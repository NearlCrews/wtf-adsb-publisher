"""A stale Ghost backup must never be accepted as the live source."""

import gzip
import hashlib
import io
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

from tools import privacy_ghost_baseline as baseline
from wtf_adsb_publisher import wire


class GhostBaselineTests(unittest.TestCase):
    def test_database_comparison_ignores_only_dump_completion_time(self):
        def dump(body, stamp):
            return io.BytesIO(gzip.compress(body + b"\n-- Dump completed on " + stamp + b"\n"))

        baseline.compare_sql(
            dump(b"INSERT INTO t VALUES (1);", b"2026-12-22 12:34:56"),
            dump(b"INSERT INTO t VALUES (1);", b"2026-12-23  0:00:01"),
        )
        with self.assertRaisesRegex(ValueError, "changed"):
            baseline.compare_sql(
                dump(b"INSERT INTO t VALUES (1);", b"2026-12-22 12:34:56"),
                dump(b"INSERT INTO t VALUES (2);", b"2026-12-23  0:00:01"),
            )
        with self.assertRaisesRegex(ValueError, "completion"):
            baseline.compare_sql(io.BytesIO(gzip.compress(b"no footer")), dump(b"x", b"2026-12-22 12:34:56"))

    def test_content_comparison_checks_names_bytes_and_modes(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work) / "content"
            (root / "images").mkdir(parents=True)
            file = root / "images" / "sample.jpg"
            file.write_bytes(b"before")
            archive = Path(work) / "content.tar.gz"
            subprocess.run(["tar", "-czf", str(archive), "-C", str(root), "."], check=True)
            with archive.open("rb") as stream:
                baseline.compare_content(stream, root)
            original_mode = root.stat().st_mode & 0o777
            os.chmod(root, 0o700 if original_mode != 0o700 else 0o755)
            with archive.open("rb") as stream, self.assertRaisesRegex(ValueError, "changed"):
                baseline.compare_content(stream, root)
            os.chmod(root, original_mode)
            file.write_bytes(b"after")
            with archive.open("rb") as stream, self.assertRaisesRegex(ValueError, "changed"):
                baseline.compare_content(stream, root)
            file.write_bytes(b"before")
            os.chmod(file, 0o600 if file.stat().st_mode & 0o777 != 0o600 else 0o644)
            with archive.open("rb") as stream, self.assertRaisesRegex(ValueError, "changed"):
                baseline.compare_content(stream, root)
            file.unlink()
            with archive.open("rb") as stream, self.assertRaisesRegex(ValueError, "changed"):
                baseline.compare_content(stream, root)

    def test_content_comparison_rejects_unknown_symlink(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work) / "content"
            root.mkdir()
            (root / "link").symlink_to("/etc")
            archive = Path(work) / "content.tar.gz"
            subprocess.run(["tar", "-czf", str(archive), "-C", str(root), "."], check=True)
            with archive.open("rb") as stream, self.assertRaisesRegex(ValueError, "unsupported"):
                baseline.compare_content(stream, root)

    def test_package_comparison_checks_digest_and_live_source(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            content = root / "content"
            content.mkdir()
            (content / "sample").write_bytes(b"sample")
            content_archive = root / "content.tar.gz"
            subprocess.run(["tar", "-czf", str(content_archive), "-C", str(content), "."], check=True)
            sql = gzip.compress(b"SELECT 1;\n-- Dump completed on 2026-12-22 12:34:56\n")
            live_sql = root / "live.sql.gz"
            live_sql.write_bytes(sql)
            live_sql.chmod(0o600)
            payloads = {
                "source.sql.gz": sql,
                "source-content.tar.gz": content_archive.read_bytes(),
                "staged.sql.gz": b"held database",
                "staged-content.tar.gz": b"held content",
            }
            manifest = {
                "version": 1,
                "held": True,
                "local_transaction_token": "a" * 32,
                **{
                    name: "b" * 64
                    for name in (
                        "case_sha256",
                        "ghost_backup_sha256",
                        "assessment_sha256",
                        "ghost_ownership_sha256",
                        "database_receipt_sha256",
                        "content_receipt_sha256",
                        "local_transaction_sha256",
                        "guard_sha256",
                    )
                },
                "payloads": {
                    name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                    for name, data in payloads.items()
                },
            }
            package = root / "package.tar"
            with tarfile.open(package, "w:") as archive:
                for name, data in {**payloads, "manifest.json": wire.canonical(manifest) + b"\n"}.items():
                    entry = tarfile.TarInfo(name)
                    entry.size = len(data)
                    archive.addfile(entry, io.BytesIO(data))
            package.chmod(0o600)
            digest = hashlib.sha256(package.read_bytes()).hexdigest()
            self.assertEqual(baseline.compare_package(package, digest, live_sql, content), {"matches": True})
            with self.assertRaisesRegex(ValueError, "digest differs"):
                baseline.compare_package(package, "0" * 64, live_sql, content)
            (content / "sample").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "content changed"):
                baseline.compare_package(package, digest, live_sql, content)


if __name__ == "__main__":
    unittest.main()
