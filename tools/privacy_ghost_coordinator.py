"""Bind a remote held Ghost phase to a verified local privacy transaction.

The supplied transport must authenticate the website and invoke the matching
root-owned receiver. This module never releases a hold, publishes a site, or
claims that retained and external copies have been erased.
"""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import install_privacy_local as local
from tools import privacy_ghost_baseline as baseline
from tools import privacy_ghost_candidate as candidate
from tools import run_container_job as jobs
from tools import stage_privacy_ledger as ledger
from tools import stage_privacy_producer as producer
from tools import stage_privacy_publisher as publisher
from tools import stage_privacy_replacement as replacement

PHASES = {"receive", "begin", "quiesce", "prepare", "exchange"}


def _local_evidence(runner, transaction, package, expected_sha256):
    transaction, package = Path(transaction).absolute(), Path(package).absolute()
    if any(".." in path.parts for path in (transaction, package)):
        raise ValueError("Ghost coordination paths contain parent traversal")
    publisher._private_directory(transaction)
    producer._private_file(package)
    record_path = transaction / "transaction.json"
    producer._private_file(record_path)
    before = {path: ledger._signature(path) for path in (record_path, package)}
    if local.resume(runner, transaction, verify_only=True).get("held") is not True:
        raise ValueError("Local privacy cutover is not held")
    record = publisher._read_json(record_path)
    manifest = baseline.inspect_package(package, expected_sha256)
    case = [item for item in record.get("evidence", []) if item.get("name") == "case"]
    if (
        record.get("phase") != "held"
        or record.get("token") != manifest["local_transaction_token"]
        or transaction.name != "privacy-cutover-" + manifest["local_transaction_token"]
        or replacement._digest(record_path) != manifest["local_transaction_sha256"]
        or len(case) != 1
        or case[0].get("sha256") != manifest["case_sha256"]
        or any(ledger._signature(path) != signature for path, signature in before.items())
    ):
        raise ValueError("Ghost package no longer matches the held local transaction")
    return manifest, before


def _reply(phase, value):
    expected = {
        "receive": {"held": True, "received": True},
        "begin": {"held": True, "prepared": True},
        "quiesce": {"held": True, "stopped": True},
        "prepare": {"held": True, "candidates": 2},
        "exchange": {"held": True, "exchanged": 2},
    }[phase]
    if not isinstance(value, dict) or any(
        type(value.get(k)) is not type(v) or value.get(k) != v for k, v in expected.items()
    ):
        raise ValueError("Ghost receiver returned an invalid phase receipt")
    if phase == "receive":
        if set(value) != set(expected) | {"existing"} or type(value["existing"]) is not bool:
            raise ValueError("Ghost receiver returned an invalid phase receipt")
    elif set(value) != set(expected):
        raise ValueError("Ghost receiver returned an invalid phase receipt")
    return value


def run_phase(runner, transaction, package, expected_sha256, phase, transport):
    """Verify the local hold around one authenticated remote, held operation."""
    if phase not in PHASES or not callable(transport):
        raise ValueError("Invalid Ghost coordination phase")
    transaction, package = Path(transaction).absolute(), Path(package).absolute()
    manifest, before = _local_evidence(runner, transaction, package, expected_sha256)
    token = manifest["local_transaction_token"]
    if not candidate.TOKEN.fullmatch(token):
        raise ValueError("Invalid Ghost coordination token")
    evidence = {
        "token": token,
        "package_sha256": expected_sha256,
        "case_sha256": manifest["case_sha256"],
        "local_sha256": manifest["local_transaction_sha256"],
    }
    try:
        if phase == "receive":
            with package.open("rb") as stream:
                result = transport(phase, evidence, stream)
        else:
            result = transport(phase, evidence, None)
    finally:
        after_manifest, after = _local_evidence(runner, transaction, package, expected_sha256)
        if manifest != after_manifest or before != after:
            raise ValueError("Local privacy evidence changed during Ghost coordination")
    _reply(phase, result)
    return result


def main():
    from tools import privacy_ghost_ssh

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs-config", type=Path, required=True)
    parser.add_argument("--transaction", type=Path, required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--package-sha256", required=True)
    parser.add_argument("--ssh-target", required=True)
    parser.add_argument("--ssh-key", type=Path, required=True)
    parser.add_argument("--ssh-known-hosts", type=Path, required=True)
    parser.add_argument("--ssh-host-key-alias", required=True)
    parser.add_argument("phase", choices=sorted(PHASES))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        runner = jobs.Runner(jobs.load_config(args.jobs_config))
        transport = privacy_ghost_ssh.Transport(
            args.ssh_target, args.ssh_key, args.ssh_known_hosts, args.ssh_host_key_alias
        )
        result = run_phase(runner, args.transaction, args.package, args.package_sha256, args.phase, transport)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, TypeError, jobs.JobError, subprocess.SubprocessError):
        print("Ghost privacy coordination is held; inspect the private transactions.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
