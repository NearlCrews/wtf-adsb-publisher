"""Host maintenance templates render privately and cannot inject shell syntax."""

import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import render_host_maintenance as renderer

ROOT = Path(__file__).resolve().parents[1]
SETTINGS = {
    "engine_root": "/srv/aircraft/engine",
    "publisher_root": "/srv/aircraft/publisher",
    "host_root": "/srv/compose/adsb",
    "systemd_root": "/srv/compose/systemd",
    "remote_ssh": "/srv/secure/website",
    "flightaware_key": "/srv/secure/flightaware-key",
    "user_units": "/srv/user-units",
    "user": "adsb",
    "ssh_user": "deploy",
    "peer_hint": "adsb-site",
}


class HostMaintenanceTemplatesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_rendered_scripts_and_tests_compile_in_a_private_directory(self):
        destination = self.root / "rendered"
        result = renderer.render(SETTINGS, destination)
        files = [path for path in destination.rglob("*") if path.is_file()]
        self.assertEqual(result["files"], len(files))
        self.assertGreaterEqual(len(files), 10)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o700)
        for path in files:
            content = path.read_text()
            self.assertNotRegex(content, renderer.TOKEN)
            if path.suffix == ".py":
                ast.parse(content, filename=str(path))
            expected_mode = 0o700 if path.parent.name == "scripts" else 0o600
            self.assertEqual(path.stat().st_mode & 0o777, expected_mode)
        with self.assertRaises(FileExistsError):
            renderer.render(SETTINGS, destination)

    def test_shell_metacharacters_and_relative_paths_are_rejected(self):
        for key, value in (("user", "user;id"), ("host_root", "/srv/../private"), ("peer_hint", "$(id)")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                renderer.render({**SETTINGS, key: value}, self.root / key)
            self.assertFalse((self.root / key).exists())

    def test_rendered_nas_verifier_suite(self):
        destination = self.root / "rendered"
        renderer.render({**SETTINGS, "host_root": str(destination)}, destination)
        subprocess.run(
            [sys.executable, str(destination / "tests/test_verify_nas_mirror.py")],
            check=True,
            capture_output=True,
            text=True,
        )

    def test_unrecognized_or_malformed_tokens_do_not_render(self):
        templates = self.root / "templates"
        templates.mkdir()
        (templates / "bad.py.in").write_text("value = '@@NOT-VALID@@'\n")
        with patch.object(renderer, "TEMPLATES", templates):
            with self.assertRaisesRegex(ValueError, "Unresolved"):
                renderer.render(SETTINGS, self.root / "rendered")

    def test_cli_requires_private_settings_and_does_not_print_them(self):
        settings = self.root / "settings.json"
        settings.write_text(json.dumps(SETTINGS))
        settings.chmod(0o600)
        command = [
            sys.executable,
            str(ROOT / "tools/render_host_maintenance.py"),
            "--settings",
            str(settings),
            "--destination",
            str(self.root / "output"),
        ]
        result = subprocess.run(command, check=True, capture_output=True, text=True)
        self.assertEqual(set(json.loads(result.stdout)), {"files"})
        self.assertNotIn(SETTINGS["remote_ssh"], result.stdout)
        settings.chmod(0o644)
        command[-1] = str(self.root / "other")
        self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)


if __name__ == "__main__":
    unittest.main()
