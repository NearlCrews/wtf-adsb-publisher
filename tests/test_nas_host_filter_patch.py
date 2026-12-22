"""The host mirror never uses partially written optional filter rules."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

PATCH = Path(__file__).resolve().parents[1] / "deploy/host/nas-host-backup-filters.patch"
HELPER = "/usr/local/sbin/wtf-adsb-nas-backup-filters"
SNAPSHOT = "/opt/docker-compose/adsb/manual-backups/wtf-adsb-coordinated-20261222T172858Z"
LOCAL = SNAPSHOT + "/local-restore-drill/***"
SITE = SNAPSHOT + "/site-restore-drill/***"


def filter_snippet():
    lines = PATCH.read_text().splitlines()
    start = next(index for index, line in enumerate(lines) if line.startswith("+# The optional root-owned"))
    selected = []
    for line in lines[start:]:
        if line.startswith("@@"):
            break
        if not line.startswith("+"):
            raise ValueError("Unexpected host mirror patch format")
        selected.append(line[1:])
    return "\n".join(selected)


class HostMirrorFilterPatchTests(unittest.TestCase):
    def run_snippet(self, helper_body=None):
        with tempfile.TemporaryDirectory(prefix="nas-host-patch-") as directory:
            root = Path(directory)
            helper = root / "helper"
            if helper_body is not None:
                helper.write_text("#!/bin/sh\n" + helper_body + "\n")
                helper.chmod(0o700)
            snippet = filter_snippet().replace(HELPER, str(helper))
            script = "set -uo pipefail\n" + snippet + "\nprintf '%s\\0' \"${adsb_filters[@]}\"\n"
            result = subprocess.run(
                ["bash", "-c", script],
                env={**os.environ, "STATE": str(root)},
                capture_output=True,
                check=True,
                timeout=10,
            )
            return [value for value in result.stdout.split(b"\0") if value], result.stderr

    def test_success_uses_complete_null_delimited_rules(self):
        expected = ["--filter=P " + LOCAL, "--filter=P " + SITE, "--filter=- " + LOCAL, "--filter=- " + SITE]
        command = "printf '%s\\0' " + " ".join("'" + value + "'" for value in expected)
        values, _ = self.run_snippet(command)
        self.assertEqual(values, [value.encode() for value in expected])

    def test_failure_discards_partial_output(self):
        values, stderr = self.run_snippet("printf '%s\\0' '--filter=- /unsafe/***'; exit 1")
        self.assertEqual(values, [])
        self.assertIn(b"copying all files", stderr)

    def test_missing_helper_keeps_normal_full_copy(self):
        values, _ = self.run_snippet()
        self.assertEqual(values, [])

    def test_success_without_eligible_bundles_keeps_normal_full_copy(self):
        values, stderr = self.run_snippet(":")
        self.assertEqual(values, [])
        self.assertEqual(stderr, b"")

    def test_successful_helper_with_unpaired_or_broad_rules_is_rejected(self):
        for values in (
            ["--filter=P " + LOCAL, "--filter=P " + SITE, "--filter=- /unsafe/***", "--filter=- " + SITE],
            ["--filter=P /unsafe/***", "--filter=P " + SITE, "--filter=- /unsafe/***", "--filter=- " + SITE],
        ):
            with self.subTest(values=values):
                command = "printf '%s\\0' " + " ".join("'" + value + "'" for value in values)
                actual, stderr = self.run_snippet(command)
                self.assertEqual(actual, [])
                self.assertIn(b"Invalid ADS-B backup filters", stderr)


if __name__ == "__main__":
    unittest.main()
