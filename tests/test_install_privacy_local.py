"""Local privacy cutover holds writers and resumes atomic swaps after interruption."""

import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_privacy_journal as journal_tests
import test_privacy_publisher as publisher_tests

from tools import install_privacy_local as install
from tools import stage_privacy_archive
from wtf_adsb_publisher import cli, public_events, wire

RUNTIME_PREFLIGHT = install._runtime_preflight


class FakeRunner:
    def __init__(self, fixture):
        self.directory = fixture.root / "jobs"
        self.directory.mkdir(mode=0o700)
        self.config = {
            "activation_hold": str(fixture.hold),
            "publisher_state_directory": str(fixture.state),
            "budget_database": str(fixture.budget),
        }

    def drain(self):
        if not Path(self.config["activation_hold"]).is_file():
            raise ValueError("fixture hold missing")

    def application_locks(self):
        state = Path(self.config["publisher_state_directory"])
        return {
            "writer": state / "writer/status.json.lock",
            "weekly": state / "weekly/status.json.lock",
            "ledger": state / "ledger.json.lock",
            "ai": state / "budget.ai.lock",
        }


class ViewerRuntimeTests(unittest.TestCase):
    def test_refuses_ambiguous_or_invalid_mounts(self):
        bind = {"target": "/archive", "type": "bind", "source": "/private/archive", "read_only": True}
        for value in (
            None,
            {"command": "serve", "volumes": []},
            {"command": ["serve"], "volumes": [bind, bind]},
            {"command": ["serve"], "volumes": [{**bind, "source": "relative"}]},
            {"command": ["serve"], "volumes": [{**bind, "read_only": 1}]},
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                install._viewer_runtime(value)

    def test_archive_requires_an_unambiguous_read_only_bind_mount(self):
        mount = {"target": "/archive", "type": "bind", "source": "/private/archive", "read_only": True}
        self.assertEqual(
            install._viewer_archive(
                install._viewer_runtime({"command": ["serve", "--archive=/archive/a.db"], "volumes": [mount]})
            ),
            Path("/private/archive/a.db"),
        )
        for command, volumes in (
            (["serve", "--archive", "/archive/a.db", "--archive=/archive/b.db"], [mount]),
            (["serve", "--arch=/archive/a.db"], [mount]),
            (["serve", "--config", "/config/receiver.toml", "--config=/other.toml"], [mount]),
            (["serve", "--archive", "relative"], [mount]),
            (["serve", "--archive", "/archive/a.db"], [{**mount, "read_only": False}]),
            (["serve", "--archive", "/archive/a.db"], []),
        ):
            with self.subTest(command=command, volumes=volumes), self.assertRaises(ValueError):
                install._viewer_archive(install._viewer_runtime({"command": command, "volumes": volumes}))


class PrivacyLocalInstallTests(unittest.TestCase):
    def setUp(self):
        self.publisher = publisher_tests.PublisherPrivacyTests(
            "test_bundle_preserves_unrelated_history_and_budget_and_holds_every_reader"
        )
        self.publisher.setUp()
        self.addCleanup(self.publisher.doCleanups)
        self.publisher.stage()
        self.fixture = self.publisher.ledger_fixture.fixture
        self.fixture.stage()
        self.fixture.feed.chmod(0o700)
        for path in self.fixture.feed.rglob("*"):
            path.chmod(0o700 if path.is_dir() else 0o600)
        self.runner = FakeRunner(self.publisher)
        self.root = self.fixture.root
        guard = patch.object(install, "_runtime_preflight", return_value="a" * 64)
        guard.start()
        self.addCleanup(guard.stop)
        case_dir = self.root / "case-files"
        case_dir.mkdir(mode=0o700)
        self.case, self.scope = case_dir / "case.json", case_dir / "scope.json"
        public_events.write_json_atomic(
            self.case, {"event_ids": [self.fixture.target], "terms": [journal_tests.MARKER]}, private=True
        )
        public_events.write_json_atomic(
            self.scope,
            {"scope": "all_history_for_addresses", "addresses": [journal_tests.ADDRESS]},
            private=True,
        )
        self.transactions = self.root / "transactions"
        self.transactions.mkdir(mode=0o700)

    def install(self, **options):
        f = self.fixture
        return install.install(
            self.runner,
            f.source,
            f.staged_producer,
            f.journal,
            f.identity,
            f.output,
            self.publisher.destination,
            f.feed,
            self.case,
            self.scope,
            journal_tests.PIPELINE,
            journal_tests.DETECTOR,
            "files",
            self.transactions,
            self.root,
            **options,
        )

    def test_installs_held_components_and_preserves_originals_in_quarantine(self):
        before = {
            "producer": self.fixture.source.read_bytes(),
            "journal": self.fixture.journal.read_bytes(),
            "identity": self.fixture.identity.read_bytes(),
            "feed": cli.state_manifest(self.fixture.feed),
            "state": cli.state_manifest(self.publisher.state),
        }
        result = self.install()
        self.assertTrue(result["held"])
        self.assertEqual(result["components"], 5)
        transaction = Path(result["transaction"])
        record = json.loads((transaction / "transaction.json").read_text())
        self.assertEqual(record["version"], 3)
        self.assertEqual(record["phase"], "held")
        for item in record["targets"]:
            scratch = Path(item["scratch"])
            self.assertEqual(
                scratch.read_bytes() if item["kind"] == "file" else cli.state_manifest(scratch),
                before[item["name"]],
            )
        self.assertTrue((self.fixture.state / "privacy-cutover.hold").exists())
        self.assertTrue(self.publisher.hold.with_name("privacy-cutover.hold").exists())
        for path in (self.fixture.source, self.fixture.journal, self.fixture.identity):
            self.assertNotIn(journal_tests.MARKER.encode(), path.read_bytes())
            self.assertNotIn(self.fixture.target.encode(), path.read_bytes())
        with closing(sqlite3.connect(self.fixture.source)) as db:
            self.assertEqual(
                db.execute("SELECT value FROM meta WHERE key='privacy_staging'").fetchone(), ("true",)
            )
        transaction_file = transaction / "transaction.json"
        before_verify = transaction_file.read_bytes(), transaction_file.stat().st_ino
        self.assertTrue(install.resume(self.runner, transaction, verify_only=True)["held"])
        self.assertEqual((transaction_file.read_bytes(), transaction_file.stat().st_ino), before_verify)
        self.assertEqual(install.resume(self.runner, transaction)["components"], 5)

    def test_legacy_transaction_resumes_with_legacy_runtime_check(self):
        result = self.install()
        transaction = Path(result["transaction"])
        transaction_file = transaction / "transaction.json"
        record = json.loads(transaction_file.read_text())
        record["version"] = 1
        public_events.write_json_atomic(transaction_file, record, private=True)
        with patch.object(install, "_runtime_preflight", return_value="a" * 64) as preflight:
            self.assertTrue(install.resume(self.runner, transaction, verify_only=True)["held"])
        self.assertTrue(preflight.called)
        self.assertTrue(all(call.kwargs == {"legacy": True} for call in preflight.call_args_list))

    def test_version_two_transaction_keeps_its_existing_runtime_check(self):
        result = self.install()
        transaction = Path(result["transaction"])
        transaction_file = transaction / "transaction.json"
        record = json.loads(transaction_file.read_text())
        record["version"] = 2
        public_events.write_json_atomic(transaction_file, record, private=True)
        with patch.object(install, "_runtime_preflight", return_value="a" * 64) as preflight:
            self.assertTrue(install.resume(self.runner, transaction, verify_only=True)["held"])
        self.assertTrue(preflight.called)
        self.assertTrue(all(not call.kwargs for call in preflight.call_args_list))

    def test_resume_refuses_a_transaction_changed_while_acquiring_locks(self):
        result = self.install()
        transaction = Path(result["transaction"])
        record_path = transaction / "transaction.json"
        original = install._locks

        def change_after_lock(*args, **kwargs):
            original(*args, **kwargs)
            record = json.loads(record_path.read_text())
            record["runtime_sha256"] = "0" * 64
            install.jobs.private_json(record_path, record)

        with patch.object(install, "_locks", side_effect=change_after_lock):
            with self.assertRaisesRegex(ValueError, "changed while acquiring locks"):
                install.resume(self.runner, transaction, verify_only=True)

    def test_resume_refuses_a_nonstring_phase_without_a_type_error(self):
        result = self.install()
        transaction = Path(result["transaction"])
        path = transaction / "transaction.json"
        record = json.loads(path.read_text())
        record["phase"] = []
        install.jobs.private_json(path, record)
        with self.assertRaisesRegex(ValueError, "Invalid privacy cutover transaction"):
            install.resume(self.runner, transaction, verify_only=True)

    def archive_fixture(self):
        directory = self.root / "viewer-archive"
        directory.mkdir(mode=0o700)
        archive = directory / "writing.sqlite3"
        with closing(sqlite3.connect(self.fixture.journal)) as source:
            with closing(sqlite3.connect(archive)) as copy:
                source.backup(copy)
        archive.chmod(0o600)
        staged = self.root / "viewer-archive-stage"
        stage_privacy_archive.stage(
            archive,
            staged,
            [self.fixture.target],
            [journal_tests.MARKER],
            [journal_tests.ADDRESS],
            journal_tests.PIPELINE,
            journal_tests.DETECTOR,
        )
        return archive, staged

    def test_installs_held_archive_and_resumes_after_its_exchange(self):
        archive, staged = self.archive_fixture()
        before = archive.read_bytes()
        real = install._exchange
        calls = 0

        def interrupt_after_archive(left, right):
            nonlocal calls
            real(left, right)
            calls += 1
            if calls == 6:
                raise RuntimeError("synthetic interruption")

        with (
            patch.object(install, "_exchange", side_effect=interrupt_after_archive),
            self.assertRaises(RuntimeError),
        ):
            self.install(archive=archive, archive_stage=staged)
        (transaction,) = self.transactions.glob("privacy-cutover-*")
        record = json.loads((transaction / "transaction.json").read_text())
        self.assertEqual(record["targets"][-1]["name"], "archive")
        self.assertEqual(Path(record["targets"][-1]["scratch"]).read_bytes(), before)
        self.assertTrue(install.resume(self.runner, transaction)["held"])
        self.assertEqual(install.resume(self.runner, transaction, verify_only=True)["components"], 6)
        with closing(sqlite3.connect(archive)) as db:
            self.assertEqual(db.execute("SELECT hex FROM events").fetchall(), [(journal_tests.OTHER,)])
            self.assertEqual(db.execute("SELECT held FROM privacy_staging").fetchall(), [(1,)])

    def test_archive_changed_after_staging_refuses_without_installing(self):
        archive, staged = self.archive_fixture()
        with closing(sqlite3.connect(archive)) as db, db:
            db.execute("UPDATE coverage SET polls='3'")
        with self.assertRaisesRegex(ValueError, "archive does not match"):
            self.install(archive=archive, archive_stage=staged)
        self.assertFalse((self.fixture.state / "privacy-cutover.hold").exists())

    def test_archive_with_case_data_is_refused_even_if_its_receipt_was_updated(self):
        archive, staged = self.archive_fixture()
        staged_archive = staged / "archive.sqlite3"
        with closing(sqlite3.connect(staged_archive)) as db, db:
            db.execute(
                "UPDATE events SET evidence=? WHERE hex=?", (journal_tests.MARKER, journal_tests.OTHER)
            )
        receipt_path = staged / "receipt.json"
        receipt = json.loads(receipt_path.read_text())
        receipt["archive_sha256"] = install._file_digest(staged_archive)
        public_events.write_json_atomic(receipt_path, receipt, private=True)
        with self.assertRaisesRegex(ValueError, "archive contains case references"):
            self.install(archive=archive, archive_stage=staged)
        self.assertFalse((self.fixture.state / "privacy-cutover.hold").exists())

    def test_archive_with_unrelated_data_removed_is_refused_even_with_updated_receipt(self):
        archive, staged = self.archive_fixture()
        staged_archive = staged / "archive.sqlite3"
        with closing(sqlite3.connect(staged_archive)) as db, db:
            db.execute("DELETE FROM events WHERE hex=?", (journal_tests.OTHER,))
        receipt_path = staged / "receipt.json"
        receipt = json.loads(receipt_path.read_text())
        receipt["archive_sha256"] = install._file_digest(staged_archive)
        public_events.write_json_atomic(receipt_path, receipt, private=True)
        with self.assertRaisesRegex(ValueError, "archive does not match"):
            self.install(archive=archive, archive_stage=staged)
        self.assertFalse((self.fixture.state / "privacy-cutover.hold").exists())

    def test_archive_changed_after_validation_is_not_installed(self):
        archive, staged = self.archive_fixture()
        real = install._validate

        def modify_after_validation(*args, **kwargs):
            result = real(*args, **kwargs)
            with closing(sqlite3.connect(staged / "archive.sqlite3")) as db, db:
                db.execute("UPDATE coverage SET polls='9'")
            return result

        with patch.object(install, "_validate", side_effect=modify_after_validation):
            with self.assertRaisesRegex(ValueError, "archive changed after verification"):
                self.install(archive=archive, archive_stage=staged)
        self.assertFalse((self.fixture.state / "privacy-cutover.hold").exists())

    def test_archive_and_stage_must_be_supplied_together(self):
        archive, staged = self.archive_fixture()
        for options in ({"archive": archive}, {"archive_stage": staged}):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, "provided together"):
                self.install(**options)

    def test_archive_is_locked_against_sqlite_writers_during_cutover(self):
        archive, staged = self.archive_fixture()
        observed = []

        def verify_lock(_transaction):
            with closing(sqlite3.connect(archive, timeout=0)) as other:
                with self.assertRaises(sqlite3.OperationalError):
                    other.execute("UPDATE coverage SET polls='9'")
            observed.append(True)

        self.install(archive=archive, archive_stage=staged, on_transaction=verify_lock)
        self.assertEqual(observed, [True])

    def test_archive_with_wal_mode_is_refused_before_installing(self):
        archive, staged = self.archive_fixture()
        with closing(sqlite3.connect(archive)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        for suffix in ("-wal", "-shm"):
            archive.with_name(archive.name + suffix).unlink(missing_ok=True)
        with self.assertRaisesRegex(ValueError, "delete journal mode"):
            self.install(archive=archive, archive_stage=staged)
        self.assertFalse((self.fixture.state / "privacy-cutover.hold").exists())

    def test_interruption_after_each_atomic_exchange_resumes_forward(self):
        for interrupted_at in range(1, 6):
            with self.subTest(interrupted_at=interrupted_at):
                case = type(self)("test_installs_held_components_and_preserves_originals_in_quarantine")
                case.setUp()
                try:
                    real = install._exchange
                    calls = 0

                    def interrupt_after_exchange(left, right, *, _real=real, _at=interrupted_at):
                        nonlocal calls
                        _real(left, right)
                        calls += 1
                        if calls == _at:
                            raise RuntimeError("synthetic interruption")

                    with (
                        patch.object(install, "_exchange", side_effect=interrupt_after_exchange),
                        self.assertRaises(RuntimeError),
                    ):
                        case.install()
                    (transaction,) = case.transactions.glob("privacy-cutover-*")
                    self.assertTrue((case.fixture.state / "privacy-cutover.hold").exists())
                    self.assertTrue(case.publisher.hold.with_name("privacy-cutover.hold").exists())
                    with self.assertRaisesRegex(ValueError, "not reached its held state"):
                        install.resume(case.runner, transaction, verify_only=True)
                    self.assertTrue(install.resume(case.runner, transaction)["held"])
                finally:
                    case.doCleanups()

    def test_missing_cutover_hold_after_a_swap_refuses_recovery(self):
        real = install._exchange
        announced = []

        def interrupt_after_exchange(left, right):
            real(left, right)
            raise RuntimeError("synthetic interruption")

        with (
            patch.object(install, "_exchange", side_effect=interrupt_after_exchange),
            self.assertRaises(RuntimeError),
        ):
            self.install(on_transaction=announced.append)
        (transaction,) = self.transactions.glob("privacy-cutover-*")
        self.assertEqual(announced, [transaction])
        self.publisher.hold.with_name("privacy-cutover.hold").unlink()
        with self.assertRaisesRegex(ValueError, "hold is missing"):
            install.resume(self.runner, transaction)

    def test_interruption_during_hold_creation_can_resume_before_any_swap(self):
        real_link = install.os.link

        def interrupted_link(*args, **kwargs):
            real_link(*args, **kwargs)
            raise RuntimeError("synthetic interruption")

        with patch.object(install.os, "link", side_effect=interrupted_link), self.assertRaises(RuntimeError):
            self.install()
        (transaction,) = self.transactions.glob("privacy-cutover-*")
        self.assertTrue(self.publisher.hold.with_name("privacy-cutover.hold").exists())
        self.assertFalse((self.fixture.state / "privacy-cutover.hold").exists())
        self.assertTrue(install.resume(self.runner, transaction)["held"])

    def test_interrupted_partial_tree_copy_is_recreated_on_resume(self):
        def interrupted_copy(_source, destination):
            destination.mkdir(mode=0o700)
            (destination / "partial").write_bytes(b"partial")
            (destination / "partial").chmod(0o600)
            raise RuntimeError("synthetic interruption")

        with (
            patch.object(install.cli, "copy_private_tree", side_effect=interrupted_copy),
            self.assertRaises(RuntimeError),
        ):
            self.install()
        (transaction,) = self.transactions.glob("privacy-cutover-*")
        self.assertTrue(install.resume(self.runner, transaction)["held"])

    def test_new_sqlite_sidecar_stops_swap_and_can_be_recovered(self):
        real = install._copy
        sidecar = Path(str(self.fixture.source) + "-wal")

        def create_sidecar(source, destination, kind):
            real(source, destination, kind)
            sidecar.write_bytes(b"unexpected")
            sidecar.chmod(0o600)

        with (
            patch.object(install, "_copy", side_effect=create_sidecar),
            self.assertRaisesRegex(ValueError, "sidecars"),
        ):
            self.install()
        (transaction,) = self.transactions.glob("privacy-cutover-*")
        self.assertTrue((self.fixture.state / "privacy-cutover.hold").exists())
        sidecar.unlink()
        self.assertTrue(install.resume(self.runner, transaction)["held"])

    def test_live_target_change_during_copy_stops_before_exchange(self):
        real = install._copy

        def change_live(source, destination, kind):
            real(source, destination, kind)
            with self.fixture.source.open("ab") as stream:
                stream.write(b"unexpected")

        with (
            patch.object(install, "_copy", side_effect=change_live),
            self.assertRaisesRegex(ValueError, "target changed during preparation"),
        ):
            self.install()
        self.assertTrue((self.fixture.state / "privacy-cutover.hold").exists())
        self.assertTrue(self.publisher.hold.with_name("privacy-cutover.hold").exists())

    def test_insufficient_space_refuses_without_installing(self):
        with (
            patch.object(install.shutil, "disk_usage", return_value=SimpleNamespace(free=0)),
            self.assertRaisesRegex(ValueError, "space"),
        ):
            self.install()
        self.assertFalse((self.fixture.state / "privacy-cutover.hold").exists())

    def test_runtime_change_refuses_recovery(self):
        result = self.install()
        with (
            patch.object(install, "_runtime_preflight", return_value="b" * 64),
            self.assertRaisesRegex(ValueError, "runtime changed"),
        ):
            install.resume(self.runner, Path(result["transaction"]))

    def test_changed_activation_hold_refuses_recovery(self):
        result = self.install()
        self.publisher.hold.write_text("different owner")
        with self.assertRaisesRegex(ValueError, "activation hold changed"):
            install.resume(self.runner, Path(result["transaction"]))

    def test_changed_case_or_receipt_refuses_recovery(self):
        result = self.install()
        self.case.write_text("{}")
        with self.assertRaisesRegex(ValueError, "case or receipt changed"):
            install.resume(self.runner, Path(result["transaction"]))
        self.assertTrue((self.fixture.state / "privacy-cutover.hold").exists())
        self.assertTrue(self.publisher.hold.with_name("privacy-cutover.hold").exists())

    def test_changed_source_producer_refuses_without_installing(self):
        with closing(sqlite3.connect(self.fixture.source)) as db, db:
            db.execute("UPDATE inputs SET checkpoint='different'")
        with self.assertRaisesRegex(ValueError, "original producer changed"):
            self.install()
        self.assertFalse((self.fixture.state / "privacy-cutover.hold").exists())

    def test_parent_traversal_refuses_before_draining(self):
        source = self.fixture.state / "other/../engine.sqlite3"
        with (
            patch.object(self.fixture, "source", source),
            patch.object(self.runner, "drain") as drain,
            self.assertRaisesRegex(ValueError, "parent traversal"),
        ):
            self.install()
        drain.assert_not_called()

    def test_changed_source_publisher_state_refuses_without_installing(self):
        (self.publisher.state / "entities.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "do not match"):
            self.install()
        self.assertFalse((self.fixture.state / "privacy-cutover.hold").exists())

    def test_changed_staged_identity_refuses_without_installing(self):
        with (self.fixture.output / "identities.sqlite3").open("ab") as stream:
            stream.write(b"changed")
        with self.assertRaisesRegex(ValueError, "staged journal component changed"):
            self.install()
        self.assertFalse((self.fixture.state / "privacy-cutover.hold").exists())

    def test_invalid_journal_receipt_version_refuses(self):
        path = self.fixture.output / "receipt.json"
        receipt = json.loads(path.read_text())
        receipt["version"] = 2.0
        public_events.write_json_atomic(path, receipt, private=True)
        with self.assertRaisesRegex(ValueError, "do not match"):
            self.install()
        self.assertFalse((self.fixture.state / "privacy-cutover.hold").exists())

    def test_unreplaced_engine_cache_with_case_reference_refuses(self):
        cache = self.fixture.state / "old-cache.json"
        cache.write_text(json.dumps({"private": journal_tests.MARKER}))
        cache.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "Unreplaced engine state"):
            self.install()
        self.assertFalse((self.fixture.state / "privacy-cutover.hold").exists())

    def test_changed_source_journal_refuses_without_installing(self):
        before = self.fixture.source.read_bytes()
        with closing(sqlite3.connect(self.fixture.journal)) as db, db:
            db.execute("UPDATE coverage SET polls='999'")
        with self.assertRaisesRegex(ValueError, "source journal component changed"):
            self.install()
        self.assertEqual(self.fixture.source.read_bytes(), before)
        self.assertFalse((self.fixture.state / "privacy-cutover.hold").exists())

    def test_different_case_scope_refuses_without_installing(self):
        public_events.write_json_atomic(
            self.scope,
            {"scope": "all_history_for_addresses", "addresses": [journal_tests.OTHER]},
            private=True,
        )
        with self.assertRaisesRegex(ValueError, "do not match"):
            self.install()
        self.assertFalse((self.fixture.state / "privacy-cutover.hold").exists())

    def test_changed_staged_feed_refuses_without_installing(self):
        path = self.publisher.destination / "feed/extra"
        path.write_text("unexpected")
        path.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "tree changed"):
            self.install()
        self.assertFalse((self.fixture.state / "privacy-cutover.hold").exists())

    def test_runtime_preflight_checks_stopped_services_mounts_and_both_image_guards(self):
        image = "sha256:" + "d" * 64
        publisher_image = "sha256:" + "e" * 64
        config_dir = self.root / "engine-config"
        config_dir.mkdir(mode=0o700)
        config = config_dir / "receiver.toml"
        config.write_text(
            'state_directory = "/state"\n'
            '[[pipelines]]\nname = "native"\n'
            'input = {plugin = "wtf_adsb.receiver_service", name = "receiver"}\n'
            'detectors = [{plugin = "wtf_adsb.collection"}]\n'
            '[[outputs]]\nname = "files"\nplugin = "wtf_adsb.files"\n'
            'options = {directory = "/feed"}\n'
        )
        config.chmod(0o600)
        journal = self.fixture.source.parent / "plugins/native/receiver/journal.sqlite3"
        identity = self.fixture.source.parent / "plugins/native/wtf_adsb-collection/identities.sqlite3"
        engine = {
            "image": image,
            "command": ["run", "--config", "/config/receiver.toml"],
            "volumes": [
                {"target": "/state", "type": "bind", "source": str(self.fixture.source.parent)},
                {"target": "/feed", "type": "bind", "source": str(self.fixture.feed)},
                {"target": "/config", "type": "bind", "source": str(config_dir)},
            ],
        }
        viewer = {
            "command": ["serve", "--config", "/config/receiver.toml"],
            "volumes": list(engine["volumes"]),
        }
        publisher = {
            "volumes": [{"target": "/feed", "source": str(self.fixture.feed), "read_only": True}],
            "environment": {"PUBLISHER_ACTIVATION_HOLD": "/control/activation.hold"},
        }
        self.runner.signature = lambda: (publisher_image, "signature")
        self.runner.docker = SimpleNamespace(
            configuration=lambda: {"services": {role: publisher for role in install.jobs.ROLES}},
            containers=lambda: [],
        )
        probes = []
        unknown_consumer = False
        wrong_archive_mode = False

        def command(arguments, *, cwd=None, check=True):
            if arguments[:4] == ["docker", "compose", "config", "--format"]:
                return json.dumps({"services": {"engine": engine, "discoveries": viewer}}).encode()
            if arguments[:3] == ["docker", "image", "inspect"]:
                return image.encode()
            if arguments[:4] == ["docker", "compose", "ps", "--all"]:
                return (arguments[-1] + "-container").encode()
            if arguments == ["docker", "inspect", "unknown-container"]:
                return json.dumps([{"Mounts": [{"Type": "bind", "Source": str(self.fixture.feed)}]}]).encode()
            if arguments[:2] == ["docker", "inspect"]:
                service = arguments[2].removesuffix("-container")
                selected = engine if service == "engine" else viewer
                command_line = selected["command"]
                mounts = [
                    {
                        "Destination": item["target"],
                        "Type": "bind",
                        "Source": item["source"],
                        "RW": True
                        if wrong_archive_mode and item["target"] == "/archive"
                        else not item.get("read_only", False),
                    }
                    for item in selected["volumes"]
                ]
                return json.dumps(
                    [
                        {
                            "State": {"Running": False, "Status": "exited"},
                            "Image": image,
                            "Config": {"Entrypoint": ["wtf-adsb-engine"], "Cmd": command_line},
                            "Mounts": mounts,
                        }
                    ]
                ).encode()
            if arguments == ["docker", "ps", "--quiet"]:
                return b"unknown-container" if unknown_consumer else b""
            if arguments[:2] == ["docker", "run"]:
                probes.append(arguments)
                return b""
            if arguments[:3] == ["docker", "rm", "--force"]:
                self.assertFalse(check)
                return b""
            raise AssertionError(arguments)

        evidence = {}
        with patch.object(install, "_command", side_effect=command):
            result = RUNTIME_PREFLIGHT(
                self.runner,
                self.root,
                self.fixture.source,
                journal,
                identity,
                self.fixture.feed,
                "native",
                "wtf_adsb-collection",
                "files",
                capture=evidence,
            )
        self.assertRegex(result, r"^[0-9a-f]{64}$")
        self.assertEqual(result, wire.digest(evidence))
        self.assertIn("viewer", evidence)
        self.assertEqual(len(probes), 2)
        self.assertTrue(all("--read-only" in probe and "--network" in probe for probe in probes))
        self.assertTrue(all("privacy-cutover.hold" in probe[-1] for probe in probes))
        original_config = config.read_bytes()
        config.write_bytes(original_config + b"\n# Changed config bytes.\n")
        with patch.object(install, "_command", side_effect=command):
            changed = RUNTIME_PREFLIGHT(
                self.runner,
                self.root,
                self.fixture.source,
                journal,
                identity,
                self.fixture.feed,
                "native",
                "wtf_adsb-collection",
                "files",
            )
        self.assertEqual(changed, wire.digest({**evidence, "engine_config": install._file_digest(config)}))
        config.write_bytes(original_config)
        archive = self.root / "archive"
        archive.mkdir(mode=0o700)
        viewer["command"] += ["--archive", "/archive/writing.sqlite3", "--captured-at", "1791000000"]
        viewer["volumes"].append(
            {"target": "/archive", "type": "bind", "source": str(archive), "read_only": True}
        )
        arguments = (
            self.runner,
            self.root,
            self.fixture.source,
            journal,
            identity,
            self.fixture.feed,
            "native",
            "wtf_adsb-collection",
            "files",
        )
        with patch.object(install, "_command", side_effect=command):
            with_archive = RUNTIME_PREFLIGHT(*arguments)
            self.assertNotEqual(with_archive, result)
            with self.assertRaisesRegex(ValueError, "archive differs"):
                RUNTIME_PREFLIGHT(*arguments, expected_archive=None)
            self.assertEqual(
                RUNTIME_PREFLIGHT(*arguments, expected_archive=archive / "writing.sqlite3"), with_archive
            )
            viewer["volumes"].reverse()
            self.assertEqual(RUNTIME_PREFLIGHT(*arguments), with_archive)
            alternate = self.root / "alternate-archive"
            alternate.mkdir(mode=0o700)
            archive_mount = next(item for item in viewer["volumes"] if item["target"] == "/archive")
            archive_mount["source"] = str(alternate)
            self.assertNotEqual(RUNTIME_PREFLIGHT(*arguments), with_archive)
            archive_mount["source"] = str(archive)
        with patch.object(install, "_command", side_effect=command):
            legacy_with_archive = RUNTIME_PREFLIGHT(*arguments, legacy=True)
            self.assertEqual(probes[-2][-1], install.ENGINE_PRIVACY_PROBE_V1)
            archive_mount["source"] = str(alternate)
            self.assertEqual(RUNTIME_PREFLIGHT(*arguments, legacy=True), legacy_with_archive)
            archive_mount["source"] = str(archive)
        wrong_archive_mode = True
        with patch.object(install, "_command", side_effect=command):
            self.assertEqual(RUNTIME_PREFLIGHT(*arguments, legacy=True), legacy_with_archive)
        with (
            patch.object(install, "_command", side_effect=command),
            self.assertRaisesRegex(ValueError, "container differs"),
        ):
            RUNTIME_PREFLIGHT(*arguments)
        wrong_archive_mode = False
        unknown_consumer = True
        with (
            patch.object(install, "_command", side_effect=command),
            self.assertRaisesRegex(ValueError, "running container"),
        ):
            RUNTIME_PREFLIGHT(
                self.runner,
                self.root,
                self.fixture.source,
                journal,
                identity,
                self.fixture.feed,
                "native",
                "wtf_adsb-collection",
                "files",
            )


if __name__ == "__main__":
    unittest.main()
