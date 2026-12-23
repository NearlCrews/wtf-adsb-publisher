"""Image builds retain the immutable image selected by scheduled jobs."""

import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools import build_publisher_image as build


class PublisherImageBuildTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / "jobs.json"
        self.config.write_text("{}")
        self.config.chmod(0o600)
        self.active = "sha256:" + "a" * 64
        self.other = "sha256:" + "b" * 64
        self.target = "wtf-adsb-publisher:local"
        self.retained = "wtf-adsb-publisher:runtime-" + "a" * 64
        self.images = {self.target: self.active, self.active: self.active}
        self.events = []
        self.locked = False
        settings = {"activation_hold": str(self.root / "activation.hold")}
        patches = (
            patch.object(build.jobs, "load_config", return_value=settings),
            patch.object(
                build.jobs, "Runner", return_value=SimpleNamespace(signature=lambda: (self.active, "x"))
            ),
            patch.object(build.jobs, "locked", side_effect=self.lock),
            patch.object(build.subprocess, "run", side_effect=self.command),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    @contextmanager
    def lock(self, _path, **_kwargs):
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    def command(self, command, **_kwargs):
        self.events.append(command)
        if command[1:3] == ["image", "inspect"]:
            value = self.images.get(command[-1])
            return subprocess.CompletedProcess(
                command, 0 if value else 1, (value or "") + "\n", "" if value else "No such image"
            )
        if command[1:3] == ["image", "tag"]:
            self.assertTrue(self.locked)
            self.images[command[-1]] = self.images[command[-2]]
            return subprocess.CompletedProcess(command, 0)
        if command[1] == "build":
            if self.config.exists():
                self.assertTrue(self.locked)
            self.images[self.target] = self.other
            if self.active not in self.images.values():
                self.images.pop(self.active, None)
            return subprocess.CompletedProcess(command, 0)
        raise AssertionError(command)

    def test_build_tags_active_image_before_replacing_build_target(self):
        build.build(self.target, self.config)
        self.assertEqual(self.images[self.retained], self.active)
        self.assertEqual(self.images[self.target], self.other)
        tag_index = next(i for i, command in enumerate(self.events) if command[1:3] == ["image", "tag"])
        build_index = next(i for i, command in enumerate(self.events) if command[1] == "build")
        self.assertLess(tag_index, build_index)
        self.assertFalse(self.locked)

    def test_different_build_target_does_not_tag_active_image(self):
        self.images[self.target] = self.other
        build.build(self.target, self.config)
        self.assertFalse(any(command[1:3] == ["image", "tag"] for command in self.events))

    def test_missing_active_image_refuses_build(self):
        self.images.pop(self.active)
        with self.assertRaisesRegex(ValueError, "unavailable"):
            build.build(self.target, self.config)
        self.assertFalse(any(command[1] == "build" for command in self.events))

    def test_conflicting_retained_tag_refuses_build(self):
        self.images[self.retained] = self.other
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            build.build(self.target, self.config)
        self.assertFalse(any(command[1] == "build" for command in self.events))

    def test_without_deployed_configuration_builds_normally(self):
        self.config.unlink()
        build.build(self.target, self.config)
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0][1], "build")

    def test_accepts_setup_directory_mode_but_rejects_group_writes(self):
        self.root.chmod(0o750)
        build.build(self.target, self.config)
        self.root.chmod(0o770)
        with self.assertRaisesRegex(ValueError, "private"):
            build.build(self.target, self.config)


if __name__ == "__main__":
    unittest.main()
