"""Ghost candidate preparation retains originals and recovers interrupted builds."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import privacy_ghost_prepare as prepare
from tools import privacy_ghost_swap as swap
from tools import stage_privacy_publisher as publisher


class GhostPrepareTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.transaction = self.root / "transaction"
        self.transaction.mkdir(mode=0o700)
        self.token, self.package, self.case, self.local = "a" * 32, "b" * 64, "c" * 64, "d" * 64
        self.volumes = {}
        self.cleaned = []
        self.interrupt = None
        self.signature = [1] * len(prepare.candidate.SIGNATURE_FIELDS)
        self.source = {"services": {"mysql": "1" * 64, "ghost": "2" * 64}}
        patches = (
            patch.object(swap, "_require_root"),
            patch.object(swap, "_transaction", return_value=self.transaction),
            patch.object(swap, "BACKUP_LOCK", self.root / "backup.lock"),
            patch.object(swap, "_configuration", return_value={"mysql_root_password": self.signature}),
            patch.object(swap, "_mount", side_effect=self.mount),
            patch.object(prepare.quiesce, "_docker_guard"),
            patch.object(prepare.quiesce, "_verify", return_value=self.source),
            patch.object(prepare.quiesce, "_states", return_value={"mysql": "stopped", "ghost": "stopped"}),
            patch.object(prepare.baseline, "compare_package"),
            patch.object(prepare.candidate, "_volume_exists", side_effect=lambda name: name in self.volumes),
            patch.object(prepare.candidate, "_container_exists", return_value=False),
            patch.object(prepare.candidate, "prepare_mysql", side_effect=self.mysql),
            patch.object(prepare.candidate, "prepare_content", side_effect=self.content),
            patch.object(prepare.candidate, "cleanup", side_effect=self.cleanup),
            patch.object(prepare.volume, "identity", side_effect=lambda path: self.volumes[path.name][0]),
            patch.object(
                prepare.volume, "digest_tree", side_effect=lambda path, _kind: self.volumes[path.name][1]
            ),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def mount(self, name, **_kwargs):
        return self.root / name

    def mysql(self, _source, _sql, _password, token, *, record_identity, **_kwargs):
        name = prepare.candidate._name(token, "mysql")
        self.volumes[name] = ("1:2", "e" * 64)
        if self.interrupt == "before_identity":
            self.interrupt = None
            raise RuntimeError("interrupted allocation")
        record_identity("mysql", "1:2")
        if self.interrupt == "after_identity":
            self.interrupt = None
            raise RuntimeError("interrupted preparation")
        return {"root_password_signature": self.signature}

    def content(self, _content, token, *, record_identity, **_kwargs):
        name = prepare.candidate._name(token, "content")
        self.volumes[name] = ("1:3", "f" * 64)
        record_identity("content", "1:3")
        return {}

    def cleanup(self, token, *, identities):
        for kind, identity in identities.items():
            name = prepare.candidate._name(token, kind)
            if name in self.volumes and self.volumes[name][0] != identity:
                raise ValueError("Ghost candidate volume may contain original data")
        self.cleaned.append(dict(identities))
        self.volumes.clear()

    def prepare(self):
        return prepare.prepare(self.transaction, self.token, self.package, self.case, self.local)

    def test_prepares_and_rechecks_both_candidates(self):
        self.assertEqual(self.prepare(), {"held": True, "candidates": 2})
        self.assertEqual(self.prepare(), {"held": True, "candidates": 2})
        self.assertEqual(self.cleaned, [])
        record = publisher._read_json(self.transaction / "candidates.json")
        self.assertEqual(record["phase"], "ready")
        self.assertEqual(set(record["identities"]), {"mysql", "content"})

    def test_recovers_candidate_allocated_before_or_after_identity_was_saved(self):
        for step in ("before_identity", "after_identity"):
            with self.subTest(step=step):
                self.interrupt = step
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    self.prepare()
                self.assertEqual(self.prepare(), {"held": True, "candidates": 2})
                self.assertEqual(self.cleaned[-1], {"mysql": "1:2"})
                (self.transaction / "candidates.json").unlink()
                self.volumes.clear()

    def test_refuses_unrecorded_candidate_and_changed_ready_volume(self):
        name = prepare.candidate._name(self.token, "mysql")
        self.volumes[name] = ("1:2", "e" * 64)
        with self.assertRaisesRegex(ValueError, "Unrecorded"):
            self.prepare()
        self.assertEqual(self.cleaned, [])
        self.volumes.clear()
        self.prepare()
        self.volumes[name] = ("1:2", "0" * 64)
        with self.assertRaisesRegex(ValueError, "candidate changed"):
            self.prepare()
        self.assertEqual(self.cleaned, [])

    def test_exchange_journal_prevents_candidate_cleanup(self):
        self.interrupt = "after_identity"
        with self.assertRaises(RuntimeError):
            self.prepare()
        (self.transaction / "volume-swap.json").write_text("synthetic")
        with self.assertRaisesRegex(ValueError, "already has a journal"):
            self.prepare()
        self.assertEqual(self.cleaned, [])

    def test_exchange_journal_symlink_prevents_candidate_cleanup(self):
        self.interrupt = "after_identity"
        with self.assertRaises(RuntimeError):
            self.prepare()
        (self.transaction / "volume-swap.json").symlink_to(self.root / "missing")
        with self.assertRaisesRegex(ValueError, "already has a journal"):
            self.prepare()
        self.assertEqual(self.cleaned, [])


if __name__ == "__main__":
    unittest.main()
