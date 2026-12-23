"""A policy binding candidate remains inside the verified held transaction."""

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from collections import Counter
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import test_install_privacy_local as local_fixtures
import test_privacy_journal as journal_fixtures

from tools import stage_privacy_exclusion_transition as transition
from tools import stage_privacy_exclusions as exclusions
from tools import stage_privacy_producer as producer
from wtf_adsb_publisher import wire

REAL_ENGINE_CONFIG = transition._engine_config


class ExclusionTransitionTests(unittest.TestCase):
    def setUp(self):
        original_setup = journal_fixtures.PrivacyJournalTests.setUp

        def with_binding(fixture):
            original_setup(fixture)
            directory = fixture.root / "engine-config"
            directory.mkdir(mode=0o700)
            fixture.engine_config = directory / "receiver.toml"
            config = {
                "version": 1,
                "state_directory": "/state",
                "source_instance": "fixture",
                "pipelines": [
                    {
                        "name": journal_fixtures.PIPELINE,
                        "input": {
                            "plugin": "wtf_adsb.receiver_service",
                            "options": {"url": "http://example.invalid/aircraft.json", "poll_seconds": 10},
                        },
                        "detectors": [{"plugin": "wtf_adsb.collection"}],
                    }
                ],
                "outputs": [{"name": "files", "plugin": "wtf_adsb.files", "options": {"directory": "/feed"}}],
                "synthetic": True,
            }
            old_policy = None
            if getattr(self, "existing_policy", False):
                address = (
                    journal_fixtures.ADDRESS
                    if self.existing_policy in {"selected", "selected_canonical"}
                    else "fedcba"
                )
                old_policy = wire.canonical({"addresses": [address]}) + b"\n"
                path = directory / "aircraft-exclusions.json"
                path.write_bytes(old_policy)
                path.chmod(0o600)
                config["pipelines"][0]["input"]["options"]["aircraft_exclusions_file"] = (
                    exclusions.DEFAULT_POLICY
                )
            raw_config = exclusions._config_bytes(config)
            if old_policy is not None and self.existing_policy != "selected_canonical":
                raw_config += b"\n# Existing operator comment.\n"
            fixture.engine_config.write_bytes(raw_config)
            fixture.engine_config.chmod(0o600)
            binding = exclusions._normal_binding(config["pipelines"][0]["input"])
            if old_policy is not None:
                binding = {"binding": binding, "exclusions_sha256": hashlib.sha256(old_policy).hexdigest()}
            binding = wire.digest(binding)
            with closing(sqlite3.connect(fixture.source)) as database, database:
                database.execute("INSERT INTO bindings VALUES (?,?)", ("inputs/native", binding))
            fixture.staged_producer.unlink()
            fixture.stage_producer()

        self.local = local_fixtures.PrivacyLocalInstallTests(
            "test_installs_held_components_and_preserves_originals_in_quarantine"
        )
        self.addCleanup(self.local.doCleanups)
        with patch.object(journal_fixtures.PrivacyJournalTests, "setUp", with_binding):
            self.local.setUp()
        self.fixture = self.local.fixture
        self.bundle_parent = self.fixture.root / "exclusion-staging"
        self.bundle_parent.mkdir(mode=0o700)
        self.bundle = self.bundle_parent / "held"
        exclusions.stage(
            self.fixture.source, self.fixture.engine_config, self.local.case, self.local.scope, self.bundle
        )
        options = {}
        if getattr(self, "with_archive", False):
            archive, archive_stage = self.local.archive_fixture()
            options = {"archive": archive, "archive_stage": archive_stage}
        self.transaction = Path(self.local.install(**options)["transaction"])
        self.output_parent = self.fixture.root / "transition-output"
        self.output_parent.mkdir(mode=0o700)
        self.destination = self.output_parent / "held"
        config_patch = patch.object(transition, "_engine_config", return_value=self.fixture.engine_config)
        config_patch.start()
        self.addCleanup(config_patch.stop)

    def stage(self):
        return transition.stage(self.local.runner, self.transaction, self.bundle, self.destination)

    def test_candidate_changes_only_the_binding_and_remains_held(self):
        record = json.loads((self.transaction / "transaction.json").read_text())
        held = self.fixture.source
        original = Path(record["targets"][0]["scratch"])
        held_before, original_before = held.read_bytes(), original.read_bytes()
        self.assertEqual(self.stage(), {"held": True, "binding_changes": True})
        candidate = self.destination / "engine.sqlite3"
        receipt = json.loads((self.destination / "receipt.json").read_text())
        policy = json.loads((self.bundle / "receipt.json").read_text())
        with closing(sqlite3.connect(candidate)) as database, closing(sqlite3.connect(held)) as previous:
            self.assertEqual(database.execute("PRAGMA quick_check").fetchall(), [("ok",)])
            self.assertEqual(
                database.execute("SELECT value FROM meta WHERE key='privacy_staging'").fetchone(), ("true",)
            )
            self.assertEqual(
                database.execute("SELECT fingerprint FROM bindings WHERE name='inputs/native'").fetchone(),
                (policy["new_binding_sha256"],),
            )
            self.assertIsNone(
                database.execute("SELECT 1 FROM records WHERE event_id=?", (self.fixture.target,)).fetchone()
            )
            self.assertIsNotNone(
                database.execute("SELECT 1 FROM records WHERE event_id=?", (self.fixture.other,)).fetchone()
            )
            for table in producer.TABLES:
                query = f'SELECT * FROM "{table}"'
                if table == "bindings":
                    query += " WHERE name != 'inputs/native'"
                with self.subTest(table=table):
                    self.assertEqual(Counter(database.execute(query)), Counter(previous.execute(query)))
        self.assertEqual(receipt["old_binding_sha256"], policy["old_binding_sha256"])
        self.assertEqual(receipt["new_binding_sha256"], policy["new_binding_sha256"])
        self.assertEqual(held.read_bytes(), held_before)
        self.assertEqual(original.read_bytes(), original_before)
        self.assertTrue((self.fixture.state / "privacy-cutover.hold").is_file())
        self.assertTrue(self.local.publisher.hold.with_name("privacy-cutover.hold").is_file())
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o700)
        for item in self.destination.iterdir():
            self.assertEqual(item.stat().st_mode & 0o777, 0o600)

    def test_changed_bundle_or_scope_cannot_produce_a_candidate(self):
        policy = self.bundle / "aircraft-exclusions.json"
        policy.write_text('{"addresses":["fedcba"]}\n')
        with self.assertRaisesRegex(ValueError, "bundle differs"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_verification_regenerates_the_candidate_without_changing_held_inputs(self):
        self.stage()
        paths = [self.fixture.source, self.transaction / "transaction.json", *self.destination.iterdir()]
        before = {path: path.read_bytes() for path in paths}
        receipt = transition.verify(self.local.runner, self.transaction, self.bundle, self.destination)
        self.assertEqual(receipt, json.loads((self.destination / "receipt.json").read_text()))
        self.assertEqual(before, {path: path.read_bytes() for path in paths})
        self.assertTrue(receipt["held"])

    def test_verification_rejects_changed_candidate_even_with_updated_receipt(self):
        self.stage()
        candidate = self.destination / "engine.sqlite3"
        with closing(sqlite3.connect(candidate)) as db, db:
            db.execute("DELETE FROM records WHERE event_id=?", (self.fixture.other,))
        path = self.destination / "receipt.json"
        receipt = json.loads(path.read_text())
        receipt["producer_sha256"] = transition.replacement._digest(candidate)
        path.write_bytes(wire.canonical(receipt) + b"\n")
        with self.assertRaisesRegex(ValueError, "differs from its inputs"):
            transition.verify(self.local.runner, self.transaction, self.bundle, self.destination)

    def test_verification_rejects_unexpected_files_and_changed_inputs(self):
        self.stage()
        unexpected = self.destination / "unexpected"
        unexpected.write_text("unexpected")
        with self.assertRaisesRegex(ValueError, "inventory"):
            transition.verify(self.local.runner, self.transaction, self.bundle, self.destination)
        unexpected.unlink()
        original = transition.stage

        def change_after_regeneration(*args, **kwargs):
            result = original(*args, **kwargs)
            with (self.destination / "engine.sqlite3").open("ab") as stream:
                stream.write(b"changed")
            return result

        with patch.object(transition, "stage", side_effect=change_after_regeneration):
            with self.assertRaisesRegex(ValueError, "differs from its inputs"):
                transition.verify(self.local.runner, self.transaction, self.bundle, self.destination)

    def test_verification_rejects_hard_linked_inputs(self):
        self.stage()
        receipt = self.destination / "receipt.json"
        receipt.unlink()
        os.link(self.bundle / "receipt.json", receipt)
        with self.assertRaisesRegex(ValueError, "inputs must be distinct"):
            transition.verify(self.local.runner, self.transaction, self.bundle, self.destination)

    def test_verification_rechecks_the_local_hold(self):
        self.stage()
        self.local.publisher.hold.with_name("privacy-cutover.hold").unlink()
        with self.assertRaisesRegex(ValueError, "hold is missing"):
            transition.verify(self.local.runner, self.transaction, self.bundle, self.destination)

    def test_missing_local_hold_cannot_produce_a_candidate(self):
        self.local.publisher.hold.with_name("privacy-cutover.hold").unlink()
        with self.assertRaisesRegex(ValueError, "hold is missing"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_changed_held_producer_cannot_produce_a_candidate(self):
        with closing(sqlite3.connect(self.fixture.source)) as database, database:
            database.execute("UPDATE bindings SET fingerprint=? WHERE name='inputs/native'", ("a" * 64,))
        with self.assertRaises(ValueError):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_corrupted_copy_fails_before_binding_update(self):
        original = transition._copy

        def corrupt(source, destination, signature):
            original(source, destination, signature)
            with closing(sqlite3.connect(destination)) as database, database:
                database.execute("DELETE FROM bindings WHERE name='inputs/native'")

        with patch.object(transition, "_copy", side_effect=corrupt):
            with self.assertRaisesRegex(ValueError, "Copied held producer differs"):
                self.stage()
        self.assertFalse(self.destination.exists())

    def test_changed_configuration_during_copy_fails_closed(self):
        original = transition._copy

        def change(source, destination, signature):
            original(source, destination, signature)
            self.fixture.engine_config.write_bytes(self.fixture.engine_config.read_bytes() + b"\n")

        with patch.object(transition, "_copy", side_effect=change):
            with self.assertRaisesRegex(ValueError, "input changed"):
                self.stage()
        self.assertFalse(self.destination.exists())

    def test_changed_candidate_before_publication_fails_closed(self):
        original = transition.local.resume
        calls = 0

        def change(*args, **kwargs):
            nonlocal calls
            result = original(*args, **kwargs)
            calls += 1
            if calls == 2:
                workspace = next(self.output_parent.glob(".privacy-transition-*"))
                with (workspace / "held/engine.sqlite3").open("ab") as candidate:
                    candidate.write(b"changed")
            return result

        with patch.object(transition.local, "resume", side_effect=change):
            with self.assertRaisesRegex(ValueError, "changed before publication"):
                self.stage()
        self.assertFalse(self.destination.exists())

    def test_extra_candidate_file_before_publication_fails_closed(self):
        original = transition.local.resume
        calls = 0

        def change(*args, **kwargs):
            nonlocal calls
            result = original(*args, **kwargs)
            calls += 1
            if calls == 2:
                workspace = next(self.output_parent.glob(".privacy-transition-*"))
                (workspace / "held/unexpected").write_text("unexpected")
            return result

        with patch.object(transition.local, "resume", side_effect=change):
            with self.assertRaisesRegex(ValueError, "inventory changed"):
                self.stage()
        self.assertFalse(self.destination.exists())

    def test_configuration_mount_must_be_an_unambiguous_private_bind(self):
        mount = {"type": "bind", "target": "/config", "source": str(self.fixture.engine_config.parent)}
        output = json.dumps({"services": {"engine": {"volumes": [mount]}}}).encode()
        with patch.object(transition.local, "_command", return_value=output):
            self.assertEqual(
                REAL_ENGINE_CONFIG({"compose_directory": str(self.fixture.root)}),
                self.fixture.engine_config,
            )
        duplicate = json.dumps({"services": {"engine": {"volumes": [mount, mount]}}}).encode()
        with patch.object(transition.local, "_command", return_value=duplicate):
            with self.assertRaisesRegex(ValueError, "mount is invalid"):
                REAL_ENGINE_CONFIG({"compose_directory": str(self.fixture.root)})

    def test_cli_hides_failed_command_details(self):
        arguments = [
            "stage_privacy_exclusion_transition.py",
            "--jobs-config",
            "/private/jobs.json",
            "--transaction",
            "/private/transaction",
            "--bundle",
            "/private/bundle",
            "--destination",
            "/private/output",
        ]
        error = subprocess.CalledProcessError(1, ["sensitive-command-argument"])
        output = io.StringIO()
        with (
            patch.object(sys, "argv", arguments),
            patch.object(sys, "stderr", output),
            patch.object(transition.jobs, "load_config", return_value={}),
            patch.object(transition.jobs, "Runner", return_value=object()),
            patch.object(transition, "stage", side_effect=error),
        ):
            self.assertEqual(transition.main(), 1)
        self.assertIn("CalledProcessError", output.getvalue())
        self.assertNotIn("sensitive-command-argument", output.getvalue())

    def test_cli_can_verify_an_existing_candidate(self):
        arguments = [
            "stage_privacy_exclusion_transition.py",
            "--jobs-config",
            "/private/jobs.json",
            "--transaction",
            "/private/transaction",
            "--bundle",
            "/private/bundle",
            "--verify-candidate",
            "/private/candidate",
        ]
        output = io.StringIO()
        receipt = {"old_binding_sha256": "a" * 64, "new_binding_sha256": "b" * 64}
        with (
            patch.object(sys, "argv", arguments),
            patch.object(sys, "stdout", output),
            patch.object(transition.jobs, "load_config", return_value={}),
            patch.object(transition.jobs, "Runner", return_value=object()),
            patch.object(transition, "verify", return_value=receipt) as verify,
        ):
            self.assertEqual(transition.main(), 0)
        self.assertTrue(verify.called)
        self.assertEqual(json.loads(output.getvalue()), {"held": True, "binding_changes": True})


if __name__ == "__main__":
    unittest.main()
