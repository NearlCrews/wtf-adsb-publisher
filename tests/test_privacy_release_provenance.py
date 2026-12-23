"""Privacy snapshot checks bind the held ledger to isolated Ghost post data."""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_public_events as fixtures
import test_stage_privacy_ghost_database as database_fixtures

from tools import privacy_release_provenance as provenance
from tools import stage_privacy_replacement
from wtf_adsb_publisher import public_events as public


class PrivacyReleaseProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.ledger = public.new_ledger("2026-09-20")
        fixtures.add(self.ledger)
        self.post = fixtures.inventory(self.ledger)["posts"][0]
        self.post.update(html="<p>Public synthetic text</p>", tags=[{"id": "b" * 24, "name": "Example"}])
        self.inventory = {
            "schema_version": 1,
            "complete": True,
            "total": 1,
            "as_of_utc": fixtures.NOW,
            "posts": [self.post],
            "pages": [],
            "counts": {
                "posts": 1,
                "pages": 0,
                "posts_by_status": {"published": 1},
                "pages_by_status": {},
                "duplicate_slugs": [],
            },
        }
        self.rows = [self.post[key] for key in provenance.FIELDS]
        self.tags = [[self.post["id"], "b" * 24, "Example"]]
        self.selected = {"c" * 24}
        self.mysql = "wtf-adsb-restore-" + "a" * 32 + "-mysql"

    def query(self, mysql, source, columns, where):
        self.assertEqual(mysql, self.mysql)
        if source == "posts" and columns == ("id",):
            return []
        if source == "posts":
            return [self.rows]
        if source.startswith("posts_tags"):
            return self.tags
        raise AssertionError(source)

    def compared(self):
        with patch.object(provenance.stage_privacy_ghost_database, "_rows", side_effect=self.query):
            return provenance.compare_ghost(self.mysql, self.inventory, self.selected)

    def test_matching_isolated_data_and_held_ledger_produce_same_snapshot(self):
        inventory = self.compared()
        expected = public.export_snapshot(
            self.ledger, mode="published", as_of=fixtures.NOW, inventory=inventory
        )
        held = {**copy.deepcopy(self.ledger), "privacy_ledger_staging": True}
        before = copy.deepcopy(held)
        self.assertEqual(
            provenance.compare_snapshot(held, inventory, expected)["snapshot_id"], expected["snapshot_id"]
        )
        self.assertEqual(held, before)

    def test_changed_missing_or_extra_ghost_posts_refuse(self):
        for value in ("other-slug", None):
            with self.subTest(value=value):
                original = self.rows[1]
                self.rows[1] = value
                with self.assertRaisesRegex(ValueError, "posts differ"):
                    self.compared()
                self.rows[1] = original
        with patch.object(provenance.stage_privacy_ghost_database, "_rows", return_value=[]):
            with self.assertRaisesRegex(ValueError, "posts differ"):
                provenance.compare_ghost(self.mysql, self.inventory, self.selected)

    def test_changed_tag_or_selected_post_still_present_refuses(self):
        self.tags[0][2] = "Changed"
        with self.assertRaisesRegex(ValueError, "tags differ"):
            self.compared()
        self.tags[0][2] = "Example"

        def selected_still_present(mysql, source, columns, where):
            if source == "posts" and columns == ("id",):
                return [[next(iter(self.selected))]]
            return self.query(mysql, source, columns, where)

        with patch.object(
            provenance.stage_privacy_ghost_database, "_rows", side_effect=selected_still_present
        ):
            with self.assertRaisesRegex(ValueError, "selected Ghost post remains"):
                provenance.compare_ghost(self.mysql, self.inventory, self.selected)

    def test_snapshot_must_match_held_ledger_and_verified_inventory(self):
        inventory = self.compared()
        snapshot = public.export_snapshot(
            self.ledger, mode="published", as_of=fixtures.NOW, inventory=inventory
        )
        held = {**copy.deepcopy(self.ledger), "privacy_ledger_staging": True}
        altered = copy.deepcopy(held)
        altered["available_from"] = "2026-09-19"
        with self.assertRaisesRegex(ValueError, "differs"):
            provenance.compare_snapshot(altered, inventory, snapshot)
        with self.assertRaisesRegex(ValueError, "held publisher"):
            provenance.compare_snapshot(self.ledger, inventory, snapshot)
        changed = copy.deepcopy(inventory)
        changed["posts"][0]["status"] = "draft"
        with self.assertRaisesRegex(ValueError, "differs"):
            provenance.compare_snapshot(held, changed, snapshot)

    def test_held_release_binds_inventory_backup_package_and_snapshot(self):
        case = database_fixtures.GhostDatabaseStagingTests(
            "test_present_post_matches_inventory_and_rejects_changes"
        )
        case.setUp()
        self.addCleanup(case.doCleanups)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ledger, inventory, package, archive = (
                root / name for name in ("ledger", "inventory", "package", "archive")
            )
            for path in (ledger, inventory, package, archive):
                path.write_text("{}")
                path.chmod(0o600)
            assessment = json.loads(case.assessment.read_text())
            assessment["ghost_inventory_sha256"] = stage_privacy_replacement._digest(inventory)
            case.write(case.assessment, assessment)
            manifest = {
                "case_sha256": stage_privacy_replacement._digest(case.case),
                "ghost_ownership_sha256": stage_privacy_replacement._digest(case.ownership),
                "assessment_sha256": stage_privacy_replacement._digest(case.assessment),
                "ghost_backup_sha256": stage_privacy_replacement._digest(case.backup),
                "local_transaction_token": "a" * 32,
                "local_transaction_sha256": "b" * 64,
            }

            def extract_release(_source, _digest, destination):
                site = destination / "site"
                site.mkdir()
                (site / "event-snapshot.json").write_text("{}")
                return site

            def restore(_archive, _marker, _root, *, allowed_root, prepare):
                self.assertEqual(allowed_root.parent, root)
                return {"preparation": prepare(self.mysql)}

            args = (
                ledger,
                case.case,
                case.ownership,
                case.assessment,
                inventory,
                case.backup,
                package,
                "c" * 64,
                archive,
                "d" * 64,
                manifest,
            )
            with (
                patch.object(provenance.privacy_ghost_baseline, "inspect_package", return_value=manifest),
                patch.object(provenance.privacy_ghost_payloads, "extract"),
                patch.object(provenance.stage_privacy_ghost_database, "_rehearsal_archive"),
                patch.object(
                    provenance.verify_privacy_static_release.receiver,
                    "read_release",
                    side_effect=extract_release,
                ),
                patch.object(provenance.restore_ghost_backup, "restore", side_effect=restore) as restore_mock,
                patch.object(provenance, "compare_ghost", return_value={"posts": []}),
                patch.object(
                    provenance, "compare_snapshot", return_value={"snapshot_id": "e" * 64, "events": 0}
                ),
            ):
                self.assertEqual(provenance.verify_held_release(*args)["events"], 0)

                def interrupted(_archive, marker, _root, **_kwargs):
                    marker.write_text("synthetic recovery marker")
                    raise OSError("cleanup failed")

                restore_mock.side_effect = interrupted
                with self.assertRaisesRegex(OSError, "cleanup failed"):
                    provenance.verify_held_release(*args)
                remaining = list(root.glob(".privacy-provenance-*/restore.json"))
                self.assertEqual(len(remaining), 1)
                self.assertEqual(remaining[0].read_text(), "synthetic recovery marker")
                manifest["ghost_backup_sha256"] = "f" * 64
                with self.assertRaisesRegex(ValueError, "do not match"):
                    provenance.verify_held_release(*args)


if __name__ == "__main__":
    unittest.main()
