"""Private ledger staging follows producer bindings and stays held."""

import fcntl
import json
import sqlite3
import unittest
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import test_privacy_journal as journal_tests
from test_public_events import add, editorial, story_path

from tools import stage_privacy_ledger as staging
from wtf_adsb_publisher import autopilot, public_events

MARKER = journal_tests.MARKER


class PrivacyLedgerTests(unittest.TestCase):
    def setUp(self):
        self.fixture = journal_tests.PrivacyJournalTests(
            "test_stages_held_copies_and_preserves_unrelated_records_and_budgets"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        self.publisher = f.root / "publisher"
        self.publisher.mkdir(mode=0o700)
        self.ledger_path = self.publisher / "ledger.json"
        self.output_parent = f.root / "ledger-output"
        self.output_parent.mkdir(mode=0o700)
        self.output = self.output_parent / "held"
        self.ledger = public_events.new_ledger("2026-09-20")
        self.record_id = add(self.ledger, key="case-" + MARKER, metadata=editorial(story_path("target")))
        self.other_record_id = add(self.ledger, key="other", metadata=editorial(story_path("other")))
        with closing(sqlite3.connect(f.source)) as db:
            stream = json.loads(db.execute("SELECT value FROM meta WHERE key='stream_id'").fetchone()[0])
            changes = [
                json.loads(row[0]) for row in db.execute("SELECT change FROM changes ORDER BY sequence")
            ]
        for record, change, finding in zip(
            self.ledger["records"], changes, (f.target_finding, f.other_finding), strict=True
        ):
            record["automation"] = {
                "engine_event_id": change["event_id"],
                "engine_finding_id": finding,
                "engine_stream_id": stream,
                "engine_revision": 1,
                "source": deepcopy(change["observation"]["group"]["events"][0]),
                "released_at": "2026-10-04T20:00:00Z",
            }
        public_events.write_json_atomic(self.ledger_path, self.ledger, private=True)

    def write(self):
        public_events.write_json_atomic(self.ledger_path, self.ledger, private=True)

    def stage(self):
        f = self.fixture
        return staging.stage(f.source, f.staged_producer, self.ledger_path, self.output, [f.target], [MARKER])

    def test_stages_held_ledger_and_private_ownership_inventory(self):
        original = self.ledger_path.read_bytes()
        result = self.stage()
        self.assertEqual(
            result, {"events": 1, "records_removed": 1, "ghost_ownership_records": 1, "held": True}
        )
        self.assertEqual(self.ledger_path.read_bytes(), original)
        candidate_path = self.output / "ledger.json"
        with self.assertRaisesRegex(ValueError, "staged privacy ledger"):
            public_events.read_json(candidate_path)
        candidate = public_events.loads_strict(candidate_path.read_text())
        self.assertIs(candidate["privacy_ledger_staging"], True)
        self.assertEqual([row["id"] for row in candidate["records"]], [self.other_record_id])
        self.assertNotIn(MARKER.encode(), candidate_path.read_bytes())
        self.assertNotIn(self.fixture.target.encode(), candidate_path.read_bytes())
        plan_path = self.output / "ghost-ownership.json"
        plan = json.loads(plan_path.read_text())
        self.assertTrue(plan["sensitive"])
        claim = plan["records"][0]
        self.assertEqual(claim["record_id"], self.record_id)
        self.assertEqual(claim["owner_tag"], autopilot.owner_tag(self.record_id))
        self.assertEqual(claim["claims"][0]["path"], story_path("target"))
        self.assertTrue(claim["claims"][0]["released"])
        self.assertEqual(plan_path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(json.loads((self.output / "receipt.json").read_text())["held"])

    def test_unambiguous_legacy_source_is_traced(self):
        auto = self.ledger["records"][0]["automation"]
        for key in ("engine_event_id", "engine_finding_id", "engine_stream_id", "engine_revision"):
            auto.pop(key)
        self.write()
        self.assertEqual(self.stage()["records_removed"], 1)

    def test_ambiguous_legacy_source_is_refused(self):
        auto = self.ledger["records"][0]["automation"]
        for key in ("engine_event_id", "engine_finding_id", "engine_stream_id", "engine_revision"):
            auto.pop(key)
        key = staging._source_key(auto["source"])
        with self.assertRaisesRegex(ValueError, "legacy ledger source has ambiguous"):
            staging._partition(self.ledger, "stream", set(), set(), {key: {"one", "two"}}, {key})

    def test_record_with_an_unselected_revision_is_refused(self):
        old = deepcopy(self.ledger["records"][0])
        old.pop("history", None)
        old["automation"] = deepcopy(self.ledger["records"][1]["automation"])
        self.ledger["records"][0]["history"] = [old]
        self.write()
        with self.assertRaisesRegex(ValueError, "revisions outside the selected scope"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_nested_revision_history_is_refused(self):
        old = deepcopy(self.ledger["records"][0])
        old["history"] = []
        self.ledger["records"][0]["history"] = [old]
        self.write()
        with self.assertRaisesRegex(ValueError, "revision history is invalid"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_ownership_claims_keep_each_historical_path_and_post_paired(self):
        old = deepcopy(self.ledger["records"][0])
        old.pop("history", None)
        old["editorial"]["article_path"] = story_path("old-target")
        old["editorial"]["ghost_id"] = "oldpost0123456789abcdef"
        self.ledger["records"][0]["history"] = [old]
        self.write()
        self.stage()
        claims = json.loads((self.output / "ghost-ownership.json").read_text())["records"][0]["claims"]
        self.assertIn(
            {"path": story_path("old-target"), "ghost_id": "oldpost0123456789abcdef", "released": True},
            claims,
        )
        self.assertIn(
            {
                "path": story_path("target"),
                "ghost_id": self.ledger["records"][0]["editorial"]["ghost_id"],
                "released": True,
            },
            claims,
        )

    def test_retained_record_referring_to_deleted_story_path_is_refused(self):
        self.ledger["records"][1]["private_related_path"] = story_path("target")
        self.write()
        with self.assertRaisesRegex(ValueError, "still refers to a selected event"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_cross_stream_binding_is_refused(self):
        self.ledger["records"][0]["automation"]["engine_stream_id"] = "different-stream"
        self.write()
        with self.assertRaisesRegex(ValueError, "binding crosses"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_bound_record_with_a_different_source_is_refused(self):
        self.ledger["records"][0]["automation"]["source"] = deepcopy(
            self.ledger["records"][1]["automation"]["source"]
        )
        self.write()
        with self.assertRaisesRegex(ValueError, "source conflicts with its selected producer finding"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_legacy_source_conflicting_with_another_binding_is_refused(self):
        target = self.ledger["records"][0]["automation"]
        other = self.ledger["records"][1]["automation"]
        target["engine_event_id"] = other["engine_event_id"]
        target["engine_finding_id"] = other["engine_finding_id"]
        self.write()
        with self.assertRaisesRegex(ValueError, "legacy source conflicts"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_unselected_event_cannot_reuse_a_selected_finding(self):
        f = self.fixture
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE changes(sequence INTEGER,change TEXT)")
            with closing(sqlite3.connect(f.source)) as source:
                rows = [
                    (seq, json.loads(raw))
                    for seq, raw in source.execute("SELECT sequence,change FROM changes")
                ]
            rows[1][1]["observation"]["group"]["events"][0]["id"] = f.target_finding
            db.executemany(
                "INSERT INTO changes VALUES (?,?)", [(seq, json.dumps(value)) for seq, value in rows]
            )
            with self.assertRaisesRegex(ValueError, "unselected producer event"):
                staging._history(db, {f.target})

    def test_selected_event_cannot_have_an_unselected_replacement(self):
        f = self.fixture
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE changes(sequence INTEGER,change TEXT)")
            with closing(sqlite3.connect(f.source)) as source:
                rows = [(seq, raw) for seq, raw in source.execute("SELECT sequence,change FROM changes")]
            db.executemany("INSERT INTO changes VALUES (?,?)", rows)
            db.execute(
                "INSERT INTO changes VALUES (?,?)",
                (
                    3,
                    json.dumps(
                        {
                            "event_id": f.target,
                            "operation": "retract",
                            "reason_code": "superseded",
                            "superseded_by": [f.other],
                        }
                    ),
                ),
            )
            with self.assertRaisesRegex(ValueError, "unselected replacement"):
                staging._history(db, {f.target})

    def test_selected_supersession_requires_replacements(self):
        f = self.fixture
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE changes(sequence INTEGER,change TEXT)")
            with closing(sqlite3.connect(f.source)) as source:
                rows = [(seq, raw) for seq, raw in source.execute("SELECT sequence,change FROM changes")]
            db.executemany("INSERT INTO changes VALUES (?,?)", rows)
            db.execute(
                "INSERT INTO changes VALUES (?,?)",
                (3, json.dumps({"event_id": f.target, "operation": "retract", "reason_code": "superseded"})),
            )
            with self.assertRaisesRegex(ValueError, "retraction is invalid"):
                staging._history(db, {f.target})

    def test_unselected_empty_group_does_not_block_source_matching(self):
        f = self.fixture
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE changes(sequence INTEGER,change TEXT)")
            with closing(sqlite3.connect(f.source)) as source:
                rows = [
                    (seq, json.loads(raw))
                    for seq, raw in source.execute("SELECT sequence,change FROM changes")
                ]
            rows[1][1]["observation"]["group"]["events"] = []
            db.executemany(
                "INSERT INTO changes VALUES (?,?)", [(seq, json.dumps(value)) for seq, value in rows]
            )
            findings, _, _, _ = staging._history(db, {f.target})
            self.assertEqual(findings, {f.target_finding})

    def test_unselected_finding_without_a_legacy_source_does_not_block_matching(self):
        f = self.fixture
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE changes(sequence INTEGER,change TEXT)")
            with closing(sqlite3.connect(f.source)) as source:
                rows = [
                    (seq, json.loads(raw))
                    for seq, raw in source.execute("SELECT sequence,change FROM changes")
                ]
            other = rows[1][1]["observation"]["group"]["events"][0]
            other.pop("hex")
            other.pop("first_seen")
            db.executemany(
                "INSERT INTO changes VALUES (?,?)", [(seq, json.dumps(value)) for seq, value in rows]
            )
            findings, _, _, _ = staging._history(db, {f.target})
            self.assertEqual(findings, {f.target_finding})

    def test_ledger_lock_and_destination_are_respected(self):
        lock_path = self.ledger_path.with_name("ledger.json.lock")
        lock_path.touch(mode=0o600)
        with lock_path.open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, "ledger is in use"):
                self.stage()
        self.output.mkdir()
        with self.assertRaises(FileExistsError):
            self.stage()

    def test_insufficient_disk_is_refused(self):
        with (
            patch.object(staging.shutil, "disk_usage", return_value=SimpleNamespace(free=0)),
            self.assertRaisesRegex(ValueError, "Insufficient space"),
        ):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_changed_ledger_and_publication_failure_leave_no_output(self):
        original = staging._partition

        def change_after_read(*args):
            result = original(*args)
            self.write()
            return result

        with (
            patch.object(staging, "_partition", side_effect=change_after_read),
            self.assertRaisesRegex(ValueError, "staging input changed"),
        ):
            self.stage()
        self.assertFalse(self.output.exists())
        with (
            patch.object(
                staging.stage_privacy_replacement, "_publish_directory", side_effect=OSError("simulated")
            ),
            self.assertRaises(OSError),
        ):
            self.stage()
        self.assertEqual(list(self.output_parent.iterdir()), [])

    def test_concurrent_producer_wal_commit_is_refused(self):
        original = staging._partition
        with closing(sqlite3.connect(self.fixture.source)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")

            def change_after_matching(*args):
                result = original(*args)
                writer.execute("UPDATE meta SET value=? WHERE key='source_instance'", ('"changed"',))
                writer.commit()
                return result

            with (
                patch.object(staging, "_partition", side_effect=change_after_matching),
                self.assertRaisesRegex(ValueError, "changed during staging|sidecar changed"),
            ):
                self.stage()
        self.assertFalse(self.output.exists())

    def test_no_matching_ledger_record_remains_held_with_empty_inventory(self):
        self.ledger["records"] = [self.ledger["records"][1]]
        self.write()
        result = self.stage()
        self.assertEqual(result["records_removed"], 0)
        self.assertEqual(json.loads((self.output / "ghost-ownership.json").read_text())["records"], [])
        with self.assertRaisesRegex(ValueError, "staged privacy ledger"):
            public_events.read_json(self.output / "ledger.json")


if __name__ == "__main__":
    unittest.main()
