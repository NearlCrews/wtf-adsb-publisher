"""A held Ghost volume exchange is checked, recoverable, and never activates services."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import privacy_ghost_candidate as candidate
from tools import privacy_ghost_swap as swap
from tools import privacy_ghost_volume as volume
from tools import run_container_job as jobs

SERVICE_GUARD = swap._service_guard
ANCHOR_GUARD = swap._anchor
UNUSED_GUARD = swap._unused


class GhostVolumeSwapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.control = self.root / "control"
        self.control.mkdir(mode=0o755)
        self.control.chmod(0o755)
        self.transactions = self.control / "transactions"
        self.transactions.mkdir(mode=0o700)
        self.token = "a" * 32
        self.transaction = self.transactions / ("privacy-cutover-" + self.token)
        self.transaction.mkdir(mode=0o700)
        self.guard = self.root / "guard.sh"
        self.guard.write_bytes(b"synthetic guard\n")
        self.guard.chmod(0o755)
        self.guard_sha = hashlib.sha256(self.guard.read_bytes()).hexdigest()
        self.package_sha, self.case_sha = "b" * 64, "c" * 64
        self.compose = self.root / "compose"
        secrets = self.compose / "secrets"
        secrets.mkdir(parents=True, mode=0o700)
        self.compose.chmod(0o700)
        (secrets / "mysql_password").write_text("synthetic\n")
        (secrets / "mysql_root_password").write_text("synthetic-root\n")
        (secrets / "ghost.production.json").write_text(
            json.dumps(
                {
                    "database": {
                        "client": "mysql",
                        "connection": {
                            "host": "mysql",
                            "user": "ghost",
                            "password": "synthetic",
                            "database": "ghost",
                        },
                    }
                }
            )
        )
        for path in secrets.iterdir():
            path.chmod(0o600)
        for name in ("compose.yaml", ".env"):
            path = self.compose / name
            path.write_text("synthetic\n")
            path.chmod(0o600)
        self.root_password_signature = candidate._signature(secrets / "mysql_root_password")
        self.hold = self.control / "cutover.hold"
        jobs.private_json(
            self.hold,
            {
                "version": 1,
                "token": self.token,
                "transaction": str(self.transaction),
                "package_sha256": self.package_sha,
                "case_sha256": self.case_sha,
            },
        )
        self.volumes = self.root / "volumes"
        self.volumes.mkdir()
        self.paths, self.identities = {}, {}
        for kind in ("mysql", "content"):
            live, prepared = swap.LIVE[kind], candidate._name(self.token, kind)
            for name, content in (
                (live, b"original-" + kind.encode()),
                (prepared, b"replacement-" + kind.encode()),
            ):
                path = self.volumes / name / "_data"
                path.mkdir(parents=True)
                (path / "fixture").write_bytes(content)
                self.paths[name] = path
            self.identities[kind] = volume.identity(self.paths[prepared])
        patches = (
            patch.object(swap, "CONTROL", self.control),
            patch.object(swap, "TRANSACTIONS", self.transactions),
            patch.object(swap, "BACKUP_LOCK", self.root / "backup.lock"),
            patch.object(swap, "GUARD", self.guard),
            patch.object(swap, "COMPOSE_DIRECTORY", self.compose),
            patch.object(swap, "VOLUME_ROOT", self.volumes),
            patch.object(swap, "_require_root"),
            patch.object(swap, "_service_guard"),
            patch.object(swap, "_anchor"),
            patch.object(swap, "_unused"),
            patch.object(candidate, "_container_exists", return_value=False),
            patch.object(candidate, "_volume", side_effect=self.inspect_volume),
            patch.object(candidate, "_unused"),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def inspect_volume(self, name):
        labels = {candidate.LABEL: self.token}
        for kind, live in swap.LIVE.items():
            if name == live:
                labels = {
                    "com.docker.compose.project": "wtf-adsb",
                    "com.docker.compose.volume": swap.COMPOSE[kind],
                }
        return {"Name": name, "Mountpoint": str(self.paths[name]), "Labels": labels}

    def prepare(self):
        return swap.prepare(
            self.transaction,
            self.token,
            self.package_sha,
            self.case_sha,
            self.guard_sha,
            self.identities,
            self.root_password_signature,
        )

    def fixture(self, kind, *, original):
        name = swap.LIVE[kind] if original else candidate._name(self.token, kind)
        return (self.paths[name] / "fixture").read_bytes()

    def test_exchange_is_held_recoverable_and_idempotent(self):
        self.prepare()
        self.assertEqual(swap.install(self.transaction, self.token), {"held": True, "exchanged": 2})
        for kind in ("mysql", "content"):
            self.assertEqual(self.fixture(kind, original=True), b"replacement-" + kind.encode())
            self.assertEqual(self.fixture(kind, original=False), b"original-" + kind.encode())
        record = self.transaction / "volume-swap.json"
        before = record.read_bytes(), record.stat().st_ino
        self.assertEqual(json.loads(before[0])["phase"], "held")
        swap.install(self.transaction, self.token)
        self.assertEqual((record.read_bytes(), record.stat().st_ino), before)
        self.assertTrue(self.hold.exists())

    def assert_resumes_after_exchange(self, interrupted):
        real = swap.install_privacy_local._exchange
        self.prepare()
        calls = 0

        def crash_after(left, right):
            nonlocal calls
            real(left, right)
            calls += 1
            if calls == interrupted:
                raise RuntimeError("simulated interruption")

        with patch.object(swap.install_privacy_local, "_exchange", side_effect=crash_after):
            with self.assertRaisesRegex(RuntimeError, "interruption"):
                swap.install(self.transaction, self.token)
        self.assertTrue(self.hold.exists())
        self.assertEqual(json.loads((self.transaction / "volume-swap.json").read_text())["phase"], "prepared")
        swap.install(self.transaction, self.token)
        for kind in ("mysql", "content"):
            self.assertEqual(self.fixture(kind, original=True), b"replacement-" + kind.encode())
            self.assertEqual(self.fixture(kind, original=False), b"original-" + kind.encode())

    def test_resumes_after_first_exchange(self):
        self.assert_resumes_after_exchange(1)

    def test_resumes_after_second_exchange(self):
        self.assert_resumes_after_exchange(2)

    def test_changed_content_refuses_before_either_exchange(self):
        self.prepare()
        (self.paths[candidate._name(self.token, "content")] / "fixture").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "content changed"):
            swap.install(self.transaction, self.token)
        self.assertEqual(self.fixture("mysql", original=True), b"original-mysql")
        self.assertEqual(self.fixture("content", original=True), b"original-content")
        self.assertTrue(self.hold.exists())

    def test_preparing_twice_never_overwrites_the_existing_journal(self):
        self.prepare()
        journal = self.transaction / "volume-swap.json"
        before = journal.read_bytes(), journal.stat().st_ino
        with self.assertRaises(FileExistsError):
            self.prepare()
        self.assertEqual((journal.read_bytes(), journal.stat().st_ino), before)
        self.assertEqual(list(self.transaction.glob(".volume-swap-*")), [])

    def test_interrupted_journal_publication_leaves_no_partial_record(self):
        with patch.object(swap.os, "link", side_effect=OSError("simulated publication failure")):
            with self.assertRaisesRegex(OSError, "publication failure"):
                self.prepare()
        self.assertFalse((self.transaction / "volume-swap.json").exists())
        self.assertEqual(list(self.transaction.glob(".volume-swap-*")), [])
        self.assertTrue(self.hold.exists())

    def test_hold_for_another_case_cannot_be_used(self):
        self.prepare()
        hold = json.loads(self.hold.read_text())
        hold["case_sha256"] = "f" * 64
        jobs.private_json(self.hold, hold)
        with self.assertRaisesRegex(ValueError, "hold does not match"):
            swap.install(self.transaction, self.token)
        self.assertEqual(self.fixture("mysql", original=True), b"original-mysql")
        self.assertEqual(self.fixture("content", original=True), b"original-content")

    def test_missing_hold_or_changed_guard_refuses_without_exchange(self):
        self.prepare()
        self.hold.unlink()
        with self.assertRaises((ValueError, OSError)):
            swap.install(self.transaction, self.token)
        self.assertEqual(self.fixture("mysql", original=True), b"original-mysql")
        jobs.private_json(
            self.hold,
            {
                "version": 1,
                "token": self.token,
                "transaction": str(self.transaction),
                "package_sha256": self.package_sha,
                "case_sha256": self.case_sha,
            },
        )
        self.guard.write_bytes(b"changed guard")
        with self.assertRaisesRegex(ValueError, "guard changed"):
            swap.install(self.transaction, self.token)
        self.assertEqual(self.fixture("mysql", original=True), b"original-mysql")

    def test_candidate_identity_or_live_volume_label_mismatch_refuses_preparation(self):
        with self.assertRaisesRegex(ValueError, "candidate identity"):
            swap.prepare(
                self.transaction,
                self.token,
                self.package_sha,
                self.case_sha,
                self.guard_sha,
                {**self.identities, "mysql": "0:0"},
                self.root_password_signature,
            )
        self.assertFalse((self.transaction / "volume-swap.json").exists())
        with patch.object(
            candidate,
            "_volume",
            return_value={"Mountpoint": str(self.paths[swap.LIVE["mysql"]]), "Labels": {}},
        ):
            with self.assertRaisesRegex(ValueError, "live volume label"):
                self.prepare()
        self.assertFalse((self.transaction / "volume-swap.json").exists())

    def test_changed_configuration_refuses_before_exchange(self):
        self.prepare()
        path = self.compose / "secrets/ghost.production.json"
        with path.open("a") as stream:
            stream.write("\n")
        with self.assertRaisesRegex(ValueError, "configuration changed"):
            swap.install(self.transaction, self.token)
        self.assertEqual(self.fixture("mysql", original=True), b"original-mysql")
        self.assertEqual(self.fixture("content", original=True), b"original-content")

    def test_changed_root_credential_refuses_preparation(self):
        (self.compose / "secrets/mysql_root_password").write_text("different synthetic credential\n")
        with self.assertRaisesRegex(ValueError, "root credential changed"):
            self.prepare()
        self.assertFalse((self.transaction / "volume-swap.json").exists())

    def test_changed_compose_environment_refuses_before_exchange(self):
        self.prepare()
        (self.compose / ".env").write_text("changed synthetic configuration\n")
        with self.assertRaisesRegex(ValueError, "configuration changed"):
            swap.install(self.transaction, self.token)
        self.assertEqual(self.fixture("mysql", original=True), b"original-mysql")
        self.assertEqual(self.fixture("content", original=True), b"original-content")

    def test_service_guard_rejects_running_or_unprotected_containers(self):
        with self.assertRaisesRegex(ValueError, "service states"):
            SERVICE_GUARD({"mysql": [], "ghost": "stopped"})
        image_id = "sha256:" + "d" * 64
        ids = {"mysql": "1" * 64, "ghost": "2" * 64}
        image_env = ["PATH=/usr/bin:/bin"]
        services = {}
        for service, image, name, target in (
            ("mysql", swap.restore_ghost_backup.MYSQL, swap.LIVE["mysql"], "/var/lib/mysql"),
            ("ghost", swap.restore_ghost_backup.GHOST, swap.LIVE["content"], "/var/lib/ghost/content"),
        ):
            services[ids[service]] = {
                "Id": ids[service],
                "Image": image_id,
                "HostConfig": {
                    "Privileged": False,
                    "NetworkMode": swap.PROJECT + "_database",
                    "PortBindings": {},
                },
                "NetworkSettings": {"Networks": {swap.PROJECT + "_database": {}}},
                "Config": {
                    "Image": image,
                    "Entrypoint": ["/bin/sh", "/run/wtf-adsb-privacy-entrypoint.sh"],
                    "Cmd": ["node", "current/index.js"] if service == "ghost" else list(swap.MYSQL_COMMAND),
                    "Env": image_env + [f"{key}={value}" for key, value in swap.SERVICE_ENV[service].items()],
                    "Labels": {
                        "com.docker.compose.project": "wtf-adsb",
                        "com.docker.compose.service": service,
                    },
                },
                "State": {
                    "Running": False,
                    "Paused": False,
                    "Restarting": False,
                    "Dead": False,
                    "Status": "exited",
                },
                "Mounts": [
                    {
                        "Type": "bind",
                        "Source": str(self.guard),
                        "Destination": "/run/wtf-adsb-privacy-entrypoint.sh",
                        "RW": False,
                    },
                    {
                        "Type": "bind",
                        "Source": str(self.control),
                        "Destination": "/run/wtf-adsb-privacy",
                        "RW": False,
                    },
                    {"Type": "volume", "Name": name, "Destination": target, "RW": True},
                ],
            }
            files = (
                {
                    "/run/secrets/mysql_password": "mysql_password",
                    "/run/secrets/mysql_root_password": "mysql_root_password",
                }
                if service == "mysql"
                else {"/var/lib/ghost/config.production.json": "ghost.production.json"}
            )
            services[ids[service]]["Mounts"].extend(
                {
                    "Type": "bind",
                    "Source": str(swap.COMPOSE_DIRECTORY / "secrets" / name),
                    "Destination": destination,
                    "RW": False,
                }
                for destination, name in files.items()
            )

        unexpected = {"running": False, "network": False}

        def command(arguments, **_kwargs):
            if arguments[1] == "compose":
                return ids[arguments[-1]].encode()
            if arguments[1] == "inspect":
                return json.dumps([services[arguments[-1]]]).encode()
            if arguments[1:3] == ["image", "inspect"]:
                return json.dumps([{"Id": image_id, "Config": {"Env": image_env}}]).encode()
            if arguments[1:3] == ["network", "inspect"]:
                members = {key: {} for key, value in services.items() if value["State"]["Running"]}
                if unexpected["network"]:
                    members["6" * 64] = {}
                return json.dumps(
                    [
                        {
                            "Name": swap.PROJECT + "_database",
                            "Driver": "bridge",
                            "Internal": True,
                            "Labels": {
                                "com.docker.compose.project": swap.PROJECT,
                                "com.docker.compose.network": "database",
                            },
                            "Containers": members,
                        }
                    ]
                ).encode()
            if arguments[1] == "ps":
                service = "mysql" if arguments[-1] == "volume=" + swap.LIVE["mysql"] else "ghost"
                running = [ids[service]] if services[ids[service]]["State"]["Running"] else []
                if unexpected["running"]:
                    running.append("5" * 64)
                return "\n".join(running).encode()
            raise AssertionError("Unexpected Docker command")

        with patch.object(candidate, "_run", side_effect=command):
            self.assertEqual(SERVICE_GUARD(), ids)
            for container in services.values():
                container["State"].update(
                    {"Running": True, "Status": "running", "Health": {"Status": "healthy"}}
                )
            self.assertEqual(SERVICE_GUARD({"mysql": "running", "ghost": "running"}), ids)
            services[ids["ghost"]]["State"]["Health"]["Status"] = "unhealthy"
            with self.assertRaisesRegex(ValueError, "running"):
                SERVICE_GUARD({"mysql": "running", "ghost": "running"})
            services[ids["ghost"]]["State"].update({"Running": False, "Status": "exited"})
            self.assertEqual(SERVICE_GUARD({"mysql": "running", "ghost": "stopped"}), ids)
            for container in services.values():
                container["State"].update({"Running": False, "Status": "exited"})
            unexpected["running"] = True
            with self.assertRaisesRegex(ValueError, "unexpected running user"):
                SERVICE_GUARD()
            unexpected["running"] = False
            unexpected["network"] = True
            with self.assertRaisesRegex(ValueError, "network has unexpected access"):
                SERVICE_GUARD()
            unexpected["network"] = False
            ghost = services[ids["ghost"]]
            ghost["State"]["Running"] = True
            with self.assertRaisesRegex(ValueError, "running"):
                SERVICE_GUARD()
            ghost["State"]["Running"] = False
            ghost["Mounts"][1]["RW"] = True
            with self.assertRaisesRegex(ValueError, "guard"):
                SERVICE_GUARD()
            ghost["Mounts"][1]["RW"] = False
            ghost["Config"]["Entrypoint"] = ["docker-entrypoint.sh"]
            with self.assertRaisesRegex(ValueError, "unguarded"):
                SERVICE_GUARD()
            ghost["Config"]["Entrypoint"] = ["/bin/sh", "/run/wtf-adsb-privacy-entrypoint.sh"]
            for destination in ("/run", "/var/lib/ghost/content/images"):
                with self.subTest(destination=destination):
                    ghost["Mounts"].append(
                        {"Type": "bind", "Source": "/tmp", "Destination": destination, "RW": True}
                    )
                    with self.assertRaisesRegex(ValueError, "mounts differ"):
                        SERVICE_GUARD()
                    ghost["Mounts"].pop()
            ghost["Config"]["Env"].append("UNEXPECTED_SETTING=1")
            with self.assertRaisesRegex(ValueError, "changed"):
                SERVICE_GUARD()
            ghost["Config"]["Env"].pop()
            ghost["Config"]["WorkingDir"] = "/unexpected"
            with self.assertRaisesRegex(ValueError, "changed"):
                SERVICE_GUARD()
            ghost["Config"]["WorkingDir"] = ""
            ghost["HostConfig"]["Privileged"] = True
            with self.assertRaisesRegex(ValueError, "changed"):
                SERVICE_GUARD()
            ghost["HostConfig"]["Privileged"] = False
            mysql = services[ids["mysql"]]
            mysql["Config"]["Cmd"].append("--skip-grant-tables")
            with self.assertRaisesRegex(ValueError, "changed"):
                SERVICE_GUARD()
            mysql["Config"]["Cmd"].pop()
            mysql["HostConfig"]["PortBindings"] = {"3306/tcp": [{"HostPort": "3306"}]}
            with self.assertRaisesRegex(ValueError, "changed"):
                SERVICE_GUARD()
            mysql["HostConfig"]["PortBindings"] = {}
            mysql["NetworkSettings"]["Networks"]["unexpected"] = {}
            with self.assertRaisesRegex(ValueError, "changed"):
                SERVICE_GUARD()

    def test_ghost_connection_refuses_wrong_database_and_password(self):
        path = self.compose / "secrets/ghost.production.json"
        original = json.loads(path.read_text())
        swap._ghost_connection()
        for key, value in (("host", "elsewhere"), ("database", "other"), ("password", "wrong")):
            with self.subTest(key=key):
                changed = json.loads(json.dumps(original))
                changed["database"]["connection"][key] = value
                path.write_text(json.dumps(changed))
                with self.assertRaisesRegex(ValueError, "does not match"):
                    swap._ghost_connection()
        path.write_text(json.dumps(original))
        original["database"]["connection"]["password"] = "synthetic\u0000password"
        path.write_text(json.dumps(original))
        (self.compose / "secrets/mysql_password").write_bytes(b"synthetic\0password")
        with self.assertRaisesRegex(ValueError, "does not match"):
            swap._ghost_connection()

    def test_quarantine_anchor_must_be_running_readonly_and_bound_to_candidates(self):
        image_id = "sha256:" + "d" * 64
        anchor = {
            "Id": "3" * 64,
            "Image": image_id,
            "Config": {
                "Image": swap.restore_ghost_backup.MYSQL,
                "Entrypoint": ["/bin/sleep"],
                "Cmd": ["infinity"],
                "User": "65534:65534",
                "Labels": {candidate.LABEL: self.token},
            },
            "HostConfig": {
                "NetworkMode": "none",
                "ReadonlyRootfs": True,
                "Privileged": False,
                "RestartPolicy": {"Name": "unless-stopped"},
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
                "Memory": 32 * 1024**2,
                "PidsLimit": 16,
            },
            "State": {
                "Running": True,
                "Paused": False,
                "Restarting": False,
                "Dead": False,
                "Status": "running",
            },
            "Mounts": [
                {
                    "Type": "volume",
                    "Name": candidate._name(self.token, "mysql"),
                    "Destination": "/var/lib/mysql",
                    "RW": False,
                },
                {
                    "Type": "volume",
                    "Name": candidate._name(self.token, "content"),
                    "Destination": "/protected/content",
                    "RW": False,
                },
            ],
        }

        def command(arguments, **_kwargs):
            if arguments[1] == "inspect":
                return json.dumps([anchor]).encode()
            if arguments[1:3] == ["image", "inspect"]:
                return image_id.encode()
            raise AssertionError("Unexpected Docker command")

        with (
            patch.object(candidate, "_container_exists", return_value=True),
            patch.object(candidate, "_run", side_effect=command),
        ):
            ANCHOR_GUARD(self.token, create=False)
            anchor["Mounts"][1]["RW"] = True
            with self.assertRaisesRegex(ValueError, "mounts changed"):
                ANCHOR_GUARD(self.token, create=False)
            anchor["Mounts"][1]["RW"] = False
            anchor["State"]["Running"] = False
            with self.assertRaisesRegex(ValueError, "protection changed"):
                ANCHOR_GUARD(self.token, create=False)
            anchor["State"]["Running"] = True
            anchor["HostConfig"]["Privileged"] = True
            with self.assertRaisesRegex(ValueError, "protection changed"):
                ANCHOR_GUARD(self.token, create=False)
        with patch.object(candidate, "_container_exists", return_value=False):
            with self.assertRaisesRegex(ValueError, "protection is missing"):
                ANCHOR_GUARD(self.token, create=False)

    def test_candidate_volume_allows_only_its_running_anchor(self):
        anchor_id = "3" * 64
        paths = {"mysql": ("live", "prepared", Path("/live"), Path("/prepared"))}
        with (
            patch.object(candidate, "_unused"),
            patch.object(candidate, "_run", return_value=anchor_id.encode()),
        ):
            UNUSED_GUARD(paths, anchor_id=anchor_id)
        with patch.object(candidate, "_unused"), patch.object(candidate, "_run", return_value=b""):
            with self.assertRaisesRegex(ValueError, "unexpected running user"):
                UNUSED_GUARD(paths, anchor_id=anchor_id)
        with (
            patch.object(candidate, "_unused"),
            patch.object(candidate, "_run", return_value=(anchor_id + "\n" + "4" * 64).encode()),
        ):
            with self.assertRaisesRegex(ValueError, "unexpected running user"):
                UNUSED_GUARD(paths, anchor_id=anchor_id)


if __name__ == "__main__":
    unittest.main()
