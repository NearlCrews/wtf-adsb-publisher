"""Static installation remains bound to the held local and Ghost case."""

import hashlib
import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests import test_receive_autopilot as static_fixtures
from tests import test_stage_privacy_ghost_database as database_fixtures
from tools import privacy_ghost_coordinator as coordinator
from tools import privacy_ghost_receive as remote
from tools import privacy_site_coordinator as retirement
from tools import stage_privacy_replacement as replacement
from wtf_adsb_publisher import wire


class StaticCoordinatorTests(unittest.TestCase):
    def setUp(self):
        source = database_fixtures.GhostDatabaseStagingTests(
            "test_present_post_matches_inventory_and_rejects_changes"
        )
        source.setUp()
        self.addCleanup(source.doCleanups)
        self.source = source
        static = static_fixtures.PrivacyInstallation(
            "test_install_checks_assembled_site_and_blocks_normal_releases"
        )
        static.setUp()
        self.addCleanup(static.doCleanups)
        self.static = static
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.token = "d" * 32
        self.transaction = root / ("privacy-cutover-" + self.token)
        self.transaction.mkdir(mode=0o700)
        self.hold = root / "activation.hold"
        self.hold.touch(mode=0o600)
        self.runner = SimpleNamespace(config={"activation_hold": str(self.hold)})
        state = root / "state"
        state.mkdir(mode=0o700)
        (state / "ledger.json").write_text("{}")
        (state / "ledger.json").chmod(0o600)
        self.inventory = root / "inventory.json"
        self.inventory.write_text("{}")
        self.inventory.chmod(0o600)
        assessed = json.loads(source.assessment.read_text())
        assessed["ghost_inventory_sha256"] = replacement._digest(self.inventory)
        source.write(source.assessment, assessed)
        record = {
            "evidence": [
                {"name": "case", "path": str(source.case)},
                {"name": "ghost_ownership", "path": str(source.ownership)},
            ],
            "targets": [{"name": "state", "live": str(state)}],
        }
        (self.transaction / "transaction.json").write_text(json.dumps(record))
        (self.transaction / "transaction.json").chmod(0o600)
        self.package = root / "package.tar"
        self.package.write_bytes(b"synthetic package")
        self.package.chmod(0o600)
        self.package_digest = hashlib.sha256(self.package.read_bytes()).hexdigest()
        self.digest, data = static.archive()
        self.archive = root / "release.tar.gz"
        self.archive.write_bytes(data)
        self.archive.chmod(0o600)
        rendered = self.transaction / "rendered-site"
        rendered.mkdir(mode=0o700)
        (rendered / "receipt.json").write_text("{}")
        (rendered / "receipt.json").chmod(0o600)
        self.manifest = {
            "local_transaction_token": self.token,
            "local_transaction_sha256": "b" * 64,
            "case_sha256": replacement._digest(source.case),
            "ghost_ownership_sha256": replacement._digest(source.ownership),
            "assessment_sha256": replacement._digest(source.assessment),
            "ghost_backup_sha256": replacement._digest(source.backup),
        }
        patcher = patch.object(
            coordinator, "_local_evidence", side_effect=lambda *_: (self.manifest.copy(), {})
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(coordinator.renderer, "build", return_value=(self.archive, self.digest))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(
            coordinator.provenance, "verify_held_release", return_value={"events": 1, "snapshot_id": "e" * 64}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def install(self, transport):
        return coordinator.install_site(
            self.runner,
            self.transaction,
            self.package,
            self.package_digest,
            self.source.assessment,
            self.inventory,
            self.source.backup,
            self.archive,
            self.digest,
            transport,
        )

    def test_synthetic_case_reaches_ghost_guard_and_static_receiver(self):
        calls = []

        @contextmanager
        def held(*_args):
            calls.append("held")
            yield
            calls.append("rechecked")

        def transport(phase, evidence, stream):
            self.assertEqual(phase, "site-install")
            self.assertEqual(evidence["case_sha256"], self.manifest["case_sha256"])
            return remote.run_phase(phase, stream=stream, **evidence)

        with (
            patch.object(remote.exchange, "held_exchange", side_effect=held),
            patch.object(remote, "_static_receiver", return_value=static_fixtures.receive),
            patch.object(static_fixtures.receive, "reload_preview"),
            patch.dict("sys.modules", {"privacy_site_retire": static_fixtures.privacy}),
        ):
            result = self.install(transport)
        self.assertEqual(calls, ["held", "rechecked"])
        self.assertTrue(result["healthy"])
        self.assertEqual(result["sha256"], self.digest)
        self.assertTrue((self.static.root / "privacy-release.hold").is_file())
        receipt = self.transaction / "site-install.json"
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(receipt.read_text())["snapshot_id"], "e" * 64)

    def test_changed_case_or_assessment_cannot_reach_remote(self):
        calls = []
        self.manifest["assessment_sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "differs"):
            self.install(lambda *args: calls.append(args))
        self.assertEqual(calls, [])

    def test_installs_rendered_archive_instead_of_source_archive(self):
        digest, data = self.static.archive(body="clean replacement 2")
        rendered = self.transaction / "rendered-site/release.tar.gz"
        rendered.write_bytes(data)
        rendered.chmod(0o600)
        self.assertNotEqual(digest, self.digest)
        coordinator.renderer.build.return_value = (rendered, digest)

        def transport(_phase, _evidence, stream):
            header = json.loads(stream.readline())
            self.assertEqual(header["release_sha256"], digest)
            self.assertEqual(stream.read(), data)
            request = header["request"]
            return {
                "sha256": digest,
                "healthy": True,
                "files": 3,
                "privacy_case_sha256": wire.digest({key: sorted(value) for key, value in request.items()}),
                "privacy_site_sha256": "c" * 64,
            }

        self.install(transport)
        receipt = json.loads((self.transaction / "site-install.json").read_text())
        self.assertEqual(receipt["source_release_sha256"], self.digest)
        self.assertEqual(receipt["release_sha256"], digest)

    def prepare_retirement(self, *, matches=True):
        rendered = self.transaction / "rendered-site/release.tar.gz"
        rendered.write_bytes(self.archive.read_bytes())
        rendered.chmod(0o600)
        receipt = {
            "held": True,
            "case_sha256": self.manifest["case_sha256"],
            "snapshot_id": "e" * 64,
            "source_release_sha256": self.digest,
            "release_sha256": self.digest,
        }
        (rendered.parent / "receipt.json").write_text(json.dumps(receipt))
        coordinator.renderer.build.return_value = (rendered, self.digest)
        site = self.static.root / "site"
        if matches:
            (site / "index.html").write_text("fixture-private")
            (site / "event-snapshot.json").write_text(
                json.dumps(
                    {
                        "mode": "published",
                        "events": [
                            {"id": self.source.record, "synthetic": False},
                            {"id": self.static.other, "synthetic": False},
                        ],
                    }
                )
            )

        def transport(phase, binding, stream):
            return remote.run_phase(phase, stream=stream, **binding)

        self.install(transport)
        return transport

    @contextmanager
    def guarded_remote(self):
        @contextmanager
        def held(*_args):
            yield

        with (
            patch.object(remote.exchange, "held_exchange", side_effect=held),
            patch.object(remote, "_static_receiver", return_value=static_fixtures.receive),
            patch.object(static_fixtures.receive, "reload_preview"),
            patch.dict("sys.modules", {"privacy_site_retire": static_fixtures.privacy}),
        ):
            yield

    def retire(self, transport):
        return retirement.retire(
            self.runner,
            self.transaction,
            self.package,
            self.package_digest,
            self.source.assessment,
            transport,
        )

    def test_retirement_binds_local_and_ghost_holds_and_is_idempotent(self):
        with self.guarded_remote():
            transport = self.prepare_retirement()
            self.assertTrue(self.retire(transport)["retired"])
            self.assertTrue(self.retire(transport)["already_retired"])
        self.assertFalse((self.static.root / "site-before-autopilot").exists())
        self.assertTrue((self.static.root / "privacy-release.hold").is_file())
        for name in ("site-retirement-plan.json", "site-retirement.json"):
            self.assertEqual((self.transaction / name).stat().st_mode & 0o777, 0o600)

    def test_retirement_removes_the_held_source_even_without_a_literal_match(self):
        with self.guarded_remote():
            transport = self.prepare_retirement(matches=False)
            self.assertTrue(self.retire(transport)["retired"])
            self.assertTrue(self.retire(transport)["already_retired"])
        receipt = json.loads((self.transaction / "site-retirement.json").read_text())
        self.assertIs(receipt["backup_matches"], False)
        self.assertFalse((self.static.root / "site-before-autopilot").exists())

    def test_retirement_resumes_after_lost_reply(self):
        with self.guarded_remote():
            transport = self.prepare_retirement()

            def lost(phase, binding, stream):
                value = transport(phase, binding, stream)
                if phase == "site-retire":
                    raise OSError("lost response")
                return value

            with self.assertRaisesRegex(OSError, "lost response"):
                self.retire(lost)
            self.assertTrue((self.transaction / "site-retirement-plan.json").is_file())
            self.assertTrue(self.retire(transport)["already_retired"])

    def test_retirement_rejects_a_changed_remote_hold(self):
        with self.guarded_remote():
            transport = self.prepare_retirement()
            hold = self.static.root / "privacy-release.hold"
            marker = json.loads(hold.read_text())
            marker["case_sha256"] = "f" * 64
            hold.write_text(json.dumps(marker))
            with self.assertRaisesRegex(ValueError, "not held for this case"):
                self.retire(transport)
        self.assertTrue((self.static.root / "site-before-autopilot").exists())

    def test_retirement_rejects_a_changed_installed_site(self):
        with self.guarded_remote():
            transport = self.prepare_retirement()
            (self.static.root / "site/index.html").write_text("different but unrelated")
            with self.assertRaisesRegex(ValueError, "differs from its installation"):
                self.retire(transport)
        self.assertTrue((self.static.root / "site-before-autopilot").exists())

    def test_retirement_rejects_a_changed_source_rollback_even_if_it_still_matches(self):
        with self.guarded_remote():
            transport = self.prepare_retirement()
            backup = self.static.root / "site-before-autopilot/index.html"
            backup.write_text("fixture-private changed after installation")
            with self.assertRaisesRegex(ValueError, "rollback differs from the held source"):
                self.retire(transport)
        self.assertTrue(backup.is_file())

    def test_retirement_rechecks_the_rollback_after_assessment(self):
        with self.guarded_remote():
            transport = self.prepare_retirement()
            backup = self.static.root / "site-before-autopilot/index.html"

            def mutate(phase, binding, stream):
                result = transport(phase, binding, stream)
                if phase == "site-assess":
                    backup.write_text("fixture-private changed after assessment")
                return result

            with self.assertRaisesRegex(ValueError, "rollback changed"):
                self.retire(mutate)
        self.assertTrue(backup.is_file())

    def test_retirement_rejects_a_conflicting_prior_receipt_before_deleting(self):
        with self.guarded_remote():
            transport = self.prepare_retirement()
            prior = self.transaction / "site-retirement.json"
            prior.write_text('{"retired":true}')
            prior.chmod(0o600)
            with self.assertRaisesRegex(ValueError, "Different static retirement evidence"):
                self.retire(transport)
        self.assertTrue((self.static.root / "site-before-autopilot").exists())

    def test_retirement_checks_local_evidence_after_assessment(self):
        with self.guarded_remote():
            transport = self.prepare_retirement()

            def mutate(phase, binding, stream):
                result = transport(phase, binding, stream)
                if phase == "site-assess":
                    self.source.assessment.write_text(self.source.assessment.read_text() + " ")
                return result

            with self.assertRaisesRegex(ValueError, "evidence changed"):
                self.retire(mutate)
        self.assertTrue((self.static.root / "site-before-autopilot").exists())
        self.assertFalse((self.transaction / "site-retirement-plan.json").exists())

    def test_retirement_resumes_an_interrupted_remote_deletion(self):
        with self.guarded_remote():
            transport = self.prepare_retirement()

            def interrupted(_path):
                raise OSError("interrupted")

            interrupted.avoids_symlink_attacks = True
            with (
                patch.object(static_fixtures.privacy, "shutil", SimpleNamespace(rmtree=interrupted)),
                self.assertRaisesRegex(OSError, "interrupted"),
            ):
                self.retire(transport)
            self.assertTrue((self.static.root / "privacy-retire.json").exists())
            self.assertTrue((self.transaction / "site-retirement-plan.json").exists())
            self.assertTrue(self.retire(transport)["retired"])
        self.assertFalse((self.static.root / "site-privacy-retired").exists())

    def test_evidence_change_fails_closed(self):
        def change(_phase, _binding, stream):
            header = json.loads(stream.readline())
            self.source.assessment.write_text(self.source.assessment.read_text() + " ")
            request = header["request"]
            return {
                "sha256": self.digest,
                "healthy": True,
                "files": 3,
                "privacy_case_sha256": wire.digest({key: sorted(value) for key, value in request.items()}),
                "privacy_site_sha256": "c" * 64,
            }

        with self.assertRaisesRegex(ValueError, "evidence changed"):
            self.install(change)

    def test_invalid_site_receipt_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "invalid privacy installation receipt"):
            self.install(lambda *_: {"healthy": True})

    def test_unverified_provenance_never_reaches_remote(self):
        calls = []
        coordinator.provenance.verify_held_release.side_effect = ValueError("snapshot differs")
        with self.assertRaisesRegex(ValueError, "snapshot differs"):
            self.install(lambda *args: calls.append(args))
        self.assertEqual(calls, [])

    def test_site_receipt_is_private_idempotent_and_never_overwritten(self):
        value = {"version": 1, "held": True}
        coordinator._site_receipt(self.transaction, value)
        coordinator._site_receipt(self.transaction, value)
        path = self.transaction / "site-install.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(ValueError, "different privacy site receipt"):
            coordinator._site_receipt(self.transaction, {"version": 1, "held": False})
        with self.assertRaisesRegex(ValueError, "different privacy site receipt"):
            coordinator._site_receipt(self.transaction, {"version": 1, "held": 1})
        self.assertEqual(json.loads(path.read_text()), value)

    def test_conflicting_prior_receipt_never_reaches_remote(self):
        coordinator._site_receipt(self.transaction, {"version": 1, "held": True})
        calls = []
        with self.assertRaisesRegex(ValueError, "different privacy site receipt"):
            self.install(lambda *args: calls.append(args))
        self.assertEqual(calls, [])

    def test_evidence_changed_during_preflight_never_reaches_remote(self):
        original = coordinator.static_release.verify
        calls = []

        def change(*args):
            result = original(*args)
            self.source.assessment.write_text(self.source.assessment.read_text() + " ")
            return result

        with patch.object(coordinator.static_release, "verify", side_effect=change):
            with self.assertRaisesRegex(ValueError, "changed before"):
                self.install(lambda *args: calls.append(args))
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
