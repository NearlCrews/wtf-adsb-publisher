"""Held Ghost payload extraction is private, case-bound, and atomic."""

import gzip
import hashlib
import io
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import privacy_ghost_payloads as payloads
from tools import stage_privacy_ghost_database as ghost_database
from wtf_adsb_publisher import wire


class GhostPayloadTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.package = self.root / "package.tar"
        self.output = self.root / "output"
        self.output.mkdir(mode=0o700)
        self.destination = self.output / "held"
        self.case, self.token, self.local = "c" * 64, "a" * 32, "d" * 64
        self.sql = gzip.compress(
            ghost_database.HELD_SQL_PREFIX
            + b"CREATE TABLE fixture (id INT);\n-- Dump completed on 2026-12-22 12:34:56\n"
        )
        content = io.BytesIO()
        with tarfile.open(fileobj=content, mode="w:gz") as archive:
            root = tarfile.TarInfo(".")
            root.type = tarfile.DIRTYPE
            archive.addfile(root)
            file = tarfile.TarInfo("./fixture.txt")
            file.size = 7
            archive.addfile(file, io.BytesIO(b"fixture"))
        self.content = content.getvalue()
        self.create_package()

    def create_package(self, *, staged_sql=None, staged_content=None):
        data = {
            "source.sql.gz": gzip.compress(b"SELECT 1;\n-- Dump completed on 2026-12-22 12:34:56\n"),
            "source-content.tar.gz": self.content,
            "staged.sql.gz": self.sql if staged_sql is None else staged_sql,
            "staged-content.tar.gz": self.content if staged_content is None else staged_content,
        }
        manifest = {
            "version": 1,
            "held": True,
            "local_transaction_token": self.token,
            "case_sha256": self.case,
            "local_transaction_sha256": self.local,
            **{
                key: "b" * 64
                for key in (
                    "ghost_backup_sha256",
                    "assessment_sha256",
                    "ghost_ownership_sha256",
                    "database_receipt_sha256",
                    "content_receipt_sha256",
                    "guard_sha256",
                )
            },
            "payloads": {
                name: {"size": len(value), "sha256": hashlib.sha256(value).hexdigest()}
                for name, value in data.items()
            },
        }
        with tarfile.open(self.package, "w:") as archive:
            for name, value in {**data, "manifest.json": wire.canonical(manifest) + b"\n"}.items():
                member = tarfile.TarInfo(name)
                member.size = len(value)
                archive.addfile(member, io.BytesIO(value))
        self.package.chmod(0o600)
        self.digest = hashlib.sha256(self.package.read_bytes()).hexdigest()
        self.manifest = manifest

    def extract(self, **overrides):
        args = {
            "package_sha256": self.digest,
            "case_sha256": self.case,
            "token": self.token,
            "local_transaction_sha256": self.local,
            "destination": self.destination,
        }
        args.update(overrides)
        return payloads.extract(self.package, **args)

    def test_extracts_only_verified_held_payloads_with_private_permissions(self):
        self.assertEqual(self.extract(), {"held": True, "payloads": 2})
        self.assertEqual(
            {path.name for path in self.destination.iterdir()},
            {"ghost.sql.gz", "content.tar.gz", "receipt.json"},
        )
        self.assertEqual((self.destination / "ghost.sql.gz").read_bytes(), self.sql)
        self.assertEqual((self.destination / "content.tar.gz").read_bytes(), self.content)
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o700)
        self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in self.destination.iterdir()))
        self.assertEqual(
            payloads.verify(self.destination, self.manifest, self.digest), {"held": True, "payloads": 2}
        )

    def test_wrong_case_token_or_local_transaction_cannot_create_output(self):
        for overrides in (
            {"case_sha256": "0" * 64},
            {"token": "f" * 32},
            {"local_transaction_sha256": "1" * 64},
        ):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, "does not match"):
                self.extract(**overrides)
            self.assertFalse(self.destination.exists())
            self.assertEqual(list(self.output.iterdir()), [])

    def test_unheld_or_corrupted_replacement_is_rejected(self):
        self.create_package(
            staged_sql=gzip.compress(b"SELECT 1;\n-- Dump completed on 2026-12-22 12:34:56\n")
        )
        with self.assertRaisesRegex(ValueError, "not held"):
            self.extract()
        self.assertFalse(self.destination.exists())
        self.create_package(staged_content=b"not a gzip archive")
        with self.assertRaises((OSError, tarfile.TarError)):
            self.extract()
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.output.iterdir()), [])

    def test_truncated_held_sql_is_rejected(self):
        self.create_package(staged_sql=self.sql[:-4])
        with self.assertRaises((EOFError, OSError)):
            self.extract()
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.output.iterdir()), [])

    def test_changed_package_and_existing_destination_are_never_accepted(self):
        with self.package.open("ab") as stream:
            stream.write(b"changed")
        with self.assertRaisesRegex(ValueError, "digest differs"):
            self.extract()
        self.assertFalse(self.destination.exists())
        self.create_package()
        self.destination.mkdir(mode=0o700)
        (self.destination / "keep").write_text("preserve")
        with self.assertRaises(FileExistsError):
            self.extract()
        self.assertEqual((self.destination / "keep").read_text(), "preserve")

    def test_destination_created_during_publish_is_not_replaced(self):
        publish = payloads._publish_directory

        def race(source, destination):
            destination.mkdir(mode=0o700)
            (destination / "keep").write_text("preserve")
            publish(source, destination)

        with patch.object(payloads, "_publish_directory", side_effect=race):
            with self.assertRaises(FileExistsError):
                self.extract()
        self.assertEqual((self.destination / "keep").read_text(), "preserve")
        self.assertEqual({path.name for path in self.output.iterdir()}, {"held"})

    def test_package_change_after_verification_is_rejected(self):
        inspect = payloads.privacy_ghost_baseline.inspect_package

        def change_after_inspection(package, digest):
            manifest = inspect(package, digest)
            with self.package.open("ab") as stream:
                stream.write(b"changed")
            return manifest

        with patch.object(
            payloads.privacy_ghost_baseline, "inspect_package", side_effect=change_after_inspection
        ):
            with self.assertRaisesRegex(ValueError, "changed during extraction"):
                self.extract()
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.output.iterdir()), [])

    def test_extracted_payload_change_is_detected(self):
        self.extract()
        with (self.destination / "content.tar.gz").open("ab") as stream:
            stream.write(b"changed")
        with self.assertRaisesRegex(ValueError, "payload changed"):
            payloads.verify(self.destination, self.manifest, self.digest)


if __name__ == "__main__":
    unittest.main()
