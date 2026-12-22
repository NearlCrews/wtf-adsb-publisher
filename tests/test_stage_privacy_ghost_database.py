"""Ghost database staging removes only identified orphaned records in a clone."""

import gzip
import json
import os
import tarfile
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_restore_ghost_backup as backup_fixtures

from tools import stage_privacy_ghost_database as stage
from tools import stage_privacy_replacement, website_backup
from wtf_adsb_publisher import autopilot, public_events


class GhostDatabaseStagingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ("case", "backup", "assessment", "ownership", "database", "output"):
            (self.root / name).mkdir(mode=0o700)
        self.case = self.root / "case/case.json"
        self.backup = self.root / "backup/ghost.tar"
        self.assessment = self.root / "assessment/assessment.json"
        self.ownership = self.root / "ownership/ownership.json"
        self.database_assessment = self.root / "database/assessment.json"
        self.destination = self.root / "output/held"
        self.post = "a" * 24
        self.tag = "b" * 24
        self.record = str(uuid.uuid4())
        self.event = str(uuid.uuid4())
        self.write(self.case, {"event_ids": [self.event], "terms": ["fixture-private"]})
        self.write(
            self.ownership,
            {
                "version": 1,
                "sensitive": True,
                "records": [
                    {
                        "record_id": self.record,
                        "owner_tag": autopilot.owner_tag(self.record),
                        "claims": [
                            {"path": "/stories/fixture-case/", "ghost_id": self.post, "released": True}
                        ],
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
                "post_revisions_included": True,
                "candidates": [],
            },
        )
        self.backup.write_bytes(b"private synthetic backup")
        self.backup.chmod(0o600)
        self.write(
            self.database_assessment,
            {
                "version": 1,
                "held": True,
                "sensitive": True,
                "case_sha256": stage_privacy_replacement._digest(self.case),
                "assessment_sha256": stage_privacy_replacement._digest(self.assessment),
                "ghost_ownership_sha256": stage_privacy_replacement._digest(self.ownership),
                "ghost_backup_sha256": stage_privacy_replacement._digest(self.backup),
                "database": {"columns": 4, "values": 5, "matches": []},
            },
        )
        self.scope = stage.database._scope(self.case, self.assessment, self.ownership)

    @staticmethod
    def write(path, value):
        public_events.write_json_atomic(path, value, private=True)

    def run_stage(self):
        return stage.stage(
            self.backup,
            self.case,
            self.assessment,
            self.ownership,
            self.database_assessment,
            self.destination,
        )

    def test_present_post_matches_inventory_and_rejects_changes(self):
        owner = autopilot.owner_tag(self.record)
        expected = {field: None for field in (*stage.POST_FIELDS, *stage.META_FIELDS)}
        expected.update(
            id=self.post,
            slug="fixture-case",
            status="draft",
            featured=False,
            updated_at="2026-12-22T12:00:00.000Z",
            tags=[{"id": self.tag, "name": owner}],
            authors=[{"id": "c" * 24}],
            post_revisions=[],
        )
        post_row = [
            "post" if field == "type" else "0" if field == "featured" else expected[field]
            for field in stage.POST_FIELDS
        ]
        rows = [
            [[self.post]],
            [post_row],
            [[self.post, self.tag, owner]],
            [[self.post, "c" * 24]],
            [],
            [],
        ]
        scope = {
            **self.scope,
            "assessment": {
                "candidates": [
                    {
                        "post_id": self.post,
                        "exact_post_match": True,
                        "slug": expected["slug"],
                        "status": expected["status"],
                        "updated_at": expected["updated_at"],
                    }
                ]
            },
        }
        with patch.object(stage, "_rows", side_effect=rows):
            self.assertEqual(stage._verify_present("isolated", scope, {self.post: expected}), {self.post})
        for field, value in (
            ("slug", "changed"),
            ("title", "changed"),
            ("updated_at", "2026-12-23T12:00:00Z"),
        ):
            changed = {**expected, field: value}
            with self.subTest(field=field), patch.object(stage, "_rows", side_effect=rows):
                with self.assertRaises(ValueError):
                    stage._verify_present("isolated", scope, {self.post: changed})
        with patch.object(stage, "_rows", return_value=[[self.post]]):
            with self.assertRaisesRegex(ValueError, "inventory"):
                stage._verify_present("isolated", scope, None)

    def test_present_post_with_unsupported_associations_is_refused(self):
        columns = [(table, "post_id") for table in ("posts_tags", "posts_authors", "posts_meta")]
        with (
            patch.object(stage, "_rows", return_value=[["ghost", "comments", "post_id", "id"]]),
            patch.object(stage, "_numbers", side_effect=[[0], [1]]),
            patch.object(stage.database, "_columns", return_value=columns),
            self.assertRaisesRegex(ValueError, "unsupported associated"),
        ):
            stage._post_links("isolated", {self.post})
        with (
            patch.object(stage, "_rows", return_value=[["ghost", "comments", "post_id", "id"]]),
            patch.object(stage, "_numbers", return_value=[1]),
            self.assertRaisesRegex(ValueError, "ambiguous"),
        ):
            stage._post_links("isolated", {self.post})

    def test_present_post_removes_its_exact_links(self):
        with (
            patch.object(stage, "_verify_present", return_value={self.post}),
            patch.object(stage, "_post_links", return_value={"posts_tags", "posts_authors", "posts_meta"}),
            patch.object(stage, "_tag_ids", return_value={self.tag}),
            patch.object(stage, "_numbers", side_effect=[[0] * 5, [1, 1, 1, 1, 2, 1, 0, 1, 1]]) as query,
            patch.object(stage.database, "_scan", return_value={"matches": []}),
        ):
            removed, tags = stage._remove("isolated", self.scope, {self.post: {}})
        self.assertEqual(removed["posts"], 1)
        self.assertEqual(tags, {self.tag})
        sql = query.call_args_list[1].args[1]
        self.assertIn("DELETE FROM `posts_tags`", sql)
        self.assertIn("DELETE FROM posts WHERE BINARY id", sql)
        self.assertNotIn(self.post, sql)

    def test_removes_only_exact_post_and_unused_tag_records(self):
        with (
            patch.object(stage, "_verify_present", return_value=set()),
            patch.object(stage, "_tag_ids", return_value={self.tag}),
            patch.object(stage, "_numbers", side_effect=[[0, 0, 0, 0, 0], [0, 2, 1, 3, 1, 1]]) as query,
            patch.object(stage.database, "_scan", return_value={"matches": []}) as scan,
        ):
            removed, tags = stage._remove("isolated", self.scope)
        self.assertEqual(
            removed,
            {
                "posts": 0,
                "post_actions": 2,
                "post_revisions": 1,
                "mobiledoc_revisions": 3,
                "tag_actions": 1,
                "tags": 1,
            },
        )
        self.assertEqual(tags, {self.tag})
        sql = query.call_args_list[1].args[1]
        self.assertIn("START TRANSACTION", sql)
        self.assertIn("BINARY resource_type=BINARY 'post'", sql)
        self.assertIn("BINARY resource_type=BINARY 'tag'", sql)
        self.assertNotIn(self.post, sql)
        self.assertIn(self.tag, scan.call_args.args[2])

    def test_live_post_shared_tag_and_database_hooks_refuse_before_deletion(self):
        for index in range(5):
            counts = [0] * 5
            counts[index] = 1
            with (
                self.subTest(check=index),
                patch.object(stage, "_verify_present", return_value=set()),
                patch.object(stage, "_tag_ids", return_value={self.tag}),
                patch.object(stage, "_numbers", return_value=counts) as query,
                self.assertRaisesRegex(ValueError, "remain"),
            ):
                stage._remove("isolated", self.scope)
            self.assertEqual(query.call_count, 1)

    def test_ambiguous_case_and_remaining_references_refuse(self):
        for changed in (
            {**self.scope, "missing_id": True},
            {**self.scope, "short_slug": True},
            {**self.scope, "post_owners": {self.post: {"one", "two"}}},
            {**self.scope, "assessment": {"post_revisions_included": False, "candidates": []}},
            {
                **self.scope,
                "assessment": {
                    "post_revisions_included": True,
                    "candidates": [{"post_id": self.post, "exact_post_match": False}],
                },
            },
        ):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                stage._remove("isolated", changed)
        with (
            patch.object(stage, "_verify_present", return_value=set()),
            patch.object(stage, "_tag_ids", return_value=set()),
            patch.object(stage, "_numbers", side_effect=[[0] * 5, [0, 1, 0, 0, 0, 0]]),
            patch.object(stage.database, "_scan", return_value={"matches": [{"table": "actions"}]}),
            self.assertRaisesRegex(ValueError, "still contains"),
        ):
            stage._remove("isolated", self.scope)

    def test_tag_lookup_refuses_duplicates_and_unexpected_names(self):
        name = autopilot.owner_tag(self.record)
        row = self.tag.encode().hex().encode() + b"\t" + name.encode().hex().encode()
        with patch.object(stage.database, "_query", return_value=iter([row])):
            self.assertEqual(stage._tag_ids("isolated", {name}), {self.tag})
        for rows in (
            [row, row],
            [b"malformed"],
            [self.tag.encode().hex().encode() + b"\t" + b"other".hex().encode()],
        ):
            with self.subTest(rows=rows), patch.object(stage.database, "_query", return_value=iter(rows)):
                with self.assertRaises(ValueError):
                    stage._tag_ids("isolated", {name})

    def test_dump_is_private_and_rejects_incomplete_output(self):
        binary = self.root / "bin"
        binary.mkdir()
        docker = binary / "docker"
        mysql = "wtf-adsb-restore-" + "a" * 32 + "-mysql"
        destination = self.root / "output/ghost.sql.gz"
        with patch.dict(os.environ, {"PATH": str(binary) + os.pathsep + os.environ["PATH"]}):
            docker.write_text(
                "#!/bin/sh\nprintf 'CREATE TABLE x (id INT);\\n-- Dump completed on fixture\\n'\n"
            )
            docker.chmod(0o700)
            stage._dump(mysql, destination)
            content = gzip.decompress(destination.read_bytes())
            self.assertTrue(content.startswith(stage.HELD_SQL_PREFIX))
            self.assertIn(b"-- Dump completed", content)
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
            destination.unlink()
            docker.write_text("#!/bin/sh\nprintf 'truncated'\n")
            with self.assertRaisesRegex(ValueError, "incomplete"):
                stage._dump(mysql, destination)

    def test_rehearsal_archive_uses_staged_sql_and_original_content(self):
        backup = backup_fixtures.ghost_archive(self.root)
        sql = self.root / "output/ghost.sql.gz"
        sql.write_bytes(
            gzip.compress(stage.HELD_SQL_PREFIX + b"CREATE TABLE t (id INT);\n-- Dump completed on fixture\n")
        )
        rehearsal = self.root / "output/rehearsal.tar"
        stage._rehearsal_archive(backup, sql, rehearsal)
        self.assertEqual(website_backup.verify_ghost(rehearsal), {"payloads": 3})
        with tarfile.open(rehearsal) as archive:
            self.assertFalse(
                gzip.decompress(archive.extractfile("ghost.sql.gz").read()).startswith(stage.HELD_SQL_PREFIX)
            )
        self.assertEqual(rehearsal.stat().st_mode & 0o777, 0o600)

    def test_rehearsal_requires_the_exact_sql_hold(self):
        backup = backup_fixtures.ghost_archive(self.root)
        sql = self.root / "output/ghost.sql.gz"
        sql.write_bytes(gzip.compress(b"CREATE TABLE t (id INT);\n-- Dump completed on fixture\n"))
        rehearsal = self.root / "output/rehearsal.tar"
        with self.assertRaisesRegex(ValueError, "hold marker"):
            stage._rehearsal_archive(backup, sql, rehearsal)
        self.assertFalse(rehearsal.exists())

    def test_low_disk_space_refuses_before_writing(self):
        backup = backup_fixtures.ghost_archive(self.root)
        sql = self.root / "output/ghost.sql.gz"
        sql.write_bytes(gzip.compress(stage.HELD_SQL_PREFIX + b"-- Dump completed on fixture\n"))
        rehearsal = self.root / "output/rehearsal.tar"
        with patch.object(stage.shutil, "disk_usage", return_value=SimpleNamespace(free=0)):
            with self.assertRaisesRegex(ValueError, "Insufficient space"):
                stage._rehearsal_archive(backup, sql, rehearsal)
            with self.assertRaisesRegex(ValueError, "Insufficient space"):
                stage._dump("wtf-adsb-restore-" + "a" * 32 + "-mysql", self.root / "output/other.gz")
        self.assertFalse(rehearsal.exists())
        self.assertFalse((self.root / "output/rehearsal.tar.sql.gz").exists())
        self.assertFalse((self.root / "output/other.gz").exists())

    def test_stage_restores_twice_and_publishes_only_held_sql(self):
        removed = {
            "post_actions": 2,
            "post_revisions": 1,
            "mobiledoc_revisions": 0,
            "tag_actions": 0,
            "tags": 1,
        }

        def restore(_backup, _marker, _root, *, allowed_root, prepare=None, inspect):
            self.assertEqual(allowed_root, self.destination.parent)
            result = {"tables": 100, "published_posts": 3}
            if prepare:
                result["preparation"] = prepare("isolated-mysql")
            result["inspection"] = inspect("isolated-mysql", "isolated-ghost")
            return result

        def dump(_mysql, path):
            path.write_bytes(gzip.compress(stage.HELD_SQL_PREFIX + b"synthetic sql"))
            path.chmod(0o600)

        def rehearsal(_backup, _dump, path):
            path.write_bytes(b"synthetic rehearsal")

        with (
            patch.object(stage.restore_ghost_backup, "restore", side_effect=restore) as restored,
            patch.object(stage.restore_ghost_backup, "_command"),
            patch.object(stage, "_remove", return_value=(removed, {self.tag})),
            patch.object(stage, "_dump", side_effect=dump),
            patch.object(stage, "_rehearsal_archive", side_effect=rehearsal),
            patch.object(stage.database, "_scan", return_value={"columns": 4, "values": 5, "matches": []}),
        ):
            result = self.run_stage()
        self.assertEqual(result, {"held": True, "removed": removed})
        self.assertEqual(restored.call_count, 2)
        self.assertEqual({item.name for item in self.destination.iterdir()}, {"ghost.sql.gz", "receipt.json"})
        receipt = json.loads((self.destination / "receipt.json").read_text())
        self.assertEqual(
            receipt["staged_sql_sha256"], stage_privacy_replacement._digest(self.destination / "ghost.sql.gz")
        )
        self.assertTrue(receipt["held"] and receipt["sensitive"])
        self.assertEqual(self.backup.read_bytes(), b"private synthetic backup")

    def test_changed_or_unbound_database_assessment_refuses(self):
        report = json.loads(self.database_assessment.read_text())
        report["ghost_backup_sha256"] = "0" * 64
        self.write(self.database_assessment, report)
        with patch.object(stage.restore_ghost_backup, "restore") as restored, self.assertRaises(ValueError):
            self.run_stage()
        restored.assert_not_called()
        self.assertFalse(self.destination.exists())

    def test_interrupted_stage_workspace_can_be_cleaned_without_touching_other_files(self):
        parent = self.destination.parent
        marker = parent / stage.database.STAGE_MARKER
        record = stage.restore_ghost_backup._token_marker(marker, parent)
        workspace = Path(record["workdir"])
        workspace.mkdir(mode=0o700)
        (workspace / "private.tar").write_bytes(b"private fixture")
        other = parent / "keep"
        other.write_bytes(b"unrelated")
        self.assertTrue(stage.database.cleanup_stage(parent))
        self.assertFalse(marker.exists())
        self.assertFalse(workspace.exists())
        self.assertEqual(other.read_bytes(), b"unrelated")
        self.assertFalse(stage.database.cleanup_stage(parent))

    def test_failed_staging_cleans_private_workspace(self):
        def restore(_backup, _marker, _root, *, allowed_root, prepare, inspect):
            prepare("isolated-mysql")
            raise AssertionError("Unreachable")

        with (
            patch.object(stage.restore_ghost_backup, "restore", side_effect=restore),
            patch.object(stage, "_remove", side_effect=ValueError("fixture failure")),
            self.assertRaisesRegex(ValueError, "fixture failure"),
        ):
            self.run_stage()
        self.assertFalse(self.destination.exists())
        self.assertFalse((self.destination.parent / stage.database.STAGE_MARKER).exists())
        self.assertFalse(list(self.destination.parent.glob(".ghost-restore-*")))


if __name__ == "__main__":
    unittest.main()
