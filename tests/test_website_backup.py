"""Website backups are checked without extracting their private contents."""

import gzip
import hashlib
import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import website_backup


def archive(path, entries):
    with tarfile.open(path, "w") as bundle:
        for name, value in entries:
            member = tarfile.TarInfo(name)
            if value is None:
                member.type = tarfile.SYMTYPE
                member.linkname = "outside"
                bundle.addfile(member)
            else:
                member.size = len(value)
                bundle.addfile(member, io.BytesIO(value))


class WebsiteBackupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def ghost(self, *, complete=True, corrupt=False):
        contents = {
            "ghost.sql.gz": gzip.compress(
                b"database\n-- Dump completed on fixture\n" if complete else b"database\n"
            ),
            "content.tar.gz": gzip.compress(b"content"),
            "configuration.tar.gz": gzip.compress(b"private configuration"),
        }
        checksums = "".join(
            f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in contents.items()
        ).encode()
        if corrupt:
            contents["content.tar.gz"] += b"changed"
        path = self.root / "ghost.tar"
        archive(path, [*contents.items(), ("SHA256SUMS", checksums), ("manifest.txt", b"fixture\n")])
        return path

    def test_ghost_archive_validates_checksums_and_complete_dump(self):
        self.assertEqual(website_backup.verify_ghost(self.ghost()), {"payloads": 3})
        with self.assertRaisesRegex(ValueError, "checksum differs"):
            website_backup.verify_ghost(self.ghost(corrupt=True))
        with self.assertRaisesRegex(ValueError, "dump is incomplete"):
            website_backup.verify_ghost(self.ghost(complete=False))

    def test_site_archive_rejects_links_and_traversal(self):
        path = self.root / "site.tar"
        archive(path, [("site/index.html", b"home"), ("site/css/app.css", b"css")])
        self.assertEqual(website_backup.verify_site(path), {"entries": 2, "bytes": 7})
        for bad in ("site/../../outside", "site/./ambiguous", "site//ambiguous"):
            with self.subTest(bad=bad):
                archive(path, [("site/index.html", b"home"), (bad, b"bad")])
                with self.assertRaisesRegex(ValueError, "Unsafe"):
                    website_backup.verify_site(path)
        archive(path, [("site/index.html", b"home"), ("site/link", None)])
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            website_backup.verify_site(path)

    def test_site_archive_needs_one_unique_homepage(self):
        path = self.root / "site.tar"
        archive(path, [("site/style.css", b"css")])
        with self.assertRaisesRegex(ValueError, "homepage"):
            website_backup.verify_site(path)
        archive(path, [("site/index.html", b"one"), ("site/index.html", b"two")])
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            website_backup.verify_site(path)

    def test_site_restore_serves_an_isolated_copy_without_overwriting(self):
        path = self.root / "site.tar"
        archive(path, [("site/index.html", b"home"), ("site/css/app.css", b"css")])
        restored = self.root / "restored"
        self.assertEqual(website_backup.restore_site(path, restored), {"entries": 2, "bytes": 7})
        self.assertEqual((restored / "site/css/app.css").read_bytes(), b"css")
        with self.assertRaises(FileExistsError):
            website_backup.restore_site(path, restored)

    def test_image_restore_requires_exact_untagged_inventory(self):
        path = self.root / "images.tar"
        image = "sha256:" + "a" * 64
        index = json.dumps({"manifests": [{"digest": image}]}).encode()
        manifest = json.dumps([{"RepoTags": None}]).encode()
        archive(path, [("index.json", index), ("manifest.json", manifest)])
        checksum = website_backup.digest(path)

        def command(args, **_options):
            value = (image + "\n").encode() if "inspect" in args else b""
            return subprocess.CompletedProcess(args, 0, stdout=value)

        with patch.object(website_backup.subprocess, "run", side_effect=command) as run:
            self.assertEqual(website_backup.restore_images(path, [image], checksum), {"images": 1})
        self.assertEqual(run.call_count, 2)
        tagged = json.dumps([{"RepoTags": ["protected:tag"]}]).encode()
        archive(path, [("index.json", index), ("manifest.json", tagged)])
        with patch.object(website_backup.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "must not overwrite"):
                website_backup.restore_images(path, [image], website_backup.digest(path))
        run.assert_not_called()
        tagged_index = json.dumps(
            {
                "manifests": [
                    {"digest": image, "annotations": {"org.opencontainers.image.ref.name": "protected"}}
                ]
            }
        ).encode()
        archive(path, [("index.json", tagged_index), ("manifest.json", manifest)])
        with patch.object(website_backup.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "must not overwrite"):
                website_backup.restore_images(path, [image], website_backup.digest(path))
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
