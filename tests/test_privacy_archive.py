"""Saved-writing privacy staging preserves unrelated history and remains held."""

import json
import os
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

import test_privacy_journal as fixtures

from tools import stage_privacy_archive as archive_stage
from tools import stage_privacy_journal, stage_privacy_replacement


class PrivacyArchiveTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PrivacyJournalTests(
            "test_stages_held_copies_and_preserves_unrelated_records_and_budgets"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.archive_dir = self.fixture.root / "archive-source"
        self.archive_dir.mkdir(mode=0o700)
        self.archive = self.archive_dir / "writing.sqlite3"
        with closing(sqlite3.connect(self.fixture.journal)) as source:
            with closing(sqlite3.connect(self.archive)) as copy:
                source.backup(copy)
        self.archive.chmod(0o600)
        self.destination = self.fixture.output_dir / "archive-held"

    def stage(self):
        return archive_stage.stage(
            self.archive,
            self.destination,
            [self.fixture.target],
            [fixtures.MARKER],
            [fixtures.ADDRESS],
            fixtures.PIPELINE,
            fixtures.DETECTOR,
        )

    def legacy(self):
        with closing(sqlite3.connect(self.archive)) as db, db:
            db.execute("ALTER TABLE daily DROP COLUMN designator")
            db.execute("DROP TABLE day_speed_samples")

    def test_known_schemas_remove_scoped_data_and_preserve_unrelated_history(self):
        for old_schema in (False, True):
            with self.subTest(old_schema=old_schema):
                if old_schema:
                    self.legacy()
                before = self.archive.read_bytes()
                self.assertEqual(self.stage(), {"addresses": 1, "archive_events_removed": 1, "held": True})
                self.assertEqual(self.archive.read_bytes(), before)
                staged = self.destination / "archive.sqlite3"
                with closing(sqlite3.connect(staged)) as db:
                    self.assertEqual(db.execute("SELECT hex FROM events").fetchall(), [(fixtures.OTHER,)])
                    self.assertEqual(db.execute("SELECT event_id FROM notes").fetchall(), [(2,)])
                    self.assertEqual(db.execute("SELECT seconds FROM coverage").fetchall(), [("100",)])
                    self.assertEqual(db.execute("SELECT held FROM privacy_staging").fetchall(), [(1,)])
                for value in (fixtures.MARKER, fixtures.ADDRESS, self.fixture.target):
                    self.assertNotIn(value.encode(), staged.read_bytes())
                receipt = json.loads((self.destination / "receipt.json").read_text())
                self.assertTrue(receipt["held"])
                snapshot = self.fixture.root / "archive-verification.sqlite3"
                with closing(sqlite3.connect(self.archive.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                    stage_privacy_journal._backup(db, snapshot)
                self.assertEqual(
                    receipt["source_archive_snapshot_sha256"], stage_privacy_replacement._digest(snapshot)
                )
                snapshot.unlink()
                self.assertEqual(receipt["archive_sha256"], stage_privacy_replacement._digest(staged))
                self.assertEqual(staged.stat().st_mode & 0o777, 0o600)
                if not old_schema:
                    import shutil

                    shutil.rmtree(self.destination)

    def test_absent_address_still_requires_no_case_terms(self):
        with closing(sqlite3.connect(self.archive)) as db, db:
            db.execute("UPDATE events SET hex=? WHERE hex=?", (fixtures.OTHER, fixtures.ADDRESS))
            db.execute("UPDATE aircraft SET hex=? WHERE hex=?", (fixtures.OTHER, fixtures.ADDRESS))
        with self.assertRaisesRegex(ValueError, "case term"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_absent_address_without_case_terms_still_produces_a_held_copy(self):
        with closing(sqlite3.connect(self.archive)) as db, db:
            db.execute("DELETE FROM events WHERE hex=?", (fixtures.ADDRESS,))
            db.execute("DELETE FROM aircraft WHERE hex=?", (fixtures.ADDRESS,))
            db.execute("DELETE FROM notes WHERE event_id=1")
            db.execute("DELETE FROM meta WHERE key='baseline'")
        self.assertEqual(self.stage(), {"addresses": 1, "archive_events_removed": 0, "held": True})
        with closing(sqlite3.connect(self.destination / "archive.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT hex FROM events").fetchall(), [(fixtures.OTHER,)])
            self.assertEqual(db.execute("SELECT held FROM privacy_staging").fetchall(), [(1,)])

    def test_repeated_staging_produces_the_same_held_archive_and_receipt(self):
        self.stage()
        repeated = self.fixture.output_dir / "archive-held-again"
        archive_stage.stage(
            self.archive,
            repeated,
            [self.fixture.target],
            [fixtures.MARKER],
            [fixtures.ADDRESS],
            fixtures.PIPELINE,
            fixtures.DETECTOR,
        )
        for name in ("archive.sqlite3", "receipt.json"):
            self.assertEqual((self.destination / name).read_bytes(), (repeated / name).read_bytes())

    def test_unknown_schema_is_refused(self):
        with closing(sqlite3.connect(self.archive)) as db, db:
            db.execute("ALTER TABLE daily DROP COLUMN designator")
        with self.assertRaisesRegex(ValueError, "schema is not supported"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_inconsistent_event_link_is_refused(self):
        with closing(sqlite3.connect(self.archive)) as db, db:
            db.execute("INSERT INTO event_reviews(event_id,hex) VALUES (1,?)", (fixtures.OTHER,))
        with self.assertRaisesRegex(ValueError, "inconsistent address"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_event_id_shared_with_another_address_is_refused(self):
        with closing(sqlite3.connect(self.archive)) as db, db:
            db.execute("INSERT INTO events(id,hex) VALUES (1,?)", (fixtures.OTHER,))
        with self.assertRaisesRegex(ValueError, "identifier belongs to multiple addresses"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_selected_event_without_an_integer_id_is_refused(self):
        with closing(sqlite3.connect(self.archive)) as db, db:
            db.execute("UPDATE events SET id=NULL WHERE hex=?", (fixtures.ADDRESS,))
        with self.assertRaisesRegex(ValueError, "invalid identifier"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_sidecar_is_refused_without_writing_a_replacement(self):
        self.archive.with_name(self.archive.name + "-wal").touch(mode=0o600)
        with self.assertRaisesRegex(ValueError, "sidecars"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_wal_archive_is_refused_even_without_sidecars(self):
        with closing(sqlite3.connect(self.archive)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        for suffix in ("-wal", "-shm"):
            self.archive.with_name(self.archive.name + suffix).unlink(missing_ok=True)
        with self.assertRaisesRegex(ValueError, "delete journal mode"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_archive_with_another_hard_link_is_refused(self):
        os.link(self.archive, self.fixture.root / "another-link.sqlite3")
        with self.assertRaisesRegex(ValueError, "hard links"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_changed_source_is_not_published(self):
        real = stage_privacy_replacement._identity
        calls = 0

        def changed(path):
            nonlocal calls
            value = real(path)
            if path == self.archive:
                calls += 1
                if calls > 1:
                    return (*value[:-1], value[-1] + 1)
            return value

        with patch.object(stage_privacy_replacement, "_identity", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "changed during staging"):
                self.stage()
        self.assertFalse(self.destination.exists())


if __name__ == "__main__":
    unittest.main()
