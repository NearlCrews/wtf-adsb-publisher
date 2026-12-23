"""Ghost assessment binds the selected case to held state and a complete inventory."""

import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import Mock, patch

import test_privacy_publisher as publisher_tests

from tools import assess_privacy_ghost as assessment
from tools.export_ghost_inventory import export
from wtf_adsb_publisher import public_events

MARKER = publisher_tests.MARKER


class PrivacyGhostAssessmentTests(unittest.TestCase):
    def setUp(self):
        self.fixture = publisher_tests.PublisherPrivacyTests(
            "test_bundle_preserves_unrelated_history_and_budget_and_holds_every_reader"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.stage()
        f = self.fixture
        (f.root / "case").mkdir(mode=0o700)
        (f.root / "inventory").mkdir(mode=0o700)
        self.case = f.root / "case/case.json"
        public_events.write_json_atomic(
            self.case, {"event_ids": [f.ledger_fixture.fixture.target], "terms": [MARKER]}, private=True
        )
        ownership = json.loads((f.destination / "ghost-ownership.json").read_text())["records"][0]
        claim = ownership["claims"][0]
        self.post = {
            "id": claim["ghost_id"],
            "slug": claim["path"].strip("/").split("/")[-1],
            "status": "published",
            "updated_at": "2026-12-22T12:00:00Z",
            "html": "target " + MARKER,
            "tags": [{"name": ownership["owner_tag"]}],
        }
        self.page = {
            "id": "222222222222222222222222",
            "slug": "about",
            "status": "published",
            "updated_at": "2026-12-22T12:00:00Z",
            "html": "related " + MARKER,
            "tags": [],
        }
        client = Mock(inventory=Mock(return_value=[self.post]), pages=Mock(return_value=[self.page]))
        self.inventory = f.root / "inventory/ghost-inventory.json"
        self.write_inventory(export(client, at="2026-12-22T12:00:00Z"))
        parent = f.root / "assessment-output"
        parent.mkdir(mode=0o700)
        self.destination = parent / "held"

    def write_inventory(self, value):
        public_events.write_json_atomic(self.inventory, value, private=True)

    def assess(self):
        f, producer = self.fixture, self.fixture.ledger_fixture.fixture
        return assessment.assess(
            producer.source,
            producer.staged_producer,
            f.state,
            f.hold,
            f.destination,
            self.case,
            self.inventory,
            self.destination,
        )

    def test_matches_owned_post_and_reports_page_reference_without_modifying_sources(self):
        source = self.fixture.state / "ledger.json"
        original = source.read_bytes()
        result = self.assess()
        self.assertEqual(
            result,
            {"held": True, "candidates": 1, "references": 2, "revision_references": 0, "unmatched_claims": 0},
        )
        path = self.destination / "assessment.json"
        saved = json.loads(path.read_text())
        self.assertTrue(saved["sensitive"] and saved["held"])
        self.assertTrue(saved["candidates"][0]["exact_post_match"])
        self.assertEqual({item["collection"] for item in saved["references"]}, {"posts", "pages"})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(source.read_bytes(), original)

    def test_partial_match_and_unmatched_claims_are_not_exact(self):
        ownership = [
            {
                "record_id": "a",
                "owner_tag": "#autopilot-a",
                "claims": [
                    {"path": "/stories/first/", "ghost_id": "a" * 24, "released": True},
                    {"path": "/stories/missing/", "ghost_id": "b" * 24, "released": True},
                ],
            }
        ]
        item = {**self.post, "id": "c" * 24, "slug": "first", "tags": []}
        candidates, _, unmatched, _ = assessment._assessment(ownership, [item], [], [MARKER], [])
        self.assertFalse(candidates[0]["exact_post_match"])
        self.assertEqual(unmatched, [{"record_id": "a", "claim": 2}])

    def test_page_cannot_be_an_exact_post_match(self):
        ownership = json.loads((self.fixture.destination / "ghost-ownership.json").read_text())["records"]
        candidates, _, _, _ = assessment._assessment(ownership, [], [self.post], [MARKER], [])
        self.assertFalse(candidates[0]["exact_post_match"])

    def test_conflicting_partial_record_claim_blocks_exact_match(self):
        ownership = json.loads((self.fixture.destination / "ghost-ownership.json").read_text())["records"]
        first = ownership[0]
        ownership.append(
            {
                "record_id": "other",
                "owner_tag": "#autopilot-other",
                "claims": [{"path": "/stories/other/", "ghost_id": self.post["id"], "released": True}],
            }
        )
        candidates, _, _, _ = assessment._assessment(ownership, [self.post], [], [MARKER], [])
        claimed = next(item for item in candidates if item["record_id"] == first["record_id"])
        self.assertFalse(claimed["exact_post_match"])
        self.assertTrue(claimed["conflicting_record_claims"])

    def test_incomplete_or_tampered_inventory_is_refused(self):
        value = json.loads(self.inventory.read_text())
        for changed in ({**value, "complete": False}, {**value, "total": 3}, {**value, "total": True}):
            with self.subTest(changed=changed["total"]):
                self.write_inventory(changed)
                with self.assertRaises(ValueError):
                    self.assess()
                self.assertFalse(self.destination.exists())

    def test_historical_match_is_separate_from_current_content(self):
        value = json.loads(self.inventory.read_text())
        value["post_revisions_included"] = True
        value["posts"][0]["html"] = "current text"
        value["posts"][0]["post_revisions"] = [
            {"id": "3" * 24, "post_id": self.post["id"], "lexical": MARKER}
        ]
        value["pages"][0]["post_revisions"] = []
        self.write_inventory(value)
        result = self.assess()
        saved = json.loads((self.destination / "assessment.json").read_text())
        self.assertFalse(
            next(item for item in saved["references"] if item["collection"] == "posts")["case_term_numbers"]
        )
        self.assertEqual(result["revision_references"], 1)
        self.assertTrue(saved["post_revisions_included"])
        self.assertEqual(saved["revision_references"][0]["revision_id"], "3" * 24)

    def test_claimed_revision_coverage_requires_valid_related_revisions(self):
        value = json.loads(self.inventory.read_text())
        value["post_revisions_included"] = True
        value["pages"][0]["post_revisions"] = []
        for revisions in (
            None,
            [{"id": "3" * 24, "post_id": "4" * 24}],
            [{"id": "3" * 24, "post_id": self.post["id"]}] * 2,
        ):
            value["posts"][0]["post_revisions"] = revisions
            self.write_inventory(value)
            with self.assertRaises(ValueError):
                self.assess()
            self.assertFalse(self.destination.exists())

    def test_editor_documents_are_scanned_before_and_after_json_decoding(self):
        terms = ['N7"AA', r"route\\private", "Café Pilot"]
        revision = {
            "id": "3" * 24,
            "post_id": self.post["id"],
            "lexical": json.dumps({"root": {"children": [{"text": terms[0]}, {"text": terms[2]}]}}),
        }
        post = {
            **self.post,
            "html": "current content",
            "mobiledoc": json.dumps({"cards": [["text", {"content": terms[1]}]]}),
            "post_revisions": [revision],
        }
        _, references, _, revision_references = assessment._assessment([], [post], [], terms, [])
        self.assertEqual(references[0]["case_term_numbers"], [2])
        self.assertEqual(revision_references[0]["case_term_numbers"], [1, 3])

    def test_unparsed_editor_document_is_still_scanned(self):
        term = 'N7"AA'
        post = {**self.post, "html": "current content", "lexical": "not json: " + term}
        _, references, _, _ = assessment._assessment([], [post], [], [term], [])
        self.assertEqual(references[0]["case_term_numbers"], [1])

    def test_comparison_limit_refuses_without_creating_output(self):
        with (
            patch.object(assessment, "MAX_COMPARISONS", 1),
            self.assertRaisesRegex(ValueError, "comparison exceeds"),
        ):
            self.assess()
        self.assertFalse(self.destination.exists())

    def test_wrong_case_and_changed_publisher_state_are_refused(self):
        f = self.fixture
        other = f.ledger_fixture.fixture.other
        public_events.write_json_atomic(self.case, {"event_ids": [other], "terms": [MARKER]}, private=True)
        with self.assertRaises(ValueError):
            self.assess()
        public_events.write_json_atomic(
            self.case, {"event_ids": [f.ledger_fixture.fixture.target], "terms": [MARKER]}, private=True
        )
        public_events.write_json_atomic(f.state / "entities.json", {"changed": True}, private=True)
        with self.assertRaisesRegex(ValueError, "state differs"):
            self.assess()
        self.assertFalse(self.destination.exists())

    def test_tampered_ownership_is_refused(self):
        path = self.fixture.destination / "ghost-ownership.json"
        changed = json.loads(path.read_text())
        changed["records"] = []
        public_events.write_json_atomic(path, changed, private=True)
        with self.assertRaisesRegex(ValueError, "ownership differs"):
            self.assess()
        self.assertFalse(self.destination.exists())

    def test_source_producer_changes_after_staging_are_refused(self):
        source = self.fixture.ledger_fixture.fixture.source
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("UPDATE deliveries SET cursor=cursor-1")
        with self.assertRaisesRegex(ValueError, "Producer changed"):
            self.assess()
        self.assertFalse(self.destination.exists())

    def test_removed_hold_prevents_publication(self):
        original = assessment._assessment

        def remove_hold(*args):
            result = original(*args)
            self.fixture.hold.unlink()
            return result

        with patch.object(assessment, "_assessment", side_effect=remove_hold), self.assertRaises(OSError):
            self.assess()
        self.assertFalse(self.destination.exists())

    def test_export_rejects_duplicate_ids_across_posts_and_pages(self):
        changed = json.loads(self.inventory.read_text())
        changed["pages"][0]["id"] = changed["posts"][0]["id"]
        self.write_inventory(changed)
        with self.assertRaisesRegex(ValueError, "identity is invalid"):
            self.assess()


if __name__ == "__main__":
    unittest.main()
