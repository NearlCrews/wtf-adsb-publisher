"""Maintenance recovery preserves other operators' launch holds."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools import maintenance_fence as fence


class MaintenanceFenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.hold = self.root / "activation.hold"
        self.marker = self.root / "maintenance.json"
        self.runner = SimpleNamespace(directory=self.root, config={"activation_hold": str(self.hold)})
        self.running = {"engine": True, "discoveries": False}

    def test_recovery_restarts_recorded_services_before_releasing_its_hold(self):
        fence.begin(self.runner, self.marker, self.running)
        self.assertEqual(self.marker.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.hold.stat().st_mode & 0o777, 0o600)

        def restart(running):
            self.assertEqual(running, self.running)
            self.assertTrue(self.hold.exists())
            self.assertTrue(self.marker.exists())

        self.assertTrue(fence.recover(self.runner, self.marker, restart))
        self.assertFalse(self.hold.exists())
        self.assertFalse(self.marker.exists())
        self.assertFalse(fence.recover(self.runner, self.marker, restart))

    def test_existing_hold_is_never_replaced(self):
        self.hold.write_text("operator hold")
        with self.assertRaisesRegex(ValueError, "already exists"):
            fence.begin(self.runner, self.marker, self.running)
        self.assertEqual(self.hold.read_text(), "operator hold")
        self.assertFalse(self.marker.exists())

    def test_marker_cannot_be_the_hold(self):
        with self.assertRaisesRegex(ValueError, "must be distinct"):
            fence.begin(self.runner, self.hold, self.running)
        self.assertFalse(self.hold.exists())

    def test_changed_hold_is_never_removed_or_used_to_restart(self):
        fence.begin(self.runner, self.marker, self.running)
        self.hold.write_text(json.dumps({"maintenance_token": "another operation"}))
        with self.assertRaisesRegex(ValueError, "another operation"):
            fence.recover(self.runner, self.marker, lambda _: self.fail("unexpected restart"))
        self.assertTrue(self.hold.exists())
        self.assertTrue(self.marker.exists())

    def test_failed_restart_retains_marker_and_hold(self):
        fence.begin(self.runner, self.marker, self.running)
        with self.assertRaisesRegex(RuntimeError, "failed"):
            fence.recover(self.runner, self.marker, lambda _: (_ for _ in ()).throw(RuntimeError("failed")))
        self.assertTrue(self.hold.exists())
        self.assertTrue(self.marker.exists())
        self.assertTrue(fence.recover(self.runner, self.marker, lambda _: None))

    def test_interruption_before_hold_creation_remains_recoverable(self):
        with patch.object(fence.os, "link", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                fence.begin(self.runner, self.marker, self.running)
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.hold.exists())
        self.assertTrue(
            fence.recover(self.runner, self.marker, lambda running: self.assertEqual(running, self.running))
        )


if __name__ == "__main__":
    unittest.main()
