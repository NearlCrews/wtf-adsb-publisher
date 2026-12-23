"""The exchange stays held and must match its prepared case evidence."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import privacy_ghost_exchange as exchange
from tools import privacy_ghost_swap as swap
from tools import run_container_job as jobs


class GhostExchangeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.transaction = self.root / "transaction"
        self.transaction.mkdir(mode=0o700)
        self.token, self.package, self.case, self.local = "a" * 32, "b" * 64, "c" * 64, "d" * 64
        self.guard = "e" * 64
        self.signature = [1] * len(exchange.swap.privacy_ghost_candidate.SIGNATURE_FIELDS)
        self.manifest = {"guard_sha256": self.guard}
        self.source = {
            "configuration": {"mysql_root_password": self.signature},
            "volumes": {"mysql": "1:2", "content": "1:3"},
        }
        self.candidates = {
            "phase": "ready",
            "root_password_signature": self.signature,
            "identities": {"mysql": "1:4", "content": "1:5"},
            "digests": {"mysql": "f" * 64, "content": "0" * 64},
        }
        self.installs = 0
        self.interrupt = False
        patches = (
            patch.object(swap, "_require_root"),
            patch.object(swap, "_transaction", return_value=self.transaction),
            patch.object(swap, "BACKUP_LOCK", self.root / "backup.lock"),
            patch.object(swap, "_control"),
            patch.object(swap, "_mount", return_value=self.root),
            patch.object(swap, "_validate_record", side_effect=lambda value, _token: value),
            patch.object(swap, "prepare", side_effect=self.make_plan),
            patch.object(swap, "install", side_effect=self.install),
            patch.object(exchange.quiesce, "_docker_guard"),
            patch.object(exchange.quiesce, "_manifest", return_value=self.manifest),
            patch.object(exchange.quiesce, "_record", return_value=self.source),
            patch.object(exchange.quiesce, "_verify", return_value=self.source),
            patch.object(exchange.quiesce, "_states", return_value={"mysql": "stopped", "ghost": "stopped"}),
            patch.object(exchange.payloads, "verify"),
            patch.object(exchange.prepare, "_read", return_value=self.candidates),
            patch.object(exchange.prepare, "_validate_ready"),
            patch.object(exchange.baseline, "compare_package"),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def make_plan(self, *_args):
        components = {
            kind: {
                "original_identity": self.source["volumes"][kind],
                "candidate_identity": self.candidates["identities"][kind],
                "candidate_sha256": self.candidates["digests"][kind],
            }
            for kind in ("mysql", "content")
        }
        jobs.private_json(
            self.transaction / "volume-swap.json",
            {
                "phase": "held",
                "package_sha256": self.package,
                "case_sha256": self.case,
                "guard_sha256": self.guard,
                "configuration": self.source["configuration"],
                "components": components,
            },
        )

    def install(self, *_args):
        self.installs += 1
        if self.interrupt:
            self.interrupt = False
            raise RuntimeError("interrupted")
        return {"held": True, "exchanged": 2}

    def exchange(self):
        return exchange.exchange(self.transaction, self.token, self.package, self.case, self.local)

    def test_resumes_existing_matching_exchange_plan(self):
        self.interrupt = True
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.exchange()
        self.assertEqual(self.exchange(), {"held": True, "exchanged": 2})
        self.assertEqual(self.installs, 2)

    def test_changed_candidate_evidence_refuses_install(self):
        self.make_plan()
        self.candidates["digests"]["content"] = "1" * 64
        with self.assertRaisesRegex(ValueError, "held candidates"):
            self.exchange()
        self.assertEqual(self.installs, 0)

    def test_unready_candidates_refuse_before_plan(self):
        self.candidates["phase"] = "building"
        with self.assertRaisesRegex(ValueError, "not ready"):
            self.exchange()
        self.assertFalse((self.transaction / "volume-swap.json").exists())

    def test_verify_requires_both_exchanges_and_never_installs(self):
        self.make_plan()
        paths = {kind: ("live", "candidate", self.root, self.root) for kind in ("mysql", "content")}
        with (
            patch.object(swap, "_service_guard"),
            patch.object(swap, "_configuration", return_value=self.source["configuration"]),
            patch.object(swap, "_paths", return_value=paths),
            patch.object(swap, "_anchor", return_value="anchor") as anchor,
            patch.object(swap, "_unused"),
            patch.object(swap, "_state", return_value="exchanged") as state,
        ):
            result = exchange.verify(self.transaction, self.token, self.package, self.case, self.local)
            self.assertEqual(result, {"held": True, "exchanged": 2})
            self.assertEqual(anchor.call_count, 2)
            anchor.assert_called_with(self.token, create=False)
            self.assertEqual(state.call_count, 4)
            self.assertEqual(self.installs, 0)
            state.return_value = "original"
            with self.assertRaisesRegex(ValueError, "incomplete"):
                exchange.verify(self.transaction, self.token, self.package, self.case, self.local)
            self.assertEqual(self.installs, 0)

    def test_held_exchange_rechecks_its_evidence_after_the_caller(self):
        self.make_plan()
        paths = {kind: ("live", "candidate", self.root, self.root) for kind in ("mysql", "content")}
        with (
            patch.object(swap, "_service_guard"),
            patch.object(swap, "_configuration", return_value=self.source["configuration"]),
            patch.object(swap, "_paths", return_value=paths),
            patch.object(swap, "_anchor", return_value="anchor"),
            patch.object(swap, "_unused"),
            patch.object(swap, "_state", return_value="exchanged"),
        ):
            with self.assertRaisesRegex(ValueError, "held candidates"):
                with exchange.held_exchange(
                    self.transaction, self.token, self.package, self.case, self.local
                ):
                    self.candidates["digests"]["content"] = "1" * 64

    def test_verify_rejects_a_prepared_but_unfinished_exchange(self):
        self.make_plan()
        path = self.transaction / "volume-swap.json"
        record = exchange.publisher._read_json(path)
        record["phase"] = "prepared"
        jobs.private_json(path, record)
        with self.assertRaisesRegex(ValueError, "not held"):
            exchange.verify(self.transaction, self.token, self.package, self.case, self.local)
        self.assertEqual(self.installs, 0)


if __name__ == "__main__":
    unittest.main()
