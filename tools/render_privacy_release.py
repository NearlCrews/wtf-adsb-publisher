#!/usr/bin/env python3
"""Render a held publisher snapshot without Ghost, AI, SSH, or network access.

The caller must verify the snapshot against the held ledger and Ghost data and
check the resulting archive against the privacy case before installing it.
"""

import argparse
import hashlib
import json
import os
import shutil
import sys
import tarfile
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from tools import run_autopilot, stage_privacy_ledger, stage_privacy_producer, stage_privacy_publisher  # noqa: E402
from wtf_adsb_publisher import plugins, public_events  # noqa: E402

ARTIFACTS = ROOT / "artifacts/ghost-theme"


def _isolated_network():
    return {path.name for path in Path("/sys/class/net").iterdir()} == {"lo"}


def render(ledger_path, snapshot_path, config_path, output):
    """Build a production archive in a new private offline workspace."""
    if not _isolated_network():
        raise ValueError("Privacy rendering requires an isolated network namespace")
    ledger_path, snapshot_path, config_path, output = (
        Path(path).absolute() for path in (ledger_path, snapshot_path, config_path, output)
    )
    for path in (ledger_path, snapshot_path, config_path):
        stage_privacy_producer._private_file(path)
    before = {
        path: stage_privacy_ledger._signature(path) for path in (ledger_path, snapshot_path, config_path)
    }
    if len({value[:2] for value in before.values()}) != len(before):
        raise ValueError("Privacy rendering inputs must be distinct")
    if (
        any(path.is_symlink() for path in (output, *output.parents))
        or not output.parent.is_dir()
        or not output.parent.resolve().is_relative_to(ARTIFACTS.resolve())
        or output.exists()
    ):
        raise ValueError("Privacy rendering requires a new private artifact directory")
    stage_privacy_publisher._private_directory(output.parent)
    held = stage_privacy_publisher._read_json(ledger_path, 256 * 1024**2)
    snapshot = public_events.validate_snapshot(
        stage_privacy_publisher._read_json(snapshot_path, 64 * 1024**2)
    )
    if (
        not isinstance(held, dict)
        or held.get("privacy_ledger_staging") is not True
        or snapshot["mode"] != "published"
    ):
        raise ValueError("A held ledger and published snapshot are required")
    ledger = deepcopy(held)
    del ledger["privacy_ledger_staging"]
    public_events._validate_ledger(ledger)
    if not {event["id"] for event in snapshot["events"]} <= {record["id"] for record in ledger["records"]}:
        raise ValueError("The snapshot refers to records outside the held ledger")
    config = public_events.load_config(config_path)
    if config.get("production") is not True:
        raise ValueError("Privacy rendering requires the production site configuration")
    identity = plugins.identity("renderer", config)
    if identity["plugin"] != "site-media" or identity["settings"]:
        raise ValueError("Privacy rendering requires the built-in site renderer")
    output.mkdir(mode=0o700)
    try:
        photos, _ = run_autopilot.airframe_photos(snapshot, config, fetch=False)
        site, files = run_autopilot.build_site(
            snapshot_path,
            snapshot,
            ledger,
            config,
            output,
            photos=photos,
            basemaps=None,
            integrations={"renderer": plugins.SiteMedia({})},
        )
        manifest = output / "manifest.json"
        public_events.write_json_atomic(manifest, files, private=True)
        archive = output / "release.tar.gz"
        with tarfile.open(archive, mode="w:gz") as package:
            package.add(manifest, arcname="manifest.json", recursive=False)
            for name in sorted(files):
                package.add(site / name, arcname="site/" + name, recursive=False)
        archive.chmod(0o600)
        with archive.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
            raise ValueError("Privacy rendering input changed")
        return {"release_sha256": digest, "snapshot_id": snapshot["snapshot_id"], "files": len(files)}
    except BaseException:
        shutil.rmtree(output)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("ledger", "snapshot", "config", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        print(json.dumps(render(args.ledger, args.snapshot, args.config, args.output), sort_keys=True))
    except (OSError, ValueError, KeyError, RuntimeError, tarfile.TarError) as error:
        print(f"Privacy rendering failed ({type(error).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
