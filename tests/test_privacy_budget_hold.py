"""A held privacy recovery budget cannot authorize paid work."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from wtf_adsb_publisher import budget_store


class PrivacyBudgetHoldTests(unittest.TestCase):
    def test_budget_open_and_initialization_refuse_the_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "budget.sqlite3"
            budget_store.initialize(path)
            with budget_store.connect(path) as db:
                db.execute("INSERT INTO ai_runs(id,status,reserved_cost) VALUES (1,'reserved',0.25)")
                budget_store.put_meta(db, "privacy_budget_staging", False)
            for create in (False, True):
                with self.subTest(create=create), self.assertRaisesRegex(ValueError, "staged privacy budget"):
                    budget_store.connect(path, create=create)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(
                    db.execute("SELECT status,reserved_cost FROM ai_runs").fetchall(), [("reserved", 0.25)]
                )
                self.assertIsNotNone(
                    db.execute("SELECT value FROM meta WHERE key='privacy_budget_staging'").fetchone()
                )


if __name__ == "__main__":
    unittest.main()
