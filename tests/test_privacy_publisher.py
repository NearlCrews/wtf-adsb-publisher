"""Coordinated publisher staging holds budgets, ledger, inbox, and known receipts."""

import copy
import fcntl
import gzip
import json
import shutil
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

import test_privacy_ledger as ledger_tests

from tools import stage_privacy_inbox, stage_privacy_producer
from tools import stage_privacy_publisher as staging
from wtf_adsb_publisher import budget_store, cli, ingest, public_events, wire

MARKER = ledger_tests.MARKER


class PublisherPrivacyTests(unittest.TestCase):
    def setUp(self):
        self.ledger_fixture = ledger_tests.PrivacyLedgerTests(
            "test_stages_held_ledger_and_private_ownership_inventory"
        )
        self.ledger_fixture.setUp()
        self.addCleanup(self.ledger_fixture.doCleanups)
        lf, f = self.ledger_fixture, self.ledger_fixture.fixture
        self.root, self.state = f.root, lf.publisher
        # The shared fixture's target is deliberately skipped by producer validation.
        # Make its synthetic registration valid for an actual inbox import.
        with closing(sqlite3.connect(f.source)) as db, db:
            target = json.loads(db.execute("SELECT change FROM changes WHERE sequence=1").fetchone()[0])
            target["observation"]["group"]["registration"] = "N12345AB"
            target["evidence_digest"] = wire.digest(target["observation"])
            db.execute("UPDATE changes SET change=? WHERE sequence=1", (json.dumps(target),))
            db.execute(
                "UPDATE records SET digest=?,observation=? WHERE event_id=?",
                (target["evidence_digest"], json.dumps(target["observation"]), f.target),
            )
        f.staged_producer.unlink()
        stage_privacy_producer.stage(f.source, f.staged_producer, [f.target], [MARKER])
        lf.stage()
        with closing(sqlite3.connect(f.source)) as db:
            rows = db.execute("SELECT sequence,change FROM changes ORDER BY sequence").fetchall()
        for sequence, raw in rows:
            batch = copy.deepcopy(f.batch)
            batch.update(sequence_start=sequence, sequence_end=sequence, changes=[json.loads(raw)])
            f.append(batch)
        self.inbox = self.state / "inbox.sqlite3"
        ingest.ingest_directory(f.feed, self.inbox, allow_synthetic=True)
        inbox_dir = self.root / "inbox-stage"
        inbox_dir.mkdir(mode=0o700)
        self.held_inbox = inbox_dir / "inbox.sqlite3"
        stage_privacy_inbox.stage(self.inbox, self.held_inbox, [f.target], [MARKER])
        self.budget = self.state / "budget.sqlite3"
        budget_store.initialize(self.budget)
        with budget_store.connect(self.budget) as db:
            db.execute(
                "INSERT INTO ai_runs(id,status,reserved_cost,estimated_cost) VALUES (1,'reserved',0.25,0.2)"
            )
            budget_store.put_meta(db, "ai_paused", False)
            budget_store.put_meta(db, "ai_one_time_spent", 0.75)
        writer = self.state / "writer"
        weekly = self.state / "weekly"
        writer.mkdir(mode=0o700)
        weekly.mkdir(mode=0o700)
        (writer / "receipts").mkdir(mode=0o700)
        (writer / "receipts/retired").mkdir(mode=0o700)
        public_events.write_json_atomic(
            writer / "status.json",
            {
                "records": {lf.record_id: {"outcome": "written"}, lf.other_record_id: {"outcome": "waiting"}},
                "types": {"shared": {"outcome": "researched"}},
                "one_time_spent": 0.75,
                "breaker": {"failures": 2},
            },
            private=True,
        )
        public_events.write_json_atomic(
            weekly / "status.json",
            {
                "weeks": {
                    "2026-09-28": {"event_id": lf.record_id, "status": "attached"},
                    "2026-09-21": {"event_id": lf.other_record_id, "status": "attached"},
                },
                "explainers": {"shared": {"status": "ok"}},
            },
            private=True,
        )
        public_events.write_json_atomic(
            self.state / "status.json",
            {
                "staged": {"editorial_failures": [{"key": "case-" + MARKER}, {"key": "unrelated"}]},
                "release_fingerprint": "preserved",
            },
            private=True,
        )
        public_events.write_json_atomic(self.state / "snapshot.json", {"private": MARKER}, private=True)
        public_events.write_json_atomic(self.state / "entities.json", {"other": "retained"}, private=True)
        shutil.copy2(lf.ledger_path, self.state / "ledger.json.before-20261118T230945Z")
        for path in (
            writer / "receipts" / (lf.record_id + "-evidence-p1-model.json"),
            writer / "receipts/retired" / (lf.record_id + "-evidence.response-1.json"),
            weekly / ("2026-09-28-" + lf.record_id + "-digest.response.json"),
        ):
            public_events.write_json_atomic(path, {"content": MARKER}, private=True)
        for path in (
            writer / "receipts" / (lf.other_record_id + "-evidence-p1-model.json"),
            weekly / ("2026-09-21-" + lf.other_record_id + "-digest.json"),
        ):
            public_events.write_json_atomic(path, {"content": "unrelated"}, private=True)
        for path in (
            self.state / "ledger.json.lock",
            writer / "status.json.lock",
            weekly / "status.json.lock",
            self.state / "budget.ai.lock",
            self.state / "inbox.sqlite3.ingest.lock",
        ):
            path.touch(mode=0o600, exist_ok=True)
        control = self.root / "control"
        control.mkdir(mode=0o700)
        self.hold = control / "activation.hold"
        self.hold.touch(mode=0o600)
        parent = self.root / "publisher-bundle"
        parent.mkdir(mode=0o700)
        self.destination = parent / "held"

    def stage(self):
        lf, f = self.ledger_fixture, self.ledger_fixture.fixture
        return staging.stage(
            f.source,
            f.staged_producer,
            self.held_inbox,
            lf.output,
            self.state,
            self.hold,
            self.destination,
            [f.target],
            [MARKER],
        )

    def test_bundle_preserves_unrelated_history_and_budget_and_holds_every_reader(self):
        before = cli.state_manifest(self.state)
        result = self.stage()
        self.assertEqual(
            result,
            {
                "events": 1,
                "ledger_records": 1,
                "retained_changes": 1,
                "ghost_ownership_records": 1,
                "held": True,
            },
        )
        self.assertEqual(cli.state_manifest(self.state), before)
        candidate = self.destination / "state"
        self.assertFalse((candidate / "snapshot.json").exists())
        for name in (
            "ledger.json",
            "ledger.json.before-20261118T230945Z",
            "status.json",
            "writer/status.json",
            "weekly/status.json",
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "staged privacy ledger"):
                public_events.read_json(candidate / name)
        for name in ("ledger.json", "ledger.json.before-20261118T230945Z"):
            ledger = public_events.loads_strict((candidate / name).read_text())
            self.assertEqual([r["id"] for r in ledger["records"]], [self.ledger_fixture.other_record_id])
        writer = public_events.loads_strict((candidate / "writer/status.json").read_text())
        self.assertEqual(set(writer["records"]), {self.ledger_fixture.other_record_id})
        self.assertEqual(writer["one_time_spent"], 0.75)
        self.assertEqual(writer["breaker"], {"failures": 2})
        weekly = public_events.loads_strict((candidate / "weekly/status.json").read_text())
        self.assertEqual(set(weekly["weeks"]), {"2026-09-21"})
        status = public_events.loads_strict((candidate / "status.json").read_text())
        self.assertNotIn("release_fingerprint", status)
        self.assertTrue(status["release_pending"])
        self.assertTrue(
            (
                candidate
                / "writer/receipts"
                / (self.ledger_fixture.other_record_id + "-evidence-p1-model.json")
            ).exists()
        )
        for path in (candidate / "writer/receipts").rglob("*"):
            self.assertNotIn(self.ledger_fixture.record_id, path.name)
        with self.assertRaisesRegex(ValueError, "staged privacy budget"):
            budget_store.connect(candidate / "budget.sqlite3")
        with closing(sqlite3.connect(candidate / "budget.sqlite3")) as db:
            self.assertEqual(
                db.execute("SELECT status,reserved_cost,estimated_cost FROM ai_runs").fetchall(),
                [("reserved", 0.25, 0.2)],
            )
            self.assertEqual(
                json.loads(db.execute("SELECT value FROM meta WHERE key='ai_one_time_spent'").fetchone()[0]),
                0.75,
            )
            self.assertIs(
                json.loads(db.execute("SELECT value FROM meta WHERE key='ai_paused'").fetchone()[0]), True
            )
        inbox = ingest.read_state(candidate / "inbox.sqlite3")
        self.assertFalse(inbox["health"]["ready"])
        self.assertEqual(
            [row["event_id"] for row in inbox["retractions"]], [self.ledger_fixture.fixture.target]
        )
        receipt = json.loads((self.destination / "receipt.json").read_text())
        self.assertTrue(receipt["snapshot_removed"])
        self.assertEqual(receipt["status_cleanup"]["writer_receipts"], 2)
        self.assertEqual(receipt["status_cleanup"]["weekly_receipts"], 1)
        plan = json.loads((self.destination / "ghost-ownership.json").read_text())
        self.assertTrue(plan["sensitive"])
        self.assertEqual(plan["records"][0]["record_id"], self.ledger_fixture.record_id)

    def test_missing_or_wrong_hold_refuses_before_copy(self):
        self.hold.unlink()
        with self.assertRaises(ValueError):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_bundle_receipt_binds_case_and_every_feed_and_state_file(self):
        self.stage()
        target = self.ledger_fixture.fixture.target
        receipt = json.loads((self.destination / "receipt.json").read_text())
        staging._verify_bundle(self.destination, receipt, [target], [MARKER])
        with self.assertRaisesRegex(ValueError, "does not match"):
            staging._verify_bundle(self.destination, receipt, [target], ["DIFFERENT-PRIVATE-TERM"])
        state_file = self.destination / "state/entities.json"
        original = state_file.read_bytes()
        state_file.write_bytes(b"{}\n")
        with self.assertRaisesRegex(ValueError, "tree changed"):
            staging._verify_bundle(self.destination, receipt, [target], [MARKER])
        state_file.write_bytes(original)
        extra = self.destination / "feed/extra.json"
        extra.write_text("{}")
        extra.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "tree changed"):
            staging._verify_bundle(self.destination, receipt, [target], [MARKER])

    def test_private_json_reader_allows_ledger_sized_documents(self):
        path = self.state / "large-synthetic.json"
        public_events.write_json_atomic(path, {"data": "x" * 100}, private=True)
        with patch.object(wire, "MAX_BYTES", 64):
            self.assertEqual(staging._read_json(path), {"data": "x" * 100})

    def test_fenced_writer_and_existing_destination_are_respected(self):
        path = self.state / "writer/status.json.lock"
        with path.open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, "ledger is in use"):
                self.stage()
        self.destination.mkdir()
        with self.assertRaises(FileExistsError):
            self.stage()

    def test_unexpected_sensitive_file_fails_without_changing_source(self):
        public_events.write_json_atomic(self.state / "unknown.json", {"private": MARKER}, private=True)
        before = cli.state_manifest(self.state)
        with self.assertRaisesRegex(ValueError, "case term or unresolved"):
            self.stage()
        self.assertEqual(cli.state_manifest(self.state), before)
        self.assertFalse(self.destination.exists())

    def test_unknown_receipt_filename_refers_to_case_and_is_refused(self):
        public_events.write_json_atomic(
            self.state / "weekly" / ("unexpected-" + self.ledger_fixture.record_id + ".json"),
            {"content": "unknown"},
            private=True,
        )
        with self.assertRaisesRegex(ValueError, "path contains a case identifier"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_compressed_unrelated_file_cannot_hide_a_case_identifier(self):
        path = self.state / "opaque-cache.gz"
        with gzip.open(path, "wb") as stream:
            stream.write(self.ledger_fixture.record_id.encode())
        path.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "case identifier or unresolved"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_changed_source_inbox_quarantine_is_refused(self):
        with closing(sqlite3.connect(self.inbox)) as db, db:
            db.execute(
                "UPDATE feed_observations SET quarantined=1 WHERE event_id=?",
                (self.ledger_fixture.fixture.other,),
            )
        with self.assertRaisesRegex(ValueError, "inbox differs"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_changed_selected_observation_is_refused(self):
        with closing(sqlite3.connect(self.inbox)) as db, db:
            db.execute(
                "UPDATE feed_observations SET digest=? WHERE event_id=?",
                ("0" * 64, self.ledger_fixture.fixture.target),
            )
        with self.assertRaisesRegex(ValueError, "selected observation is inconsistent"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_tampered_held_ledger_is_refused(self):
        path = self.ledger_fixture.output / "ledger.json"
        data = public_events.loads_strict(path.read_text())
        data["records"] = []
        public_events.write_json_atomic(path, data, private=True)
        with self.assertRaisesRegex(ValueError, "Held ledger differs"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_unknown_budget_schema_is_refused_without_publishing(self):
        with closing(sqlite3.connect(self.budget)) as db, db:
            db.execute("CREATE TABLE unsupported(value TEXT)")
        with self.assertRaisesRegex(ValueError, "budget schema"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_uncheckpointed_budget_reservations_survive(self):
        with closing(sqlite3.connect(self.budget)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute(
                "INSERT INTO ai_runs(id,status,reserved_cost,estimated_cost) VALUES (2,'reserved',0.4,0.3)"
            )
            writer.commit()
            self.stage()
        with closing(sqlite3.connect(self.destination / "state/budget.sqlite3")) as db:
            self.assertEqual(
                db.execute("SELECT id,reserved_cost FROM ai_runs ORDER BY id").fetchall(),
                [(1, 0.25), (2, 0.4)],
            )
        receipt = json.loads((self.destination / "receipt.json").read_text())
        self.assertEqual(receipt["budget_rows"], 2)

    def test_source_change_during_staging_is_refused(self):
        original = staging._sanitize_status

        def mutate(*args):
            result = original(*args)
            public_events.write_json_atomic(self.state / "entities.json", {"other": "changed"}, private=True)
            return result

        with (
            patch.object(staging, "_sanitize_status", side_effect=mutate),
            self.assertRaisesRegex(ValueError, "Publisher state changed"),
        ):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_removed_activation_hold_is_refused(self):
        original = staging._sanitize_status

        def release_hold(*args):
            result = original(*args)
            self.hold.unlink()
            return result

        with (
            patch.object(staging, "_sanitize_status", side_effect=release_hold),
            self.assertRaisesRegex(ValueError, "activation hold changed"),
        ):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_publication_failure_removes_temporary_bundle(self):
        with (
            patch.object(
                staging.stage_privacy_replacement, "_publish_directory", side_effect=OSError("simulated")
            ),
            self.assertRaises(OSError),
        ):
            self.stage()
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.destination.parent.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
