"""A privacy recovery ledger cannot be mistaken for publishable state."""

import json
import tempfile
import unittest
from pathlib import Path

from wtf_adsb_publisher import autopilot, public_events


class HeldLedgerTests(unittest.TestCase):
    def setUp(self):
        self.ledger = public_events.new_ledger("2026-10-01")
        self.ledger["privacy_ledger_staging"] = True

    def test_reader_and_ledger_validation_refuse_the_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.json"
            path.write_text(json.dumps(self.ledger))
            with self.assertRaisesRegex(ValueError, "staged privacy ledger"):
                public_events.read_json(path)
        with self.assertRaisesRegex(ValueError, "staged privacy ledger"):
            public_events._validate_ledger(self.ledger)
        with self.assertRaisesRegex(ValueError, "staged privacy ledger"):
            public_events.export_snapshot(self.ledger, mode="review")

    def test_direct_stage_and_publish_refuse_before_contacting_ghost(self):
        class NoGhost:
            def inventory(self):
                raise AssertionError("A held ledger must not contact Ghost")

        with self.assertRaisesRegex(ValueError, "staged privacy ledger"):
            autopilot.require_story_scheme(self.ledger)
        with self.assertRaisesRegex(ValueError, "staged privacy ledger"):
            autopilot.stage(self.ledger, [], at="2026-10-01T00:00:00Z")
        with self.assertRaisesRegex(ValueError, "staged privacy ledger"):
            autopilot.publish(self.ledger, NoGhost(), persist=lambda _: None)

    def test_any_marker_value_stays_held(self):
        self.ledger["privacy_ledger_staging"] = False
        with self.assertRaisesRegex(ValueError, "staged privacy ledger"):
            public_events._validate_ledger(self.ledger)


if __name__ == "__main__":
    unittest.main()
