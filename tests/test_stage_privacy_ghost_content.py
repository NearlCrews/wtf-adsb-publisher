"""Ghost content staging is case-bound and refuses unresolved references."""

import gzip
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools import (
    restore_ghost_backup,
    stage_privacy_ghost_database,
    stage_privacy_replacement,
    website_backup,
)
from tools import stage_privacy_ghost_content as stage
from wtf_adsb_publisher import autopilot, public_events


def add(archive, name, data):
    member = tarfile.TarInfo(name)
    member.size = len(data)
    archive.addfile(member, io.BytesIO(data))


class GhostContentStagingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ("backup", "case", "assessment", "ownership", "database", "selection", "output"):
            (self.root / name).mkdir(mode=0o700)
        self.backup = self.root / "backup/ghost.tar"
        self.case = self.root / "case/case.json"
        self.assessment = self.root / "assessment/assessment.json"
        self.ownership = self.root / "ownership/ownership.json"
        self.sql = self.root / "database/ghost.sql.gz"
        self.receipt = self.root / "database/receipt.json"
        self.selection = self.root / "selection/files.json"
        self.destination = self.root / "output/held"
        event, record, post = str(uuid.uuid4()), str(uuid.uuid4()), "a" * 24
        self.write(self.case, {"event_ids": [event], "terms": ["fixture-private"]})
        self.write(
            self.ownership,
            {
                "version": 1,
                "sensitive": True,
                "records": [
                    {
                        "record_id": record,
                        "owner_tag": autopilot.owner_tag(record),
                        "claims": [{"path": "/stories/test-case/", "ghost_id": post, "released": True}],
                    }
                ],
            },
        )
        self.write(
            self.assessment,
            {
                "version": 1,
                "held": True,
                "sensitive": True,
                "case_sha256": stage_privacy_replacement._digest(self.case),
                "ghost_ownership_sha256": stage_privacy_replacement._digest(self.ownership),
                "candidates": [],
            },
        )
        content = io.BytesIO()
        with tarfile.open(fileobj=content, mode="w:gz") as archive:
            add(archive, "images/private.jpg", b"fixture-private image")
            add(archive, "images/keep.jpg", b"unrelated image")
            member = tarfile.TarInfo("themes/casper")
            member.type, member.linkname = tarfile.SYMTYPE, "/var/lib/ghost/current/content/themes/casper"
            archive.addfile(member)
        payloads = {
            "ghost.sql.gz": gzip.compress(
                b"CREATE TABLE test (id INT);\n-- Dump completed on 2026-12-22 12:34:56\n"
            ),
            "content.tar.gz": content.getvalue(),
            "configuration.tar.gz": gzip.compress(b"private configuration"),
        }
        checksums = "".join(
            f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in payloads.items()
        )
        with tarfile.open(self.backup, "w:") as archive:
            for name, data in payloads.items():
                add(archive, name, data)
            add(archive, "SHA256SUMS", checksums.encode())
            add(archive, "manifest.txt", b"fixture\n")
        self.backup.chmod(0o600)
        self.sql.write_bytes(
            gzip.compress(
                stage_privacy_ghost_database.HELD_SQL_PREFIX
                + b"CREATE TABLE test (id INT);\n-- Dump completed on 2026-12-22 12:34:56\n"
            )
        )
        self.sql.chmod(0o600)
        self.expected = {
            "case_sha256": stage_privacy_replacement._digest(self.case),
            "ghost_backup_sha256": stage_privacy_replacement._digest(self.backup),
            "staged_sql_sha256": stage_privacy_replacement._digest(self.sql),
        }
        self.write(
            self.receipt,
            {
                "version": 1,
                "held": True,
                "sensitive": True,
                **self.expected,
                "assessment_sha256": stage_privacy_replacement._digest(self.assessment),
                "ghost_ownership_sha256": stage_privacy_replacement._digest(self.ownership),
            },
        )
        self.write(self.selection, {"version": 1, **self.expected, "files": ["images/private.jpg"]})

    @staticmethod
    def write(path, value):
        public_events.write_json_atomic(path, value, private=True)

    def run_stage(self):
        return stage.stage(
            self.backup,
            self.case,
            self.assessment,
            self.ownership,
            self.sql.parent,
            self.selection,
            self.destination,
        )

    def restore(self, archive, marker, root, *, allowed_root, inspect):
        self.assertEqual(allowed_root, self.destination.parent)
        website_backup.verify_ghost(archive)
        with tempfile.TemporaryDirectory(dir=root) as directory:
            extracted = Path(directory)
            restore_ghost_backup._extract_content(archive, extracted)
            self.assertFalse((extracted / "images/private.jpg").exists())
            self.assertEqual((extracted / "images/keep.jpg").read_bytes(), b"unrelated image")
            self.assertTrue((extracted / "themes/casper").is_symlink())
            result = inspect("isolated-mysql", "isolated-ghost")
        return {"tables": 1, "published_posts": 0, "inspection": result}

    def test_stages_selected_content_and_rehearses_with_held_database(self):
        with (
            patch.object(stage.restore_ghost_backup, "restore", side_effect=self.restore),
            patch.object(stage.restore_ghost_backup, "_command", return_value=b""),
            patch.object(
                stage.database, "_scan", return_value={"columns": 4, "values": 5, "matches": []}
            ) as scan,
        ):
            result = self.run_stage()
        self.assertEqual(result["files_removed"], 1)
        self.assertTrue(result["held"])
        self.assertIn("images/private.jpg", scan.call_args.args[2])
        self.assertIn("private.jpg", scan.call_args.args[2])
        self.assertEqual({p.name for p in self.destination.iterdir()}, {"content.tar.gz", "receipt.json"})
        receipt = json.loads((self.destination / "receipt.json").read_text())
        self.assertEqual(
            receipt["content_sha256"], stage_privacy_replacement._digest(self.destination / "content.tar.gz")
        )
        self.assertEqual(stage_privacy_replacement._digest(self.backup), self.expected["ghost_backup_sha256"])
        self.assertEqual(stage_privacy_replacement._digest(self.sql), self.expected["staged_sql_sha256"])

    def test_unremoved_case_reference_refuses(self):
        self.write(self.selection, {"version": 1, **self.expected, "files": []})
        with (
            patch.object(stage.restore_ghost_backup, "_command", return_value=b""),
            self.assertRaises(ValueError),
        ):
            self.run_stage()
        self.assertFalse(self.destination.exists())

    def test_shared_database_reference_refuses(self):
        with (
            patch.object(stage.restore_ghost_backup, "restore", side_effect=self.restore),
            patch.object(stage.restore_ghost_backup, "_command", return_value=b""),
            patch.object(stage.database, "_scan", return_value={"columns": 4, "values": 5, "matches": [{}]}),
            self.assertRaisesRegex(ValueError, "database still refers"),
        ):
            self.run_stage()
        self.assertFalse(self.destination.exists())

    def test_invalid_or_changed_selection_refuses(self):
        for files in (
            ["../outside"],
            ["themes/casper"],
            ["images//file"],
            ["images/private.jpg"] * 2,
            ["images/missing.jpg"],
        ):
            with self.subTest(files=files):
                self.write(self.selection, {"version": 1, **self.expected, "files": files})
                with (
                    patch.object(stage.restore_ghost_backup, "_command", return_value=b""),
                    self.assertRaises(ValueError),
                ):
                    self.run_stage()
                self.assertFalse(self.destination.exists())
        self.write(self.selection, {"version": 1, **{**self.expected, "case_sha256": "0" * 64}, "files": []})
        with self.assertRaises(ValueError):
            self.run_stage()

    def test_unrecognized_symlink_refuses(self):
        content = self.root / "tree"
        content.mkdir()
        (content / "outside").symlink_to("/etc")
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            stage._scan_content(content, stage.privacy_inventory._patterns(["fixture-private"]))

    def test_selected_symlink_is_not_removed(self):
        root = self.root / "tree"
        (root / "images").mkdir(parents=True)
        path = root / "images/target.jpg"
        path.symlink_to("/etc/passwd")
        with self.assertRaises(ValueError):
            stage._remove_content(root, ["images/target.jpg"])
        self.assertTrue(path.is_symlink())

    def test_duplicate_content_under_another_name_refuses(self):
        root = self.root / "tree"
        (root / "images").mkdir(parents=True)
        (root / "images/selected.jpg").write_bytes(b"opaque image bytes")
        (root / "images/another.jpg").write_bytes(b"opaque image bytes")
        digests = stage._remove_content(root, ["images/selected.jpg"])
        with self.assertRaisesRegex(ValueError, "duplicates"):
            stage._scan_content(root, stage.privacy_inventory._patterns(["fixture-private"]), digests)

    def test_insufficient_space_refuses_before_extracting(self):
        with (
            patch.object(stage.shutil, "disk_usage", return_value=SimpleNamespace(free=0)),
            patch.object(stage.restore_ghost_backup, "_extract_content") as extract,
            self.assertRaisesRegex(ValueError, "space"),
        ):
            self.run_stage()
        extract.assert_not_called()
        self.assertFalse(self.destination.exists())

    def test_changed_held_sql_refuses_before_extracting(self):
        with self.sql.open("ab") as stream:
            stream.write(b"changed")
        with (
            patch.object(stage.restore_ghost_backup, "_extract_content") as extract,
            self.assertRaises(ValueError),
        ):
            self.run_stage()
        extract.assert_not_called()
        self.assertFalse(self.destination.exists())

    def test_resized_image_url_is_detected_as_a_shared_reference(self):
        url = b"https://example.test/content/images/size/w600/private.jpg"
        row = b"posts\thtml\t" + url.hex().encode()
        with (
            patch.object(stage.database, "_columns", return_value=[("posts", "html")]),
            patch.object(stage.database, "_query", return_value=[row]),
        ):
            result = stage.database._scan("isolated", ["fixture-private"], ["private.jpg"])
        self.assertTrue(result["matches"][0]["identifier"])


if __name__ == "__main__":
    unittest.main()
