"""Privacy staging only rewrites a separate, held synthetic inbox."""

import copy
import json
import os
import sqlite3
import subprocess
import sys
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from test_ingest import FeedFixture

from tools import stage_privacy_inbox
from wtf_adsb_publisher import checkpoint, ingest, wire

MARKER = "PRIVATE-SYNTHETIC-RETIRED-ABCDEF"
ROOT = Path(__file__).resolve().parents[1]


class PrivacyInboxTests(FeedFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.root / "live").mkdir(mode=0o700)
        self.database = self.root / "live" / "inbox.sqlite3"
        self.staging = self.root / "staging"
        self.staging.mkdir(mode=0o700)
        self.destination = self.staging / "inbox.sqlite3"
        self.event_id = self.batch["changes"][0]["event_id"]

    def _privacy_tombstone(self):
        self.append(self.batch)
        self.run_import()
        batch = copy.deepcopy(self.batch)
        batch.update(sequence_start=2, sequence_end=2)
        change = batch["changes"][0]
        change.pop("observation")
        change.pop("evidence_digest")
        change.update(sequence=2, revision=2, operation="retract", reason_code="privacy_removal")
        self.append(batch)
        self.run_import()

    def test_rewrites_freelist_without_changing_source_or_other_events(self):
        self._privacy_tombstone()
        other = str(uuid.uuid4())
        ghost = str(uuid.uuid4())
        observation = json.dumps(self.batch["changes"][0]["observation"])
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("PRAGMA secure_delete=OFF")
            db.execute(
                "INSERT INTO feed_observations VALUES (?,?,?, ?,1,NULL,0)", (other, 1, "digest", observation)
            )
            db.execute(
                "INSERT INTO feed_observations VALUES (?,?,?, ?,1,NULL,0)", (ghost, 1, "digest", MARKER * 20)
            )
            db.commit()
            db.execute("DELETE FROM feed_observations WHERE event_id=?", (ghost,))
        self.assertTrue(MARKER.encode() in self.database.read_bytes(), "Fixture must retain deleted bytes")
        before = ingest.read_state(self.database)
        result = stage_privacy_inbox.stage(self.database, self.destination, [self.event_id], [MARKER])
        self.assertEqual(result, {"events": 1, "held": True})
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o600)
        self.assertFalse(MARKER.encode() in self.destination.read_bytes())
        self.assertTrue(MARKER.encode() in self.database.read_bytes())
        self.assertEqual(ingest.read_state(self.database), before)
        after = ingest.read_state(self.destination)
        self.assertEqual(after["observations"], before["observations"])
        self.assertEqual(after["retractions"], before["retractions"])
        self.assertEqual(after["quarantined"], 1)
        self.assertFalse(after["health"]["ready"])
        self.assertFalse(after["health"]["complete"])
        with closing(sqlite3.connect(self.destination)) as db:
            self.assertEqual(
                db.execute("SELECT source_privacy_retraction FROM privacy_local_staging").fetchone(), (1,)
            )

    def test_stages_active_event_without_forging_a_producer_retraction(self):
        marker = "N12345AB"
        change = self.batch["changes"][0]
        change["observation"]["group"]["registration"] = marker
        change["evidence_digest"] = wire.digest(change["observation"])
        self.append(self.batch)
        before = self.run_import()
        self.assertTrue(marker.encode() in self.database.read_bytes())
        stage_privacy_inbox.stage(self.database, self.destination, [self.event_id], [marker])
        self.assertEqual(ingest.read_state(self.database), before)
        staged = ingest.read_state(self.destination)
        self.assertFalse(staged["observations"])
        self.assertEqual(staged["retractions"][0]["reason_code"], "privacy_removal")
        self.assertEqual(staged["quarantined"], 1)
        self.assertFalse(staged["health"]["ready"])
        self.assertFalse(marker.encode() in self.destination.read_bytes())
        with closing(sqlite3.connect(self.destination)) as db:
            self.assertEqual(
                db.execute("SELECT source_privacy_retraction FROM privacy_local_staging").fetchone(), (0,)
            )
        second = self.root / "second"
        second.mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError, "schema"):
            stage_privacy_inbox.stage(self.destination, second / "inbox.sqlite3", [self.event_id], [marker])
        with self.assertRaisesRegex(ValueError, "complete imported prefix"):
            checkpoint.create(self.destination, self.feed, self.root / "not-promotable")
        revival = copy.deepcopy(self.batch)
        revival.update(sequence_start=2, sequence_end=2)
        revival["changes"][0].update(sequence=2, revision=2)
        self.append(revival)
        result = ingest.ingest_directory(self.feed, self.destination, allow_synthetic=True)
        self.assertFalse(result["observations"])
        self.assertEqual(result["quarantined"], 1)
        self.assertFalse(result["health"]["ready"])

    def test_refuses_missing_event_and_existing_destination(self):
        self.append(self.batch)
        self.run_import()
        with self.assertRaisesRegex(ValueError, "must exist"):
            stage_privacy_inbox.stage(self.database, self.destination, [str(uuid.uuid4())], [MARKER])
        self.assertFalse(self.destination.exists())
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "UPDATE feed_observations SET reason_code='privacy_removal' WHERE event_id=?",
                (self.event_id,),
            )
        with self.assertRaisesRegex(ValueError, "consistent inbox state"):
            stage_privacy_inbox.stage(self.database, self.destination, [self.event_id], [MARKER])
        self.assertFalse(self.destination.exists())
        self.destination.write_text("untouched")
        with self.assertRaises(FileExistsError):
            stage_privacy_inbox.stage(self.database, self.destination, [self.event_id], [MARKER])
        self.assertEqual(self.destination.read_text(), "untouched")

    def test_stages_multiple_events_with_distinct_provenance(self):
        self._privacy_tombstone()
        other = str(uuid.uuid4())
        marker = "N98765ZZ"
        observation = copy.deepcopy(self.batch["changes"][0]["observation"])
        observation["group"]["registration"] = marker
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "INSERT INTO feed_observations VALUES (?,?,?, ?,1,NULL,0)",
                (other, 1, wire.digest(observation), json.dumps(observation)),
            )
        stage_privacy_inbox.stage(self.database, self.destination, [self.event_id, other], [marker, MARKER])
        result = ingest.read_state(self.destination)
        self.assertFalse(result["observations"])
        self.assertEqual(len(result["retractions"]), 2)
        self.assertEqual(result["quarantined"], 2)
        with closing(sqlite3.connect(self.destination)) as db:
            provenance = dict(
                db.execute("SELECT event_id,source_privacy_retraction FROM privacy_local_staging")
            )
        self.assertEqual(provenance, {self.event_id: 1, other: 0})
        self.assertEqual(len(ingest.read_state(self.database)["observations"]), 1)

    def test_refuses_live_matching_evidence_and_unknown_schema(self):
        self._privacy_tombstone()
        other = str(uuid.uuid4())
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(
                "INSERT INTO feed_observations VALUES (?,?,?, ?,1,NULL,0)", (other, 1, "digest", MARKER)
            )
        with self.assertRaisesRegex(ValueError, "still has a match"):
            stage_privacy_inbox.stage(self.database, self.destination, [self.event_id], [MARKER])
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.staging.glob(".privacy-inbox-*")), [])
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE sqliteXprivate(content TEXT)")
        with self.assertRaisesRegex(ValueError, "schema"):
            stage_privacy_inbox.stage(self.database, self.destination, [self.event_id], [MARKER])
        self.assertFalse(self.destination.exists())
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DROP TABLE sqliteXprivate")
            db.execute("CREATE INDEX unexpected_index ON feed_observations(reason_code)")
        with self.assertRaisesRegex(ValueError, "schema"):
            stage_privacy_inbox.stage(self.database, self.destination, [self.event_id], [MARKER])
        self.assertFalse(self.destination.exists())

    def test_refuses_destination_inside_source_directory(self):
        self._privacy_tombstone()
        with self.assertRaisesRegex(ValueError, "outside"):
            stage_privacy_inbox.stage(
                self.database, self.database.parent / "copy.sqlite3", [self.event_id], [MARKER]
            )
        traversal = self.staging / ".." / "live" / "copy.sqlite3"
        with self.assertRaisesRegex(ValueError, "parent traversal"):
            stage_privacy_inbox.stage(self.database, traversal, [self.event_id], [MARKER])
        self.assertFalse((self.database.parent / "copy.sqlite3").exists())

    def test_refuses_a_destination_path_containing_a_case_term(self):
        self._privacy_tombstone()
        destination = self.staging / (MARKER + ".sqlite3")
        with self.assertRaisesRegex(ValueError, "Destination path contains a case term"):
            stage_privacy_inbox.stage(self.database, destination, [self.event_id], [MARKER])
        self.assertFalse(destination.exists())

    def test_wal_snapshot_and_memory_limit(self):
        self._privacy_tombstone()
        other = str(uuid.uuid4())
        observation = json.dumps(self.batch["changes"][0]["observation"])
        with closing(sqlite3.connect(self.database)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute(
                "INSERT INTO feed_observations VALUES (?,?,?, ?,1,NULL,0)", (other, 1, "digest", observation)
            )
            writer.commit()
            with patch.object(stage_privacy_inbox, "MAX_DATABASE_BYTES", 1024):
                with self.assertRaisesRegex(ValueError, "memory limit"):
                    stage_privacy_inbox.stage(self.database, self.destination, [self.event_id], [MARKER])
            self.assertFalse(self.destination.exists())
            stage_privacy_inbox.stage(self.database, self.destination, [self.event_id], [MARKER])
            self.assertEqual(len(ingest.read_state(self.destination)["observations"]), 1)

    def test_snapshot_timeout_leaves_no_destination(self):
        self._privacy_tombstone()
        with patch.object(stage_privacy_inbox.time, "monotonic", side_effect=[0, 301]):
            with self.assertRaisesRegex(TimeoutError, "timed out"):
                stage_privacy_inbox.stage(self.database, self.destination, [self.event_id], [MARKER])
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_refuses_incomplete_change_history(self):
        self._privacy_tombstone()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM feed_changes WHERE sequence=1")
        with self.assertRaisesRegex(ValueError, "change history is incomplete"):
            stage_privacy_inbox.stage(self.database, self.destination, [self.event_id], [MARKER])
        self.assertFalse(self.destination.exists())

    def test_failed_publication_cleans_the_staged_file_and_preserves_source(self):
        self._privacy_tombstone()
        before = ingest.read_state(self.database)
        with patch.object(stage_privacy_inbox.os, "link", side_effect=OSError("link failed")):
            with self.assertRaisesRegex(OSError, "link failed"):
                stage_privacy_inbox.stage(self.database, self.destination, [self.event_id], [MARKER])
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.staging.iterdir()), [])
        self.assertEqual(ingest.read_state(self.database), before)

    def test_refuses_unexpected_sqlite_sidecar(self):
        self._privacy_tombstone()

        def create_sidecar(roots, _terms):
            Path(str(roots[0]) + "-wal").write_bytes(b"unverified")
            return {"matches": [], "unresolved": []}

        with patch.object(stage_privacy_inbox.privacy_inventory, "inventory", side_effect=create_sidecar):
            with self.assertRaisesRegex(ValueError, "unexpected SQLite sidecars"):
                stage_privacy_inbox.stage(self.database, self.destination, [self.event_id], [MARKER])
        self.assertFalse(self.destination.exists())

    def test_refuses_symbolic_paths_and_duplicate_case_ids(self):
        self._privacy_tombstone()
        link = self.root / "linked-inbox"
        link.symlink_to(self.database)
        with self.assertRaisesRegex(ValueError, "symbolic links"):
            stage_privacy_inbox.stage(link, self.destination, [self.event_id], [MARKER])
        link = self.root / "linked-staging"
        link.symlink_to(self.staging, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "real private directory"):
            stage_privacy_inbox.stage(self.database, link / "out.sqlite3", [self.event_id], [MARKER])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            stage_privacy_inbox.stage(
                self.database, self.destination, [self.event_id, self.event_id], [MARKER]
            )
        self.assertFalse(self.destination.exists())

    def test_refuses_a_symbolic_source_lock(self):
        self._privacy_tombstone()
        lock = Path(str(self.database) + ".ingest.lock")
        lock.unlink()
        other = self.root / "unrelated"
        other.write_text("untouched")
        lock.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "lock is not a regular file"):
            stage_privacy_inbox.stage(self.database, self.destination, [self.event_id], [MARKER])
        self.assertEqual(other.read_text(), "untouched")
        self.assertFalse(self.destination.exists())

    def test_refuses_a_symbolic_source_sidecar(self):
        self._privacy_tombstone()
        sidecar = Path(str(self.database) + "-wal")
        other = self.root / "unrelated"
        other.write_text("untouched")
        sidecar.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "invalid SQLite sidecar"):
            stage_privacy_inbox.stage(self.database, self.destination, [self.event_id], [MARKER])
        self.assertEqual(other.read_text(), "untouched")
        self.assertFalse(self.destination.exists())

    def test_cli_keeps_case_private_and_refuses_public_case_or_source(self):
        self._privacy_tombstone()
        case = self.root / "case.json"
        case.write_text(json.dumps({"event_ids": [self.event_id], "terms": [MARKER]}))
        case.chmod(0o600)
        args = [
            sys.executable,
            str(ROOT / "tools/stage_privacy_inbox.py"),
            "--source",
            str(self.database),
            "--destination",
            str(self.destination),
            "--case",
            str(case),
        ]
        env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
        result = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True, check=True)
        self.assertNotIn(MARKER, result.stdout + result.stderr)
        self.assertNotIn(self.event_id, result.stdout + result.stderr)
        case.chmod(0o644)
        failed = subprocess.run(
            args[:-3] + [str(self.staging / "other.sqlite3"), "--case", str(case)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("Case file must be private", failed.stderr)
        self.assertNotIn(MARKER, failed.stdout + failed.stderr)
        self.assertNotIn(self.event_id, failed.stdout + failed.stderr)
        case.chmod(0o600)
        case.write_text('{"event_ids":[],"event_ids":[],"terms":["abcdef"]}')
        failed = subprocess.run(
            args[:-3] + [str(self.staging / "duplicate.sqlite3"), "--case", str(case)],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertFalse((self.staging / "duplicate.sqlite3").exists())
        self.database.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            stage_privacy_inbox.stage(
                self.database, self.staging / "third.sqlite3", [self.event_id], [MARKER]
            )


if __name__ == "__main__":
    unittest.main()
