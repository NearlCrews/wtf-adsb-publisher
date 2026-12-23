"""Exclusion candidates preserve the existing policy and cannot change live state."""

import copy
import fcntl
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from unittest.mock import patch

import test_privacy_journal as fixtures

from tools import stage_privacy_exclusions as exclusions
from wtf_adsb_publisher import public_events, wire


class ExclusionStagingTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PrivacyJournalTests(
            "test_stages_held_copies_and_preserves_unrelated_records_and_budgets"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        root = self.fixture.root
        self.config_dir = root / "config"
        self.config_dir.mkdir(mode=0o700)
        self.config = self.config_dir / "receiver.toml"
        self.policy = self.config_dir / "aircraft-exclusions.json"
        self.case_dir = root / "case"
        self.case_dir.mkdir(mode=0o700)
        self.case = self.case_dir / "case.json"
        self.scope = self.case_dir / "scope.json"
        self.output_parent = root / "exclusion-output"
        self.output_parent.mkdir(mode=0o700)
        self.destination = self.output_parent / "held"
        public_events.write_json_atomic(
            self.case,
            {"event_ids": [self.fixture.target], "terms": [fixtures.MARKER]},
            private=True,
        )
        public_events.write_json_atomic(
            self.scope,
            {"scope": "all_history_for_addresses", "addresses": [fixtures.ADDRESS]},
            private=True,
        )
        self.value = {
            "version": 1,
            "state_directory": "/state",
            "source_instance": "fixture",
            "pipelines": [
                {
                    "name": fixtures.PIPELINE,
                    "input": {
                        "plugin": "wtf_adsb.receiver_service",
                        "options": {
                            "url": "http://example.invalid/aircraft.json",
                            "poll_seconds": 10,
                            "fleet_reference_file": "fleet.json",
                        },
                    },
                    "detectors": [{"plugin": "wtf_adsb.collection"}],
                }
            ],
            "outputs": [{"name": "files", "plugin": "wtf_adsb.files", "options": {"directory": "/feed"}}],
            "synthetic": True,
        }
        self.write_config()
        self.bind()

    def write_config(self):
        self.config.write_bytes(exclusions._config_bytes(self.value))
        self.config.chmod(0o600)

    def bind(self, *, policy=None):
        source = exclusions._normal_binding(self.value["pipelines"][0]["input"])
        if policy is not None:
            source = {"binding": source, "exclusions_sha256": hashlib.sha256(policy).hexdigest()}
        with closing(sqlite3.connect(self.fixture.source)) as database, database:
            database.execute(
                "INSERT OR REPLACE INTO bindings VALUES (?,?)", ("inputs/native", wire.digest(source))
            )

    def stage(self):
        return exclusions.stage(self.fixture.source, self.config, self.case, self.scope, self.destination)

    def read_result(self):
        return (
            json.loads((self.destination / "receipt.json").read_text()),
            json.loads((self.destination / "aircraft-exclusions.json").read_text()),
            __import__("tomllib").loads((self.destination / "receiver.toml").read_text()),
        )

    def test_new_policy_is_bound_to_the_stopped_input_and_private(self):
        before_config = self.config.read_bytes()
        before_producer = self.fixture.source.read_bytes()
        self.assertEqual(self.stage(), {"held": True, "addresses": 1, "added": 1})
        receipt, policy, config = self.read_result()
        expected = copy.deepcopy(self.value)
        expected["pipelines"][0]["input"]["options"]["aircraft_exclusions_file"] = exclusions.DEFAULT_POLICY
        self.assertEqual(config, expected)
        self.assertEqual(policy, {"addresses": [fixtures.ADDRESS]})
        self.assertIsNone(receipt["source_policy_sha256"])
        self.assertEqual(
            receipt["old_binding_sha256"],
            wire.digest(exclusions._normal_binding(self.value["pipelines"][0]["input"])),
        )
        self.assertEqual(
            receipt["new_binding_sha256"],
            wire.digest(
                {
                    "binding": exclusions._normal_binding(expected["pipelines"][0]["input"]),
                    "exclusions_sha256": receipt["policy_sha256"],
                }
            ),
        )
        self.assertEqual(self.config.read_bytes(), before_config)
        self.assertEqual(self.fixture.source.read_bytes(), before_producer)
        self.assertFalse(self.policy.exists())
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o700)
        for path in self.destination.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_verifies_the_complete_held_bundle_against_current_inputs(self):
        self.stage()
        saved = {path.name: path.read_bytes() for path in self.destination.iterdir()}
        receipt = exclusions.verify(self.fixture.source, self.config, self.case, self.scope, self.destination)
        self.assertTrue(receipt["held"])
        self.assertEqual(saved, {path.name: path.read_bytes() for path in self.destination.iterdir()})
        self.assertFalse(list(self.output_parent.glob(".privacy-exclusion-check-*")))

    def test_verification_rejects_a_changed_candidate_or_case_scope(self):
        self.stage()
        policy = self.destination / "aircraft-exclusions.json"
        original = policy.read_bytes()
        policy.write_bytes(b'{"addresses":["fedcba"]}\n')
        with self.assertRaisesRegex(ValueError, "bundle differs"):
            exclusions.verify(self.fixture.source, self.config, self.case, self.scope, self.destination)
        policy.write_bytes(original)
        public_events.write_json_atomic(
            self.scope,
            {"scope": "all_history_for_addresses", "addresses": [fixtures.OTHER]},
            private=True,
        )
        with self.assertRaisesRegex(ValueError, "bundle differs"):
            exclusions.verify(self.fixture.source, self.config, self.case, self.scope, self.destination)

    def test_verification_refuses_extra_or_insecure_bundle_files(self):
        self.stage()
        extra = self.destination / "unexpected"
        extra.write_text("private")
        extra.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "bundle inventory"):
            exclusions.verify(self.fixture.source, self.config, self.case, self.scope, self.destination)
        extra.unlink()
        (self.destination / "receipt.json").chmod(0o644)
        with self.assertRaises(ValueError):
            exclusions.verify(self.fixture.source, self.config, self.case, self.scope, self.destination)

    def test_verification_rejects_a_policy_hard_linked_to_the_bundle(self):
        old = b'{"addresses":["abc123"]}\n'
        self.policy.write_bytes(old)
        self.policy.chmod(0o600)
        self.value["pipelines"][0]["input"]["options"]["aircraft_exclusions_file"] = exclusions.DEFAULT_POLICY
        self.write_config()
        self.bind(policy=old)
        self.stage()
        self.policy.unlink()
        os.link(self.destination / "aircraft-exclusions.json", self.policy)
        with self.assertRaisesRegex(ValueError, "inputs must be distinct"):
            exclusions.verify(self.fixture.source, self.config, self.case, self.scope, self.destination)

    def test_verification_rechecks_source_after_regeneration(self):
        self.stage()
        original = exclusions.stage

        def change(*args):
            result = original(*args)
            self.config.write_bytes(self.config.read_bytes() + b"\n")
            return result

        with patch.object(exclusions, "stage", side_effect=change):
            with self.assertRaisesRegex(ValueError, "source changed"):
                exclusions.verify(self.fixture.source, self.config, self.case, self.scope, self.destination)

    def test_verification_rejects_a_bundle_file_replaced_by_a_symlink(self):
        self.stage()
        original = exclusions.stage

        def change(*args):
            result = original(*args)
            policy = self.destination / "aircraft-exclusions.json"
            moved = self.output_parent / "moved-policy"
            policy.rename(moved)
            policy.symlink_to(moved)
            return result

        with patch.object(exclusions, "stage", side_effect=change):
            with self.assertRaisesRegex(ValueError, "symbolic links"):
                exclusions.verify(self.fixture.source, self.config, self.case, self.scope, self.destination)

    def test_cli_can_verify_a_bundle_without_printing_case_data(self):
        self.stage()
        result = subprocess.run(
            [
                sys.executable,
                exclusions.__file__,
                "--producer",
                str(self.fixture.source),
                "--config",
                str(self.config),
                "--case",
                str(self.case),
                "--scope",
                str(self.scope),
                "--verify-bundle",
                str(self.destination),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout), {"held": True, "addresses": 1, "added": 1, "binding_changes": True}
        )
        self.assertNotIn(fixtures.ADDRESS, result.stdout)
        self.assertNotIn(fixtures.MARKER, result.stdout)

    def test_existing_exclusions_are_preserved_and_normalized(self):
        old = b'{"addresses":["DEF456","~112233"]}\n'
        self.policy.write_bytes(old)
        self.policy.chmod(0o600)
        self.value["pipelines"][0]["input"]["options"]["aircraft_exclusions_file"] = (
            "aircraft-exclusions.json"
        )
        self.write_config()
        self.bind(policy=old)
        self.assertEqual(self.stage(), {"held": True, "addresses": 3, "added": 1})
        receipt, policy, config = self.read_result()
        self.assertEqual(policy["addresses"], [fixtures.ADDRESS, "def456", "~112233"])
        self.assertEqual(receipt["source_policy_sha256"], hashlib.sha256(old).hexdigest())
        self.assertEqual(receipt["policy_path"], exclusions.DEFAULT_POLICY)
        self.assertEqual(config, self.value)
        self.assertEqual(self.policy.read_bytes(), old)

    def test_existing_policy_bytes_and_binding_stay_unchanged_when_already_excluded(self):
        old = b'{ "addresses" : ["ABC123"] }\n'
        self.policy.write_bytes(old)
        self.policy.chmod(0o600)
        self.value["pipelines"][0]["input"]["options"]["aircraft_exclusions_file"] = exclusions.DEFAULT_POLICY
        self.write_config()
        self.bind(policy=old)
        self.assertEqual(self.stage(), {"held": True, "addresses": 1, "added": 0})
        receipt, _, _ = self.read_result()
        self.assertEqual((self.destination / "aircraft-exclusions.json").read_bytes(), old)
        self.assertEqual(receipt["old_binding_sha256"], receipt["new_binding_sha256"])

    def test_refuses_changed_input_binding_and_an_unconfigured_policy_file(self):
        self.value["pipelines"][0]["input"]["options"]["poll_seconds"] = 11
        self.write_config()
        with self.assertRaisesRegex(ValueError, "binding differs"):
            self.stage()
        self.assertFalse(self.destination.exists())
        self.bind()
        self.policy.write_text('{"addresses":["def456"]}')
        self.policy.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "unconfigured exclusion policy"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_cli_reports_the_reason_without_case_contents(self):
        self.value["pipelines"][0]["input"]["options"]["poll_seconds"] = 11
        self.write_config()
        script = exclusions.__file__
        result = subprocess.run(
            [
                sys.executable,
                script,
                "--producer",
                str(self.fixture.source),
                "--config",
                str(self.config),
                "--case",
                str(self.case),
                "--scope",
                str(self.scope),
                "--destination",
                str(self.destination),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("binding differs", result.stderr)
        self.assertNotIn(fixtures.ADDRESS, result.stderr)
        self.assertNotIn(fixtures.MARKER, result.stderr)

    def test_refuses_a_changed_source_and_a_locked_engine(self):
        with (self.fixture.source.parent / "engine.lock").open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(ValueError, "producer state is in use"):
                self.stage()
        original = exclusions._config_bytes

        def change(value):
            result = original(value)
            self.config.write_bytes(self.config.read_bytes() + b"\n")
            return result

        with patch.object(exclusions, "_config_bytes", side_effect=change):
            with self.assertRaisesRegex(ValueError, "source changed"):
                self.stage()
        self.assertFalse(self.destination.exists())

    def test_rejects_invalid_policy_scope_and_unsafe_paths(self):
        options = self.value["pipelines"][0]["input"]["options"]
        options["aircraft_exclusions_file"] = "/outside/policy.json"
        self.write_config()
        with self.assertRaisesRegex(ValueError, "inside /config"):
            self.stage()
        options["aircraft_exclusions_file"] = exclusions.DEFAULT_POLICY
        self.write_config()
        self.policy.write_text('{"addresses":["ABC123","abc123"]}')
        self.policy.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "duplicate addresses"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_rejects_reused_input_files(self):
        with self.assertRaisesRegex(ValueError, "inputs must be distinct"):
            exclusions.stage(self.fixture.source, self.config, self.case, self.case, self.destination)
        self.assertFalse(self.destination.exists())

    def test_refuses_an_existing_policy_that_changes_during_staging(self):
        old = b'{"addresses":["def456"]}\n'
        self.policy.write_bytes(old)
        self.policy.chmod(0o600)
        self.value["pipelines"][0]["input"]["options"]["aircraft_exclusions_file"] = exclusions.DEFAULT_POLICY
        self.write_config()
        self.bind(policy=old)
        original = exclusions._config_bytes

        def change(value):
            result = original(value)
            self.policy.write_bytes(b'{"addresses":["fedcba"]}\n')
            return result

        with patch.object(exclusions, "_config_bytes", side_effect=change):
            with self.assertRaisesRegex(ValueError, "source changed"):
                self.stage()
        self.assertFalse(self.destination.exists())

    def test_refuses_a_policy_union_above_the_engine_limit(self):
        old = wire.canonical({"addresses": [f"{number:06x}" for number in range(1000)]}) + b"\n"
        self.policy.write_bytes(old)
        self.policy.chmod(0o600)
        self.value["pipelines"][0]["input"]["options"]["aircraft_exclusions_file"] = exclusions.DEFAULT_POLICY
        self.write_config()
        self.bind(policy=old)
        with self.assertRaisesRegex(ValueError, "exceed its address limit"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_refuses_a_case_that_is_not_in_the_stopped_producer(self):
        public_events.write_json_atomic(
            self.case,
            {"event_ids": ["11111111-1111-4111-8111-111111111111"], "terms": [fixtures.MARKER]},
            private=True,
        )
        with self.assertRaisesRegex(ValueError, "selected event must exist"):
            self.stage()
        self.assertFalse(self.destination.exists())

    def test_toml_round_trip_supports_unicode_and_rejects_unhandled_values(self):
        value = {"emoji": "Aircraft ✈️", "numeric": [1, 1.5, True], "table": {"quoted key": "line\nnext"}}
        self.assertEqual(__import__("tomllib").loads(exclusions._config_bytes(value).decode()), value)
        with self.assertRaisesRegex(ValueError, "unsupported TOML value"):
            exclusions._config_bytes({"number": float("nan")})


if __name__ == "__main__":
    unittest.main()
