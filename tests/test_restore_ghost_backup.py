"""The Ghost restore drill confines its temporary resources and workspaces."""

import gzip
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import restore_ghost_backup as restore


def write_tar(path, entries, mode="w"):
    with tarfile.open(path, mode) as archive:
        for name, data in entries:
            member = tarfile.TarInfo(name)
            if isinstance(data, tuple):
                member.type = tarfile.SYMTYPE
                member.linkname = data[0]
                archive.addfile(member)
            else:
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))


def ghost_archive(root, *, bad_path=False):
    content = root / "content.tar.gz"
    write_tar(
        content,
        [
            ("../outside" if bad_path else "images/photo.txt", b"image"),
            ("themes/casper", ("/var/lib/ghost/current/content/themes/casper",)),
        ],
        "w:gz",
    )
    payloads = {
        "ghost.sql.gz": gzip.compress(b"CREATE TABLE test (id INT);\n-- Dump completed on fixture\n"),
        "content.tar.gz": content.read_bytes(),
        "configuration.tar.gz": gzip.compress(b"configuration"),
    }
    checksums = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in payloads.items()
    ).encode()
    path = root / "ghost.tar"
    write_tar(path, [*payloads.items(), ("SHA256SUMS", checksums), ("manifest.txt", b"fixture")])
    return path


class GhostRestoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.marker = self.root / "restore.json"
        self.backup_root = self.root / "backup"
        self.backup_root.mkdir()

    def test_restore_uses_an_internal_network_and_cleans_up(self):
        path = ghost_archive(self.root)
        commands = []

        def command(args, **_kwargs):
            commands.append(args)
            if "SELECT COUNT" in args[-1]:
                return b"98\n2\n"
            return b""

        with (
            patch.object(restore, "_command", side_effect=command),
            patch.object(restore, "_wait") as wait,
            patch.object(restore, "_import_sql") as import_sql,
        ):
            result = restore.restore(path, self.marker, self.backup_root, allowed_root=self.root)
        self.assertEqual(result, {"tables": 98, "published_posts": 2})
        self.assertFalse(self.marker.exists())
        self.assertFalse(list(self.backup_root.iterdir()))
        network = next(args for args in commands if args[:3] == ["docker", "network", "create"])
        self.assertIn("--internal", network)
        self.assertTrue(any(args[:3] == ["docker", "volume", "create"] for args in commands))
        self.assertEqual(wait.call_count, 2)
        import_sql.assert_called_once()

    def test_cleanup_refuses_an_outside_workspace_before_calling_docker(self):
        marker = {"version": 1, "token": "a" * 32, "workdir": "/tmp/.ghost-restore-" + "a" * 32}
        self.marker.write_text(json.dumps(marker))
        with patch.object(restore, "_command") as command:
            with self.assertRaisesRegex(ValueError, "workspace"):
                restore.cleanup(self.marker, self.root)
        command.assert_not_called()
        self.assertTrue(self.marker.exists())

    def test_inspection_runs_inside_the_restore_and_cleanup_runs_on_failure(self):
        path = ghost_archive(self.root)

        def command(args, **_kwargs):
            return b"98\n2\n" if "SELECT COUNT" in args[-1] else b""

        def inspect(mysql, ghost):
            self.assertTrue(self.marker.exists())
            self.assertTrue(mysql.startswith("wtf-adsb-restore-") and mysql.endswith("-mysql"))
            self.assertTrue(ghost.startswith("wtf-adsb-restore-") and ghost.endswith("-ghost"))
            raise ValueError("fixture inspection failed")

        with (
            patch.object(restore, "_command", side_effect=command),
            patch.object(restore, "_wait"),
            patch.object(restore, "_import_sql"),
            self.assertRaisesRegex(ValueError, "fixture inspection failed"),
        ):
            restore.restore(path, self.marker, self.backup_root, allowed_root=self.root, inspect=inspect)
        self.assertFalse(self.marker.exists())
        self.assertFalse(list(self.backup_root.iterdir()))

    def test_preparation_runs_before_ghost_starts_with_scheduler_disabled(self):
        path = ghost_archive(self.root)
        commands = []

        def command(args, **_kwargs):
            commands.append(args)
            return b"98\n2\n" if "SELECT COUNT" in args[-1] else b""

        def prepare(mysql):
            self.assertTrue(mysql.endswith("-mysql"))
            self.assertFalse(any(restore.GHOST in args for args in commands))
            return {"prepared": True}

        with (
            patch.object(restore, "_command", side_effect=command),
            patch.object(restore, "_wait"),
            patch.object(restore, "_import_sql"),
        ):
            result = restore.restore(
                path, self.marker, self.backup_root, allowed_root=self.root, prepare=prepare
            )
        self.assertEqual(result["preparation"], {"prepared": True})
        mysql_start = next(args for args in commands if restore.MYSQL in args)
        self.assertEqual(mysql_start[-1], "--event-scheduler=OFF")
        self.assertFalse(self.marker.exists())

    def test_cleanup_failure_preserves_marker_and_workspace(self):
        value = restore._token_marker(self.marker, self.backup_root)
        work = Path(value["workdir"])
        work.mkdir()
        with patch.object(restore, "_command", side_effect=OSError("Docker unavailable")):
            with self.assertRaisesRegex(OSError, "Docker unavailable"):
                restore.cleanup(self.marker, self.root)
        self.assertTrue(self.marker.exists())
        self.assertTrue(work.exists())

    def test_cleanup_removes_only_labeled_temporary_database_volumes(self):
        value = restore._token_marker(self.marker, self.backup_root)
        Path(value["workdir"]).mkdir()
        commands = []

        def command(args, **_kwargs):
            commands.append(args)
            if args[:3] == ["docker", "volume", "ls"]:
                return b"temporary-volume\n"
            return b""

        with patch.object(restore, "_command", side_effect=command):
            self.assertTrue(restore.cleanup(self.marker, self.root))
        self.assertIn(["docker", "volume", "rm", "temporary-volume"], commands)
        self.assertFalse(self.marker.exists())

    def test_cleanup_removes_anonymous_volumes_with_their_containers(self):
        value = restore._token_marker(self.marker, self.backup_root)
        Path(value["workdir"]).mkdir()
        commands = []

        def command(args, **_kwargs):
            commands.append(args)
            return b"temporary-mysql\ntemporary-ghost\n" if args[:2] == ["docker", "ps"] else b""

        with patch.object(restore, "_command", side_effect=command):
            self.assertTrue(restore.cleanup(self.marker, self.root))
        # The MySQL image declares a data volume. Without -v, Docker keeps an unlabeled
        # copy that the volume label filter cannot find.
        self.assertIn(["docker", "rm", "-f", "-v", "temporary-mysql", "temporary-ghost"], commands)

    def test_cleanup_accepts_only_one_of_the_configured_backup_roots(self):
        other = self.root / "automatic"
        other.mkdir()
        value = restore._token_marker(self.marker, other)
        Path(value["workdir"]).mkdir()
        with patch.object(restore, "_command", return_value=b""):
            self.assertTrue(restore.cleanup(self.marker, (self.backup_root, other)))
        self.assertFalse(Path(value["workdir"]).exists())

    def test_content_extraction_rejects_traversal(self):
        path = ghost_archive(self.root, bad_path=True)
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            restore._extract_content(path, self.backup_root)
        self.assertFalse((self.root / "outside").exists())

    def test_held_sql_is_refused_before_mysql_is_started(self):
        path = self.root / "held.tar"
        write_tar(path, [("ghost.sql.gz", gzip.compress(restore.HELD_SQL_MARKER + b"held"))])
        with patch.object(restore.subprocess, "Popen") as process:
            with self.assertRaisesRegex(ValueError, "cannot be restored directly"):
                restore._import_sql(path, "isolated-mysql")
        process.assert_not_called()


if __name__ == "__main__":
    unittest.main()
