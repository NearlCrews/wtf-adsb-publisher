"""Ghost and MySQL refuse startup during a privacy cutover."""

import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class GhostPrivacyEntrypointTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="ghost-privacy-entrypoint-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.control = self.root / "control"
        self.control.mkdir()
        source = (ROOT / "deploy/ghost/privacy-entrypoint.sh").read_text()
        self.assertEqual(source.count("control=/run/wtf-adsb-privacy"), 1)
        self.script = self.root / "guard.sh"
        self.script.write_text(
            source.replace("control=/run/wtf-adsb-privacy", f"control={shlex.quote(str(self.control))}")
        )
        entrypoint = self.root / "docker-entrypoint.sh"
        entrypoint.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$TEST_CAPTURE"\n')
        entrypoint.chmod(0o755)
        self.capture = self.root / "args"
        self.env = {
            **os.environ,
            "PATH": str(self.root) + ":/usr/bin:/bin",
            "TEST_CAPTURE": str(self.capture),
        }

    def run_entrypoint(self, *args):
        return subprocess.run(
            ["/bin/sh", str(self.script), *args], env=self.env, capture_output=True, timeout=10, check=False
        )

    def test_clear_control_executes_original_entrypoint_with_exact_arguments(self):
        for arguments in (("mysqld", "--max-connections=50"), ("node", "current/index.js")):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.run_entrypoint(*arguments).returncode, 0)
                self.assertEqual(self.capture.read_text().splitlines(), list(arguments))

    def test_hold_or_dangling_link_blocks_startup(self):
        hold = self.control / "cutover.hold"
        for dangling in (False, True):
            with self.subTest(dangling=dangling):
                if dangling:
                    hold.symlink_to(self.root / "missing")
                else:
                    hold.touch()
                self.assertEqual(self.run_entrypoint("mysqld").returncode, 75)
                self.assertFalse(self.capture.exists())
                hold.unlink()

    def test_missing_or_symbolic_link_control_blocks_startup(self):
        self.control.rmdir()
        self.assertEqual(self.run_entrypoint("mysqld").returncode, 75)
        self.control.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(self.run_entrypoint("mysqld").returncode, 75)
        self.assertFalse(self.capture.exists())


if __name__ == "__main__":
    unittest.main()
