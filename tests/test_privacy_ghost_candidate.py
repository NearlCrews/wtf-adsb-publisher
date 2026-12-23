"""Candidate content validation rejects paths that could escape or collide."""

import gzip
import hashlib
import io
import json
import os
import shlex
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import privacy_ghost_candidate as candidate


def entry(name, *, kind="file", target="", body=b"data"):
    item = tarfile.TarInfo(name)
    if kind == "directory":
        item.type = tarfile.DIRTYPE
    elif kind == "link":
        item.type, item.linkname = tarfile.SYMTYPE, target
    elif kind == "hardlink":
        item.type, item.linkname = tarfile.LNKTYPE, target
    else:
        item.size = len(body)
    return item, body if kind == "file" else None


class GhostCandidateContentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "content.tar.gz"

    def archive(self, *entries):
        with tarfile.open(self.path, "w:gz") as archive:
            for member, body in entries:
                archive.addfile(member, io.BytesIO(body) if body is not None else None)

    def test_accepts_ordinary_content_and_known_ghost_link(self):
        self.archive(
            entry(".", kind="directory"),
            entry("./images", kind="directory"),
            entry("./images/photo.jpg"),
            entry("./themes", kind="directory"),
            entry("./themes/casper", kind="link", target="/var/lib/ghost/current/content/themes/casper"),
        )
        candidate._validate_content(self.path)

    def test_rejects_traversal_duplicate_and_links_with_children(self):
        root = entry(".", kind="directory")
        unsafe = (
            (entry("./../outside"),),
            (entry("/absolute"),),
            (entry("./same"), entry("./same")),
            (entry("./ordinary", kind="link", target="/etc"),),
            (entry("./file", kind="hardlink", target="other"),),
            (
                entry("./themes/casper", kind="link", target="/var/lib/ghost/current/content/themes/casper"),
                entry("./themes/casper/escape"),
            ),
            (entry("./ordinary"), entry("./ordinary/child")),
        )
        for entries in unsafe:
            with self.subTest(entries=tuple(item[0].name for item in entries)):
                self.archive(root, *entries)
                with self.assertRaises(ValueError):
                    candidate._validate_content(self.path)

    def test_cleanup_rejects_invalid_token_before_calling_docker(self):
        for token in ("../../not-a-token", None):
            with self.subTest(token=token), self.assertRaisesRegex(ValueError, "token"):
                candidate.cleanup(token)

    def test_cleanup_refuses_to_delete_a_volume_with_a_changed_identity(self):
        token = "a" * 32
        volume = candidate._name(token, "mysql")
        result = json.dumps([{"Name": volume, "Labels": {candidate.LABEL: token}}]).encode()
        with (
            patch.object(candidate, "_remove_container") as remove_container,
            patch.object(candidate, "_volume_exists", side_effect=lambda name: name == volume),
            patch.object(candidate, "_run", return_value=result),
            patch.object(candidate, "_volume_identity", return_value="12:34"),
            patch.object(candidate, "_remove_volume") as remove,
            self.assertRaisesRegex(ValueError, "original data"),
        ):
            candidate.cleanup(token, identities={"mysql": "56:78"})
        remove.assert_not_called()
        self.assertNotIn(
            candidate._name(token, "anchor"), [call.args[0] for call in remove_container.call_args_list]
        )

    def test_cleanup_does_not_report_success_when_docker_is_unavailable(self):
        failure = subprocess.CalledProcessError(1, "docker")
        with (
            patch.object(candidate, "_container_exists", side_effect=failure),
            patch.object(candidate, "_remove_volume") as remove,
            self.assertRaises(subprocess.CalledProcessError),
        ):
            candidate.cleanup("a" * 32)
        remove.assert_not_called()

    def test_volume_lookup_failure_is_not_treated_as_a_missing_volume(self):
        failure = subprocess.CalledProcessError(1, "docker")
        with (
            patch.object(candidate, "_remove_container"),
            patch.object(candidate, "_volume_exists", side_effect=failure),
            patch.object(candidate, "_remove_volume") as remove,
            self.assertRaises(subprocess.CalledProcessError),
        ):
            candidate.cleanup("a" * 32, identities={"mysql": "1:2"})
        remove.assert_not_called()

    def test_preexisting_mysql_candidate_is_not_removed(self):
        sql = Path(self.temp.name) / "held.sql.gz"
        with gzip.open(sql, "wb") as stream:
            stream.write(candidate.ghost_database.HELD_SQL_PREFIX)
        password = Path(self.temp.name) / "password"
        password.write_text("synthetic")
        package = Path(self.temp.name) / "package.tar"
        package.write_text("synthetic")
        sql.chmod(0o600)
        password.chmod(0o600)
        package.chmod(0o600)
        manifest = {
            "local_transaction_token": "b" * 32,
            "case_sha256": "c" * 64,
            "local_transaction_sha256": "d" * 64,
            "payloads": {
                "staged.sql.gz": {
                    "size": sql.stat().st_size,
                    "sha256": hashlib.sha256(sql.read_bytes()).hexdigest(),
                }
            },
        }
        with (
            patch.object(candidate.privacy_ghost_baseline, "inspect_package", return_value=manifest),
            patch.object(candidate, "_volume", return_value={}),
            patch.object(candidate, "_unused"),
            patch.object(candidate, "_require_container_absent"),
            patch.object(candidate, "_create_volume", side_effect=FileExistsError("existing")),
            patch.object(candidate, "_remove_container") as remove_container,
            patch.object(candidate, "_remove_volume") as remove_volume,
            self.assertRaises(FileExistsError),
        ):
            candidate.prepare_mysql(
                "synthetic-source",
                sql,
                password,
                "b" * 32,
                source_package=package,
                package_sha256="e" * 64,
                case_sha256="c" * 64,
                local_transaction_sha256="d" * 64,
                record_identity=lambda *_: None,
            )
        remove_container.assert_not_called()
        remove_volume.assert_not_called()

    def test_content_from_another_package_is_refused_before_docker(self):
        self.archive(entry(".", kind="directory"), entry("./fixture"))
        self.path.chmod(0o600)
        package = Path(self.temp.name) / "package.tar"
        package.write_text("synthetic")
        package.chmod(0o600)
        manifest = {
            "local_transaction_token": "b" * 32,
            "case_sha256": "c" * 64,
            "local_transaction_sha256": "d" * 64,
            "payloads": {"staged-content.tar.gz": {"size": self.path.stat().st_size, "sha256": "0" * 64}},
        }
        with (
            patch.object(candidate.privacy_ghost_baseline, "inspect_package", return_value=manifest),
            patch.object(candidate, "_run") as docker,
            self.assertRaisesRegex(ValueError, "does not match its package"),
        ):
            candidate.prepare_content(
                self.path,
                "b" * 32,
                source_package=package,
                package_sha256="e" * 64,
                case_sha256="c" * 64,
                local_transaction_sha256="d" * 64,
                record_identity=lambda *_: None,
            )
        docker.assert_not_called()

    def test_mysql_clone_checks_size_and_free_space_before_copying(self):
        root = Path(self.temp.name)
        source, destination, commands = root / "source", root / "destination", root / "bin"
        for path in (source / "mysql", source / "ghost", destination, commands):
            path.mkdir(parents=True, exist_ok=True)
        (source / "marker").write_text("source")
        (commands / "du").write_text('#!/bin/sh\nprintf "%s\\t/source\\n" "$TEST_NEEDED"\n')
        (commands / "df").write_text(
            '#!/bin/sh\nprintf "Filesystem 1024-blocks Used Available Capacity Mounted\\nfixture 1 1 %s 1%% /destination\\n" "$TEST_FREE"\n'
        )
        for path in commands.iterdir():
            path.chmod(0o755)
        script = candidate.MYSQL_COPY_SCRIPT.replace("/source", shlex.quote(str(source))).replace(
            "/destination", shlex.quote(str(destination))
        )
        for needed, free, success in (
            (candidate.MAX_SQL // 1024 + 1, 99999999, False),
            (200, 100, False),
            (200, 99999999, True),
        ):
            with self.subTest(needed=needed, free=free):
                env = {
                    **os.environ,
                    "PATH": str(commands) + ":/usr/bin:/bin",
                    "TEST_NEEDED": str(needed),
                    "TEST_FREE": str(free),
                }
                result = subprocess.run(["sh", "-eu", "-c", script], env=env, capture_output=True, timeout=10)
                self.assertEqual(result.returncode == 0, success)
                self.assertEqual((destination / "marker").exists(), success)


if __name__ == "__main__":
    unittest.main()
