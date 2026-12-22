"""Replacement staging binds producer history, feed, and the held inbox."""

import copy
import hashlib
import json
import sqlite3
import unittest
import uuid
from contextlib import closing

import test_privacy_producer as fixtures

from tools import stage_privacy_inbox, stage_privacy_producer, stage_privacy_replacement
from wtf_adsb_publisher import checkpoint, ingest, wire


class ReplacementTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PrivacyProducerTests(
            "test_stage_rebases_unrelated_history_and_removes_selected_bytes"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        self.terms = ["N12345AB", fixtures.MARKER]
        target = copy.deepcopy(f.target_change)
        target["observation"]["group"]["registration"] = self.terms[0]
        target["evidence_digest"] = wire.digest(target["observation"])
        with closing(sqlite3.connect(f.source)) as db, db:
            db.execute("UPDATE changes SET change=? WHERE sequence=1", (json.dumps(target),))
            db.execute(
                "UPDATE records SET digest=?,observation=? WHERE event_id=?",
                (
                    target["evidence_digest"],
                    json.dumps(target["observation"]),
                    f.target,
                ),
            )
        consumer = f.root / "consumer"
        consumer.mkdir(mode=0o700)
        f.database = consumer / "inbox.sqlite3"
        with closing(sqlite3.connect(f.source)) as db:
            rows = db.execute("SELECT sequence,change FROM changes ORDER BY sequence").fetchall()
        for sequence, raw in rows:
            change = json.loads(raw)
            batch = copy.deepcopy(f.batch)
            batch.update(sequence_start=sequence, sequence_end=sequence, changes=[change])
            f.append(batch)
        ingest.ingest_directory(f.feed, f.database, allow_synthetic=True)
        inbox_stage = f.root / "inbox-stage"
        inbox_stage.mkdir(mode=0o700)
        self.staged_inbox = inbox_stage / "inbox.sqlite3"
        stage_privacy_inbox.stage(f.database, self.staged_inbox, [f.target], self.terms)
        stage_privacy_producer.stage(f.source, f.destination, [f.target], self.terms)
        self.output = f.root / "replacement"

    def stage(self):
        f = self.fixture
        return stage_privacy_replacement.stage(
            f.source, f.destination, self.staged_inbox, self.output, [f.target], self.terms
        )

    def test_stages_feed_and_held_inbox_without_losing_unrelated_evidence(self):
        f = self.fixture
        before = [p.read_bytes() for p in (f.source, f.destination, self.staged_inbox)]
        result = self.stage()
        self.assertEqual(result, {"events": 1, "retained_changes": 1, "held": True})
        self.assertEqual([p.read_bytes() for p in (f.source, f.destination, self.staged_inbox)], before)
        receipt = json.loads((self.output / "receipt.json").read_text())
        self.assertEqual(receipt["producer_sha256"], hashlib.sha256(f.destination.read_bytes()).hexdigest())
        self.assertEqual(
            receipt["inbox_sha256"], hashlib.sha256((self.output / "inbox.sqlite3").read_bytes()).hexdigest()
        )
        manifest = wire.loads((self.output / "feed/manifest.json").read_bytes())
        self.assertEqual(
            receipt["manifest_sha256"],
            hashlib.sha256((self.output / "feed/manifest.json").read_bytes()).hexdigest(),
        )
        self.assertNotEqual(manifest["generation"], f.generation)
        self.assertEqual(manifest["head_sequence"], 1)
        self.assertFalse(manifest["health"]["ready"])
        self.assertFalse(manifest["health"]["complete"])
        staged = ingest.read_state(self.output / "inbox.sqlite3")
        self.assertEqual([row["event_id"] for row in staged["observations"]], [f.other])
        self.assertEqual([row["event_id"] for row in staged["retractions"]], [f.target])
        self.assertEqual(staged["quarantined"], 1)
        self.assertFalse(staged["health"]["ready"])
        self.assertFalse(staged["health"]["complete"])
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o700)
        for path in self.output.rglob("*"):
            self.assertFalse(path.is_symlink())
            self.assertEqual(path.stat().st_mode & 0o777, 0o700 if path.is_dir() else 0o600)
        for path in (self.output / "feed").rglob("*"):
            if path.is_file():
                self.assertNotIn(self.terms[0].encode(), path.read_bytes())
                self.assertNotIn(f.target.encode(), path.read_bytes())
        with closing(sqlite3.connect(self.output / "inbox.sqlite3")) as db:
            self.assertEqual(
                db.execute("SELECT event_id,source_privacy_retraction FROM privacy_local_staging").fetchall(),
                [(f.target, 0)],
            )

    def test_preserves_unrelated_quarantine_and_stays_held_after_reimport(self):
        f = self.fixture
        with closing(sqlite3.connect(self.staged_inbox)) as db, db:
            db.execute("UPDATE feed_observations SET quarantined=1 WHERE event_id=?", (f.other,))
        self.stage()
        output = self.output / "inbox.sqlite3"
        self.assertEqual(ingest.read_state(output)["quarantined"], 2)
        result = ingest.ingest_directory(self.output / "feed", output, allow_synthetic=True)
        self.assertEqual(result["quarantined"], 1)
        self.assertFalse(result["health"]["ready"])
        self.assertFalse(result["health"]["complete"])
        with closing(sqlite3.connect(output)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT quarantined FROM feed_observations WHERE event_id=?", (f.target,)
                ).fetchone(),
                (1,),
            )

    def test_staging_marker_holds_raw_health_and_refuses_checkpoint(self):
        f = self.fixture
        self.stage()
        feed = self.output / "feed"
        database = self.output / "inbox.sqlite3"
        manifest = wire.loads((feed / "manifest.json").read_bytes())
        manifest["health"].update(ready=True, complete=True)
        wire.atomic_bytes(feed / "manifest.json", wire.canonical(manifest))
        result = ingest.ingest_directory(feed, database, allow_synthetic=True)
        self.assertFalse(result["health"]["ready"])
        with closing(sqlite3.connect(database)) as db, db:
            health = json.loads(db.execute("SELECT health FROM feed_stream").fetchone()[0])
            self.assertFalse(health["ready"])
            self.assertFalse(health["complete"])
            health.update(ready=True, complete=True)
            db.execute("UPDATE feed_stream SET health=?", (json.dumps(health),))
            db.execute("UPDATE feed_observations SET quarantined=0 WHERE event_id=?", (f.target,))
        self.assertFalse(ingest.read_state(database)["health"]["ready"])
        with self.assertRaisesRegex(ValueError, "privacy staging"):
            checkpoint.create(database, feed, f.root / "not-a-checkpoint")

    def test_staging_marker_remains_held_when_a_new_batch_arrives(self):
        f = self.fixture
        self.stage()
        feed = self.output / "feed"
        database = self.output / "inbox.sqlite3"
        manifest = wire.loads((feed / "manifest.json").read_bytes())
        first = wire.loads((feed / manifest["batches"][0]["path"]).read_bytes())
        change = copy.deepcopy(first["changes"][0])
        change.update(sequence=2, revision=2)
        change["observation"]["group"]["events"][0]["hits"] += 1
        change["evidence_digest"] = wire.digest(change["observation"])
        first.update(sequence_start=2, sequence_end=2, changes=[change])
        data = wire.canonical(first) + b"\n"
        relative = "batches/00000000000000000002-00000000000000000002.json"
        wire.atomic_bytes(feed / relative, data)
        manifest["batches"].append(
            {
                "path": relative,
                "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data),
                "sequence_start": 2,
                "sequence_end": 2,
            }
        )
        manifest["head_sequence"] = 2
        manifest["health"].update(ready=True, complete=True)
        wire.atomic_bytes(feed / "manifest.json", wire.canonical(manifest))
        result = ingest.ingest_directory(feed, database, allow_synthetic=True)
        self.assertEqual(result["cursor"], 2)
        self.assertEqual(result["observations"][0]["revision"], 2)
        self.assertFalse(result["health"]["ready"])
        with closing(sqlite3.connect(database)) as db:
            self.assertFalse(json.loads(db.execute("SELECT health FROM feed_stream").fetchone()[0])["ready"])
            self.assertEqual(
                db.execute(
                    "SELECT quarantined FROM feed_observations WHERE event_id=?", (f.target,)
                ).fetchone(),
                (1,),
            )

    def test_all_selected_events_produce_an_empty_held_feed(self):
        f = self.fixture
        ids = [f.target, f.other]
        other_producer = f.root / "all-producer"
        other_producer.mkdir(mode=0o700)
        producer_db = other_producer / "engine.sqlite3"
        stage_privacy_producer.stage(f.source, producer_db, ids, self.terms)
        other_inbox = f.root / "all-inbox"
        other_inbox.mkdir(mode=0o700)
        inbox_db = other_inbox / "inbox.sqlite3"
        stage_privacy_inbox.stage(f.database, inbox_db, ids, self.terms)
        result = stage_privacy_replacement.stage(
            f.source, producer_db, inbox_db, self.output, ids, self.terms
        )
        self.assertEqual(result, {"events": 2, "retained_changes": 0, "held": True})
        manifest = wire.loads((self.output / "feed/manifest.json").read_bytes())
        self.assertEqual((manifest["head_sequence"], manifest["batches"]), (0, []))
        staged = ingest.read_state(self.output / "inbox.sqlite3")
        self.assertTrue(staged["synthetic"])
        self.assertEqual(staged["quarantined"], 2)
        self.assertEqual({item["event_id"] for item in staged["retractions"]}, set(ids))
        self.assertFalse(staged["health"]["ready"])

    def test_atomic_publication_does_not_replace_existing_directory(self):
        source = self.fixture.root / "publish-source"
        source.mkdir(mode=0o700)
        self.output.mkdir(mode=0o700)
        inode = self.output.stat().st_ino
        with self.assertRaises(FileExistsError):
            stage_privacy_replacement._publish_directory(source, self.output)
        self.assertEqual(self.output.stat().st_ino, inode)
        self.assertTrue(source.is_dir())

    def test_refuses_tampered_staged_producer_history(self):
        f = self.fixture
        with closing(sqlite3.connect(f.destination)) as db, db:
            row = db.execute("SELECT change FROM changes WHERE sequence=1").fetchone()
            change = json.loads(row[0])
            change["updated_at"] = "2020-01-01T00:00:00Z"
            db.execute("UPDATE changes SET change=? WHERE sequence=1", (json.dumps(change),))
        with self.assertRaisesRegex(ValueError, "producer history differs"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_refuses_stale_inbox_even_when_its_history_is_contiguous(self):
        with closing(sqlite3.connect(self.staged_inbox)) as db, db:
            db.execute("DELETE FROM feed_changes WHERE sequence=3")
            db.execute("UPDATE feed_stream SET cursor=2 WHERE singleton=1")
        with self.assertRaisesRegex(ValueError, "history differs|complete original"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_preserves_prior_privacy_retraction_after_a_conflicting_upsert(self):
        f = self.fixture
        with closing(sqlite3.connect(f.source)) as db, db:
            retract = json.loads(db.execute("SELECT change FROM changes WHERE sequence=3").fetchone()[0])
            retract["reason_code"] = "privacy_removal"
            db.execute("UPDATE changes SET change=? WHERE sequence=3", (json.dumps(retract),))
            upsert = json.loads(db.execute("SELECT change FROM changes WHERE sequence=1").fetchone()[0])
            upsert.update(sequence=4, revision=3)
            origin = db.execute("SELECT producer FROM changes WHERE sequence=1").fetchone()[0]
            db.execute("INSERT INTO changes VALUES (4,?,?)", (json.dumps(upsert), origin))
            db.execute("UPDATE records SET revision=3,active=1 WHERE event_id=?", (f.target,))
            rows = db.execute("SELECT sequence,change FROM changes ORDER BY sequence").fetchall()
        f.feed = f.root / "privacy-conflict-source"
        f.manifest["batches"] = []
        f.manifest["head_sequence"] = 0
        consumer = f.root / "privacy-conflict-consumer"
        consumer.mkdir(mode=0o700)
        database = consumer / "inbox.sqlite3"
        for sequence, raw in rows:
            batch = copy.deepcopy(f.batch)
            batch.update(sequence_start=sequence, sequence_end=sequence, changes=[json.loads(raw)])
            f.append(batch)
        ingest.ingest_directory(f.feed, database, allow_synthetic=True)
        stage_dir = f.root / "privacy-conflict-staging"
        stage_dir.mkdir(mode=0o700)
        producer_db, inbox_db = stage_dir / "producer.sqlite3", stage_dir / "inbox.sqlite3"
        stage_privacy_producer.stage(f.source, producer_db, [f.target], self.terms)
        stage_privacy_inbox.stage(database, inbox_db, [f.target], self.terms)
        stage_privacy_replacement.stage(f.source, producer_db, inbox_db, self.output, [f.target], self.terms)
        with closing(sqlite3.connect(self.output / "inbox.sqlite3")) as db:
            self.assertEqual(
                db.execute(
                    "SELECT source_revision,source_privacy_retraction FROM privacy_local_staging"
                ).fetchone(),
                (3, 1),
            )
        self.assertFalse(ingest.read_state(self.output / "inbox.sqlite3")["health"]["ready"])

    def test_reconciles_previously_approved_extension_without_clearing_the_hold(self):
        from jsonschema import Draft202012Validator

        f = self.fixture
        change = copy.deepcopy(f.other_change)
        change["observation"]["extensions"] = [
            {"namespace": "example.label", "schema_version": "1.0.0", "payload": {"label": "fixture"}}
        ]
        change["evidence_digest"] = wire.digest(change["observation"])
        with closing(sqlite3.connect(f.source)) as db, db:
            db.execute("UPDATE changes SET change=? WHERE sequence=2", (json.dumps(change),))
            db.execute(
                "UPDATE records SET digest=?,observation=? WHERE event_id=?",
                (change["evidence_digest"], json.dumps(change["observation"]), f.other),
            )
            db.execute("INSERT INTO schemas VALUES ('example.label','1.0.0',?)", ("a" * 64,))
            rows = db.execute("SELECT sequence,change FROM changes ORDER BY sequence").fetchall()
        f.feed = f.root / "extension-source-feed"
        f.manifest["batches"] = []
        f.manifest["head_sequence"] = 0
        consumer = f.root / "extension-consumer"
        consumer.mkdir(mode=0o700)
        database = consumer / "inbox.sqlite3"
        for sequence, raw in rows:
            item = json.loads(raw)
            batch = copy.deepcopy(f.batch)
            batch.update(sequence_start=sequence, sequence_end=sequence, changes=[item])
            if sequence == 2:
                batch["extension_schemas"] = [
                    {"namespace": "example.label", "schema_version": "1.0.0", "sha256": "a" * 64}
                ]
            f.append(batch)
        approved = {("example.label", "1.0.0"): {"sha256": "a" * 64, "validator": Draft202012Validator({})}}
        ingest.ingest_directory(f.feed, database, allow_synthetic=True, approved_extensions=approved)
        stage_dir = f.root / "extension-inputs"
        stage_dir.mkdir(mode=0o700)
        producer_db, inbox_db = stage_dir / "producer.sqlite3", stage_dir / "inbox.sqlite3"
        stage_privacy_producer.stage(f.source, producer_db, [f.target], self.terms)
        stage_privacy_inbox.stage(database, inbox_db, [f.target], self.terms)
        stage_privacy_replacement.stage(f.source, producer_db, inbox_db, self.output, [f.target], self.terms)
        database = self.output / "inbox.sqlite3"
        result = ingest.read_state(database)
        self.assertEqual(result["observations"], [])
        self.assertEqual(result["quarantined"], 2)
        self.assertFalse(result["health"]["ready"])
        result = ingest.ingest_directory(
            self.output / "feed", database, allow_synthetic=True, approved_extensions=approved
        )
        self.assertEqual([item["event_id"] for item in result["observations"]], [f.other])
        self.assertEqual(result["quarantined"], 1)
        self.assertFalse(result["health"]["ready"])

    def test_batches_split_at_change_limit(self):
        f = self.fixture
        feed = f.root / "batch-limit"
        health = {**f.manifest["health"], "ready": False, "complete": False}
        meta = {"stream_id": f.batch["stream_id"], "generation": str(uuid.uuid4()), "synthetic": True}
        writer = stage_privacy_replacement._BatchWriter(feed, meta, health, f.manifest["updated_at"], {})
        for sequence in range(1, 102):
            change = copy.deepcopy(f.other_change)
            change.update(sequence=sequence, event_id=str(uuid.uuid4()))
            writer.append(change, f.batch["producer"])
        writer.finish(101)
        manifest = wire.loads((feed / "manifest.json").read_bytes())
        self.assertEqual(
            [(item["sequence_start"], item["sequence_end"]) for item in manifest["batches"]],
            [(1, 100), (101, 101)],
        )
        database = f.root / "batch-inbox.sqlite3"
        result = ingest.ingest_directory(feed, database, allow_synthetic=True)
        self.assertEqual(len(result["observations"]), 101)
        self.assertFalse(result["health"]["ready"])

    def test_batches_split_when_extension_schema_version_changes(self):
        f = self.fixture
        feed = f.root / "batch-versions"
        health = {**f.manifest["health"], "ready": False, "complete": False}
        meta = {"stream_id": f.batch["stream_id"], "generation": str(uuid.uuid4()), "synthetic": True}
        schemas = {("example.label", "1.0.0"): "a" * 64, ("example.label", "2.0.0"): "b" * 64}
        writer = stage_privacy_replacement._BatchWriter(feed, meta, health, f.manifest["updated_at"], schemas)
        for sequence, version in enumerate(("1.0.0", "2.0.0"), 1):
            change = copy.deepcopy(f.other_change)
            change.update(sequence=sequence, event_id=str(uuid.uuid4()))
            change["observation"]["extensions"] = [
                {"namespace": "example.label", "schema_version": version, "payload": {"label": "fixture"}}
            ]
            change["evidence_digest"] = wire.digest(change["observation"])
            writer.append(change, f.batch["producer"])
        writer.finish(2)
        manifest = wire.loads((feed / "manifest.json").read_bytes())
        self.assertEqual(len(manifest["batches"]), 2)
        result = ingest.ingest_directory(feed, f.root / "extension-inbox.sqlite3", allow_synthetic=True)
        self.assertEqual(result["quarantined"], 2)
        self.assertFalse(result["health"]["ready"])

    def test_batches_preserve_distinct_stored_producer_representations(self):
        f = self.fixture
        feed = f.root / "producer-representations"
        health = {**f.manifest["health"], "ready": False, "complete": False}
        meta = {"stream_id": f.batch["stream_id"], "generation": str(uuid.uuid4()), "synthetic": True}
        writer = stage_privacy_replacement._BatchWriter(feed, meta, health, f.manifest["updated_at"], {})
        producer = f.batch["producer"]
        encodings = (json.dumps(producer, separators=(",", ":")), json.dumps(producer, indent=2))
        for sequence, encoding in enumerate(encodings, 1):
            change = copy.deepcopy(f.other_change)
            change.update(sequence=sequence, event_id=str(uuid.uuid4()))
            writer.append(change, producer, producer_key=encoding)
        writer.finish(2)
        manifest = wire.loads((feed / "manifest.json").read_bytes())
        self.assertEqual(
            [(entry["sequence_start"], entry["sequence_end"]) for entry in manifest["batches"]],
            [(1, 1), (2, 2)],
        )
        result = ingest.ingest_directory(
            feed, f.root / "producer-representations.sqlite3", allow_synthetic=True
        )
        self.assertEqual(len(result["observations"]), 2)

    def test_refuses_inbox_history_changed_without_state_change(self):
        with closing(sqlite3.connect(self.staged_inbox)) as db, db:
            db.execute("UPDATE feed_changes SET digest=? WHERE sequence=2", ("0" * 64,))
        with self.assertRaisesRegex(ValueError, "history differs"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_refuses_forged_selected_revision_and_privacy_provenance(self):
        f = self.fixture
        with closing(sqlite3.connect(self.staged_inbox)) as db, db:
            db.execute("UPDATE feed_observations SET revision=9 WHERE event_id=?", (f.target,))
            db.execute("UPDATE privacy_local_staging SET source_revision=9 WHERE event_id=?", (f.target,))
        with self.assertRaisesRegex(ValueError, "privacy provenance"):
            self.stage()
        with closing(sqlite3.connect(self.staged_inbox)) as db, db:
            db.execute("UPDATE feed_observations SET revision=2 WHERE event_id=?", (f.target,))
            db.execute(
                "UPDATE privacy_local_staging SET source_revision=2,source_privacy_retraction=1 WHERE event_id=?",
                (f.target,),
            )
        with self.assertRaisesRegex(ValueError, "privacy provenance"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_refuses_selected_producer_record_divergence(self):
        f = self.fixture
        with closing(sqlite3.connect(f.source)) as db, db:
            db.execute("UPDATE records SET active=1 WHERE event_id=?", (f.target,))
        with self.assertRaisesRegex(ValueError, "privacy provenance"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_refuses_unrelated_materialized_state_divergence(self):
        f = self.fixture
        with closing(sqlite3.connect(self.staged_inbox)) as db, db:
            db.execute("UPDATE feed_observations SET revision=9 WHERE event_id=?", (f.other,))
        with self.assertRaisesRegex(ValueError, "differs from unrelated"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_refuses_staged_inbox_symbolic_lock(self):
        lock = self.staged_inbox.parent / "inbox.sqlite3.ingest.lock"
        lock.symlink_to(self.fixture.lock)
        with self.assertRaisesRegex(ValueError, "Inbox lock"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_refuses_case_terms_in_a_replacement_path(self):
        f = self.fixture
        destination = f.root / (self.terms[0] + "-replacement")
        with self.assertRaisesRegex(ValueError, "case term"):
            stage_privacy_replacement.stage(
                f.source, f.destination, self.staged_inbox, destination, [f.target], self.terms
            )
        self.assertFalse(destination.exists())

    def test_refuses_different_case_and_existing_destination(self):
        f = self.fixture
        with self.assertRaises(ValueError):
            stage_privacy_replacement.stage(
                f.source, f.destination, self.staged_inbox, self.output, [str(uuid.uuid4())], self.terms
            )
        self.output.mkdir(mode=0o700)
        with self.assertRaises(FileExistsError):
            self.stage()


if __name__ == "__main__":
    unittest.main()
