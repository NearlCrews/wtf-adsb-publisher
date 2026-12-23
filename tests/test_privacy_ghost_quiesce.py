"""The website source stops only behind its case-bound durable hold."""

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import privacy_ghost_quiesce as quiesce
from tools import privacy_ghost_swap as swap


class DockerGuardTests(unittest.TestCase):
    def test_requires_default_local_daemon(self):
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(quiesce.candidate, "_run", side_effect=[b"default\n", b"/var/lib/docker\n"]),
        ):
            quiesce._docker_guard()
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(quiesce.candidate, "_run", side_effect=[b"other\n", b"/var/lib/docker\n"]),
            self.assertRaisesRegex(ValueError, "local Docker daemon"),
        ):
            quiesce._docker_guard()
        with (
            patch.dict(os.environ, {"DOCKER_HOST": "tcp://example"}, clear=True),
            self.assertRaisesRegex(ValueError, "local Docker environment"),
        ):
            quiesce._docker_guard()


class GhostQuiesceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.control = root / "control"
        self.control.mkdir(mode=0o755)
        self.transactions = self.control / "transactions"
        self.transactions.mkdir(mode=0o700)
        self.token, self.package_sha, self.case, self.local = "a" * 32, "b" * 64, "c" * 64, "d" * 64
        self.transaction = self.transactions / ("privacy-cutover-" + self.token)
        self.transaction.mkdir(mode=0o700)
        (self.transaction / "package.tar").write_bytes(b"synthetic")
        (self.transaction / "package.tar").chmod(0o600)
        self.guard = root / "guard"
        self.guard.write_bytes(b"synthetic guard")
        self.guard.chmod(0o755)
        self.guard_sha = hashlib.sha256(self.guard.read_bytes()).hexdigest()
        self.manifest = {
            "local_transaction_token": self.token,
            "case_sha256": self.case,
            "local_transaction_sha256": self.local,
            "guard_sha256": self.guard_sha,
        }
        self.services = {"mysql": "1" * 64, "ghost": "2" * 64}
        self.states = {"mysql": "running", "ghost": "running"}
        self.identities = {"mysql": "1:2", "content": "1:3"}
        self.configuration = {key: [1, 2, 3] for key in swap.CONFIGURATION_FILES}
        self.stops = []
        self.fail_after_stop = None
        patches = (
            patch.object(swap, "CONTROL", self.control),
            patch.object(swap, "TRANSACTIONS", self.transactions),
            patch.object(swap, "GUARD", self.guard),
            patch.object(swap, "BACKUP_LOCK", root / "backup.lock"),
            patch.object(swap, "_require_root"),
            patch.object(swap, "_configuration", side_effect=lambda: self.configuration),
            patch.object(swap, "_service_guard", side_effect=self.service_guard),
            patch.object(swap, "_mount", return_value=root),
            patch.object(quiesce, "_volume_identities", side_effect=lambda: self.identities),
            patch.object(quiesce, "_docker_guard"),
            patch.object(quiesce.baseline, "inspect_package", side_effect=lambda *_: self.manifest),
            patch.object(quiesce.baseline, "compare_package"),
            patch.object(quiesce.payloads, "extract", side_effect=self.extract),
            patch.object(quiesce.payloads, "verify"),
            patch.object(quiesce.source, "dump", side_effect=self.dump),
            patch.object(quiesce.candidate, "_run", side_effect=self.run_docker),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def extract(self, *_args):
        (self.transaction / "payloads").mkdir(mode=0o700)

    @staticmethod
    def dump(_container, destination):
        destination.write_bytes(b"synthetic dump")
        destination.chmod(0o600)

    def service_guard(self, states):
        if states != self.states:
            raise ValueError("Unexpected source state")
        return self.services.copy()

    def run_docker(self, args, **_kwargs):
        if args[1] == "inspect":
            service = next(name for name, value in self.services.items() if value == args[-1])
            return b"true\n" if self.states[service] == "running" else b"false\n"
        if args[1] == "stop":
            service = next(name for name, value in self.services.items() if value == args[-1])
            self.assertTrue((self.control / "cutover.hold").is_file())
            self.states[service] = "stopped"
            self.stops.append(service)
            if self.fail_after_stop == service:
                self.fail_after_stop = None
                raise RuntimeError("interrupted")
            return b""
        raise AssertionError(args)

    def begin(self):
        return quiesce.begin(self.transaction, self.token, self.package_sha, self.case, self.local)

    def quiesce(self):
        return quiesce.quiesce(self.transaction, self.token, self.package_sha, self.case, self.local)

    def test_held_quiesce_stops_ghost_before_dump_and_mysql(self):
        self.assertEqual(self.begin(), {"held": True, "prepared": True})
        self.assertEqual(self.quiesce(), {"held": True, "stopped": True})
        self.assertEqual(self.stops, ["ghost", "mysql"])
        self.assertEqual(self.quiesce(), {"held": True, "stopped": True})
        self.assertEqual(self.stops, ["ghost", "mysql"])
        self.assertTrue((self.control / "cutover.hold").exists())

    def test_resumes_after_each_interrupted_stop(self):
        self.begin()
        self.fail_after_stop = "ghost"
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.quiesce()
        self.fail_after_stop = "mysql"
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.quiesce()
        self.assertEqual(self.quiesce(), {"held": True, "stopped": True})
        self.assertEqual(self.stops, ["ghost", "mysql"])

    def test_changed_source_leaves_mysql_running_and_hold_in_place(self):
        self.begin()
        with patch.object(quiesce.baseline, "compare_package", side_effect=ValueError("changed")):
            with self.assertRaisesRegex(ValueError, "changed"):
                self.quiesce()
        self.assertEqual(self.states, {"mysql": "running", "ghost": "stopped"})
        self.assertTrue((self.control / "cutover.hold").exists())

    def test_missing_hold_or_changed_configuration_never_stops_a_service(self):
        self.begin()
        (self.control / "cutover.hold").unlink()
        with self.assertRaises(FileNotFoundError):
            self.quiesce()
        self.assertEqual(self.stops, [])
        self.begin()
        self.configuration = {key: [9] for key in swap.CONFIGURATION_FILES}
        with self.assertRaisesRegex(ValueError, "configuration or volume identity changed"):
            self.quiesce()
        self.assertEqual(self.stops, [])

    def test_wrong_case_does_not_create_a_hold(self):
        self.manifest["case_sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.begin()
        self.assertFalse((self.control / "cutover.hold").exists())
        self.assertEqual(self.stops, [])

    def test_stopped_mysql_without_source_dump_cannot_continue(self):
        self.begin()
        self.states = {"mysql": "stopped", "ghost": "stopped"}
        with self.assertRaisesRegex(ValueError, "dump is missing"):
            self.quiesce()
        self.assertTrue((self.control / "cutover.hold").exists())


if __name__ == "__main__":
    unittest.main()
