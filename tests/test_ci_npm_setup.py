"""CI and the image use the same verified npm archive."""

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/install_ci_npm.sh"


class CiNpmSetupTests(unittest.TestCase):
    def test_image_and_ci_pin_the_same_archive_and_checksum(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        script = SCRIPT.read_text()
        for pattern in (r"npm/-/npm-([0-9.]+)\.tgz", r"\b([0-9a-f]{128})\b"):
            image_pin = re.findall(pattern, dockerfile)
            ci_pin = re.findall(pattern, script)
            self.assertEqual(len(image_pin), 1)
            self.assertEqual(ci_pin, image_pin)

    def test_corrupt_download_is_rejected_before_installation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            binary = root / "bin"
            binary.mkdir()
            curl = binary / "curl"
            curl.write_text(
                "#!/usr/bin/env bash\n"
                "while (($#)); do\n"
                "  if [[ $1 == --output ]]; then printf 'corrupt' >\"$2\"; exit 0; fi\n"
                "  shift\n"
                "done\n"
                "exit 1\n"
            )
            curl.chmod(0o700)
            github_path = root / "github-path"
            github_path.touch()
            env = {
                **os.environ,
                "RUNNER_TEMP": str(root),
                "GITHUB_PATH": str(github_path),
                "PATH": str(binary) + os.pathsep + os.environ["PATH"],
            }
            result = subprocess.run(
                ["bash", str(SCRIPT)], env=env, capture_output=True, timeout=30, check=False
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(github_path.read_text(), "")
            self.assertFalse((root / "npm-dist").exists())
            self.assertFalse((root / "npm-bin").exists())


if __name__ == "__main__":
    unittest.main()
