#!/usr/bin/env python3
"""Build the publisher image without discarding the configured runtime image."""

import argparse
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import run_container_job as jobs

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / ".private/container/jobs.json"
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")


def _image_id(reference):
    result = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", reference],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
    )
    if result.returncode:
        if "no such image" in result.stderr.lower():
            return None
        raise ValueError("Cannot inspect the publisher image")
    value = result.stdout.strip()
    if not IMAGE_ID.fullmatch(value):
        raise ValueError("Invalid publisher image identity")
    return value


def _protect(image, config):
    runner = jobs.Runner(jobs.load_config(config))
    active, _ = runner.signature()
    if _image_id(active) != active:
        raise ValueError("The configured publisher image is unavailable")
    if _image_id(image) != active:
        return
    retained = "wtf-adsb-publisher:runtime-" + active.removeprefix("sha256:")
    previous = _image_id(retained)
    if previous is not None and previous != active:
        raise ValueError("The retained publisher image tag is inconsistent")
    if previous is None:
        subprocess.run(["docker", "image", "tag", active, retained], check=True, timeout=30)
    if _image_id(retained) != active:
        raise ValueError("The configured publisher image could not be retained")
    print("Retained the configured publisher image before building.", flush=True)


def build(image, config=DEFAULT_CONFIG):
    """Hold the maintenance lock across image protection and the build."""
    if not isinstance(image, str) or not image or image.startswith("-") or any(c.isspace() for c in image):
        raise ValueError("Invalid publisher image tag")
    config = Path(config).absolute()
    if any(path.is_symlink() for path in (config, *config.parents)):
        raise ValueError("Publisher job configuration must not be a symbolic link")
    if config.exists():
        info, parent = config.stat(), config.parent.stat()
        if (
            not stat.S_ISREG(info.st_mode)
            or not stat.S_ISDIR(parent.st_mode)
            or info.st_uid != os.geteuid()
            or parent.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or parent.st_mode & 0o027
        ):
            raise ValueError("Publisher job configuration must be private")
        settings = jobs.load_config(config)
        lock = Path(settings["activation_hold"]).parent / "maintenance-owner.lock"
        with jobs.locked(lock, wait=True):
            if jobs.load_config(config) != settings:
                raise ValueError("Publisher job configuration changed before building")
            _protect(image, config)
            subprocess.run(["docker", "build", "--tag", image, str(ROOT)], check=True)
    else:
        subprocess.run(["docker", "build", "--tag", image, str(ROOT)], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--jobs-config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args()
    try:
        build(args.image, args.jobs_config)
    except (OSError, ValueError, jobs.JobError, subprocess.SubprocessError):
        print("Publisher image build could not safely preserve the configured runtime.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
