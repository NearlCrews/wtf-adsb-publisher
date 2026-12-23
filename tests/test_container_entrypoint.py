"""Publisher jobs respect a durable privacy cutover fence."""

import contextlib
import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("container_entrypoint", ROOT / "deploy/container/entrypoint.py")
entrypoint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entrypoint)


class EntrypointPrivacyHoldTests(unittest.TestCase):
    def test_cutover_marker_blocks_jobs_when_the_normal_hold_is_absent(self):
        self.addCleanup(os.umask, os.umask(0o077))
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            hold = directory / "activation.hold"
            marker = directory / "privacy-cutover.hold"
            marker.touch()
            with (
                patch.dict(os.environ, {"PUBLISHER_ACTIVATION_HOLD": str(hold)}),
                patch.object(entrypoint.os, "execv") as execute,
                contextlib.redirect_stderr(io.StringIO()),
            ):
                for role in ("publish", "write", "weekly"):
                    with self.subTest(role=role):
                        self.assertEqual(entrypoint.main([role]), 75)
                execute.assert_not_called()
            marker.unlink()
            marker.symlink_to(directory / "missing")
            with (
                patch.dict(os.environ, {"PUBLISHER_ACTIVATION_HOLD": str(hold)}),
                patch.object(entrypoint.os, "execv") as execute,
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(entrypoint.main(["publish"]), 75)
                execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
