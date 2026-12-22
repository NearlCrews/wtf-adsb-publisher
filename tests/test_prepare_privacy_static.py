"""Static privacy requests preserve the bound case and stay private."""

import importlib.util
import io
import json
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import test_receive_autopilot as release_fixtures
import test_stage_privacy_ghost_database as fixtures

from tools import prepare_privacy_static, privacy_inventory, stage_privacy_replacement
from wtf_adsb_publisher import autopilot

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "privacy_site_retire", ROOT / "deploy/ghost-preview/privacy_site_retire.py"
)
receiver = importlib.util.module_from_spec(SPEC)
with patch.dict("sys.modules", {"privacy_inventory": privacy_inventory}):
    SPEC.loader.exec_module(receiver)


class PrepareStaticPrivacyTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.GhostDatabaseStagingTests(
            "test_removes_only_exact_post_and_unused_tag_records"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        root = self.fixture.root
        (root / "control").mkdir(mode=0o700)
        (root / "request").mkdir(mode=0o700)
        self.hold = root / "control/activation.hold"
        self.hold.touch(mode=0o600)
        self.destination = root / "request/static.json"

    def prepare(self):
        f = self.fixture
        return prepare_privacy_static.prepare(f.case, f.ownership, f.assessment, self.hold, self.destination)

    def test_request_binds_all_case_identifiers_and_is_accepted_by_receiver(self):
        f = self.fixture
        result = self.prepare()
        self.assertTrue(result["held"])
        request = json.loads(self.destination.read_text())
        self.assertEqual(request["record_ids"], [f.record])
        self.assertTrue(
            {
                f.event,
                f.post,
                f.record,
                autopilot.owner_tag(f.record),
                "/stories/fixture-case/",
                "fixture-case",
            }
            <= set(request["identifiers"])
        )
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            receiver._read(io.BytesIO(self.destination.read_bytes()), "--privacy-assess"), request
        )

    def test_requires_hold_and_never_overwrites(self):
        self.hold.unlink()
        with self.assertRaises(ValueError):
            self.prepare()
        self.hold.touch(mode=0o600)
        self.prepare()
        original = self.destination.read_bytes()
        with self.assertRaises(FileExistsError):
            self.prepare()
        self.assertEqual(self.destination.read_bytes(), original)

    def test_ambiguous_assessment_is_refused(self):
        f = self.fixture
        value = json.loads(f.assessment.read_text())
        value["candidates"] = [{"post_id": f.post, "exact_post_match": False}]
        f.write(f.assessment, value)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.prepare()
        self.assertFalse(self.destination.exists())

    def test_destination_cannot_reveal_a_selected_path_or_identifier(self):
        f = self.fixture
        self.destination = f.root / "request/fixture-case.json"
        with self.assertRaisesRegex(ValueError, "identifier"):
            self.prepare()
        self.assertFalse(self.destination.exists())

    def test_shared_post_ownership_is_refused(self):
        f = self.fixture
        hints = json.loads(f.ownership.read_text())
        second = str(uuid.uuid4())
        hints["records"].append(
            {
                "record_id": second,
                "owner_tag": autopilot.owner_tag(second),
                "claims": hints["records"][0]["claims"],
            }
        )
        f.write(f.ownership, hints)
        assessment = json.loads(f.assessment.read_text())
        assessment["ghost_ownership_sha256"] = stage_privacy_replacement._digest(f.ownership)
        f.write(f.assessment, assessment)
        with self.assertRaisesRegex(ValueError, "shared"):
            self.prepare()
        self.assertFalse(self.destination.exists())

    def test_retirement_request_is_bound_to_the_case_and_remote_assessment(self):
        f = self.fixture
        self.prepare()
        request = json.loads(self.destination.read_text())
        case_digest = receiver._digest({key: sorted(value) for key, value in request.items()})
        report = {
            "case_sha256": case_digest,
            "site_sha256": "a" * 64,
            "backup_sha256": "b" * 64,
            "backup_present": True,
            "backup_matches": True,
        }
        assessment = f.root / "request/remote.json"
        f.write(assessment, report)
        (f.root / "ready").mkdir(mode=0o700)
        destination = f.root / "ready/retirement.json"
        arguments = (f.case, f.ownership, f.assessment, self.hold, destination)
        for change in ({"case_sha256": "c" * 64}, {"backup_matches": False}, {"site_sha256": "invalid"}):
            with self.subTest(change=change):
                f.write(assessment, {**report, **change})
                with self.assertRaisesRegex(ValueError, "assessment"):
                    prepare_privacy_static.prepare(*arguments, site_assessment=assessment)
                self.assertFalse(destination.exists())
        f.write(assessment, report)
        result = prepare_privacy_static.prepare(*arguments, site_assessment=assessment)
        self.assertTrue(result["retirement"])
        retired = json.loads(destination.read_text())
        self.assertEqual(retired, {**request, "site_sha256": "a" * 64, "backup_sha256": "b" * 64})
        self.assertEqual(receiver._read(io.BytesIO(destination.read_bytes()), "--privacy-retire"), retired)

    def test_case_bound_request_retires_only_the_matching_static_rollback(self):
        f = self.fixture
        self.prepare()
        static = f.root / "static"
        static.mkdir(mode=0o700)
        release_fixtures.PrivacyRetirement.site(static / "site", str(uuid.uuid4()), "clean")
        release_fixtures.PrivacyRetirement.site(static / "site-before-autopilot", f.record, "fixture-private")
        receive = release_fixtures.receive

        def remote(mode, value):
            return receiver.run(
                static,
                mode,
                io.BytesIO(json.dumps(value).encode()),
                receive.writer_lock,
                receive.inventory,
                receive.production_site,
                receive.published_events,
                receive.write_json,
                receive.sync_directory,
            )

        with patch.object(receive, "ROOT", static):
            report = remote("--privacy-assess", json.loads(self.destination.read_text()))
            self.assertTrue(report["backup_matches"])
            remote_report = f.root / "request/remote.json"
            f.write(remote_report, report)
            (f.root / "ready").mkdir(mode=0o700)
            ready = f.root / "ready/retirement.json"
            prepare_privacy_static.prepare(
                f.case, f.ownership, f.assessment, self.hold, ready, site_assessment=remote_report
            )
            self.assertTrue(remote("--privacy-retire", json.loads(ready.read_text()))["retired"])
        self.assertTrue((static / "site/index.html").is_file())
        self.assertFalse((static / "site-before-autopilot").exists())


if __name__ == "__main__":
    unittest.main()
