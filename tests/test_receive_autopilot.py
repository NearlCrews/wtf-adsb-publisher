"""The preview receiver keeps older generations unless a release corrects a public event."""

import importlib.util
import io
import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools import privacy_inventory

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "receive_autopilot", ROOT / "deploy/ghost-preview/receive-autopilot.py"
)
receive = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(receive)
PRIVACY_SPEC = importlib.util.spec_from_file_location(
    "privacy_site_retire", ROOT / "deploy/ghost-preview/privacy_site_retire.py"
)
privacy = importlib.util.module_from_spec(PRIVACY_SPEC)
with patch.dict(sys.modules, {"privacy_inventory": privacy_inventory}):
    PRIVACY_SPEC.loader.exec_module(privacy)


def event(**changes):
    return {"id": "a", "title": "A story", "measurements": [{"key": "gs", "value": 480}], **changes}


class Uncorrected(unittest.TestCase):
    def test_fields_an_earlier_release_lacked_may_appear(self):
        added = event(
            headline_measurements=["gs", "alt_baro"],
            related=[{"path": "/stories/x/", "title": "X", "observed_start": "2026-11-01T00:00:00Z"}],
            weekly_spotlight={"note": "research"},
            registration_photo=False,
        )
        self.assertTrue(receive.uncorrected({"a": event()}, {"a": added}))

    def test_a_changed_field_is_still_a_correction(self):
        for field, before, after in (
            ("headline_measurements", ["gs"], ["gs", "alt_baro"]),
            ("title", "A story", "Another story"),
        ):
            with self.subTest(field=field):
                previous = {"a": event(**{field: before})}
                self.assertFalse(receive.uncorrected(previous, {"a": event(**{field: after})}))
        # Dropping a field an earlier release had is a correction too.
        self.assertFalse(receive.uncorrected({"a": event(headline_measurements=["gs"])}, {"a": event()}))
        self.assertFalse(receive.uncorrected({"a": event()}, {}))

    def test_a_related_story_list_never_corrects_an_event(self):
        one = [{"path": "/stories/x/", "title": "X", "observed_start": "2026-11-01T00:00:00Z"}]
        two = [*one, {"path": "/stories/y/", "title": "Y", "observed_start": "2026-10-30T00:00:00Z"}]
        for before, after in ((one, two), (two, one), (one, None), (None, one)):
            with self.subTest(before=before, after=after):
                previous = event() if before is None else event(related=before)
                current = event() if after is None else event(related=after)
                self.assertTrue(receive.uncorrected({"a": previous}, {"a": current}))


class PrivacyRetirement(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.target = str(uuid.uuid4())
        self.other = str(uuid.uuid4())
        self.term = "synthetic-private-fixture"
        self.case = {"terms": [self.term], "record_ids": [self.target], "identifiers": []}
        self.site(self.root / "site", self.other, "unrelated live content")
        self.site(self.root / "site-before-autopilot", self.target, self.term)
        self.root_patch = patch.object(receive, "ROOT", self.root)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)

    @staticmethod
    def site(root, identifier, body):
        root.mkdir()
        (root / "index.html").write_text(body)
        (root / "publication.json").write_text(json.dumps({"mode": "production"}))
        (root / "event-snapshot.json").write_text(
            json.dumps({"mode": "published", "events": [{"id": identifier, "synthetic": False}]})
        )

    def call(self, mode, value):
        return privacy.run(
            self.root,
            mode,
            io.BytesIO(json.dumps(value).encode()),
            receive.writer_lock,
            receive.inventory,
            receive.production_site,
            receive.published_events,
            receive.write_json,
            receive.sync_directory,
        )

    def assessed(self):
        result = self.call("--privacy-assess", self.case)
        self.assertTrue(result["backup_present"])
        self.assertTrue(result["backup_matches"])
        return {
            **self.case,
            "site_sha256": result["site_sha256"],
            "backup_sha256": result["backup_sha256"],
        }

    def test_retires_only_matching_old_site_and_is_idempotent(self):
        request = self.assessed()
        live_before = receive.inventory(self.root / "site")
        self.assertTrue(self.call("--privacy-retire", request)["retired"])
        self.assertEqual(receive.inventory(self.root / "site"), live_before)
        self.assertFalse((self.root / "site-before-autopilot").exists())
        self.assertFalse((self.root / "site-privacy-retired").exists())
        self.assertFalse((self.root / "privacy-retire.json").exists())
        receipts = self.root / "privacy-retirements"
        self.assertEqual(receipts.stat().st_mode & 0o777, 0o700)
        self.assertEqual(len(list(receipts.iterdir())), 1)
        self.assertEqual(next(receipts.iterdir()).stat().st_mode & 0o777, 0o600)
        again = self.call("--privacy-retire", request)
        self.assertTrue(again["retired"])
        self.assertTrue(again["already_retired"])

    def test_receiver_assessment_command_accepts_private_standard_input(self):
        output = io.StringIO()
        with (
            patch.object(receive.os, "umask"),
            patch.dict(sys.modules, {"privacy_site_retire": privacy}),
            patch.object(sys, "argv", ["receive-autopilot.py", "--privacy-assess"]),
            patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(self.case).encode()))),
            patch.object(sys, "stdout", output),
        ):
            receive.main()
        report = json.loads(output.getvalue())
        self.assertTrue(report["backup_matches"])
        self.assertNotIn(self.term, output.getvalue())
        self.assertNotIn(self.target, output.getvalue())

    def test_rejects_live_references_stale_site_and_unrelated_backup(self):
        request = self.assessed()
        (self.root / "site/index.html").write_text(self.term)
        with self.assertRaisesRegex(ValueError, "case references"):
            self.call("--privacy-retire", request)
        (self.root / "site/index.html").write_text("changed but unrelated")
        with self.assertRaisesRegex(ValueError, "site changed"):
            self.call("--privacy-retire", request)
        request = self.call("--privacy-assess", self.case)
        (self.root / "site-before-autopilot/index.html").write_text("unrelated")
        (self.root / "site-before-autopilot/event-snapshot.json").write_text(
            json.dumps({"mode": "published", "events": [{"id": self.other, "synthetic": False}]})
        )
        with self.assertRaisesRegex(ValueError, "rollback changed"):
            self.call(
                "--privacy-retire",
                {
                    **self.case,
                    "site_sha256": request["site_sha256"],
                    "backup_sha256": request["backup_sha256"],
                },
            )
        request = self.call("--privacy-assess", self.case)
        with self.assertRaisesRegex(ValueError, "no detected"):
            self.call(
                "--privacy-retire",
                {
                    **self.case,
                    "site_sha256": request["site_sha256"],
                    "backup_sha256": request["backup_sha256"],
                },
            )
        self.assertTrue((self.root / "site-before-autopilot").is_dir())

    def test_interrupted_retirement_blocks_normal_recovery_and_resumes(self):
        request = self.assessed()
        with (
            patch.object(privacy.shutil, "rmtree", side_effect=OSError("interrupted")) as remove,
            patch.object(privacy.shutil.rmtree, "avoids_symlink_attacks", True, create=True),
            self.assertRaisesRegex(OSError, "interrupted"),
        ):
            self.call("--privacy-retire", request)
        self.assertEqual(remove.call_count, 1)
        self.assertTrue((self.root / "privacy-retire.json").is_file())
        journal = (self.root / "privacy-retire.json").read_text()
        self.assertNotIn(self.term, journal)
        self.assertNotIn(self.target, journal)
        self.assertTrue((self.root / "site-privacy-retired").is_dir())
        self.assertFalse((self.root / "site-before-autopilot").exists())
        with self.assertRaisesRegex(ValueError, "privacy retirement"):
            receive.recover()
        different = {**request, "terms": ["another-private-fixture"]}
        with self.assertRaisesRegex(ValueError, "different case"):
            self.call("--privacy-retire", different)
        self.assertTrue(self.call("--privacy-retire", request)["retired"])
        self.assertFalse((self.root / "privacy-retire.json").exists())
        self.assertFalse((self.root / "site-privacy-retired").exists())

    def test_interrupted_before_rename_refuses_a_changed_rollback(self):
        request = self.assessed()
        with patch.object(Path, "rename", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.call("--privacy-retire", request)
        backup = self.root / "site-before-autopilot/index.html"
        backup.write_text(self.term + " changed")
        with self.assertRaisesRegex(ValueError, "rollback changed"):
            self.call("--privacy-retire", request)
        self.assertTrue((self.root / "privacy-retire.json").exists())
        backup.write_text(self.term)
        self.assertTrue(self.call("--privacy-retire", request)["retired"])

    def test_unsafe_inputs_and_pending_install_are_refused(self):
        for case in (
            {"terms": [self.term], "record_ids": [self.target, self.target], "identifiers": []},
            {"terms": [self.term], "record_ids": ["not-a-uuid"], "identifiers": []},
            {"terms": ["x"], "record_ids": [self.target], "identifiers": []},
            {"terms": [self.term], "record_ids": [self.target], "identifiers": ["bad"]},
        ):
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.call("--privacy-assess", case)
        (self.root / "autopilot-install.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "installation"):
            self.call("--privacy-assess", self.case)
        self.assertTrue((self.root / "site-before-autopilot").is_dir())

    def test_refuses_an_unjournaled_quarantine_and_a_forged_receipt(self):
        request = self.assessed()
        (self.root / "site-privacy-retired").mkdir()
        with self.assertRaisesRegex(ValueError, "Unjournaled"):
            self.call("--privacy-retire", request)
        (self.root / "site-privacy-retired").rmdir()
        self.assertTrue(self.call("--privacy-retire", request)["retired"])
        receipt = next((self.root / "privacy-retirements").iterdir())
        saved = json.loads(receipt.read_text())
        saved["retired"] = 1
        receipt.write_text(json.dumps(saved))
        with self.assertRaisesRegex(ValueError, "rollback changed"):
            self.call("--privacy-retire", request)

    def test_uninspectable_current_content_and_linked_rollback_are_refused(self):
        malformed = self.root / "site/broken.gz"
        malformed.write_bytes(b"not gzip")
        with self.assertRaisesRegex(ValueError, "could not be completed"):
            self.call("--privacy-assess", self.case)
        malformed.unlink()
        (self.root / "site-before-autopilot/link").symlink_to(self.root / "site/index.html")
        with self.assertRaisesRegex(ValueError, "unsupported file"):
            self.call("--privacy-assess", self.case)
        self.assertTrue((self.root / "site-before-autopilot").is_dir())

    def test_many_record_identifiers_are_checked_in_one_tree_scan(self):
        identifiers = [str(uuid.uuid4()) for _ in range(60)]
        identifiers[-1] = self.target
        with patch.object(
            privacy.privacy_inventory, "_inventory", wraps=privacy.privacy_inventory._inventory
        ) as scan:
            self.assertTrue(
                privacy._scan(self.root / "site-before-autopilot", ["unrelated-term"], identifiers, [])
            )
        self.assertEqual(scan.call_count, 1)


if __name__ == "__main__":
    unittest.main()
