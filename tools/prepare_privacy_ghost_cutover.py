#!/usr/bin/env python3
"""Package a case-bound Ghost replacement after verifying the held local cutover.

The private package contains source Ghost data and must be handled as sensitive.
It does not change Ghost, install the package, or erase any retained copy.
"""

import argparse
import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import assess_privacy_ghost_database as database
from tools import (
    install_privacy_local,
    privacy_inventory,
    run_container_job,
    stage_privacy_ledger,
    stage_privacy_producer,
    stage_privacy_publisher,
    website_backup,
)
from tools import stage_privacy_ghost_database as ghost_database
from tools import stage_privacy_replacement as replacement
from wtf_adsb_publisher import wire

StageError = database.StageError
MAX_PACKAGE = 40 * 1024**3


def verify_package(path, manifest):
    """Reread every packaged byte and reject missing, extra, or changed payloads."""
    expected = manifest["payloads"]
    with tarfile.open(path, "r:") as archive:
        members = archive.getmembers()
        if len(members) != len(expected) + 1 or {member.name for member in members} != {
            *expected,
            "manifest.json",
        }:
            raise StageError("Invalid Ghost cutover package inventory")
        for member in members:
            if not member.isfile():
                raise StageError("Invalid Ghost cutover package member")
            with archive.extractfile(member) as stream:
                if member.name == "manifest.json":
                    if member.size > 65536 or stream.read() != wire.canonical(manifest) + b"\n":
                        raise StageError("Ghost cutover package manifest changed")
                elif (
                    member.size != expected[member.name]["size"]
                    or hashlib.file_digest(stream, "sha256").hexdigest() != expected[member.name]["sha256"]
                ):
                    raise StageError("Ghost cutover package payload changed")


def prepare(
    runner,
    transaction,
    case,
    assessment,
    ownership,
    backup,
    held_database,
    held_content,
    selection,
    destination,
):
    transaction, case, assessment, ownership, backup, held_database, held_content, selection, destination = (
        Path(value).absolute()
        for value in (
            transaction,
            case,
            assessment,
            ownership,
            backup,
            held_database,
            held_content,
            selection,
            destination,
        )
    )
    if any(
        ".." in path.parts
        for path in (
            transaction,
            case,
            assessment,
            ownership,
            backup,
            held_database,
            held_content,
            selection,
            destination,
        )
    ):
        raise StageError("Ghost cutover paths must not contain parent traversal")
    for directory in (transaction, held_database, held_content):
        stage_privacy_publisher._private_directory(directory)
    if {path.name for path in held_database.iterdir()} != {"ghost.sql.gz", "receipt.json"}:
        raise StageError("Invalid held Ghost database")
    if {path.name for path in held_content.iterdir()} != {"content.tar.gz", "receipt.json"}:
        raise StageError("Invalid held Ghost content")
    transaction_file = transaction / "transaction.json"
    sql, database_receipt = held_database / "ghost.sql.gz", held_database / "receipt.json"
    content, content_receipt = held_content / "content.tar.gz", held_content / "receipt.json"
    inputs = (
        transaction_file,
        case,
        assessment,
        ownership,
        backup,
        sql,
        database_receipt,
        content,
        content_receipt,
        selection,
    )
    for path in inputs:
        stage_privacy_producer._private_file(path)
    scope = database._scope(case, assessment, ownership)
    for path in inputs:
        stage_privacy_producer._destination(path, destination, scope["terms"])
    for offset in range(0, len(scope["identifiers"]), 50):
        if privacy_inventory._named_matches(
            str(destination), privacy_inventory._patterns(scope["identifiers"][offset : offset + 50])
        ):
            raise StageError("Destination contains a selected identifier")
    before = {path: stage_privacy_ledger._signature(path) for path in inputs}
    if len({value[:2] for value in before.values()}) != len(inputs):
        raise StageError("Ghost cutover inputs must be distinct")
    transaction_record = stage_privacy_publisher._read_json(transaction_file)
    if not isinstance(transaction_record, dict) or transaction_record.get("phase") != "held":
        raise StageError("The local privacy cutover must be fully installed and held")
    local = install_privacy_local.resume(runner, transaction, verify_only=True)
    if local.get("held") is not True:
        raise StageError("The local privacy cutover is not held")
    evidence = {item["name"]: item["sha256"] for item in transaction_record["evidence"]}
    expected = {
        "case_sha256": replacement._digest(case),
        "assessment_sha256": replacement._digest(assessment),
        "ghost_ownership_sha256": replacement._digest(ownership),
        "ghost_backup_sha256": replacement._digest(backup),
        "staged_sql_sha256": replacement._digest(sql),
    }
    if (
        evidence.get("case") != expected["case_sha256"]
        or evidence.get("ghost_ownership") != expected["ghost_ownership_sha256"]
    ):
        raise StageError("Ghost artifacts do not match the held local case")
    db_receipt = stage_privacy_publisher._read_json(database_receipt)
    content_report = stage_privacy_publisher._read_json(content_receipt)
    for value in (db_receipt, content_report):
        if (
            not isinstance(value, dict)
            or type(value.get("version")) is not int
            or value["version"] != 1
            or value.get("held") is not True
            or value.get("sensitive") is not True
            or any(value.get(key) != digest for key, digest in expected.items())
        ):
            raise StageError("Ghost staged receipts do not match the case")
    if (
        content_report.get("database_receipt_sha256") != replacement._digest(database_receipt)
        or content_report.get("selection_sha256") != replacement._digest(selection)
        or content_report.get("content_sha256") != replacement._digest(content)
    ):
        raise StageError("Ghost content does not match the held database and selection")
    with gzip.open(sql, "rb") as stream:
        if stream.read(len(ghost_database.HELD_SQL_PREFIX)) != ghost_database.HELD_SQL_PREFIX:
            raise StageError("Ghost SQL is not held")
    website_backup.verify_ghost(backup)
    guard = Path(__file__).resolve().parents[1] / "deploy/ghost/privacy-entrypoint.sh"
    with tarfile.open(backup, "r:") as source:
        sizes = {
            "source.sql.gz": source.getmember("ghost.sql.gz").size,
            "source-content.tar.gz": source.getmember("content.tar.gz").size,
            "staged.sql.gz": sql.stat().st_size,
            "staged-content.tar.gz": content.stat().st_size,
        }
        hashes = {}
        for output, member in (
            ("source.sql.gz", "ghost.sql.gz"),
            ("source-content.tar.gz", "content.tar.gz"),
        ):
            with source.extractfile(member) as stream:
                hashes[output] = hashlib.file_digest(stream, "sha256").hexdigest()
        hashes["staged.sql.gz"] = expected["staged_sql_sha256"]
        hashes["staged-content.tar.gz"] = content_report["content_sha256"]
        total = sum(sizes.values())
        if total > MAX_PACKAGE or shutil.disk_usage(destination.parent).free < total + 1024**3:
            raise StageError("Ghost cutover package exceeds available space or its size limit")
        manifest = {
            "version": 1,
            "held": True,
            "case_sha256": expected["case_sha256"],
            "ghost_backup_sha256": expected["ghost_backup_sha256"],
            "assessment_sha256": expected["assessment_sha256"],
            "ghost_ownership_sha256": expected["ghost_ownership_sha256"],
            "database_receipt_sha256": replacement._digest(database_receipt),
            "content_receipt_sha256": replacement._digest(content_receipt),
            "local_transaction_sha256": replacement._digest(transaction_file),
            "local_transaction_token": transaction_record["token"],
            "guard_sha256": replacement._digest(guard),
            "payloads": {name: {"size": sizes[name], "sha256": hashes[name]} for name in sorted(sizes)},
        }
        manifest_bytes = wire.canonical(manifest) + b"\n"
        descriptor, temporary = tempfile.mkstemp(prefix=".privacy-ghost-package-", dir=destination.parent)
        try:
            with os.fdopen(descriptor, "wb") as raw:
                os.fchmod(raw.fileno(), 0o600)
                with tarfile.open(fileobj=raw, mode="w:") as archive:
                    for name, member in (
                        ("source.sql.gz", "ghost.sql.gz"),
                        ("source-content.tar.gz", "content.tar.gz"),
                    ):
                        entry = tarfile.TarInfo(name)
                        entry.mode, entry.size = 0o600, sizes[name]
                        with source.extractfile(member) as stream:
                            archive.addfile(entry, stream)
                    for name, path in (("staged.sql.gz", sql), ("staged-content.tar.gz", content)):
                        entry = tarfile.TarInfo(name)
                        entry.mode, entry.size = 0o600, sizes[name]
                        with path.open("rb") as stream:
                            archive.addfile(entry, stream)
                    entry = tarfile.TarInfo("manifest.json")
                    entry.mode, entry.size = 0o600, len(manifest_bytes)
                    archive.addfile(entry, io.BytesIO(manifest_bytes))
                raw.flush()
                os.fsync(raw.fileno())
            verify_package(temporary, manifest)
            if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
                raise StageError("A Ghost cutover input changed")
            install_privacy_local.resume(runner, transaction, verify_only=True)
            if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
                raise StageError("A Ghost cutover input changed")
            os.link(temporary, destination, follow_symlinks=False)
            run_container_job.sync_directory(destination.parent)
        finally:
            Path(temporary).unlink(missing_ok=True)
    return {"held": True, "payloads": len(sizes), "bytes": total}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (
        "jobs-config",
        "transaction",
        "case",
        "assessment",
        "ownership",
        "backup",
        "held-database",
        "held-content",
        "selection",
        "destination",
    ):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    runner = run_container_job.Runner(run_container_job.load_config(args.jobs_config))
    print(
        json.dumps(
            prepare(
                runner,
                args.transaction,
                args.case,
                args.assessment,
                args.ownership,
                args.backup,
                args.held_database,
                args.held_content,
                args.selection,
                args.destination,
            ),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        ValueError,
        KeyError,
        EOFError,
        tarfile.TarError,
        TimeoutError,
        subprocess.SubprocessError,
        sqlite3.Error,
    ) as error:
        print(f"Ghost cutover package failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
