"""Bind a remote held Ghost phase to a verified local privacy transaction.

The supplied transport must authenticate the website and invoke the matching
root-owned receiver. A checked static installation remains held. This module
never releases a hold or claims that retained and external copies are erased.
"""

import argparse
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import install_privacy_local as local
from tools import prepare_privacy_static as static_request
from tools import privacy_ghost_baseline as baseline
from tools import privacy_ghost_candidate as candidate
from tools import privacy_release_provenance as provenance
from tools import privacy_render_coordinator as renderer
from tools import run_container_job as jobs
from tools import stage_privacy_ledger as ledger
from tools import stage_privacy_producer as producer
from tools import stage_privacy_publisher as publisher
from tools import stage_privacy_replacement as replacement
from tools import verify_privacy_static_release as static_release
from wtf_adsb_publisher import wire

PHASES = {"receive", "begin", "quiesce", "prepare", "exchange", "verify-exchange"}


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
        "verify-exchange": {"held": True, "exchanged": 2},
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


def _site_receipt(transaction, receipt):
    """Keep a private, immutable record for later coordinated recovery."""
    destination = transaction / "site-install.json"
    if destination.exists() or destination.is_symlink():
        producer._private_file(destination)
        if wire.canonical(publisher._read_json(destination)) != wire.canonical(receipt):
            raise ValueError("A different privacy site receipt already exists")
        return
    descriptor, name = tempfile.mkstemp(prefix=".privacy-site-receipt-", dir=transaction)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(wire.canonical(receipt) + b"\n")
            output.flush()
            os.fsync(output.fileno())
        try:
            os.link(name, destination, follow_symlinks=False)
        except FileExistsError:
            producer._private_file(destination)
            if wire.canonical(publisher._read_json(destination)) != wire.canonical(receipt):
                raise ValueError("A different privacy site receipt already exists") from None
        jobs.sync_directory(transaction)
    finally:
        Path(name).unlink(missing_ok=True)


def _check_site_receipt(transaction, expected):
    path = transaction / "site-install.json"
    if not path.exists() and not path.is_symlink():
        return
    producer._private_file(path)
    saved = publisher._read_json(path)
    if (
        not isinstance(saved, dict)
        or set(saved) != set(expected) | {"site_sha256"}
        or any(
            type(saved.get(key)) is not type(value) or saved.get(key) != value
            for key, value in expected.items()
        )
        or not isinstance(saved["site_sha256"], str)
        or not local.DIGEST.fullmatch(saved["site_sha256"])
    ):
        raise ValueError("A different privacy site receipt already exists")


def install_site(
    runner,
    transaction,
    package,
    expected_sha256,
    assessment,
    inventory,
    backup,
    archive,
    release_sha256,
    transport,
):
    """Bind a scanned static release to the locally held and remote Ghost cases."""
    if not callable(transport):
        raise ValueError("Invalid Ghost coordination transport")
    transaction, package, assessment, inventory, backup, archive = (
        Path(path).absolute() for path in (transaction, package, assessment, inventory, backup, archive)
    )
    manifest, before = _local_evidence(runner, transaction, package, expected_sha256)
    record = publisher._read_json(transaction / "transaction.json")
    evidence = {item["name"]: item for item in record["evidence"]}
    case, ownership = Path(evidence["case"]["path"]), Path(evidence["ghost_ownership"]["path"])
    hold = Path(runner.config["activation_hold"]).absolute()
    states = [item["live"] for item in record["targets"] if item.get("name") == "state"]
    if len(states) != 1:
        raise ValueError("The held publisher state is ambiguous")
    state = Path(states[0])
    held_ledger = state / "ledger.json"
    paths = (case, ownership, assessment, inventory, backup, archive, hold, held_ledger)
    for path in paths:
        producer._private_file(path)
    signatures = {path: ledger._signature(path) for path in paths}
    assessed = publisher._read_json(assessment)
    if (
        replacement._digest(case) != manifest["case_sha256"]
        or replacement._digest(ownership) != manifest["ghost_ownership_sha256"]
        or replacement._digest(assessment) != manifest["assessment_sha256"]
    ):
        raise ValueError("Static privacy evidence differs from the held Ghost package")
    token = manifest["local_transaction_token"]
    binding = {
        "token": token,
        "package_sha256": expected_sha256,
        "case_sha256": manifest["case_sha256"],
        "local_sha256": manifest["local_transaction_sha256"],
    }
    with tempfile.TemporaryDirectory(prefix="privacy-static-") as temporary:
        request_path = Path(temporary) / "request.json"
        static_request.prepare(case, ownership, assessment, hold, request_path)
        source_checked = static_release.verify(request_path, hold, archive, release_sha256)
        proof = provenance.verify_held_release(
            held_ledger,
            case,
            ownership,
            assessment,
            inventory,
            backup,
            package,
            expected_sha256,
            archive,
            release_sha256,
            manifest,
        )
        if (
            not isinstance(proof, dict)
            or set(proof) != {"snapshot_id", "events"}
            or not isinstance(proof["snapshot_id"], str)
            or not local.DIGEST.fullmatch(proof["snapshot_id"])
            or type(proof["events"]) is not int
            or proof["events"] < 0
        ):
            raise ValueError("Static release provenance is invalid")
        ready_manifest, ready = _local_evidence(runner, transaction, package, expected_sha256)
        if (
            ready_manifest != manifest
            or ready != before
            or any(ledger._signature(path) != signature for path, signature in signatures.items())
        ):
            raise ValueError("Local privacy evidence changed before static rendering")
        rendered, rendered_sha256 = renderer.build(
            runner,
            transaction,
            state,
            archive,
            release_sha256,
            proof["snapshot_id"],
            manifest["case_sha256"],
            request_path,
            hold,
        )
        checked = static_release.verify(request_path, hold, rendered, rendered_sha256)
        if checked["case_sha256"] != source_checked["case_sha256"]:
            raise ValueError("Rendered release differs from the privacy case")
        render_receipt = transaction / "rendered-site/receipt.json"
        for path in (rendered, render_receipt):
            producer._private_file(path)
            signatures[path] = ledger._signature(path)
        receipt_base = {
            "version": 1,
            "held": True,
            **binding,
            "source_release_sha256": release_sha256,
            "release_sha256": rendered_sha256,
            "snapshot_id": proof["snapshot_id"],
            "events": proof["events"],
            "inventory_sha256": assessed["ghost_inventory_sha256"],
            "backup_sha256": manifest["ghost_backup_sha256"],
            "render_receipt_sha256": replacement._digest(render_receipt),
        }
        _check_site_receipt(transaction, receipt_base)
        request = publisher._read_json(request_path, static_request.MAX_REQUEST)
        header = wire.canonical({"request": request, "release_sha256": rendered_sha256}) + b"\n"
        if len(header) > static_request.MAX_REQUEST:
            raise ValueError("Static privacy installation exceeds its request limit")
        with tempfile.TemporaryFile(mode="w+b", dir=archive.parent) as stream:
            stream.write(header)
            with rendered.open("rb") as source:
                size = 0
                while chunk := source.read(1024 * 1024):
                    size += len(chunk)
                    if size > static_release.receiver.MAX_ARCHIVE_BYTES:
                        raise ValueError("Static privacy release exceeds its size limit")
                    stream.write(chunk)
            stream.flush()
            stream.seek(0)
            ready_manifest, ready = _local_evidence(runner, transaction, package, expected_sha256)
            if (
                ready_manifest != manifest
                or ready != before
                or any(ledger._signature(path) != signature for path, signature in signatures.items())
            ):
                raise ValueError("Local privacy evidence changed before static installation")
            try:
                result = transport("site-install", binding, stream)
            finally:
                after_manifest, after = _local_evidence(runner, transaction, package, expected_sha256)
                if (
                    after_manifest != manifest
                    or after != before
                    or any(ledger._signature(path) != signature for path, signature in signatures.items())
                ):
                    raise ValueError("Local privacy evidence changed during static installation")
    if (
        not isinstance(result, dict)
        or set(result) != {"sha256", "healthy", "files", "privacy_case_sha256", "privacy_site_sha256"}
        or result["sha256"] != rendered_sha256
        or result["healthy"] is not True
        or type(result["files"]) is not int
        or result["files"] < 1
        or result["privacy_case_sha256"] != checked["case_sha256"]
        or not isinstance(result["privacy_site_sha256"], str)
        or not local.DIGEST.fullmatch(result["privacy_site_sha256"])
    ):
        raise ValueError("Static receiver returned an invalid privacy installation receipt")
    _site_receipt(
        transaction,
        {**receipt_base, "site_sha256": result["privacy_site_sha256"]},
    )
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
    parser.add_argument("--assessment", type=Path)
    parser.add_argument("--ghost-inventory", type=Path)
    parser.add_argument("--ghost-backup", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--release-sha256")
    parser.add_argument("phase", choices=sorted(PHASES | {"site-install", "site-retire"}))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        runner = jobs.Runner(jobs.load_config(args.jobs_config))
        transport = privacy_ghost_ssh.Transport(
            args.ssh_target, args.ssh_key, args.ssh_known_hosts, args.ssh_host_key_alias
        )
        if args.phase == "site-install":
            if any(
                value is None
                for value in (
                    args.assessment,
                    args.ghost_inventory,
                    args.ghost_backup,
                    args.archive,
                    args.release_sha256,
                )
            ):
                raise ValueError(
                    "Static installation needs the assessed inventory, backup, archive, and release digest"
                )
            result = install_site(
                runner,
                args.transaction,
                args.package,
                args.package_sha256,
                args.assessment,
                args.ghost_inventory,
                args.ghost_backup,
                args.archive,
                args.release_sha256,
                transport,
            )
        elif args.phase == "site-retire":
            if args.assessment is None or any(
                value is not None
                for value in (args.ghost_inventory, args.ghost_backup, args.archive, args.release_sha256)
            ):
                raise ValueError("Static retirement requires only the Ghost assessment")
            from tools import privacy_site_coordinator

            result = privacy_site_coordinator.retire(
                runner, args.transaction, args.package, args.package_sha256, args.assessment, transport
            )
        else:
            if any(
                value is not None
                for value in (
                    args.assessment,
                    args.ghost_inventory,
                    args.ghost_backup,
                    args.archive,
                    args.release_sha256,
                )
            ):
                raise ValueError("Static installation options require the site-install phase")
            result = run_phase(
                runner, args.transaction, args.package, args.package_sha256, args.phase, transport
            )
        print(json.dumps(result, sort_keys=True))
        return 0
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
        tarfile.TarError,
        jobs.JobError,
        subprocess.SubprocessError,
    ):
        print("Ghost privacy coordination is held; inspect the private transactions.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
