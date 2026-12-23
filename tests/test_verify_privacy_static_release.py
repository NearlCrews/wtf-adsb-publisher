"""Preflight the exact private release and its held privacy case."""

import hashlib
import io
import json
import tarfile
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from tools import verify_privacy_static_release as verify


class VerifyPrivacyStaticReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.target, self.other = str(uuid.uuid4()), str(uuid.uuid4())
        self.request = self.root / "request.json"
        self.request.write_text(
            json.dumps(
                {"terms": ["private-fixture"], "record_ids": [self.target], "identifiers": ["private-path"]}
            )
        )
        self.hold = self.root / "activation.hold"
        self.hold.touch(mode=0o600)
        self.request.chmod(0o600)
        self.archive = self.root / "release.tar.gz"
        self.release()

    def release(self, *, body="clean page", record=None, mode="production", extra=None):
        files = {
            "index.html": body.encode(),
            "publication.json": json.dumps({"mode": mode}).encode(),
            "event-snapshot.json": json.dumps(
                {"mode": "published", "events": [{"id": record or self.other, "synthetic": False}]}
            ).encode(),
        }
        files.update(extra or {})
        manifest = json.dumps(
            {name: hashlib.sha256(content).hexdigest() for name, content in files.items()}
        ).encode()
        with tarfile.open(self.archive, "w:gz") as archive:
            for name, content in [("manifest.json", manifest), *(("site/" + k, v) for k, v in files.items())]:
                item = tarfile.TarInfo(name)
                item.size = len(content)
                archive.addfile(item, io.BytesIO(content))
        self.archive.chmod(0o600)
        self.digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()

    def check(self):
        return verify.verify(self.request, self.hold, self.archive, self.digest)

    def test_clean_production_archive_is_bound_to_request_and_archive(self):
        result = self.check()
        self.assertEqual(result["release_sha256"], self.digest)
        self.assertTrue(result["hold_present"])
        self.assertEqual(len(result["case_sha256"]), 64)
        self.assertEqual(len(result["site_sha256"]), 64)
        self.assertTrue(self.hold.exists())

    def test_refuses_selected_event_terms_and_identifiers(self):
        for change in (
            {"record": self.target},
            {"body": "private-fixture"},
            {"extra": {"private-path/data": b"data"}},
        ):
            with self.subTest(change=change):
                self.release(**change)
                with self.assertRaises(ValueError):
                    self.check()

    def test_refuses_preview_missing_hold_or_incorrect_digest(self):
        self.release(mode="preview")
        with self.assertRaises(ValueError):
            self.check()
        self.release()
        with self.assertRaises(ValueError):
            verify.verify(self.request, self.hold, self.archive, "a" * 64)
        self.hold.unlink()
        with self.assertRaises(ValueError):
            self.check()

    def test_refuses_content_the_scanner_cannot_inspect(self):
        self.release(extra={"assets/unknown.rar": b"opaque"})
        with self.assertRaisesRegex(ValueError, "scan"):
            self.check()

    def test_input_change_during_scan_is_refused(self):
        original = verify.privacy._site

        def change(*args):
            result = original(*args)
            self.hold.write_text("changed")
            return result

        with patch.object(verify.privacy, "_site", side_effect=change):
            with self.assertRaisesRegex(ValueError, "changed"):
                self.check()


if __name__ == "__main__":
    unittest.main()
