"""Ghost packages are privately received, case-bound, and never overwritten."""

import hashlib
import io
import json
import runpy
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from tools import privacy_ghost_receive as receive
from tools import privacy_ghost_swap as swap

INSPECT_PACKAGE = receive.baseline.inspect_package


class GhostReceiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.control = self.root / "control"
        self.control.mkdir(mode=0o755)
        self.control.chmod(0o755)
        self.transactions = self.control / "transactions"
        self.token, self.case, self.local = "a" * 32, "b" * 64, "c" * 64
        self.data = b"synthetic package"
        self.digest = hashlib.sha256(self.data).hexdigest()
        self.manifest = {
            "case_sha256": self.case,
            "local_transaction_token": self.token,
            "local_transaction_sha256": self.local,
        }
        patches = (
            patch.object(swap, "CONTROL", self.control),
            patch.object(swap, "TRANSACTIONS", self.transactions),
            patch.object(swap, "_require_root"),
            patch.object(receive.baseline, "inspect_package", side_effect=lambda *_: self.manifest),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def receive(self, data=None, **overrides):
        arguments = {
            "token": self.token,
            "package_sha256": self.digest,
            "case_sha256": self.case,
            "local_sha256": self.local,
        }
        arguments.update(overrides)
        return receive.receive(io.BytesIO(self.data if data is None else data), **arguments)

    def test_receives_privately_and_accepts_existing_matching_package(self):
        self.assertEqual(self.receive(), {"held": True, "received": True, "existing": False})
        transaction = self.transactions / ("privacy-cutover-" + self.token)
        package = transaction / "package.tar"
        self.assertEqual(package.read_bytes(), self.data)
        self.assertEqual(package.stat().st_mode & 0o777, 0o600)
        self.assertEqual(transaction.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.receive(), {"held": True, "received": True, "existing": True})

    def test_digest_or_case_mismatch_does_not_publish(self):
        with self.assertRaisesRegex(ValueError, "digest differs"):
            self.receive(b"wrong")
        self.manifest["case_sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "held case"):
            self.receive()
        transaction = self.transactions / ("privacy-cutover-" + self.token)
        self.assertFalse((transaction / "package.tar").exists())
        self.assertFalse(list(transaction.glob(".ghost-package-*")))

    def test_existing_package_is_never_replaced(self):
        self.receive()
        self.manifest["local_transaction_sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "held case"):
            self.receive(b"new data")
        package = self.transactions / ("privacy-cutover-" + self.token) / "package.tar"
        self.assertEqual(package.read_bytes(), self.data)

    def test_invalid_token_and_symlinked_transactions_refuse(self):
        with self.assertRaisesRegex(ValueError, "transaction token"):
            self.receive(token="../bad")
        self.transactions.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "control path"):
            self.receive()

    def test_rejects_an_oversized_stream_without_publishing(self):
        with patch.object(receive.cutover, "MAX_PACKAGE", 0):
            with self.assertRaisesRegex(ValueError, "size limit"):
                self.receive(b"x" * (1024**2 + 1))
        transaction = self.transactions / ("privacy-cutover-" + self.token)
        self.assertFalse((transaction / "package.tar").exists())
        self.assertFalse(list(transaction.glob(".ghost-package-*")))

    def test_verifies_a_real_package_before_publishing(self):
        from tests.test_privacy_ghost_payloads import GhostPayloadTests

        fixture = GhostPayloadTests("test_extracts_only_verified_held_payloads_with_private_permissions")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.token, self.case, self.local = fixture.token, fixture.case, fixture.local
        self.data, self.digest = fixture.package.read_bytes(), fixture.digest
        with patch.object(receive.baseline, "inspect_package", INSPECT_PACKAGE):
            self.assertEqual(self.receive(), {"held": True, "received": True, "existing": False})
        package = self.transactions / ("privacy-cutover-" + self.token) / "package.tar"
        self.assertEqual(hashlib.sha256(package.read_bytes()).hexdigest(), self.digest)

    def test_dispatches_only_known_case_bound_phases(self):
        with patch.object(receive.quiesce, "begin", return_value={"held": True, "prepared": True}) as begin:
            result = receive.run_phase("begin", self.token, self.digest, self.case, self.local, io.BytesIO())
        self.assertEqual(result, {"held": True, "prepared": True})
        begin.assert_called_once_with(
            self.transactions / ("privacy-cutover-" + self.token),
            self.token,
            self.digest,
            self.case,
            self.local,
        )
        with self.assertRaisesRegex(ValueError, "phase or token"):
            receive.run_phase("release", self.token, self.digest, self.case, self.local, io.BytesIO())
        with self.assertRaisesRegex(ValueError, "evidence"):
            receive.run_phase("begin", self.token, "bad", self.case, self.local, io.BytesIO())

    def test_installs_a_synthetic_site_only_while_ghost_exchange_is_held(self):
        from tests.test_receive_autopilot import PrivacyInstallation, privacy
        from tests.test_receive_autopilot import receive as static

        fixture = PrivacyInstallation("test_install_checks_assembled_site_and_blocks_normal_releases")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        digest, archive = fixture.archive()
        header = json.dumps({"request": fixture.case, "release_sha256": digest}).encode() + b"\n"
        guarded = []

        @contextmanager
        def guard(*_args):
            guarded.append("entered")
            try:
                yield
            finally:
                guarded.append("exited")

        with (
            patch.object(receive.exchange, "held_exchange", side_effect=guard),
            patch.object(receive, "_static_receiver", return_value=static),
            patch.object(static, "reload_preview"),
            patch.dict(sys.modules, {"privacy_site_retire": privacy}),
        ):
            result = receive.run_phase(
                "site-install", self.token, self.digest, self.case, self.local, io.BytesIO(header + archive)
            )
        self.assertTrue(result["healthy"])
        self.assertEqual(result["sha256"], digest)
        self.assertEqual(guarded, ["entered", "exited"])
        self.assertTrue((fixture.root / "privacy-release.hold").is_file())

    def test_invalid_site_header_cannot_reach_exchange_or_receiver(self):
        with patch.object(receive.exchange, "held_exchange") as held:
            with self.assertRaisesRegex(ValueError, "installation"):
                receive.run_phase(
                    "site-install", self.token, self.digest, self.case, self.local, io.BytesIO(b"{}\n")
                )
        held.assert_not_called()

    def test_static_receiver_must_match_the_installed_ghost_source(self):
        root = Path(receive.__file__).resolve().parents[1]
        static = self.root / "static"
        static.mkdir()
        for name, source in (
            ("receive-autopilot.py", root / "deploy/ghost-preview/receive-autopilot.py"),
            ("privacy_site_retire.py", root / "deploy/ghost-preview/privacy_site_retire.py"),
            ("privacy_inventory.py", root / "tools/privacy_inventory.py"),
        ):
            (static / name).write_bytes(source.read_bytes())

        def secure(path, *, private, directory=False):
            self.assertFalse(private)
            return None if directory else path.read_bytes()

        with (
            patch.object(receive, "STATIC_ROOT", static),
            patch.object(receive.swap, "_secure_read", side_effect=secure),
            patch.dict(sys.modules),
            patch.object(sys, "path", list(sys.path)),
        ):
            sys.modules.pop("privacy_site_retire", None)
            sys.modules.pop("privacy_inventory", None)
            self.assertTrue(callable(receive._static_receiver().receive_privacy))
            (static / "privacy_inventory.py").write_text("changed")
            with self.assertRaisesRegex(ValueError, "does not match"):
                receive._static_receiver()

    def test_root_script_rejects_missing_private_dependencies(self):
        tools = self.root / "script" / "tools"
        tools.mkdir(parents=True)
        script = tools / "privacy_ghost_receive.py"
        script.write_bytes(Path(receive.__file__).read_bytes())
        error = io.StringIO()
        with (
            patch("os.geteuid", return_value=0),
            patch("sys.stderr", error),
            self.assertRaises(SystemExit) as caught,
        ):
            runpy.run_path(str(script), run_name="__main__")
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("dependencies are unavailable", error.getvalue())


if __name__ == "__main__":
    unittest.main()
