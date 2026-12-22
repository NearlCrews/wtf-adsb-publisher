"""The Ghost database scan is private, bounded, and limited to a restored copy."""

import hashlib
import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from tools import assess_privacy_ghost_database as scan
from tools import stage_privacy_replacement
from wtf_adsb_publisher import autopilot, public_events


class GhostDatabaseScanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.case_dir = self.root / "case"
        self.backup_dir = self.root / "backup"
        self.assessment_dir = self.root / "assessment"
        self.ownership_dir = self.root / "ownership"
        self.output_dir = self.root / "output"
        for path in (
            self.case_dir,
            self.backup_dir,
            self.assessment_dir,
            self.ownership_dir,
            self.output_dir,
        ):
            path.mkdir(mode=0o700)
        self.case = self.case_dir / "case.json"
        self.backup = self.backup_dir / "ghost.tar"
        self.assessment = self.assessment_dir / "assessment.json"
        self.ownership = self.ownership_dir / "ghost-ownership.json"
        self.destination = self.output_dir / "held"
        self.event_id = str(uuid.uuid4())
        self.post_id = "a" * 24
        self.record_id = str(uuid.uuid4())
        self.write_json(self.case, {"event_ids": [self.event_id], "terms": ['N7"AA']})
        self.write_json(
            self.ownership,
            {
                "version": 1,
                "sensitive": True,
                "records": [
                    {
                        "record_id": self.record_id,
                        "owner_tag": autopilot.owner_tag(self.record_id),
                        "claims": [{"path": "/stories/fixture/", "ghost_id": self.post_id, "released": True}],
                    }
                ],
            },
        )
        self.backup.write_bytes(b"synthetic backup")
        self.backup.chmod(0o600)
        self.write_json(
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

    @staticmethod
    def write_json(path, value):
        public_events.write_json_atomic(path, value, private=True)

    def test_finds_action_context_and_identifiers_without_recording_values(self):
        context = json.dumps({"document": json.dumps({"title": 'N7"AA'})}).encode()

        def query(_mysql, sql):
            if "information_schema" in sql:
                return iter([b"actions\tresource_id", b"actions\tcontext", b"posts\ttitle"])
            self.assertIn("HEX(`context`)", sql)
            return iter(
                [
                    b"actions\tresource_id\t" + self.post_id.encode().hex().encode(),
                    b"actions\tcontext\t" + context.hex().encode(),
                    b"posts\ttitle\t" + b"unrelated".hex().encode(),
                ]
            )

        with patch.object(scan, "_query", side_effect=query):
            result = scan._scan("isolated", ['N7"AA'], [self.event_id, self.post_id])
        self.assertEqual((result["columns"], result["values"]), (3, 3))
        self.assertEqual(
            result["matches"],
            [
                {
                    "table": "actions",
                    "column": "context",
                    "values": 1,
                    "terms": [1],
                    "identifier": False,
                    "fingerprints": [hashlib.sha256(context).hexdigest()],
                },
                {
                    "table": "actions",
                    "column": "resource_id",
                    "values": 1,
                    "terms": [],
                    "identifier": True,
                    "fingerprints": [hashlib.sha256(self.post_id.encode()).hexdigest()],
                },
            ],
        )
        self.assertNotIn(self.post_id, json.dumps(result))
        self.assertNotIn('N7"AA', json.dumps(result))

    def test_invalid_schema_oversized_values_and_work_limit_refuse(self):
        with patch.object(scan, "_query", return_value=iter([b"bad-name\tcolumn"])):
            with self.assertRaisesRegex(ValueError, "schema"):
                scan._columns("isolated")
        for row in (b"actions\tcontext\t!", b"other\tcontext\t00", b"actions\tcontext\t0g"):
            with (
                self.subTest(row=row),
                patch.object(scan, "_query", side_effect=[iter([b"actions\tcontext"]), iter([row])]),
            ):
                with self.assertRaises(ValueError):
                    scan._scan("isolated", ["fixture"], [self.event_id])
        with (
            patch.object(
                scan, "_query", side_effect=[iter([b"actions\tcontext"]), iter([b"actions\tcontext\t00"])]
            ),
            patch.object(scan, "MAX_MATCH_WORK", 1),
            self.assertRaisesRegex(ValueError, "comparison limit"),
        ):
            scan._scan("isolated", ["fixture"], [self.event_id])
        with (
            patch.object(
                scan,
                "_query",
                side_effect=[iter([b"actions\tcontext"]), iter([b"actions\tcontext\t66697874757265"])],
            ),
            patch.object(scan, "MAX_FINGERPRINTS", 0),
            self.assertRaisesRegex(ValueError, "match limit"),
        ):
            scan._scan("isolated", ["fixture"], [self.event_id])

    def test_nested_json_limits_and_duplicate_keys_refuse(self):
        with self.assertRaisesRegex(ValueError, "duplicate keys"):
            list(scan._representations(b'{"same":"first","same":"second"}'))
        with patch.object(scan, "MAX_JSON_NODES", 2), self.assertRaisesRegex(ValueError, "node limit"):
            list(scan._representations(b'["one","two","three"]'))
        nested = json.dumps(
            {"deep": json.dumps({"deep": json.dumps({"deep": json.dumps({"key": "value"})})})}
        )
        with self.assertRaisesRegex(ValueError, "depth limit"):
            list(scan._representations(nested.encode()))

    def test_report_is_private_and_bound_to_inputs(self):
        observation = {"columns": 2, "values": 3, "matches": []}

        def restore(backup, marker, root, *, allowed_root, inspect):
            self.assertEqual(
                (backup, marker.parent, root, allowed_root),
                (self.backup, self.output_dir, self.output_dir, self.output_dir),
            )
            return {"inspection": inspect("wtf-adsb-restore-" + "a" * 32 + "-mysql", "isolated-ghost")}

        with (
            patch.object(scan.restore_ghost_backup, "restore", side_effect=restore),
            patch.object(scan.restore_ghost_backup, "_command") as docker,
            patch.object(scan, "_query", return_value=iter([])),
            patch.object(scan, "_scan", return_value=observation) as checked,
        ):
            result = scan.assess(self.backup, self.case, self.assessment, self.ownership, self.destination)
        self.assertEqual(result, {"held": True, "columns": 2, "values": 3, "matching_columns": 0})
        docker.assert_called_once_with(["docker", "stop", "--time", "60", "isolated-ghost"], timeout=120)
        self.assertEqual(
            set(checked.call_args.args[2]),
            {
                self.event_id,
                self.post_id,
                self.record_id,
                autopilot.owner_tag(self.record_id),
                "/stories/fixture/",
                "fixture",
            },
        )
        report = self.destination / "assessment.json"
        saved = json.loads(report.read_text())
        self.assertEqual(saved["database"], observation)
        self.assertEqual(saved["ghost_backup_sha256"], stage_privacy_replacement._digest(self.backup))
        self.assertEqual(report.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.backup.read_bytes(), b"synthetic backup")

    def test_mismatched_case_and_changed_input_are_refused(self):
        value = json.loads(self.assessment.read_text())
        value["case_sha256"] = "0" * 64
        self.write_json(self.assessment, value)
        with self.assertRaisesRegex(ValueError, "does not match"):
            scan.assess(self.backup, self.case, self.assessment, self.ownership, self.destination)
        value["case_sha256"] = stage_privacy_replacement._digest(self.case)
        self.write_json(self.assessment, value)

        def changed(*_args, **_kwargs):
            self.backup.write_bytes(b"changed")
            return {"inspection": {"columns": 1, "values": 0, "matches": []}}

        with (
            patch.object(scan.restore_ghost_backup, "restore", side_effect=changed),
            self.assertRaisesRegex(ValueError, "input changed"),
        ):
            scan.assess(self.backup, self.case, self.assessment, self.ownership, self.destination)
        self.assertFalse(self.destination.exists())

    def test_ownership_must_match_assessment_and_have_valid_claims(self):
        hints = json.loads(self.ownership.read_text())
        hints["records"][0]["claims"][0]["ghost_id"] = "b" * 24
        self.write_json(self.ownership, hints)
        with self.assertRaisesRegex(ValueError, "does not match"):
            scan.assess(self.backup, self.case, self.assessment, self.ownership, self.destination)
        hints["records"][0]["claims"][0]["released"] = "yes"
        self.write_json(self.ownership, hints)
        saved = json.loads(self.assessment.read_text())
        saved["ghost_ownership_sha256"] = stage_privacy_replacement._digest(self.ownership)
        self.write_json(self.assessment, saved)
        with self.assertRaisesRegex(ValueError, "ownership is invalid"):
            scan.assess(self.backup, self.case, self.assessment, self.ownership, self.destination)
        self.assertFalse(self.destination.exists())

    def test_destination_cannot_expose_a_deleted_post_identifier(self):
        destination = self.output_dir / ("held-" + self.post_id)
        with self.assertRaisesRegex(ValueError, "selected identifier"):
            scan.assess(self.backup, self.case, self.assessment, self.ownership, destination)
        self.assertFalse(destination.exists())

    def test_query_rejects_other_container_names(self):
        with self.assertRaisesRegex(ValueError, "isolated"):
            list(scan._query("production-mysql", "SELECT 1"))

    def test_query_streams_complete_lines_and_rejects_incomplete_results(self):
        binary = self.root / "bin"
        binary.mkdir()
        docker = binary / "docker"
        mysql = "wtf-adsb-restore-" + "a" * 32 + "-mysql"

        def script(text):
            docker.write_text("#!/bin/sh\n" + text + "\n")
            docker.chmod(0o700)

        with patch.dict(os.environ, {"PATH": str(binary) + os.pathsep + os.environ["PATH"]}):
            script("cat >/dev/null\nprintf 'one\\ntwo\\n'")
            self.assertEqual(list(scan._query(mysql, "SELECT 1")), [b"one", b"two"])
            script("cat >/dev/null\nprintf 'truncated'")
            with self.assertRaisesRegex(ValueError, "incomplete"):
                list(scan._query(mysql, "SELECT 1"))
            script("cat >/dev/null\nexit 1")
            with self.assertRaisesRegex(ValueError, "query failed"):
                list(scan._query(mysql, "SELECT 1"))
            script("cat >/dev/null\nexec /bin/sleep 5")
            with patch.object(scan, "QUERY_TIMEOUT", 0.05), self.assertRaisesRegex(ValueError, "timed out"):
                list(scan._query(mysql, "SELECT 1"))

    def test_input_changed_during_report_write_prevents_publication(self):
        original_write = public_events.write_json_atomic

        def write_and_change(path, value, **kwargs):
            original_write(path, value, **kwargs)
            self.case.write_text("changed")

        with (
            patch.object(
                scan.restore_ghost_backup,
                "restore",
                return_value={"inspection": {"columns": 1, "values": 0, "matches": []}},
            ),
            patch.object(scan.public_events, "write_json_atomic", side_effect=write_and_change),
            self.assertRaisesRegex(ValueError, "input changed"),
        ):
            scan.assess(self.backup, self.case, self.assessment, self.ownership, self.destination)
        self.assertFalse(self.destination.exists())


if __name__ == "__main__":
    unittest.main()
