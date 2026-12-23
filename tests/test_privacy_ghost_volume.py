"""Ghost volume fingerprints reject changed or unsafe source trees."""

import hashlib
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import privacy_ghost_volume as volume


class GhostVolumeDigestTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.root = self.base / "content"
        (self.root / "images").mkdir(parents=True)
        (self.root / "images" / "item").write_bytes(b"example")

    def test_digest_is_reproducible_and_changes_with_content_mode_and_name(self):
        other = self.base / "copy"
        shutil.copytree(self.root, other)
        expected = volume.digest_tree(self.root, "content")
        self.assertEqual(volume.digest_tree(other, "content"), expected)
        file = other / "images" / "item"
        file.write_bytes(b"changed")
        self.assertNotEqual(volume.digest_tree(other, "content"), expected)
        file.write_bytes(b"example")
        file.chmod(0o600 if file.stat().st_mode & 0o777 != 0o600 else 0o644)
        self.assertNotEqual(volume.digest_tree(other, "content"), expected)
        file.chmod((self.root / "images" / "item").stat().st_mode & 0o777)
        file.rename(file.with_name("renamed"))
        self.assertNotEqual(volume.digest_tree(other, "content"), expected)

    def test_only_expected_links_are_allowed(self):
        themes = self.root / "themes"
        themes.mkdir()
        link = themes / "casper"
        link.symlink_to("/var/lib/ghost/current/content/themes/casper")
        volume.digest_tree(self.root, "content")
        link.unlink()
        link.symlink_to("/etc")
        with self.assertRaisesRegex(ValueError, "unsupported symbolic link"):
            volume.digest_tree(self.root, "content")

    def test_hardlinks_and_special_files_are_rejected(self):
        file = self.root / "images" / "item"
        alias = self.base / "outside"
        os.link(file, alias)
        with self.assertRaisesRegex(ValueError, "hard-linked"):
            volume.digest_tree(self.root, "content")
        alias.unlink()
        os.mkfifo(self.root / "images" / "pipe")
        with self.assertRaisesRegex(ValueError, "unsupported entry"):
            volume.digest_tree(self.root, "content")

    def test_change_during_file_read_is_rejected(self):
        file = self.root / "images" / "item"
        original = hashlib.sha256
        calls = 0

        class ChangingDigest:
            def __init__(self):
                self.inner = original()
                self.changed = False

            def update(self, chunk):
                self.inner.update(chunk)
                if not self.changed:
                    with file.open("ab") as stream:
                        stream.write(b"changed")
                    self.changed = True

            def digest(self):
                return self.inner.digest()

        def make_digest():
            nonlocal calls
            calls += 1
            return original() if calls == 1 else ChangingDigest()

        with patch.object(volume.hashlib, "sha256", side_effect=make_digest):
            with self.assertRaisesRegex(ValueError, "changed during inspection"):
                volume.digest_tree(self.root, "content")

    def test_invalid_root_or_kind_is_rejected(self):
        alias = self.base / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "volume path"):
            volume.identity(alias)
        with self.assertRaisesRegex(ValueError, "kind"):
            volume.digest_tree(self.root, "unknown")

    def test_nested_mounts_are_rejected_even_on_the_same_device(self):
        with patch.object(volume, "_mountpoints", return_value=[self.root / "images"]):
            with self.assertRaisesRegex(ValueError, "nested mount"):
                volume.digest_tree(self.root, "content")

    def test_mount_table_escaped_paths_are_decoded(self):
        data = b"1 0 8:1 / / rw - ext4 /dev/root rw\n2 1 8:1 / /some\\040path rw - ext4 /dev/root rw\n"
        with patch("builtins.open", return_value=io.BytesIO(data)):
            self.assertEqual(volume._mountpoints(), [Path("/"), Path("/some path")])


if __name__ == "__main__":
    unittest.main()
