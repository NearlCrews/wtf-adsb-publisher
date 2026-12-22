"""Privacy discovery reports paths, never matching contents or literal terms."""

import bz2
import gzip
import io
import json
import lzma
import os
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
import unittest
import warnings
import zipfile
from contextlib import closing, redirect_stderr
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

    def test_unreadable_directory_is_not_silently_skipped(self):
        hidden = self.root / "unreadable"
        hidden.mkdir()
        (hidden / "evidence.txt").write_text("private abcdef")
        (self.root / "visible.txt").write_text("public abcdef")
        real_scandir = os.scandir

        def scandir(path):
            if Path(path) == hidden:
                raise PermissionError("access denied")
            return real_scandir(path)

        with patch.object(privacy_inventory.os, "scandir", side_effect=scandir):
            result = privacy_inventory.inventory([self.root], ["abcdef"])
        self.assertEqual([item["path"] for item in result["matches"]], [str(self.root / "visible.txt")])
        self.assertEqual(
            result["unresolved"], [{"path": str(hidden), "reason": "directory could not be read"}]
        )

    def test_duplicate_archive_members_and_zip_special_entries_are_unresolved(self):
        tar(self.root / "duplicate.tar", [("same.txt", b"unrelated"), ("same.txt", b"private abcdef")])
        special = zipfile.ZipInfo("pipe")
        special.create_system = 3
        special.external_attr = (stat.S_IFIFO | 0o600) << 16
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(self.root / "duplicate.zip", "w") as archive:
                archive.writestr("same.txt", "unrelated")
                archive.writestr("same.txt", "private abcdef")
                archive.writestr(special, b"")
        result = privacy_inventory.inventory([self.root], ["abcdef"])
        paths = {item["path"] for item in result["matches"]}
        self.assertIn(str(self.root / "duplicate.tar") + "!same.txt", paths)
        self.assertIn(str(self.root / "duplicate.zip") + "!same.txt", paths)
        reasons = [item["reason"] for item in result["unresolved"]]
        self.assertEqual(reasons.count("duplicate archive member name"), 2)
        self.assertEqual(reasons.count("archive special entry"), 1)

    def test_zip_directory_with_compressed_content_is_scanned_and_unresolved(self):
        path = self.root / "directory.zip"
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("unexpected/", "private abcdef")
        result = privacy_inventory.inventory([path], ["abcdef"])
        self.assertEqual([item["path"] for item in result["matches"]], [str(path) + "!unexpected/"])
        self.assertIn("archive directory contains data", [item["reason"] for item in result["unresolved"]])

    def test_finds_escaped_and_normalized_terms_in_files_and_nested_archives(self):
        term = "Müller & Sons"
        (self.root / "json.txt").write_text(json.dumps({"owner": term}, ensure_ascii=True))
        (self.root / "html.txt").write_text("Müller &amp; Sons")
        (self.root / "url.txt").write_text("M%C3%BCller%20%26%20Sons")
        (self.root / "normalized.txt").write_text(unicodedata.normalize("NFD", term))
        tar(self.root / "saved.tar", [("record.json.gz", gzip.compress(json.dumps(term).encode()))])
        result = privacy_inventory.inventory([self.root], [term])
        names = {Path(item["path"].split("!")[0]).name for item in result["matches"]}
        self.assertEqual(names, {"json.txt", "html.txt", "url.txt", "normalized.txt", "saved.tar"})
        self.assertEqual(result["unresolved"], [])

    def test_encoded_match_across_chunk_boundary(self):
        path = self.root / "content"
        # Use a UTF-8 URL representation with a match crossing a read boundary.
        path.write_bytes(b"x" * 63 + b"M%C3%BCller%20%26%20Sons")
        with patch.object(privacy_inventory, "CHUNK", 64):
            result = privacy_inventory.inventory([path], ["Müller & Sons"])
        self.assertEqual([item["path"] for item in result["matches"]], [str(path)])

    def test_scans_compressed_nested_archive_and_flags_links(self):
        path = self.root / "backup.tar"
        tar(path, [("dump.sql.gz", gzip.compress(b"record ABCDEF")), ("link", None)])
        result = privacy_inventory.inventory([path], ["abcdef"])
        self.assertTrue(any("dump.sql" in item["path"] for item in result["matches"]))
        self.assertTrue(
            any(item["reason"] == "archive link or special entry" for item in result["unresolved"])
        )

    def test_gzip_member_path_cannot_be_confused_with_a_separate_file(self):
        (self.root / "record").write_text("unrelated")
        compressed = self.root / "record.gz"
        compressed.write_bytes(gzip.compress(b"sensitive abcdef"))
        result = privacy_inventory.inventory([self.root], ["abcdef"])
        self.assertEqual([item["path"] for item in result["matches"]], [str(compressed) + "!gzip"])

    def test_old_tar_inside_tgz_is_scanned_without_tar_magic(self):
        data = b"record abcdef"
        member = tarfile.TarInfo("record.txt")
        member.size = len(data)
        header = bytearray(member.tobuf(format=tarfile.USTAR_FORMAT))
        header[257:265] = b"\0" * 8
        header[148:156] = b" " * 8
        header[148:156] = f"{sum(header):06o}\0 ".encode()
        content = bytes(header) + data + b"\0" * (512 - len(data)) + b"\0" * 1024
        path = self.root / "archive.tgz"
        path.write_bytes(gzip.compress(content))
        result = privacy_inventory.inventory([path], ["abcdef"])
        self.assertTrue(any("!gzip.tar!record.txt" in item["path"] for item in result["matches"]))
        self.assertEqual(result["unresolved"], [])

    def test_recognizes_archives_without_extensions_and_flags_unsupported_formats(self):
        inner = io.BytesIO()
        with zipfile.ZipFile(inner, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("record", "sensitive ABCDEF")
        (self.root / "nested").write_bytes(gzip.compress(inner.getvalue()))
        (self.root / "unidentified").write_bytes(b"7z\xbc\xaf\x27\x1copaque")
        result = privacy_inventory.inventory([self.root], ["abcdef"])
        self.assertTrue(any("nested!gzip!record" in item["path"] for item in result["matches"]))
        self.assertTrue(
            any(
                item["path"].endswith("unidentified") and item["reason"] == "unsupported archive format"
                for item in result["unresolved"]
            )
        )

    def test_separator_in_real_names_is_reported_as_ambiguous(self):
        (self.root / "ordinary!name").write_text("abcdef")
        with zipfile.ZipFile(self.root / "bundle.zip", "w") as archive:
            archive.writestr("entry!name", "abcdef")
        result = privacy_inventory.inventory([self.root], ["abcdef"])
        self.assertEqual(
            {item["reason"] for item in result["unresolved"]},
            {"ambiguous filesystem path", "ambiguous archive member name"},
        )

    def test_common_linux_compression_is_scanned_and_corruption_is_unresolved(self):
        (self.root / "data.bz2").write_bytes(bz2.compress(b"record abcdef"))
        (self.root / "data.xz").write_bytes(lzma.compress(b"record abcdef"))
        (self.root / "broken.xz").write_bytes(b"\xfd7zXZ\x00invalid")
        if privacy_inventory.zstd is not None:
            (self.root / "data.zst").write_bytes(privacy_inventory.zstd.compress(b"record abcdef"))
            (self.root / "broken.zst").write_bytes(b"\x28\xb5\x2f\xfdinvalid")
        else:
            (self.root / "data.zst").write_bytes(b"\x28\xb5\x2f\xfdopaque")
        result = privacy_inventory.inventory([self.root], ["abcdef"])
        names = {Path(item["path"].split("!")[0]).name for item in result["matches"]}
        expected = {"data.bz2", "data.xz"}
        if privacy_inventory.zstd is not None:
            expected.add("data.zst")
        self.assertEqual(names, expected)
        self.assertTrue(any(item["path"].endswith("broken.xz") for item in result["unresolved"]))
        if privacy_inventory.zstd is None:
            self.assertTrue(any(item["path"].endswith("data.zst") for item in result["unresolved"]))
        else:
            self.assertTrue(any(item["path"].endswith("broken.zst") for item in result["unresolved"]))

    def test_xz_concatenation_and_decoder_memory_limit(self):
        path = self.root / "joined.xz"
        path.write_bytes(lzma.compress(b"private abc") + lzma.compress(b"def content"))
        with patch.object(privacy_inventory, "CHUNK", 3):
            result = privacy_inventory.inventory([path], ["abcdef"])
        self.assertTrue(any(item["path"].endswith("!xz") for item in result["matches"]))
        self.assertEqual(result["unresolved"], [])
        with patch.object(privacy_inventory, "MAX_DECODER_MEMORY", 1024 * 1024):
            limited = privacy_inventory.inventory([path], ["abcdef"])
        self.assertEqual(limited["unresolved"][0]["reason"], "archive could not be fully inspected")

    def test_bzip2_concatenation_and_trailing_data_are_not_silently_ignored(self):
        path = self.root / "joined.bz2"
        path.write_bytes(bz2.compress(b"private abc") + bz2.compress(b"def content"))
        with patch.object(privacy_inventory, "CHUNK", 3):
            result = privacy_inventory.inventory([path], ["abcdef"])
        self.assertTrue(any(item["path"].endswith("!bzip2") for item in result["matches"]))
        self.assertEqual(result["unresolved"], [])
        path.write_bytes(bz2.compress(b"ordinary") + gzip.compress(b"private abcdef"))
        result = privacy_inventory.inventory([path], ["abcdef"])
        self.assertEqual(result["unresolved"][0]["reason"], "archive could not be fully inspected")

    def test_zstandard_is_unresolved_when_runtime_lacks_decoder(self):
        path = self.root / "saved.zst"
        path.write_bytes(b"\x28\xb5\x2f\xfdopaque")
        with patch.object(privacy_inventory, "zstd", None):
            result = privacy_inventory.inventory([path], ["abcdef"])
        self.assertEqual(result["unresolved"], [{"path": str(path), "reason": "unsupported archive format"}])

    def test_archive_limit_is_reported_as_unresolved(self):
        path = self.root / "data.gz"
        path.write_bytes(gzip.compress(b"abcdefgh" * 20))
        with patch.object(privacy_inventory, "MAX_EXPANDED", 10):
            result = privacy_inventory.inventory([path], ["abcdef"])
        self.assertEqual(result["unresolved"][0]["reason"], "archive could not be fully inspected")

    def test_expansion_budget_applies_to_each_supported_compressor(self):
        samples = {"bz2": bz2.compress(b"x" * 100), "xz": lzma.compress(b"x" * 100)}
        if privacy_inventory.zstd is not None:
            samples["zst"] = privacy_inventory.zstd.compress(b"x" * 100)
        with patch.object(privacy_inventory, "MAX_EXPANDED", 10):
            for suffix, data in samples.items():
                with self.subTest(suffix=suffix):
                    path = self.root / ("compressed." + suffix)
                    path.write_bytes(data)
                    result = privacy_inventory.inventory([path], ["abcdef"])
                    self.assertEqual(
                        result["unresolved"][0]["reason"], "archive could not be fully inspected"
                    )

    def test_zip_contents_are_scanned_and_unsupported_archives_are_flagged(self):
        path = self.root / "site.zip"
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("story.txt", "Record ABCDEF")
        (self.root / "other.7z").write_bytes(b"opaque")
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

    def test_cli_saves_incomplete_report_and_exits_nonzero(self):
        source = self.root / "source"
        source.mkdir()
        (source / "unreadable-link").symlink_to(self.root / "missing")
        terms = self.root / "terms.json"
        terms.write_text(json.dumps(["abcdef"]))
        terms.chmod(0o600)
        output = self.root / "report.json"
        result = subprocess.run(
            [
                sys.executable,
                str(ROOT / "tools/privacy_inventory.py"),
                "--terms",
                str(terms),
                "--root",
                str(source),
                "--output",
                str(output),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["unresolved"], 1)
        self.assertEqual(json.loads(output.read_text())["unresolved"][0]["reason"], "symbolic link")
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("abcdef", result.stdout + result.stderr)

    def test_terms_read_is_bounded_when_size_changes_after_stat(self):
        terms = self.root / "terms.json"
        terms.write_bytes(b'["abcdef"]' + b" " * (64 * 1024))
        terms.chmod(0o600)
        output = self.root / "report.json"
        real_fstat = os.fstat

        def stale_size(fd):
            values = list(real_fstat(fd))
            values[stat.ST_SIZE] = 1
            return os.stat_result(values)

        args = [
            "privacy_inventory.py",
            "--terms",
            str(terms),
            "--root",
            str(self.root),
            "--output",
            str(output),
        ]
        error = io.StringIO()
        with (
            patch.object(sys, "argv", args),
            patch.object(privacy_inventory.os, "fstat", side_effect=stale_size),
            redirect_stderr(error),
            self.assertRaises(SystemExit) as raised,
        ):
            privacy_inventory.main()
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("exceeds the size limit", error.getvalue())
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
