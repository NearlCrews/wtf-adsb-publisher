"""Privacy discovery reports paths, never matching contents or literal terms."""

import gzip
import io
import json
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from tools import privacy_inventory

ROOT = Path(__file__).resolve().parents[1]


def tar(path, entries):
    with tarfile.open(path, "w") as archive:
        for name, data in entries:
            member = tarfile.TarInfo(name)
            if data is None:
                member.type = tarfile.SYMTYPE
                member.linkname = "elsewhere"
                archive.addfile(member)
            else:
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))


class PrivacyInventoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_finds_literal_text_utf16_and_sqlite_deleted_bytes(self):
        (self.root / "one.txt").write_text("value ABCDEF occurred")
        (self.root / "two.bin").write_bytes("different AbCdEf data".encode("utf-16le"))
        database = self.root / "evidence.sqlite3"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("PRAGMA secure_delete=OFF")
            db.execute("CREATE TABLE evidence(content TEXT)")
            db.execute("INSERT INTO evidence VALUES ('secret-abcdef-value')")
            db.execute("DELETE FROM evidence")
        result = privacy_inventory.inventory([self.root], ["abcdef"])
        names = {Path(item["path"]).name for item in result["matches"]}
        self.assertEqual(names, {"one.txt", "two.bin", "evidence.sqlite3"})
        self.assertEqual(result["unresolved"], [])

    def test_scans_compressed_nested_archive_and_flags_links(self):
        path = self.root / "backup.tar"
        tar(path, [("dump.sql.gz", gzip.compress(b"record ABCDEF")), ("link", None)])
        result = privacy_inventory.inventory([path], ["abcdef"])
        self.assertTrue(any("dump.sql" in item["path"] for item in result["matches"]))
        self.assertTrue(
            any(item["reason"] == "archive link or special entry" for item in result["unresolved"])
        )

    def test_archive_limit_is_reported_as_unresolved(self):
        path = self.root / "data.gz"
        path.write_bytes(gzip.compress(b"abcdefgh" * 20))
        with patch.object(privacy_inventory, "MAX_EXPANDED", 10):
            result = privacy_inventory.inventory([path], ["abcdef"])
        self.assertEqual(result["unresolved"][0]["reason"], "archive could not be fully inspected")

    def test_zip_contents_are_scanned_and_unsupported_archives_are_flagged(self):
        path = self.root / "site.zip"
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("story.txt", "Record ABCDEF")
        (self.root / "other.zst").write_bytes(b"opaque")
        result = privacy_inventory.inventory([self.root], ["abcdef"])
        self.assertTrue(any("story.txt" in item["path"] for item in result["matches"]))
        self.assertTrue(any(item["reason"] == "unsupported archive format" for item in result["unresolved"]))

    def test_cli_keeps_terms_private_and_refuses_existing_report(self):
        source = self.root / "source"
        source.mkdir()
        (source / "content.txt").write_text("record ABCDEF")
        terms = self.root / "terms.json"
        terms.write_text(json.dumps(["abcdef"]))
        terms.chmod(0o600)
        output = self.root / "report.json"
        args = [
            sys.executable,
            str(ROOT / "tools/privacy_inventory.py"),
            "--terms",
            str(terms),
            "--root",
            str(source),
            "--output",
            str(output),
        ]
        result = subprocess.run(args, check=True, capture_output=True, text=True)
        self.assertNotIn("abcdef", result.stdout.lower())
        self.assertNotIn("abcdef", output.read_text().lower())
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        failed = subprocess.run(args, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertNotIn("abcdef", failed.stderr.lower())
        terms.chmod(0o644)
        self.assertNotEqual(
            subprocess.run(args[:-1] + [str(self.root / "other.json")], capture_output=True).returncode, 0
        )
        terms.chmod(0o600)
        public = self.root / "public"
        public.mkdir(mode=0o755)
        self.assertNotEqual(
            subprocess.run(args[:-1] + [str(public / "report.json")], capture_output=True).returncode, 0
        )


if __name__ == "__main__":
    unittest.main()
