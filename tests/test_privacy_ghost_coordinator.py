"""A remote Ghost phase must remain bound to its locally held case."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import privacy_ghost_coordinator as coordinator
from tools import privacy_ghost_receive as receive
from tools import privacy_ghost_swap as swap

INSPECT_PACKAGE = coordinator.baseline.inspect_package


class GhostCoordinatorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.token, self.case = "a" * 32, "b" * 64
        self.transaction = root / ("privacy-cutover-" + self.token)
        self.transaction.mkdir(mode=0o700)
        self.record = self.transaction / "transaction.json"
        self.record.write_text(
            json.dumps(
                {"phase": "held", "token": self.token, "evidence": [{"name": "case", "sha256": self.case}]}
            )
        )
        self.record.chmod(0o600)
        self.package = root / "package.tar"
        self.package.write_bytes(b"synthetic package")
        self.package.chmod(0o600)
        self.digest = hashlib.sha256(self.package.read_bytes()).hexdigest()
        self.manifest = {
            "local_transaction_token": self.token,
            "case_sha256": self.case,
            "local_transaction_sha256": hashlib.sha256(self.record.read_bytes()).hexdigest(),
        }
        self.verifications, self.calls = [], []
        patches = (
            patch.object(coordinator.local, "resume", side_effect=self.verify),
            patch.object(coordinator.baseline, "inspect_package", side_effect=lambda *_: self.manifest),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def verify(self, _runner, _transaction, *, verify_only):
        self.verifications.append(verify_only)
        return {"held": True}

    def transport(self, phase, evidence, stream):
        self.calls.append((phase, evidence.copy(), None if stream is None else stream.read()))
        return {"held": True, "received": True, "existing": False}

    def run_phase(self, phase="receive", transport=None):
        return coordinator.run_phase(
            object(), self.transaction, self.package, self.digest, phase, transport or self.transport
        )

    def test_verifies_local_hold_before_and_after_receiving(self):
        self.assertEqual(self.run_phase(), {"held": True, "received": True, "existing": False})
        self.assertEqual(self.verifications, [True, True])
        self.assertEqual(self.calls[0][2], b"synthetic package")
        self.assertEqual(self.calls[0][1]["case_sha256"], self.case)

    def test_wrong_local_evidence_never_calls_remote(self):
        self.manifest["case_sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "no longer matches"):
            self.run_phase()
        self.assertEqual(self.calls, [])

    def test_changed_local_transaction_is_detected_after_remote(self):
        def change(_phase, _evidence, _stream):
            self.record.write_text(self.record.read_text() + "\n")
            return {"held": True, "prepared": True}

        with self.assertRaisesRegex(ValueError, "no longer matches|changed"):
            self.run_phase("begin", change)
        self.assertEqual(self.verifications, [True, True])

    def test_bad_receipt_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "invalid phase receipt"):
            self.run_phase("prepare", lambda *_: {"held": True, "candidates": True})
        self.assertEqual(self.verifications, [True, True])

    def test_transport_failure_still_checks_local_hold(self):
        def fail(*_args):
            raise OSError("synthetic transport failure")

        with self.assertRaisesRegex(OSError, "synthetic transport failure"):
            self.run_phase("begin", fail)
        self.assertEqual(self.verifications, [True, True])

    def test_unknown_phase_cannot_call_transport(self):
        with self.assertRaisesRegex(ValueError, "coordination phase"):
            self.run_phase("release")
        self.assertEqual(self.calls, [])

    def test_verify_exchange_checks_local_hold_before_and_after_remote_verification(self):
        result = self.run_phase("verify-exchange", lambda *_: {"held": True, "exchanged": 2})
        self.assertEqual(result, {"held": True, "exchanged": 2})
        self.assertEqual(self.verifications, [True, True])

    def test_real_package_reaches_private_receiver_with_matching_case(self):
        from tests.test_privacy_ghost_payloads import GhostPayloadTests

        fixture = GhostPayloadTests("test_extracts_only_verified_held_payloads_with_private_permissions")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.token, fixture.case = self.token, self.case
        fixture.local = hashlib.sha256(self.record.read_bytes()).hexdigest()
        fixture.create_package()
        self.package, self.digest = fixture.package, fixture.digest
        control = self.transaction.parent / "website-control"
        control.mkdir(mode=0o755)
        control.chmod(0o755)

        def remote(phase, evidence, stream):
            return receive.run_phase(phase, stream=stream, **evidence)

        with (
            patch.object(coordinator.baseline, "inspect_package", INSPECT_PACKAGE),
            patch.object(swap, "CONTROL", control),
            patch.object(swap, "TRANSACTIONS", control / "transactions"),
            patch.object(swap, "_require_root"),
        ):
            self.assertEqual(
                self.run_phase(transport=remote), {"held": True, "received": True, "existing": False}
            )
        destination = control / "transactions" / ("privacy-cutover-" + self.token) / "package.tar"
        self.assertEqual(hashlib.sha256(destination.read_bytes()).hexdigest(), self.digest)


if __name__ == "__main__":
    unittest.main()
