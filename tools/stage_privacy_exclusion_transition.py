#!/usr/bin/env python3
"""Prepare a held producer with a case-verified exclusion binding.

The current producer, configuration, and both privacy holds remain untouched.
This command does not activate the candidate or complete privacy erasure.
"""

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import install_privacy_local as local  # noqa: E402
from tools import privacy_inventory
from tools import run_container_job as jobs
from tools import stage_privacy_exclusions as exclusions
from tools import stage_privacy_inbox as inbox
from tools import stage_privacy_journal as journal
from tools import stage_privacy_ledger as ledger
from tools import stage_privacy_producer as producer
from tools import stage_privacy_publisher as publisher
from tools import stage_privacy_replacement as replacement
from wtf_adsb_publisher import wire  # noqa: E402

StageError = inbox.StageError


def _engine_config(record):
    directory = Path(record["compose_directory"])
    composition = json.loads(
        local._command(["docker", "compose", "config", "--format", "json"], cwd=directory)
    )
    if not isinstance(composition, dict) or not isinstance(composition.get("services"), dict):
        raise StageError("Engine configuration mount is invalid")
    service = composition["services"].get("engine", {})
    if not isinstance(service, dict):
        raise StageError("Engine configuration mount is invalid")
    volumes = service.get("volumes", [])
    mounts = [item for item in volumes if isinstance(item, dict) and item.get("target") == "/config"]
    if len(mounts) != 1 or mounts[0].get("type") != "bind":
        raise StageError("Engine configuration mount is invalid")
    source = Path(mounts[0].get("source", ""))
    if not source.is_absolute() or ".." in source.parts:
        raise StageError("Engine configuration mount is invalid")
    path = source / "receiver.toml"
    producer._private_file(path)
    return path


def _copy(source, destination, signature):
    descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as incoming:
        info = os.fstat(incoming.fileno())
        if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != signature:
            raise StageError("Held producer changed before copying")
        output = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(output, "wb") as outgoing:
            shutil.copyfileobj(incoming, outgoing, 1024 * 1024)
            outgoing.flush()
            os.fsync(outgoing.fileno())
        info = os.fstat(incoming.fileno())
        if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != signature:
            raise StageError("Held producer changed during copying")


def stage(runner, transaction, bundle, destination):
    """Prepare an input-binding change without activating any held state."""
    transaction, bundle, destination = (Path(path).absolute() for path in (transaction, bundle, destination))
    publisher._private_directory(transaction)
    publisher._private_directory(bundle)
    transaction_path = transaction / "transaction.json"
    producer._private_file(transaction_path)
    transaction_before = ledger._signature(transaction_path)
    initial = local.resume(runner, transaction, verify_only=True)
    if ledger._signature(transaction_path) != transaction_before:
        raise StageError("Local privacy transaction changed during verification")
    record = publisher._read_json(transaction_path)
    if initial.get("held") is not True or record.get("phase") != "held":
        raise StageError("Local privacy cutover is not held")
    targets = [item for item in record["targets"] if item.get("name") == "producer"]
    evidence = {item["name"]: item for item in record["evidence"]}
    if len(targets) != 1 or not {"case", "scope"} <= set(evidence):
        raise StageError("Local privacy transaction has ambiguous producer evidence")
    target = targets[0]
    original, held = Path(target["scratch"]), Path(target["live"])
    case, scope = Path(evidence["case"]["path"]), Path(evidence["scope"]["path"])
    config = _engine_config(record)
    paths = [transaction_path, original, held, config, case, scope]
    paths.extend(bundle / name for name in ("receiver.toml", "aircraft-exclusions.json", "receipt.json"))
    for path in paths:
        producer._private_file(path)
    before = {path: ledger._signature(path) for path in paths}
    if len(before) != len(paths) or len({value[:2] for value in before.values()}) != len(before):
        raise StageError("Privacy transition inputs must be distinct")
    ids, terms = inbox._case(case)
    addresses = journal._scope(scope)
    for path in paths:
        producer._destination(path, destination, terms)
    if privacy_inventory._named_matches(str(destination), privacy_inventory._patterns(addresses)):
        raise StageError("Destination path contains a scoped address")
    if any(identifier in str(destination).lower() for identifier in ids):
        raise StageError("Destination path contains a selected event ID")
    if held.stat().st_size > producer.MAX_DATABASE_BYTES:
        raise StageError("Held producer exceeds the staging size limit")
    if shutil.disk_usage(destination.parent).free < 2 * held.stat().st_size + 1024**3:
        raise StageError("Insufficient space for a held producer transition")
    prepared = exclusions.verify(original, config, case, scope, bundle)
    if (
        prepared["source_producer_sha256"] != target["before"]
        or prepared["case_sha256"] != evidence["case"]["sha256"]
        or prepared["scope_sha256"] != evidence["scope"]["sha256"]
    ):
        raise StageError("Exclusion candidate differs from the held privacy transaction")
    old_policy = exclusions._policy_path(prepared["policy_path"], config.parent)
    if prepared["source_policy_sha256"] is not None:
        producer._private_file(old_policy)
        policy_signature = ledger._signature(old_policy)
        if old_policy in before or policy_signature[:2] in {signature[:2] for signature in before.values()}:
            raise StageError("Privacy transition inputs must be distinct")
        before[old_policy] = policy_signature
    input_name = prepared["input_name"]
    with tempfile.TemporaryDirectory(prefix=".privacy-transition-", dir=destination.parent) as temporary:
        work = Path(temporary) / "working.sqlite3"
        output = Path(temporary) / "held"
        output.mkdir(mode=0o700)
        candidate = output / "engine.sqlite3"
        with producer._engine_lock(original):
            for path in (original, held):
                producer._check_sidecars(path)
            if any(ledger._signature(path) != signature for path, signature in before.items()):
                raise StageError("A privacy transition input changed")
            if (
                replacement._digest(original) != target["before"]
                or replacement._digest(held) != target["after"]
            ):
                raise StageError("Local privacy producer differs from the held transaction")
            _copy(held, work, before[held])
            if replacement._digest(work) != target["after"]:
                raise StageError("Copied held producer differs from the transaction")
            with closing(sqlite3.connect(work)) as database:
                database.execute("PRAGMA trusted_schema=OFF")
                database.execute("PRAGMA secure_delete=ON")
                if database.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise StageError("Held producer failed integrity verification")
                producer._schema(database)
                if database.execute("SELECT value FROM meta WHERE key='privacy_staging'").fetchone() != (
                    "true",
                ):
                    raise StageError("Producer transition requires a held producer")
                old = database.execute(
                    "SELECT fingerprint FROM bindings WHERE name=?", (input_name,)
                ).fetchone()
                if old != (prepared["old_binding_sha256"],):
                    raise StageError("Held producer input binding differs from the exclusion candidate")
                database.execute("BEGIN IMMEDIATE")
                database.execute(
                    "UPDATE bindings SET fingerprint=? WHERE name=?",
                    (prepared["new_binding_sha256"], input_name),
                )
                database.commit()
                database.execute("VACUUM INTO ?", (str(candidate),))
            os.chmod(candidate, 0o600)
            producer._check_sidecars(candidate)
            with closing(sqlite3.connect(candidate.as_uri() + "?mode=ro&immutable=1", uri=True)) as database:
                database.execute("PRAGMA trusted_schema=OFF")
                producer._schema(database)
                if (
                    database.execute("PRAGMA quick_check").fetchall() != [("ok",)]
                    or database.execute("SELECT value FROM meta WHERE key='privacy_staging'").fetchone()
                    != ("true",)
                    or database.execute(
                        "SELECT fingerprint FROM bindings WHERE name=?", (input_name,)
                    ).fetchone()
                    != (prepared["new_binding_sha256"],)
                ):
                    raise StageError("Staged producer transition failed verification")
            for scan in (terms, addresses):
                report = privacy_inventory.inventory([candidate], scan)
                if report["matches"] or report["unresolved"]:
                    raise StageError(
                        "Staged producer transition contains a case reference or unresolved content"
                    )
            replacement._scan_ids(candidate, ids)
            with candidate.open("rb") as stream:
                os.fsync(stream.fileno())
            result = {
                "version": 1,
                "held": True,
                "token": record["token"],
                "transaction_sha256": replacement._digest(transaction_path),
                "case_sha256": prepared["case_sha256"],
                "scope_sha256": prepared["scope_sha256"],
                "source_producer_sha256": target["before"],
                "held_producer_sha256": target["after"],
                "exclusion_receipt_sha256": replacement._digest(bundle / "receipt.json"),
                "input_name": input_name,
                "old_binding_sha256": prepared["old_binding_sha256"],
                "new_binding_sha256": prepared["new_binding_sha256"],
                "producer_sha256": replacement._digest(candidate),
            }
            wire.atomic_bytes(output / "receipt.json", wire.canonical(result) + b"\n")
            for scan in (terms, addresses):
                report = privacy_inventory.inventory([output], scan)
                if report["matches"] or report["unresolved"]:
                    raise StageError("Staged transition contains a case reference or unresolved content")
            staged_before = {path: ledger._signature(path) for path in (candidate, output / "receipt.json")}
            if any(ledger._signature(path) != signature for path, signature in before.items()):
                raise StageError("A privacy transition input changed")
            for path in (original, held):
                producer._check_sidecars(path)
        final = local.resume(runner, transaction, verify_only=True)
        if final != initial or _engine_config(record) != config:
            raise StageError("Local privacy transaction changed during transition staging")
        if exclusions.verify(original, config, case, scope, bundle) != prepared:
            raise StageError("Exclusion evidence changed during transition staging")
        if any(ledger._signature(path) != signature for path, signature in before.items()):
            raise StageError("A privacy transition input changed")
        publisher._private_directory(output)
        if {path.name for path in output.iterdir()} != {"engine.sqlite3", "receipt.json"}:
            raise StageError("Staged producer transition inventory changed")
        for path in staged_before:
            producer._private_file(path)
        if (
            any(ledger._signature(path) != signature for path, signature in staged_before.items())
            or replacement._digest(candidate) != result["producer_sha256"]
            or wire.canonical(publisher._read_json(output / "receipt.json")) != wire.canonical(result)
        ):
            raise StageError("Staged producer transition changed before publication")
        replacement._publish_directory(output, destination)
    return {"held": True, "binding_changes": prepared["old_binding_sha256"] != prepared["new_binding_sha256"]}


def verify(runner, transaction, bundle, candidate):
    """Regenerate the held transition and compare it with all its inputs."""
    transaction, bundle, candidate = (Path(path).absolute() for path in (transaction, bundle, candidate))
    publisher._private_directory(candidate)
    names = {"engine.sqlite3", "receipt.json"}
    if {path.name for path in candidate.iterdir()} != names:
        raise StageError("Invalid held producer transition inventory")
    paths = [candidate / name for name in sorted(names)]
    paths.extend(
        (
            transaction / "transaction.json",
            *(bundle / name for name in ("receiver.toml", "aircraft-exclusions.json", "receipt.json")),
        )
    )
    for path in paths:
        producer._private_file(path)
    before = {path: ledger._signature(path) for path in paths}
    if len(before) != len(paths) or len({value[:2] for value in before.values()}) != len(paths):
        raise StageError("Privacy transition verification inputs must be distinct")
    with tempfile.TemporaryDirectory(prefix=".privacy-transition-check-", dir=candidate.parent) as temporary:
        expected = Path(temporary) / "expected"
        stage(runner, transaction, bundle, expected)
        for name in names:
            if replacement._digest(candidate / name) != replacement._digest(expected / name):
                raise StageError("Held producer transition differs from its inputs")
        receipt = publisher._read_json(expected / "receipt.json")
        publisher._private_directory(candidate)
        if {path.name for path in candidate.iterdir()} != names:
            raise StageError("Held producer transition inventory changed during verification")
        for path in before:
            producer._private_file(path)
        if any(ledger._signature(path) != signature for path, signature in before.items()):
            raise StageError("A privacy transition verification input changed")
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("jobs-config", "transaction", "bundle"):
        parser.add_argument("--" + name, required=True, type=Path)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument("--destination", type=Path)
    operation.add_argument("--verify-candidate", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        runner = jobs.Runner(jobs.load_config(args.jobs_config))
        if args.verify_candidate:
            receipt = verify(runner, args.transaction, args.bundle, args.verify_candidate)
            result = {
                "held": True,
                "binding_changes": receipt["old_binding_sha256"] != receipt["new_binding_sha256"],
            }
        else:
            result = stage(runner, args.transaction, args.bundle, args.destination)
        print(json.dumps(result, sort_keys=True))
    except StageError as error:
        print(f"Privacy transition staging stopped: {error}.", file=sys.stderr)
        return 1
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        sqlite3.Error,
        subprocess.SubprocessError,
        RecursionError,
        jobs.JobError,
    ) as error:
        print(f"Privacy transition staging stopped ({type(error).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
