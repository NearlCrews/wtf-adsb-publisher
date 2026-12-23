"""Privacy renders stay bound to held inputs and isolated container execution."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools import privacy_render_coordinator as renderer
from wtf_adsb_publisher import public_events


class PrivacyRenderCoordinatorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.transaction = self.root / "transaction"
        self.transaction.mkdir(mode=0o700)
        self.config = self.root / "publisher.json"
        self.config.write_text("{}")
        self.config.chmod(0o600)
        self.request = self.root / "request.json"
        self.request.write_text(
            json.dumps(
                {"terms": ["private-fixture-term"], "record_ids": [str(uuid.uuid4())], "identifiers": []}
            )
        )
        self.request.chmod(0o600)
        self.hold = self.root / "activation.hold"
        self.hold.touch(mode=0o600)
        ledger = public_events.new_ledger("2026-01-01")
        inventory = {"complete": True, "total": 0, "as_of_utc": "2026-12-01T00:00:00Z", "posts": []}
        self.snapshot = public_events.export_snapshot(
            ledger, mode="published", as_of=inventory["as_of_utc"], inventory=inventory
        )
        self.archive = self.root / "source.tar.gz"
        self.make_archive(self.archive, self.snapshot)
        self.source_sha = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        mounts = [
            {"type": "bind", "target": "/state", "source": str(self.state)},
            {
                "type": "bind",
                "target": "/config/publisher.json",
                "source": str(self.config),
                "read_only": True,
            },
            {"type": "bind", "target": "/config/secret", "source": "/secret", "read_only": True},
        ]
        service = {"user": f"{os.geteuid()}:{os.getegid()}", "read_only": True, "volumes": mounts}
        self.runner = SimpleNamespace(
            docker=SimpleNamespace(configuration=lambda: {"services": {"publish": service}}),
            signature=lambda: ("sha256:" + "a" * 64, "b" * 64),
        )
        self.calls = []
        self.output_snapshot = self.snapshot
        self.fail_run = False
        self.fail_cleanup = False

    @staticmethod
    def make_archive(path, snapshot):
        files = {
            "index.html": b"fixture",
            "publication.json": b'{"mode":"production"}',
            "event-snapshot.json": json.dumps(snapshot).encode(),
        }
        manifest = json.dumps(
            {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
        ).encode()
        with tarfile.open(path, "w:gz") as archive:
            for name, data in [
                ("manifest.json", manifest),
                *((f"site/{key}", value) for key, value in files.items()),
            ]:
                item = tarfile.TarInfo(name)
                item.size = len(data)
                archive.addfile(item, io.BytesIO(data))
        path.chmod(0o600)

    def run_container(self, command, **_kwargs):
        self.calls.append(command)
        if command[1] == "run":
            if self.fail_run:
                raise subprocess.CalledProcessError(1, command)
            mount = next(
                value
                for value in command
                if value.startswith("type=bind,source=")
                and value.endswith(",target=/app/artifacts/ghost-theme")
            )
            work = Path(
                mount.removeprefix("type=bind,source=").removesuffix(",target=/app/artifacts/ghost-theme")
            )
            output = work / "rendered"
            output.mkdir(mode=0o700)
            self.make_archive(output / "release.tar.gz", self.output_snapshot)
            digest = hashlib.sha256((output / "release.tar.gz").read_bytes()).hexdigest()
            return subprocess.CompletedProcess(
                command,
                0,
                json.dumps(
                    {"release_sha256": digest, "snapshot_id": self.snapshot["snapshot_id"], "files": 3}
                ).encode(),
                b"",
            )
        if command[1] == "inspect":
            return subprocess.CompletedProcess(
                command, 0 if self.fail_cleanup else 1, b"", b"" if self.fail_cleanup else b"No such object"
            )
        return subprocess.CompletedProcess(command, 0, b"", b"")

    def build(self):
        return renderer.build(
            self.runner,
            self.transaction,
            self.state,
            self.archive,
            self.source_sha,
            self.snapshot["snapshot_id"],
            "c" * 64,
            self.request,
            self.hold,
        )

    def test_isolated_render_is_private_and_idempotent(self):
        with patch.object(renderer.subprocess, "run", side_effect=self.run_container):
            result = self.build()
            self.assertEqual(result, self.build())
        self.assertEqual(sum(command[1] == "run" for command in self.calls), 1)
        command = self.calls[0]
        for flag in ("--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges"):
            self.assertIn(flag, command)
        self.assertIn("sha256:" + "a" * 64, command)
        self.assertFalse(any("/config/secret" in value for value in command))
        self.assertTrue(any("target=/state,readonly" in value for value in command))
        self.assertEqual(result[0].stat().st_mode & 0o777, 0o600)
        self.config.write_text('{"changed":true}')
        with patch.object(renderer.subprocess, "run", side_effect=self.run_container):
            with self.assertRaisesRegex(ValueError, "different privacy evidence"):
                self.build()

    def test_cleanup_after_failure_and_uncertain_cleanup_blocks_retry(self):
        self.fail_run = True
        with patch.object(renderer.subprocess, "run", side_effect=self.run_container):
            with self.assertRaises(subprocess.CalledProcessError):
                self.build()
            self.assertFalse(list(self.transaction.glob(".privacy-render-*")))
            self.fail_cleanup = True
            with self.assertRaisesRegex(ValueError, "cleanup requires inspection"):
                self.build()
            workspace = next(self.transaction.glob(".privacy-render-*"))
            self.assertTrue((workspace / "container.json").is_file())
            with self.assertRaisesRegex(ValueError, "interrupted privacy renderer"):
                self.build()
            shutil.rmtree(workspace)

    def test_renderer_cannot_substitute_a_different_snapshot(self):
        self.output_snapshot = dict(self.snapshot, unexpected="value")
        with patch.object(renderer.subprocess, "run", side_effect=self.run_container):
            with self.assertRaisesRegex(ValueError, "Rendered snapshot differs"):
                self.build()
        self.assertFalse((self.transaction / "rendered-site").exists())

    def test_input_changes_during_render_refuse_publication(self):
        original = self.run_container

        def mutate(command, **kwargs):
            result = original(command, **kwargs)
            if command[1] == "run":
                self.config.write_text('{"changed":true}')
            return result

        with patch.object(renderer.subprocess, "run", side_effect=mutate):
            with self.assertRaisesRegex(ValueError, "runtime changed"):
                self.build()
        self.assertFalse((self.transaction / "rendered-site").exists())


if __name__ == "__main__":
    unittest.main()
