"""The offline privacy renderer uses a held copy and a private new workspace."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import render_privacy_release as render
from tools import verify_privacy_static_release as verify
from wtf_adsb_publisher import public_events


class PrivacyRendererTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir(mode=0o700)
        self.ledger = self.root / "ledger.json"
        self.snapshot = self.root / "snapshot.json"
        self.config = self.root / "config.json"
        self.output = self.artifacts / "release"
        ledger = public_events.new_ledger("2026-01-01")
        inventory = {"complete": True, "total": 0, "as_of_utc": "2026-12-01T00:00:00Z", "posts": []}
        snapshot = public_events.export_snapshot(
            ledger, mode="published", as_of=inventory["as_of_utc"], inventory=inventory
        )
        for path, value in (
            (self.ledger, {**ledger, "privacy_ledger_staging": True}),
            (self.snapshot, snapshot),
            (self.config, {}),
        ):
            path.write_text(json.dumps(value))
            path.chmod(0o600)
        self.args = (self.ledger, self.snapshot, self.config, self.output)
        patches = (
            patch.object(render, "ARTIFACTS", self.artifacts),
            patch.object(render, "_isolated_network", return_value=True),
            patch.object(
                render.public_events,
                "load_config",
                return_value={"production": True, "state_dir": str(self.root)},
            ),
            patch.object(render.plugins, "identity", return_value={"plugin": "site-media", "settings": {}}),
            patch.object(render.run_autopilot, "airframe_photos", return_value=({}, {})),
            patch.object(render.run_autopilot, "build_site", side_effect=self.build),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def build(self, snapshot_path, snapshot, ledger, config, work, **options):
        self.assertNotIn("privacy_ledger_staging", ledger)
        self.assertEqual(snapshot_path, self.snapshot)
        self.assertTrue(config["production"])
        self.assertIsNone(options["basemaps"])
        site = work / "site"
        site.mkdir()
        (site / "index.html").write_text("synthetic page")
        (site / "event-snapshot.json").write_text(json.dumps(snapshot))
        files = {p.name: __import__("hashlib").sha256(p.read_bytes()).hexdigest() for p in site.iterdir()}
        return site, files

    def test_builds_a_receiver_valid_archive_without_changing_the_held_ledger(self):
        original = self.ledger.read_bytes()
        result = render.render(*self.args)
        self.assertEqual(self.ledger.read_bytes(), original)
        self.assertEqual(result["files"], 2)
        self.assertEqual((self.output / "release.tar.gz").stat().st_mode & 0o777, 0o600)
        with (
            tempfile.TemporaryDirectory() as temporary,
            (self.output / "release.tar.gz").open("rb") as source,
        ):
            site = verify.receiver.read_release(source, result["release_sha256"], Path(temporary))
            self.assertEqual((site / "index.html").read_text(), "synthetic page")
        with self.assertRaisesRegex(ValueError, "new private"):
            render.render(*self.args)

    def test_refuses_network_and_an_unheld_ledger(self):
        with patch.object(render, "_isolated_network", return_value=False):
            with self.assertRaisesRegex(ValueError, "isolated network"):
                render.render(*self.args)
        value = json.loads(self.ledger.read_text())
        del value["privacy_ledger_staging"]
        self.ledger.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, "held ledger"):
            render.render(*self.args)
        self.assertFalse(self.output.exists())

    def test_removes_partial_output_if_input_changes_during_build(self):
        original = self.build

        def change(*args, **kwargs):
            result = original(*args, **kwargs)
            self.snapshot.write_text(self.snapshot.read_text() + " ")
            return result

        with patch.object(render.run_autopilot, "build_site", side_effect=change):
            with self.assertRaisesRegex(ValueError, "input changed"):
                render.render(*self.args)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
