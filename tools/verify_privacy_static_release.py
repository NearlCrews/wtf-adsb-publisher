#!/usr/bin/env python3
"""Check a held static release against its private privacy request before deployment."""

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "deploy/ghost-preview"))

import privacy_site_retire as privacy  # noqa: E402

from tools import stage_privacy_ledger, stage_privacy_producer  # noqa: E402

SPEC = importlib.util.spec_from_file_location(
    "privacy_release_receiver", ROOT / "deploy/ghost-preview/receive-autopilot.py"
)
receiver = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(receiver)


def verify(request_path, hold_path, archive_path, expected_sha256):
    """Validate the exact release archive with the receiver's production privacy checks."""
    request_path, hold_path, archive_path = (
        Path(value).absolute() for value in (request_path, hold_path, archive_path)
    )
    if hold_path.name != "activation.hold":
        raise ValueError("The publisher activation hold is required")
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("Invalid release digest")
    paths = (request_path, hold_path, archive_path)
    for path in paths:
        stage_privacy_producer._private_file(path)
    before = {path: stage_privacy_ledger._signature(path) for path in paths}
    if len({value[:2] for value in before.values()}) != len(paths):
        raise ValueError("Privacy release inputs must be distinct")
    with request_path.open("rb") as source:
        request = privacy._read(source, "--privacy-assess")
    case_sha256 = privacy._digest({key: sorted(value) for key, value in request.items()})
    with tempfile.TemporaryDirectory(prefix=".privacy-release-", dir=archive_path.parent) as temporary:
        root = Path(temporary)
        with archive_path.open("rb") as source:
            receiver.read_release(source, expected_sha256, root)
        site_sha256 = privacy._site(
            root,
            request["terms"],
            request["record_ids"],
            request["identifiers"],
            receiver.inventory,
            receiver.production_site,
            receiver.published_events,
        )
    if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
        raise ValueError("A privacy release input changed")
    with archive_path.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != expected_sha256:
            raise ValueError("Release archive changed during verification")
    if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
        raise ValueError("A privacy release input changed")
    return {
        "hold_present": True,
        "case_sha256": case_sha256,
        "release_sha256": expected_sha256,
        "site_sha256": site_sha256,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("request", "hold", "archive"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--release-sha256", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        print(json.dumps(verify(args.request, args.hold, args.archive, args.release_sha256), sort_keys=True))
    except (OSError, ValueError, KeyError, RecursionError, tarfile.TarError) as error:
        print(f"Static privacy release verification failed ({type(error).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
