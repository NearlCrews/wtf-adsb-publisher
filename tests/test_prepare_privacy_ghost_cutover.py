"""Ghost cutover packages are private, case-bound, and exclude configuration."""

import gzip
import json
import tarfile
import unittest
from unittest.mock import patch

import test_stage_privacy_ghost_content as fixtures

from tools import prepare_privacy_ghost_cutover as prepare
from tools import privacy_ghost_payloads
from tools import stage_privacy_replacement as replacement
from wtf_adsb_publisher import public_events


class GhostCutoverPackageTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.GhostContentStagingTests(
            "test_stages_selected_content_and_rehearses_with_held_database"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        with (
            patch.object(
                fixture_stage := prepare.ghost_database.restore_ghost_backup, "restore", side_effect=f.restore
            ),
            patch.object(fixture_stage, "_command", return_value=b""),
            patch.object(prepare.database, "_scan", return_value={"columns": 4, "values": 5, "matches": []}),
        ):
            f.run_stage()
        self.transaction = f.root / ("privacy-cutover-" + "a" * 32)
        self.transaction.mkdir(mode=0o700)
        public_events.write_json_atomic(
            self.transaction / "transaction.json",
            {
                "version": 1,
                "phase": "held",
                "token": "a" * 32,
                "evidence": [
                    {"name": "case", "sha256": replacement._digest(f.case)},
                    {"name": "ghost_ownership", "sha256": replacement._digest(f.ownership)},
                ],
            },
            private=True,
        )
        (f.root / "package").mkdir(mode=0o700)
        self.destination = f.root / "package/ghost-cutover.tar"
        self.runner = object()

    def run_prepare(self):
        f = self.fixture
        return prepare.prepare(
            self.runner,
            self.transaction,
            f.case,
            f.assessment,
            f.ownership,
            f.backup,
            f.sql.parent,
            f.destination,
            f.selection,
            self.destination,
        )

    def test_package_binds_local_case_and_contains_no_configuration_archive(self):
        with patch.object(prepare.install_privacy_local, "resume", return_value={"held": True}) as verify:
            result = self.run_prepare()
        self.assertEqual(result["payloads"], 4)
        self.assertTrue(result["held"])
        self.assertEqual(verify.call_count, 2)
        self.assertTrue(all(call.kwargs == {"verify_only": True} for call in verify.call_args_list))
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o600)
        with tarfile.open(self.destination, "r:") as package:
            self.assertEqual(
                set(package.getnames()),
                {
                    "manifest.json",
                    "source.sql.gz",
                    "source-content.tar.gz",
                    "staged.sql.gz",
                    "staged-content.tar.gz",
                },
            )
            manifest = json.load(package.extractfile("manifest.json"))
            self.assertTrue(manifest["held"])
            self.assertEqual(manifest["case_sha256"], replacement._digest(self.fixture.case))
            self.assertEqual(manifest["local_transaction_token"], "a" * 32)
            self.assertTrue(
                gzip.decompress(package.extractfile("staged.sql.gz").read()).startswith(
                    prepare.ghost_database.HELD_SQL_PREFIX
                )
            )
            self.assertNotIn("configuration.tar.gz", package.getnames())

    def test_different_local_case_or_ownership_is_refused(self):
        path = self.transaction / "transaction.json"
        record = json.loads(path.read_text())
        for name in ("case", "ghost_ownership"):
            changed = json.loads(json.dumps(record))
            next(item for item in changed["evidence"] if item["name"] == name)["sha256"] = "0" * 64
            public_events.write_json_atomic(path, changed, private=True)
            with (
                patch.object(prepare.install_privacy_local, "resume", return_value={"held": True}),
                self.assertRaisesRegex(ValueError, "do not match"),
            ):
                self.run_prepare()
            self.assertFalse(self.destination.exists())
        public_events.write_json_atomic(path, record, private=True)

    def test_reread_rejects_corrupted_payload(self):
        with patch.object(prepare.install_privacy_local, "resume", return_value={"held": True}):
            self.run_prepare()
        with tarfile.open(self.destination, "r:") as archive:
            manifest = json.load(archive.extractfile("manifest.json"))
            offset = archive.getmember("staged.sql.gz").offset_data
        with self.destination.open("r+b") as stream:
            stream.seek(offset)
            original = stream.read(1)
            stream.seek(offset)
            stream.write(bytes([original[0] ^ 1]))
        with self.assertRaisesRegex(ValueError, "payload changed"):
            prepare.verify_package(self.destination, manifest)

    def test_prepared_package_extracts_against_the_same_local_transaction(self):
        with patch.object(prepare.install_privacy_local, "resume", return_value={"held": True}):
            self.run_prepare()
        parent = self.fixture.root / "extracted"
        parent.mkdir(mode=0o700)
        destination = parent / "held"
        result = privacy_ghost_payloads.extract(
            self.destination,
            replacement._digest(self.destination),
            replacement._digest(self.fixture.case),
            "a" * 32,
            replacement._digest(self.transaction / "transaction.json"),
            destination,
        )
        self.assertEqual(result, {"held": True, "payloads": 2})
        self.assertEqual((destination / "ghost.sql.gz").read_bytes(), self.fixture.sql.read_bytes())
        self.assertEqual(
            (destination / "content.tar.gz").read_bytes(),
            (self.fixture.destination / "content.tar.gz").read_bytes(),
        )

    def test_changed_staged_content_is_refused(self):
        path = self.fixture.destination / "content.tar.gz"
        with path.open("ab") as stream:
            stream.write(b"changed")
        with (
            patch.object(prepare.install_privacy_local, "resume", return_value={"held": True}),
            self.assertRaisesRegex(ValueError, "content does not match"),
        ):
            self.run_prepare()
        self.assertFalse(self.destination.exists())

    def test_changed_selection_is_refused(self):
        with self.fixture.selection.open("a") as stream:
            stream.write("\n")
        with (
            patch.object(prepare.install_privacy_local, "resume", return_value={"held": True}),
            self.assertRaisesRegex(ValueError, "content does not match"),
        ):
            self.run_prepare()
        self.assertFalse(self.destination.exists())

    def test_local_hold_loss_during_packaging_prevents_publication(self):
        with (
            patch.object(
                prepare.install_privacy_local, "resume", side_effect=[{"held": True}, ValueError("hold lost")]
            ),
            self.assertRaisesRegex(ValueError, "hold lost"),
        ):
            self.run_prepare()
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.destination.parent.iterdir()), [])

    def test_nonheld_transaction_refuses_without_verifying_or_creating_output(self):
        path = self.transaction / "transaction.json"
        record = json.loads(path.read_text())
        record["phase"] = "installing"
        public_events.write_json_atomic(path, record, private=True)
        with (
            patch.object(prepare.install_privacy_local, "resume") as verify,
            self.assertRaisesRegex(ValueError, "fully installed"),
        ):
            self.run_prepare()
        verify.assert_not_called()
        self.assertFalse(self.destination.exists())


if __name__ == "__main__":
    unittest.main()
