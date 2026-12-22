"""A privacy staging copy removes producer history and stays held."""

import copy
import fcntl
import json
import sqlite3
import unittest
import uuid
from contextlib import closing
from unittest.mock import patch

from test_ingest import FeedFixture

from tools import stage_privacy_producer as producer
from wtf_adsb_publisher import wire

MARKER = "PRIVATE-SYNTHETIC-PRODUCER-DATA"


class PrivacyProducerTests(FeedFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.live = self.root / "producer"
        self.live.mkdir(mode=0o700)
        self.lock = self.live / "engine.lock"
        self.lock.touch(mode=0o600)
        self.source = self.live / "engine.sqlite3"
        self.staging = self.root / "producer-staging"
        self.staging.mkdir(mode=0o700)
        self.destination = self.staging / "engine.sqlite3"
        self.target = self.batch["changes"][0]["event_id"]
        self.other = str(uuid.uuid4())
        self.generation = self.batch["generation"]
        target = copy.deepcopy(self.batch["changes"][0])
        target["observation"]["group"]["registration"] = MARKER
        target["evidence_digest"] = wire.digest(target["observation"])
        other = copy.deepcopy(self.batch["changes"][0])
        other.update(event_id=self.other, sequence=2)
        retract = {
            "sequence": 3,
            "operation": "retract",
            "event_id": self.target,
            "revision": 2,
            "updated_at": target["updated_at"],
            "reason_code": "invalid_evidence",
        }
        self.target_change, self.other_change = target, other
        with closing(sqlite3.connect(self.source)) as db, db:
            db.executescript("""
                CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE inputs(name TEXT PRIMARY KEY,checkpoint TEXT,health TEXT);
                CREATE TABLE identities(source_key TEXT PRIMARY KEY,event_id TEXT UNIQUE NOT NULL);
                CREATE TABLE records(event_id TEXT PRIMARY KEY,revision INTEGER NOT NULL,digest TEXT NOT NULL,observation TEXT,active INTEGER NOT NULL);
                CREATE TABLE changes(sequence INTEGER PRIMARY KEY AUTOINCREMENT,change TEXT NOT NULL,producer TEXT NOT NULL);
                CREATE TABLE schemas(namespace TEXT NOT NULL,version TEXT NOT NULL,sha256 TEXT NOT NULL,PRIMARY KEY(namespace,version));
                CREATE TABLE batches(sequence_start INTEGER PRIMARY KEY,sequence_end INTEGER NOT NULL,envelope TEXT NOT NULL);
                CREATE TABLE artifacts(destination TEXT NOT NULL,sequence_start INTEGER NOT NULL,artifact BLOB NOT NULL,PRIMARY KEY(destination,sequence_start));
                CREATE TABLE bindings(name TEXT PRIMARY KEY,fingerprint TEXT NOT NULL);
                CREATE TABLE deliveries(name TEXT PRIMARY KEY,cursor INTEGER NOT NULL DEFAULT 0,status TEXT NOT NULL DEFAULT 'waiting',error TEXT);
            """)
            meta = {
                "stream_id": self.batch["stream_id"],
                "generation": self.generation,
                "synthetic": True,
                "active_inputs": ["input"],
            }
            db.executemany("INSERT INTO meta VALUES (?,?)", [(k, json.dumps(v)) for k, v in meta.items()])
            db.execute(
                "INSERT INTO inputs VALUES (?,?,?)", ("input", "1", json.dumps(self.manifest["health"]))
            )
            db.executemany(
                "INSERT INTO identities VALUES (?,?)",
                [("source-" + MARKER, self.target), ("other", self.other)],
            )
            db.executemany(
                "INSERT INTO records VALUES (?,?,?,?,?)",
                [
                    (self.target, 2, target["evidence_digest"], json.dumps(target["observation"]), 0),
                    (self.other, 1, other["evidence_digest"], json.dumps(other["observation"]), 1),
                ],
            )
            for change in (target, other, retract):
                db.execute(
                    "INSERT INTO changes VALUES (?,?,?)",
                    (change["sequence"], json.dumps(change), json.dumps(self.batch["producer"])),
                )
            db.execute("INSERT INTO batches VALUES (1,3,?)", (MARKER,))
            db.execute("INSERT INTO artifacts VALUES ('files',1,?)", (MARKER.encode(),))
            db.execute("INSERT INTO deliveries VALUES ('files',3,'ready',NULL)")
        self.source.chmod(0o600)

    def test_stage_rebases_unrelated_history_and_removes_selected_bytes(self):
        before = self.source.read_bytes()
        result = producer.stage(self.source, self.destination, [self.target], [MARKER])
        self.assertEqual(result, {"events": 1, "retained_changes": 1, "held": True})
        self.assertEqual(self.source.read_bytes(), before)
        self.assertNotIn(MARKER.encode(), self.destination.read_bytes())
        self.assertNotIn(self.target.encode(), self.destination.read_bytes())
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o600)
        with closing(sqlite3.connect(self.destination)) as db:
            meta = {key: json.loads(value) for key, value in db.execute("SELECT key,value FROM meta")}
            self.assertEqual(meta["stream_id"], self.batch["stream_id"])
            self.assertNotEqual(meta["generation"], self.generation)
            self.assertTrue(meta["privacy_staging"])
            rows = db.execute("SELECT sequence,change FROM changes").fetchall()
            self.assertEqual(rows[0][0], 1)
            change = json.loads(rows[0][1])
            self.assertEqual(change, {**self.other_change, "sequence": 1})
            self.assertEqual(db.execute("SELECT event_id FROM records").fetchall(), [(self.other,)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM batches").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT cursor,status FROM deliveries").fetchone(), (0, "waiting"))
            health = json.loads(db.execute("SELECT health FROM inputs").fetchone()[0])
            self.assertFalse(health["ready"])
            self.assertFalse(health["complete"])

    def test_refuses_live_engine_lock_and_preserves_source(self):
        with self.lock.open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, "in use"):
                producer.stage(self.source, self.destination, [self.target], [MARKER])
        self.assertFalse(self.destination.exists())

    def test_refuses_dangling_dependencies(self):
        self.other_change["superseded_by"] = [self.target]
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE changes SET change=? WHERE sequence=2", (json.dumps(self.other_change),))
        with self.assertRaisesRegex(ValueError, "depends on"):
            producer.stage(self.source, self.destination, [self.target], [MARKER])
        self.assertFalse(self.destination.exists())

    def test_refuses_selected_term_in_unrelated_state(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO meta VALUES ('other',?)", (json.dumps(MARKER),))
        with self.assertRaisesRegex(ValueError, "still has a match"):
            producer.stage(self.source, self.destination, [self.target], [MARKER])
        self.assertFalse(self.destination.exists())

    def test_refuses_unknown_schema_and_missing_event(self):
        with self.assertRaisesRegex(ValueError, "must exist"):
            producer.stage(self.source, self.destination, [str(uuid.uuid4())], [MARKER])
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("CREATE TABLE unknown(value TEXT)")
        with self.assertRaisesRegex(ValueError, "schema"):
            producer.stage(self.source, self.destination, [self.target], [MARKER])
        self.assertFalse(self.destination.exists())

    def test_refuses_changed_revision_and_sequence(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            change = self.target_change.copy()
            change["revision"] = 4
            db.execute("UPDATE changes SET change=? WHERE sequence=1", (json.dumps(change),))
        with self.assertRaisesRegex(ValueError, "revisions"):
            producer.stage(self.source, self.destination, [self.target], [MARKER])
        self.assertFalse(self.destination.exists())

    def test_preserves_retained_extension_with_its_schema(self):
        change = copy.deepcopy(self.other_change)
        change["observation"]["extensions"] = [
            {"namespace": "example.label", "schema_version": "1.0.0", "payload": {"label": "fixture"}}
        ]
        change["evidence_digest"] = wire.digest(change["observation"])
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE changes SET change=? WHERE sequence=2", (json.dumps(change),))
            db.execute(
                "UPDATE records SET digest=?,observation=? WHERE event_id=?",
                (change["evidence_digest"], json.dumps(change["observation"]), self.other),
            )
        with self.assertRaisesRegex(ValueError, "extension schema"):
            producer.stage(self.source, self.destination, [self.target], [MARKER])
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO schemas VALUES ('example.label','1.0.0',?)", ("a" * 64,))
        producer.stage(self.source, self.destination, [self.target], [MARKER])
        with closing(sqlite3.connect(self.destination)) as db:
            saved = json.loads(db.execute("SELECT change FROM changes").fetchone()[0])
            self.assertEqual(saved["observation"]["extensions"], change["observation"]["extensions"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM schemas").fetchone()[0], 1)

    def test_refuses_inconsistent_retained_record(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("UPDATE records SET active=0 WHERE event_id=?", (self.other,))
        with self.assertRaisesRegex(ValueError, "differs from its change history"):
            producer.stage(self.source, self.destination, [self.target], [MARKER])
        self.assertFalse(self.destination.exists())

    def test_refuses_selected_identifier_in_unrelated_state(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO meta VALUES ('other',?)", (json.dumps(self.target),))
        with self.assertRaisesRegex(ValueError, "still refers"):
            producer.stage(self.source, self.destination, [self.target], [MARKER])
        self.assertFalse(self.destination.exists())

    def test_refuses_previously_staged_state(self):
        with closing(sqlite3.connect(self.source)) as db, db:
            db.execute("INSERT INTO meta VALUES ('privacy_staging','true')")
        with self.assertRaisesRegex(ValueError, "previously staged"):
            producer.stage(self.source, self.destination, [self.target], [MARKER])
        self.assertFalse(self.destination.exists())

    def test_refuses_unexpected_staged_sidecars(self):
        sidecar = self.staging / "engine.sqlite3-wal"
        sidecar.touch(mode=0o600)
        with self.assertRaisesRegex(ValueError, "sidecars"):
            producer._check_sidecars(self.destination)

    def test_refuses_destination_path_containing_selected_identifier(self):
        destination = self.staging / (self.target + ".sqlite3")
        with self.assertRaisesRegex(ValueError, "selected event ID"):
            producer.stage(self.source, destination, [self.target], [MARKER])
        self.assertFalse(destination.exists())

    def test_refuses_noninteger_or_mismatched_change_sequence(self):
        for value in (True, 2):
            with self.subTest(value=value), closing(sqlite3.connect(self.source)) as db, db:
                change = self.target_change.copy()
                change["sequence"] = value
                db.execute("UPDATE changes SET change=? WHERE sequence=1", (json.dumps(change),))
            with self.assertRaisesRegex(ValueError, "change history"):
                producer.stage(self.source, self.destination, [self.target], [MARKER])
        self.assertFalse(self.destination.exists())

    def test_refuses_symbolic_source_sidecar(self):
        sidecar = self.live / "engine.sqlite3-wal"
        sidecar.symlink_to(self.lock)
        with self.assertRaisesRegex(ValueError, "symbolic links"):
            producer.stage(self.source, self.destination, [self.target], [MARKER])
        self.assertFalse(self.destination.exists())

    def test_refuses_public_paths_and_insufficient_space(self):
        self.staging.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "private"):
            producer.stage(self.source, self.destination, [self.target], [MARKER])
        self.staging.chmod(0o700)
        with patch.object(producer.shutil, "disk_usage", return_value=type("Disk", (), {"free": 0})()):
            with self.assertRaisesRegex(ValueError, "space"):
                producer.stage(self.source, self.destination, [self.target], [MARKER])
        self.assertFalse(self.destination.exists())

    def test_publication_failure_leaves_no_destination_or_temporary_copy(self):
        with patch.object(producer.os, "link", side_effect=OSError("failure")):
            with self.assertRaises(OSError):
                producer.stage(self.source, self.destination, [self.target], [MARKER])
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.staging.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
