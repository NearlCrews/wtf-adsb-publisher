"""The exclusion policy, configuration, and held producer move together."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import test_stage_privacy_exclusion_transition as fixtures

from tools import install_privacy_exclusion_transition as install
from tools import install_privacy_local as local
from tools import privacy_ghost_coordinator as ghost
from tools import run_container_job as jobs
from wtf_adsb_publisher import wire


class ExclusionInstallTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ExclusionTransitionTests(
            "test_candidate_changes_only_the_binding_and_remains_held"
        )
        self.fixture.existing_policy = getattr(self, "existing_policy", False)
        self.fixture.with_archive = getattr(self, "with_archive", False)
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.runner = self.fixture.local.runner
        self.transaction = self.fixture.transaction
        self.bundle = self.fixture.bundle
        self.candidate = self.fixture.destination
        self.config = self.fixture.fixture.engine_config
        self.policy = self.config.parent / "aircraft-exclusions.json"
        record_path = self.transaction / "transaction.json"
        record = json.loads(record_path.read_text())
        self.runtime_signature = "fixture"

        def runtime(_runner, directory, *_args, capture=None, **_kwargs):
            evidence = {
                "engine_image": "sha256:" + "a" * 64,
                "publisher_image": "sha256:" + "b" * 64,
                "publisher_config": self.runtime_signature,
                "engine_config": local._file_digest(self.config),
                "compose_directory": str(directory),
                "viewer": {"command": ["serve"], "mounts": []},
            }
            if capture is not None:
                capture.update(evidence)
            return wire.digest(evidence)

        local._runtime_preflight.side_effect = runtime
        record["runtime_sha256"] = runtime(self.runner, Path(record["compose_directory"]))
        jobs.private_json(record_path, record)
        self.fixture.stage()
        self.transaction_before = record_path.read_bytes()

    def install(self):
        return install.install(self.runner, self.transaction, self.bundle, self.candidate)

    def check_held(self):
        self.assertTrue(local.resume(self.runner, self.transaction, verify_only=True)["held"])
        self.assertTrue(local.resume(self.runner, self.transaction)["held"])
        self.assertEqual((self.transaction / "transaction.json").read_bytes(), self.transaction_before)
        self.assertEqual(self.policy.read_bytes(), (self.bundle / "aircraft-exclusions.json").read_bytes())
        self.assertEqual(self.config.read_bytes(), (self.bundle / "receiver.toml").read_bytes())
        with closing(sqlite3.connect(self.fixture.fixture.source)) as db:
            self.assertEqual(
                db.execute("SELECT value FROM meta WHERE key='privacy_staging'").fetchone(), ("true",)
            )
        self.assertTrue((self.fixture.fixture.state / "privacy-cutover.hold").exists())
        self.assertTrue(self.fixture.local.publisher.hold.with_name("privacy-cutover.hold").exists())

    def test_installs_verified_policy_and_keeps_original_transaction_held(self):
        self.assertEqual(self.install(), {"held": True, "binding_changes": True})
        self.check_held()
        self.assertEqual(
            install.resume(self.runner, self.transaction), {"held": True, "binding_changes": True}
        )
        self.check_held()

    def test_resumes_after_each_interrupted_exchange(self):
        for point in ("policy", "config", "producer"):
            with self.subTest(point=point):
                case = type(self)("test_installs_verified_policy_and_keeps_original_transaction_held")
                case.setUp()
                try:
                    link, exchange = install.os.link, local._exchange
                    calls = 0

                    def stop_link(
                        source, destination, *, _link=link, _policy=case.policy, _point=point, **kwargs
                    ):
                        _link(source, destination, **kwargs)
                        if Path(destination) == _policy and _point == "policy":
                            raise RuntimeError("synthetic interruption")

                    def stop_exchange(left, right, _exchange=exchange, _point=point):
                        nonlocal calls
                        _exchange(left, right)
                        calls += 1
                        if _point == ("config" if calls == 1 else "producer"):
                            raise RuntimeError("synthetic interruption")

                    with (
                        patch.object(install.os, "link", side_effect=stop_link),
                        patch.object(local, "_exchange", side_effect=stop_exchange),
                        self.assertRaises(RuntimeError),
                    ):
                        case.install()
                    with self.assertRaisesRegex(ValueError, "requires recovery"):
                        local.resume(case.runner, case.transaction, verify_only=True)
                    self.assertTrue(install.resume(case.runner, case.transaction)["held"])
                    case.check_held()
                finally:
                    case.doCleanups()

    def test_changed_candidate_is_refused_before_creating_a_journal(self):
        with (self.candidate / "engine.sqlite3").open("ab") as stream:
            stream.write(b"changed")
        with self.assertRaisesRegex(ValueError, "differs from its inputs"):
            self.install()
        self.assertFalse((self.transaction / install.PLAN).exists())
        self.assertFalse(self.policy.exists())

    def test_config_mount_change_after_verification_is_refused(self):
        directory = self.fixture.fixture.root / "other-config"
        directory.mkdir(mode=0o700)
        replacement = directory / "receiver.toml"
        replacement.write_bytes(self.config.read_bytes())
        replacement.chmod(0o600)
        original = install.transition.verify

        def switch_mount(*args, **kwargs):
            result = original(*args, **kwargs)
            install.transition._engine_config.return_value = replacement
            return result

        with patch.object(install.transition, "verify", side_effect=switch_mount):
            with self.assertRaisesRegex(ValueError, "mount changed"):
                self.install()
        self.assertFalse((self.transaction / install.PLAN).exists())

    def test_config_mount_change_during_exchange_stops_recovery(self):
        directory = self.fixture.fixture.root / "other-config"
        directory.mkdir(mode=0o700)
        replacement = directory / "receiver.toml"
        replacement.write_bytes(self.config.read_bytes())
        replacement.chmod(0o600)
        exchange = local._exchange

        def switch_mount(left, right):
            exchange(left, right)
            install.transition._engine_config.return_value = replacement

        with patch.object(local, "_exchange", side_effect=switch_mount):
            with self.assertRaisesRegex(ValueError, "step changed"):
                self.install()
        with self.assertRaisesRegex(ValueError, "step changed"):
            install.resume(self.runner, self.transaction)
        install.transition._engine_config.return_value = self.config
        self.assertTrue(install.resume(self.runner, self.transaction)["held"])
        self.check_held()

    def test_missing_hold_refuses_transition(self):
        self.fixture.local.publisher.hold.with_name("privacy-cutover.hold").unlink()
        with self.assertRaisesRegex(ValueError, "hold is missing"):
            self.install()
        self.assertFalse((self.transaction / install.PLAN).exists())

    def test_older_local_transaction_is_not_used_for_a_new_transition(self):
        path = self.transaction / "transaction.json"
        record = json.loads(path.read_text())
        record["version"] = 2
        jobs.private_json(path, record)
        shutil.rmtree(self.candidate)
        self.fixture.stage()
        with self.assertRaisesRegex(ValueError, "version-three"):
            self.install()
        self.assertFalse((self.transaction / install.PLAN).exists())

    def test_missing_transition_quarantine_blocks_held_recovery(self):
        self.install()
        plan = json.loads((self.transaction / install.PLAN).read_text())
        Path(plan["steps"][2]["scratch"]).unlink()
        with self.assertRaisesRegex(ValueError, "target or quarantine changed"):
            local.resume(self.runner, self.transaction, verify_only=True)
        self.assertTrue((self.fixture.fixture.state / "privacy-cutover.hold").exists())

    def test_quarantined_journal_sidecar_prevents_installation(self):
        record = json.loads((self.transaction / "transaction.json").read_text())
        journal = Path(record["targets"][1]["scratch"])
        journal.with_name(journal.name + "-wal").touch(mode=0o600)
        with self.assertRaisesRegex(ValueError, "sidecars"):
            self.install()
        self.assertFalse((self.transaction / install.PLAN).exists())

    def test_journal_sidecar_after_installation_blocks_recovery(self):
        self.install()
        record = json.loads((self.transaction / "transaction.json").read_text())
        journal = Path(record["targets"][1]["scratch"])
        sidecar = journal.with_name(journal.name + "-wal")
        sidecar.touch(mode=0o600)
        with self.assertRaisesRegex(ValueError, "sidecars"):
            local.resume(self.runner, self.transaction, verify_only=True)
        sidecar.unlink()
        self.check_held()

    def test_lost_hold_during_exchange_stops_until_the_same_hold_is_restored(self):
        marker = self.fixture.local.publisher.hold.with_name("privacy-cutover.hold")
        marker_bytes = marker.read_bytes()
        exchange = local._exchange

        def remove_hold(left, right):
            exchange(left, right)
            marker.unlink()

        with patch.object(local, "_exchange", side_effect=remove_hold):
            with self.assertRaisesRegex(ValueError, "hold is missing"):
                self.install()
        with self.assertRaisesRegex(ValueError, "hold is missing"):
            install.resume(self.runner, self.transaction)
        marker.write_bytes(marker_bytes)
        marker.chmod(0o600)
        self.assertTrue(install.resume(self.runner, self.transaction)["held"])
        self.check_held()

    def test_changed_activation_hold_during_copy_stops_before_exchange(self):
        hold = self.fixture.local.publisher.hold
        original_hold = hold.read_bytes()
        copy_file = local._copy

        def change_hold(source, destination, kind):
            copy_file(source, destination, kind)
            hold.write_bytes(b"changed")

        with patch.object(local, "_copy", side_effect=change_hold):
            with self.assertRaisesRegex(ValueError, "activation hold changed"):
                self.install()
        self.assertFalse(self.policy.exists())
        hold.write_bytes(original_hold)
        self.assertTrue(install.resume(self.runner, self.transaction)["held"])
        self.check_held()

    def test_partial_scratch_copy_can_be_recreated_on_resume(self):
        def partial(_source, destination, _kind):
            destination.write_bytes(b"interrupted")
            destination.chmod(0o600)
            raise RuntimeError("synthetic interruption")

        with patch.object(local, "_copy", side_effect=partial), self.assertRaises(RuntimeError):
            self.install()
        with self.assertRaisesRegex(ValueError, "requires recovery"):
            local.resume(self.runner, self.transaction, verify_only=True)
        self.assertTrue(install.resume(self.runner, self.transaction)["held"])
        self.check_held()

    def test_resume_after_journal_publication_before_first_exchange(self):
        write = install._write_once

        def interrupt_after_journal(path, value):
            write(path, value)
            raise RuntimeError("synthetic interruption")

        with patch.object(install, "_write_once", side_effect=interrupt_after_journal):
            with self.assertRaises(RuntimeError):
                self.install()
        self.assertFalse(self.policy.exists())
        with self.assertRaisesRegex(ValueError, "requires recovery"):
            local.resume(self.runner, self.transaction, verify_only=True)
        self.assertTrue(install.resume(self.runner, self.transaction)["held"])
        self.check_held()

    def test_changed_plan_stops_progress_until_the_original_plan_is_restored(self):
        original = local._exchange
        plan_file = self.transaction / install.PLAN
        saved = []

        def change_plan(left, right):
            original(left, right)
            saved.append(plan_file.read_bytes())
            value = json.loads(saved[0])
            value["steps"][2]["scratch"] = str(self.fixture.fixture.root / "unexpected")
            jobs.private_json(plan_file, value)

        with patch.object(local, "_exchange", side_effect=change_plan):
            with self.assertRaisesRegex(ValueError, "step changed"):
                self.install()
        self.assertEqual(len(saved), 1)
        with self.assertRaisesRegex(ValueError, "step changed"):
            install.resume(self.runner, self.transaction)
        plan_file.write_bytes(saved[0])
        self.assertTrue(install.resume(self.runner, self.transaction)["held"])
        self.check_held()

    def test_runtime_change_during_exchange_stops_until_restored(self):
        exchange = local._exchange

        def change_runtime(left, right):
            exchange(left, right)
            self.runtime_signature = "changed"

        with patch.object(local, "_exchange", side_effect=change_runtime):
            with self.assertRaisesRegex(ValueError, "runtime changed"):
                self.install()
        with self.assertRaisesRegex(ValueError, "runtime changed"):
            install.resume(self.runner, self.transaction)
        self.runtime_signature = "fixture"
        self.assertTrue(install.resume(self.runner, self.transaction)["held"])
        self.check_held()

    def test_changed_source_during_exchange_stops_until_restored(self):
        exchange = local._exchange
        source = self.candidate / "engine.sqlite3"
        before = source.read_bytes()

        def change_source(left, right):
            exchange(left, right)
            with source.open("ab") as stream:
                stream.write(b"changed")

        with patch.object(local, "_exchange", side_effect=change_source):
            with self.assertRaisesRegex(ValueError, "step changed"):
                self.install()
        with self.assertRaisesRegex(ValueError, "step changed"):
            install.resume(self.runner, self.transaction)
        source.write_bytes(before)
        self.assertTrue(install.resume(self.runner, self.transaction)["held"])
        self.check_held()

    def test_resume_refuses_a_transaction_changed_while_acquiring_locks(self):
        def interrupt(*_args, **_kwargs):
            raise RuntimeError("synthetic interruption")

        with patch.object(local, "_copy", side_effect=interrupt), self.assertRaises(RuntimeError):
            self.install()
        record_path = self.transaction / "transaction.json"
        locks = local._locks

        def change_after_lock(*args, **kwargs):
            locks(*args, **kwargs)
            record = json.loads(record_path.read_text())
            record["runtime_sha256"] = "0" * 64
            jobs.private_json(record_path, record)

        with patch.object(local, "_locks", side_effect=change_after_lock):
            with self.assertRaisesRegex(ValueError, "changed while acquiring locks"):
                install.resume(self.runner, self.transaction)

    def test_existing_transaction_remains_valid_for_ghost_coordination(self):
        self.install()
        record = json.loads((self.transaction / "transaction.json").read_text())
        package = self.fixture.fixture.root / "package.tar"
        package.write_bytes(b"synthetic")
        package.chmod(0o600)
        manifest = {
            "local_transaction_token": record["token"],
            "local_transaction_sha256": local._file_digest(self.transaction / "transaction.json"),
            "case_sha256": next(item["sha256"] for item in record["evidence"] if item["name"] == "case"),
        }
        with patch.object(ghost.baseline, "inspect_package", return_value=manifest):
            result, _before = ghost._local_evidence(self.runner, self.transaction, package, "a" * 64)
        self.assertEqual(result, manifest)

    def test_real_engine_accepts_the_installed_binding_in_a_disposable_copy(self):
        root = Path(__file__).resolve().parents[1]
        configured = os.environ.get("WTF_ADSB_ENGINE_SOURCE")
        engine = Path(configured) if configured else root.parent / "wtf-adsb-engine/src"
        if not (engine / "wtf_adsb_engine/storage.py").is_file():
            if configured:
                self.fail("Configured engine source is unavailable")
            self.skipTest("A sibling engine checkout is required for this cross-project test")
        self.install()
        disposable_state = self.fixture.fixture.root / "disposable-runtime"
        disposable_state.mkdir(mode=0o700)
        disposable = disposable_state / "engine.sqlite3"
        shutil.copy2(self.fixture.fixture.source, disposable)
        with closing(sqlite3.connect(disposable)) as db, db:
            db.execute("DELETE FROM meta WHERE key='privacy_staging'")
        script = """import hashlib, json, sys
from pathlib import Path
from unittest.mock import patch
from wtf_adsb_engine import registry
from wtf_adsb_engine.builtins.collection import CollectionDetector
from wtf_adsb_engine.builtins.io import AircraftExclusions, FileOutput, JsonFormat
from wtf_adsb_engine.builtins.receiver import ReceiverService
from wtf_adsb_engine.runtime import Runtime
from wtf_adsb_engine.runtime import configuration
from wtf_adsb_engine.storage import Store
database, config, policy = map(Path, sys.argv[1:])
source = configuration(config)['pipelines'][0]['input']
store = Store(database, synthetic=True)
binding = {'binding': source, 'exclusions_sha256': hashlib.sha256(policy.read_bytes()).hexdigest()}
store.bind_configuration({'inputs/native': binding})
binding['exclusions_sha256'] = '0' * 64
try:
    store.bind_configuration({'inputs/native': binding})
except ValueError:
    pass
else:
    raise SystemExit('Changed policy binding was accepted')
candidate = database.parent / 'receiver.toml'
raw = config.read_text()
assert '"state_directory" = "/state"' in raw
candidate.write_text(raw.replace('"state_directory" = "/state"',
                                 '"state_directory" = ' + json.dumps(str(database.parent)), 1))
plugins = {('inputs', 'wtf_adsb.receiver_service'): ReceiverService,
           ('detectors', 'wtf_adsb.collection'): CollectionDetector,
           ('outputs', 'wtf_adsb.files'): FileOutput,
           ('formats', 'wtf_adsb.json'): JsonFormat}
def load(kind, name, options):
    return plugins[(kind, name)](options)
with patch.object(registry, 'load', side_effect=load), \\
     patch.object(AircraftExclusions, '_read', return_value=policy.read_bytes()), \\
     patch.object(ReceiverService, 'initialize', return_value=None):
    runtime = Runtime(candidate)
    with runtime.locked():
        exclusions = runtime.pipelines[0][1][1].input.exclusions
        actual = exclusions.apply({'aircraft': [{'hex': 'abc123'}, {'hex': 'def456'}]})
        assert actual['aircraft'] == [{'hex': 'def456'}]
"""
        result = subprocess.run(
            [sys.executable, "-c", script, str(disposable), str(self.config), str(self.policy)],
            env={**os.environ, "PYTHONPATH": str(engine)},
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.check_held()

    def test_transition_preserves_a_held_viewer_archive(self):
        case = type(self)("test_installs_verified_policy_and_keeps_original_transaction_held")
        case.with_archive = True
        case.setUp()
        try:
            record = json.loads((case.transaction / "transaction.json").read_text())
            archive = Path(record["targets"][5]["live"])
            before = archive.read_bytes()
            self.assertTrue(case.install()["held"])
            case.check_held()
            self.assertEqual(archive.read_bytes(), before)
        finally:
            case.doCleanups()

    def test_held_transition_refuses_a_reverted_configuration(self):
        self.install()
        plan = json.loads((self.transaction / install.PLAN).read_text())
        config = plan["steps"][1]
        local._exchange(Path(config["live"]), Path(config["scratch"]))
        changed = self.config.read_bytes()
        with self.assertRaisesRegex(ValueError, "Held exclusion transition changed"):
            install.resume(self.runner, self.transaction)
        self.assertEqual(self.config.read_bytes(), changed)

    def test_malformed_plan_fails_closed_without_mutating_the_targets(self):
        self.install()
        plan_path = self.transaction / install.PLAN
        original = json.loads(plan_path.read_text())
        before = self.config.read_bytes(), self.policy.read_bytes()
        for invalid in (None, [], {}, 3):
            with self.subTest(phase=invalid):
                jobs.private_json(plan_path, {**original, "phase": invalid})
                with self.assertRaisesRegex(ValueError, "Invalid exclusion transition journal"):
                    local.resume(self.runner, self.transaction, verify_only=True)
                self.assertEqual((self.config.read_bytes(), self.policy.read_bytes()), before)
        jobs.private_json(plan_path, original)
        self.check_held()

    def test_cli_errors_do_not_echo_private_paths(self):
        marker = "PRIVATE-SYNTHETIC-PATH"
        script = Path(install.__file__)
        result = subprocess.run(
            [
                sys.executable,
                str(script),
                "--jobs-config",
                "/missing/" + marker,
                "resume",
                "--transaction",
                "/missing",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Privacy exclusion installation failed", result.stderr)
        self.assertNotIn(marker, result.stderr)

    def test_policy_which_already_contains_the_address_reports_no_binding_change(self):
        case = type(self)("test_installs_verified_policy_and_keeps_original_transaction_held")
        case.existing_policy = "selected"
        case.setUp()
        try:
            self.assertEqual(case.install(), {"held": True, "binding_changes": False})
            case.check_held()
        finally:
            case.doCleanups()

    def test_unchanged_policy_and_config_do_not_create_quarantines(self):
        case = type(self)("test_installs_verified_policy_and_keeps_original_transaction_held")
        case.existing_policy = "selected_canonical"
        case.setUp()
        try:
            self.assertEqual(case.install(), {"held": True, "binding_changes": False})
            plan = json.loads((case.transaction / install.PLAN).read_text())
            for step in plan["steps"][:2]:
                self.assertEqual(step["before"], step["after"])
                self.assertFalse(Path(step["scratch"]).exists())
            case.check_held()
        finally:
            case.doCleanups()

    def test_existing_policy_is_preserved_and_each_exchange_can_resume(self):
        for interrupted in (1, 2, 3):
            with self.subTest(interrupted=interrupted):
                case = type(self)("test_installs_verified_policy_and_keeps_original_transaction_held")
                case.existing_policy = True
                case.setUp()
                try:
                    old_policy = case.policy.read_bytes()
                    exchange = local._exchange
                    calls = 0

                    def stop_exchange(left, right, _exchange=exchange, _at=interrupted):
                        nonlocal calls
                        _exchange(left, right)
                        calls += 1
                        if calls == _at:
                            raise RuntimeError("synthetic interruption")

                    with (
                        patch.object(local, "_exchange", side_effect=stop_exchange),
                        self.assertRaises(RuntimeError),
                    ):
                        case.install()
                    self.assertTrue(install.resume(case.runner, case.transaction)["held"])
                    case.check_held()
                    plan = json.loads((case.transaction / install.PLAN).read_text())
                    self.assertEqual(Path(plan["steps"][0]["scratch"]).read_bytes(), old_policy)
                finally:
                    case.doCleanups()


if __name__ == "__main__":
    unittest.main()
