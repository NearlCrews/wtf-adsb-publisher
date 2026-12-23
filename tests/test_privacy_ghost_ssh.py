"""Ghost coordination uses pinned SSH and bounded private receipts."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import privacy_ghost_ssh as ssh


class GhostSSHTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.key, self.hosts = self.root / "key", self.root / "known_hosts"
        for path in (self.key, self.hosts):
            path.write_text("synthetic")
            path.chmod(0o600)
        self.transport = ssh.Transport("operator@website.example", self.key, self.hosts, "website.example")
        self.evidence = {
            "token": "a" * 32,
            "package_sha256": "b" * 64,
            "case_sha256": "c" * 64,
            "local_sha256": "d" * 64,
        }
        self.original_popen = subprocess.Popen

    def test_pinned_ssh_command_and_binary_stream(self):
        package = self.root / "package"
        package.write_bytes(b"synthetic package")
        commands = []

        def fake(command, **kwargs):
            commands.append(command)
            script = 'import sys; data=sys.stdin.buffer.read(); print(\'{"held":true}\' if data == b"synthetic package" else "bad")'
            return self.original_popen(["python3", "-c", script], **kwargs)

        with patch.object(ssh.subprocess, "Popen", side_effect=fake), package.open("rb") as stream:
            result = self.transport("receive", self.evidence, stream)
        self.assertEqual(result, {"held": True})
        self.assertIn("StrictHostKeyChecking=yes", commands[0])
        self.assertIn("GlobalKnownHostsFile=/dev/null", commands[0])
        self.assertIn("VerifyHostKeyDNS=no", commands[0])
        self.assertIn("HostKeyAlias=website.example", commands[0])
        self.assertIn("UserKnownHostsFile=" + str(self.hosts), commands[0])
        self.assertIn(ssh.RECEIVER, commands[0])
        self.assertNotIn("synthetic package", commands[0])

    def test_static_install_stream_uses_the_same_pinned_transport(self):
        payload = self.root / "release"
        payload.write_bytes(b"private request and archive")
        commands = []

        def fake(command, **kwargs):
            commands.append(command)
            script = 'import sys; data=sys.stdin.buffer.read(); print(\'{"healthy":true}\' if data == b"private request and archive" else "bad")'
            return self.original_popen(["python3", "-c", script], **kwargs)

        with patch.object(ssh.subprocess, "Popen", side_effect=fake), payload.open("rb") as stream:
            self.assertEqual(self.transport("site-install", self.evidence, stream), {"healthy": True})
        self.assertIn("site-install", commands[0])
        self.assertIn("StrictHostKeyChecking=yes", commands[0])
        self.assertNotIn("private request and archive", commands[0])

    def test_static_retirement_phases_require_private_streams(self):
        payload = self.root / "request"
        payload.write_bytes(b"private request")
        commands = []

        def fake(command, **kwargs):
            commands.append(command)
            return self.original_popen(
                ["python3", "-c", 'import sys; sys.stdin.buffer.read(); print("{}")'], **kwargs
            )

        with patch.object(ssh.subprocess, "Popen", side_effect=fake):
            for phase in ("site-assess", "site-retire"):
                with self.subTest(phase=phase), payload.open("rb") as stream:
                    self.assertEqual(self.transport(phase, self.evidence, stream), {})
                with self.assertRaises(ValueError):
                    self.transport(phase, self.evidence, None)
        self.assertEqual([command[-5] for command in commands], ["site-assess", "site-retire"])

    def test_invalid_target_credentials_or_operation_refuse_before_execution(self):
        for target in ("-oProxyCommand=bad", "operator@bad host", "operator@-bad", "operator@a..b"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                ssh.Transport(target, self.key, self.hosts, "website.example")
        self.key.chmod(0o644)
        with self.assertRaises(ValueError):
            self.transport("begin", self.evidence, None)
        self.key.chmod(0o600)
        with self.assertRaises(ValueError):
            self.transport("release", self.evidence, None)
        with self.assertRaises(ValueError):
            self.transport("receive", {**self.evidence, "case_sha256": "bad"}, None)

    def test_reply_size_and_timeout_are_bounded(self):
        def launcher(script):
            return lambda _command, **kwargs: self.original_popen(["python3", "-c", script], **kwargs)

        with (
            patch.object(ssh, "MAX_REPLY", 8),
            patch.object(ssh.subprocess, "Popen", side_effect=launcher('print("x" * 100)')),
        ):
            with self.assertRaisesRegex(ValueError, "exceeds"):
                self.transport("begin", self.evidence, None)
        with (
            patch.object(ssh, "TIMEOUT", 0.02),
            patch.object(ssh.subprocess, "Popen", side_effect=launcher("import time; time.sleep(2)")),
        ):
            with self.assertRaisesRegex(TimeoutError, "timed out"):
                self.transport("begin", self.evidence, None)


if __name__ == "__main__":
    unittest.main()
