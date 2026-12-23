"""Held source staging follows producer identity and preserves unrelated records."""

import copy
import fcntl
import json
import sqlite3
import unittest
import uuid
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

from test_ingest import FeedFixture

from tools import stage_privacy_journal as journal_stage
from tools import stage_privacy_producer as producer_stage
from tools import stage_privacy_replacement
from wtf_adsb_publisher import wire

MARKER = "PRIVATE-SYNTHETIC-SOURCE-MARKER"
ADDRESS = "abc123"
OTHER = "def456"
PIPELINE = "native"
DETECTOR = "wtf_adsb-collection"
SOURCE = "fixture:native"


class PrivacyJournalTests(FeedFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        (self.state / "engine.lock").touch(mode=0o600)
        self.source = self.state / "engine.sqlite3"
        self.journal = self.state / "journal.sqlite3"
        self.identity = self.state / "identities.sqlite3"
        self.stage_dir = self.root / "producer-stage"
        self.stage_dir.mkdir(mode=0o700)
        self.staged_producer = self.stage_dir / "engine.sqlite3"
        self.output_dir = self.root / "output"
        self.output_dir.mkdir(mode=0o700)
        self.output = self.output_dir / "held"
        identifiers = [str(uuid.UUID(int=value, version=4)) for value in range(0x101, 0x107)]
        (
            self.target,
            self.other,
            self.target_group,
            self.other_group,
            self.target_finding,
            self.other_finding,
        ) = identifiers
        changes = []
        for sequence, (event_id, group, finding, address) in enumerate(
            (
                (self.target, self.target_group, self.target_finding, ADDRESS),
                (self.other, self.other_group, self.other_finding, OTHER),
            ),
            1,
        ):
            change = copy.deepcopy(self.batch["changes"][0])
            obs = change["observation"]
            obs["group"]["id"] = group
            event = obs["group"]["events"][0]
            old_finding = event["id"]
            event.update(id=finding, hex=address)
            media = obs["media"]["by_finding"]
            media[finding] = media.pop(old_finding)
            norms = obs["context"].get("type_norms", {})
            if old_finding in norms:
                norms[finding] = norms.pop(old_finding)
            if event_id == self.target:
                obs["group"]["registration"] = MARKER
            change.update(event_id=event_id, sequence=sequence, evidence_digest=wire.digest(obs))
            changes.append(change)
        finding_kind = changes[0]["observation"]["group"]["events"][0]["kind"]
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
                "generation": self.batch["generation"],
                "synthetic": True,
                "source_instance": "fixture",
                "active_inputs": [PIPELINE],
            }
            db.executemany("INSERT INTO meta VALUES (?,?)", [(k, json.dumps(v)) for k, v in meta.items()])
            db.execute(
                "INSERT INTO inputs VALUES (?,?,?)", (PIPELINE, "1", json.dumps(self.manifest["health"]))
            )
            for change, group in zip(changes, (self.target_group, self.other_group), strict=True):
                db.execute(
                    "INSERT INTO identities VALUES (?,?)",
                    (f"{PIPELINE}:{DETECTOR}:{group}", change["event_id"]),
                )
                db.execute(
                    "INSERT INTO records VALUES (?,?,?,?,?)",
                    (change["event_id"], 1, change["evidence_digest"], json.dumps(change["observation"]), 1),
                )
                db.execute(
                    "INSERT INTO changes VALUES (?,?,?)",
                    (change["sequence"], json.dumps(change), json.dumps(self.batch["producer"])),
                )
            db.execute("INSERT INTO deliveries VALUES ('files',2,'ready',NULL)")
        for path, schema in ((self.journal, journal_stage.JOURNAL), (self.identity, journal_stage.IDENTITY)):
            with closing(sqlite3.connect(path)) as db, db:
                for table, names in schema.items():
                    columns = []
                    for name in names.split():
                        kind = (
                            "INTEGER"
                            if name in {"id", "local_id", "event_id", "active", "cost_microusd"}
                            else "REAL"
                            if name in {"first_seen", "last_seen"}
                            else "TEXT"
                        )
                        columns.append(f'"{name}" {kind}')
                    db.execute(f'CREATE TABLE "{table}" ({",".join(columns)})')
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.executemany(
                "INSERT INTO events(id,hex,kind,first_seen,last_seen,evidence) VALUES (?,?,?,?,?,?)",
                [
                    (1, ADDRESS, finding_kind, 100, 200, MARKER),
                    (2, OTHER, finding_kind, 100, 200, "unrelated"),
                ],
            )
            db.executemany(
                "INSERT INTO aircraft(hex,last_json) VALUES (?,?)", [(ADDRESS, MARKER), (OTHER, "unrelated")]
            )
            db.executemany(
                "INSERT INTO notes(event_id,content) VALUES (?,?)", [(1, MARKER), (2, "unrelated")]
            )
            db.execute(
                "INSERT INTO flightaware_requests(id,cache_key,status,cost_microusd) VALUES (1,'opaque','done',700)"
            )
            db.execute("INSERT INTO ai_runs(id,status,estimated_cost) VALUES (1,'done','0.25')")
            db.execute("INSERT INTO coverage(day,seconds,polls) VALUES ('2026-01-01','100','2')")
            db.execute("INSERT INTO meta(key,value) VALUES ('baseline',?)", (MARKER,))
            db.execute("INSERT INTO meta(key,value) VALUES ('first_sighting_baseline','cached')")
            db.execute("INSERT INTO meta(key,value) VALUES ('other','preserved')")
        with closing(sqlite3.connect(self.identity)) as db, db:
            for local, finding, address, group in (
                (1, self.target_finding, ADDRESS, self.target_group),
                (2, self.other_finding, OTHER, self.other_group),
            ):
                db.execute(
                    "INSERT INTO finding_slots(source,local_id,identity,address,kind,first_seen,last_seen,active) VALUES (?,?,?,?,?,?,?,1)",
                    (SOURCE, local, finding, address, finding_kind, 100, 200),
                )
                db.execute("INSERT INTO membership VALUES (?,?)", (finding, group))
                db.execute(
                    "INSERT INTO aliases VALUES (?,?,?)", (SOURCE, json.dumps([SOURCE, address, 123]), group)
                )
        for path in (self.source, self.journal, self.identity):
            path.chmod(0o600)
        self.stage_producer()

    def stage_producer(self):
        replacement_generation = uuid.UUID("10000000-0000-4000-8000-000000000999")
        with patch.object(producer_stage, "uuid", SimpleNamespace(uuid4=lambda: replacement_generation)):
            return producer_stage.stage(self.source, self.staged_producer, [self.target], [MARKER])

    def stage(self):
        return journal_stage.stage(
            self.source,
            self.staged_producer,
            self.journal,
            self.identity,
            self.output,
            [self.target],
            [MARKER],
            [ADDRESS],
            PIPELINE,
            DETECTOR,
        )

    def test_receipt_digest_containing_an_address_still_fails_closed(self):
        original = stage_privacy_replacement._digest

        def digest(path):
            if path.name == "journal.sqlite3" and path.parent.name == "held":
                return ADDRESS + "0" * 58
            return original(path)

        with patch.object(stage_privacy_replacement, "_digest", side_effect=digest):
            with self.assertRaisesRegex(ValueError, "staged artifact contains"):
                self.stage()
        self.assertFalse(self.output.exists())

    def test_stages_held_copies_and_preserves_unrelated_records_and_budgets(self):
        before = {path: path.read_bytes() for path in (self.source, self.journal, self.identity)}
        result = self.stage()
        self.assertEqual(result, {"events": 1, "addresses": 1, "journal_events_removed": 1, "held": True})
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        with closing(sqlite3.connect(self.output / "journal.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT hex FROM events").fetchall(), [(OTHER,)])
            self.assertEqual(db.execute("SELECT event_id FROM notes").fetchall(), [(2,)])
            self.assertEqual(
                db.execute("SELECT cost_microusd FROM flightaware_requests").fetchall(), [(700,)]
            )
            self.assertEqual(db.execute("SELECT estimated_cost FROM ai_runs").fetchall(), [("0.25",)])
            self.assertEqual(db.execute("SELECT key,value FROM meta").fetchall(), [("other", "preserved")])
            self.assertEqual(db.execute("SELECT held FROM privacy_staging").fetchall(), [(1,)])
        with closing(sqlite3.connect(self.output / "identities.sqlite3")) as db:
            self.assertEqual(
                db.execute("SELECT identity FROM finding_slots").fetchall(), [(self.other_finding,)]
            )
            self.assertEqual(db.execute("SELECT held FROM privacy_staging").fetchall(), [(1,)])
        for path in (self.output / "journal.sqlite3", self.output / "identities.sqlite3"):
            for value in (MARKER, ADDRESS, self.target, self.target_group, self.target_finding):
                self.assertNotIn(value.encode(), path.read_bytes())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(json.loads((self.output / "receipt.json").read_text())["held"])

    def test_receipt_binds_scope_and_consistent_source_snapshots_including_wal(self):
        with closing(sqlite3.connect(self.journal)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("INSERT INTO coverage(day,seconds,polls) VALUES ('2026-02-01','50','1')")
            writer.commit()
            self.stage()
            receipt = json.loads((self.output / "receipt.json").read_text())
            self.assertEqual(receipt["version"], 2)
            self.assertEqual(
                receipt["case_scope_sha256"],
                journal_stage._case_digest([self.target], [MARKER], [ADDRESS], PIPELINE, DETECTOR),
            )
            self.assertNotEqual(
                receipt["case_scope_sha256"],
                journal_stage._case_digest([self.target], [MARKER], [OTHER], PIPELINE, DETECTOR),
            )
            for source, key in (
                (self.journal, "source_journal_snapshot_sha256"),
                (self.identity, "source_identity_snapshot_sha256"),
            ):
                with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader:
                    snapshot = self.root / (source.stem + "-verification.sqlite3")
                    journal_stage._backup(reader, snapshot)
                self.assertEqual(receipt[key], stage_privacy_replacement._digest(snapshot))
            writer.execute("UPDATE coverage SET polls='2' WHERE day='2026-02-01'")
            writer.commit()
            with closing(sqlite3.connect(self.journal.as_uri() + "?mode=ro", uri=True)) as reader:
                snapshot = self.root / "changed-verification.sqlite3"
                journal_stage._backup(reader, snapshot)
            self.assertNotEqual(
                receipt["source_journal_snapshot_sha256"], stage_privacy_replacement._digest(snapshot)
            )

    def test_source_snapshot_remains_comparable_after_wal_checkpoint(self):
        with closing(sqlite3.connect(self.journal)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("INSERT INTO coverage(day,seconds,polls) VALUES ('2026-02-01','50','1')")
            writer.commit()
            self.stage()
        receipt = json.loads((self.output / "receipt.json").read_text())
        with closing(sqlite3.connect(self.journal.as_uri() + "?mode=ro", uri=True)) as reader:
            snapshot = self.root / "checkpointed-source.sqlite3"
            journal_stage._backup(reader, snapshot)
        self.assertEqual(
            receipt["source_journal_snapshot_sha256"], stage_privacy_replacement._digest(snapshot)
        )

    def test_mixed_group_is_refused_without_publishing(self):
        with closing(sqlite3.connect(self.identity)) as db, db:
            db.execute(
                "UPDATE membership SET group_id=? WHERE finding_id=?", (self.target_group, self.other_finding)
            )
        with self.assertRaisesRegex(ValueError, "unselected or unknown finding"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_unselected_alias_in_connected_group_is_refused(self):
        with closing(sqlite3.connect(self.identity)) as db, db:
            db.execute(
                "INSERT INTO aliases VALUES (?,?,?)",
                (SOURCE, json.dumps([SOURCE, OTHER, 999]), self.target_group),
            )
        with self.assertRaisesRegex(ValueError, "unselected or foreign encounter alias"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_unselected_replacement_finding_is_refused(self):
        payload = {"group": {"id": self.target_group, "events": [{"id": self.other_finding, "hex": OTHER}]}}
        with closing(sqlite3.connect(self.identity)) as db, db:
            db.execute(
                "INSERT INTO replacement_payloads VALUES (?,?,?)",
                (SOURCE, self.target_group, json.dumps(payload)),
            )
        with self.assertRaisesRegex(ValueError, "replacement has unselected or unknown findings"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_supersession_requires_all_connected_exported_events(self):
        with closing(sqlite3.connect(self.identity)) as db, db:
            db.execute(
                "INSERT INTO supersessions VALUES (?,?,?)",
                (SOURCE, self.target_group, json.dumps([self.other_group])),
            )
        with self.assertRaisesRegex(ValueError, "unselected or unknown finding"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_same_address_supersession_requires_all_exported_events(self):
        with closing(sqlite3.connect(self.identity)) as db, db:
            db.execute("UPDATE finding_slots SET address=? WHERE identity=?", (ADDRESS, self.other_finding))
            db.execute(
                "UPDATE aliases SET anchor=? WHERE group_id=?",
                (json.dumps([SOURCE, ADDRESS, 124]), self.other_group),
            )
            db.execute(
                "INSERT INTO supersessions VALUES (?,?,?)",
                (SOURCE, self.target_group, json.dumps([self.other_group])),
            )
        with self.assertRaisesRegex(ValueError, "different event selection"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_cyclic_supersession_is_refused(self):
        with closing(sqlite3.connect(self.identity)) as db, db:
            db.execute(
                "INSERT INTO supersessions VALUES (?,?,?)",
                (SOURCE, self.target_group, json.dumps([self.target_group])),
            )
        with self.assertRaisesRegex(ValueError, "supersession contains a cycle"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_unexported_same_address_supersession_is_removed(self):
        successor = str(uuid.uuid4())
        with closing(sqlite3.connect(self.identity)) as db, db:
            db.execute(
                "INSERT INTO supersessions VALUES (?,?,?)",
                (SOURCE, self.target_group, json.dumps([successor])),
            )
            db.execute(
                "INSERT INTO aliases VALUES (?,?,?)",
                (SOURCE, json.dumps([SOURCE, ADDRESS, 124]), successor),
            )
        self.stage()
        with closing(sqlite3.connect(self.output / "identities.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT * FROM supersessions").fetchall(), [])
            self.assertEqual(db.execute("SELECT group_id FROM aliases").fetchall(), [(self.other_group,)])

    def test_identity_count_limit_is_enforced(self):
        with (
            patch.object(journal_stage, "MAX_IDENTITY_ROWS", 1),
            self.assertRaisesRegex(ValueError, "count exceeds the safety limit"),
        ):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_refuses_unknown_schema_and_preserves_sources(self):
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.execute("CREATE TABLE unknown(value TEXT)")
        before = self.journal.read_bytes()
        with self.assertRaisesRegex(ValueError, "schema is not supported"):
            self.stage()
        self.assertEqual(before, self.journal.read_bytes())
        self.assertFalse(self.output.exists())

    def test_refuses_unselected_indirect_reference(self):
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.execute("UPDATE aircraft SET last_json=? WHERE hex=?", ("cross-reference " + ADDRESS, OTHER))
        with self.assertRaisesRegex(ValueError, "case term"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_refuses_group_identifier_in_held_producer_state(self):
        for path in (self.source, self.staged_producer):
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("INSERT INTO bindings VALUES ('other',?)", (self.target_group,))
        with self.assertRaisesRegex(ValueError, "still refers to a selected event"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_refuses_linked_event_with_a_different_address(self):
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.execute("INSERT INTO event_reviews(event_id,hex) VALUES (1,?)", (OTHER,))
        with self.assertRaisesRegex(ValueError, "inconsistent address"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_engine_lock_and_preexisting_destination_are_respected(self):
        with (self.state / "engine.lock").open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, "in use"):
                self.stage()
        self.output.mkdir()
        with self.assertRaises(FileExistsError):
            self.stage()

    def test_scope_requires_private_explicit_whole_address(self):
        scope = self.root / "scope.json"
        scope.write_text(json.dumps({"addresses": [ADDRESS], "scope": "all_history_for_addresses"}))
        scope.chmod(0o600)
        self.assertEqual(journal_stage._scope(scope), [ADDRESS])
        for value in (
            {"addresses": [ADDRESS]},
            {"addresses": [ADDRESS.upper()], "scope": "all_history_for_addresses"},
            {"addresses": [ADDRESS, ADDRESS], "scope": "all_history_for_addresses"},
        ):
            scope.write_text(json.dumps(value))
            with self.assertRaises(ValueError):
                journal_stage._scope(scope)
        scope.chmod(0o644)
        with self.assertRaises(ValueError):
            journal_stage._scope(scope)

    def test_incomplete_group_link_is_refused(self):
        with closing(sqlite3.connect(self.identity)) as db, db:
            db.execute("DELETE FROM finding_slots WHERE identity=?", (self.target_finding,))
        with self.assertRaisesRegex(ValueError, "traceable"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_identity_must_match_the_supplied_journal(self):
        with closing(sqlite3.connect(self.journal)) as db, db:
            db.execute("UPDATE events SET hex=? WHERE id=1", (OTHER,))
        with self.assertRaisesRegex(ValueError, "identity does not match the journal"):
            self.stage()
        self.assertFalse(self.output.exists())

    def test_publication_error_leaves_no_result(self):
        with patch.object(
            journal_stage.stage_privacy_replacement, "_publish_directory", side_effect=OSError("simulated")
        ):
            with self.assertRaises(OSError):
                self.stage()
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.output_dir.iterdir()), [])

    def test_refuses_concurrent_wal_commit(self):
        backup = journal_stage._backup
        with closing(sqlite3.connect(self.journal)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("UPDATE coverage SET polls='3'")
            writer.commit()
            changed = False

            def mutate_during_backup(source, destination):
                nonlocal changed
                if not changed:
                    writer.execute("UPDATE coverage SET polls='4'")
                    writer.commit()
                    changed = True
                return backup(source, destination)

            with (
                patch.object(journal_stage, "_backup", side_effect=mutate_during_backup),
                self.assertRaisesRegex(ValueError, "changed during staging"),
            ):
                self.stage()
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
