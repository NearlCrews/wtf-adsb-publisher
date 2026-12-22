#!/usr/bin/env python3
"""Stage a held Ghost SQL copy after selected posts have already been removed.

The source backup and live site are never changed. This is not a complete
erasure or permission to activate the staged database.
"""

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

from wtf_adsb_publisher import public_events

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import assess_privacy_ghost_database as database
from tools import (
    restore_ghost_backup,
    stage_privacy_ledger,
    stage_privacy_producer,
    stage_privacy_publisher,
    stage_privacy_replacement,
)

StageError = database.StageError
MAX_DUMP_BYTES = 20 * 1024**3
MAX_REHEARSAL_BYTES = 20 * 1024**3
MIN_FREE_BYTES = 1024**3
SPACE_CHECK_BYTES = 64 * 1024**2
DUMP_TIMEOUT = 1800
MYSQL_DUMP = (
    'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; '
    "exec mysqldump --user=root --single-transaction --quick --no-tablespaces "
    "--set-gtid-purged=OFF --routines --events --triggers --hex-blob ghost"
)
HELD_SQL_PREFIX = (
    restore_ghost_backup.HELD_SQL_MARKER
    + b"SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'Held privacy staging cannot be imported';\n"
)


def _values(values):
    """SQL binary literals for validated identifiers, or a nonmatching empty set."""
    return ",".join("UNHEX('" + value.encode("utf-8").hex() + "')" for value in sorted(values)) or "NULL"


def _numbers(mysql, sql, expected):
    rows = list(database._query(mysql, sql))
    if len(rows) != expected or any(not row.isdigit() for row in rows):
        raise StageError("Unexpected Ghost database verification result")
    return [int(row) for row in rows]


def _tag_ids(mysql, tags):
    result = {}
    query = "SELECT HEX(id),HEX(name) FROM tags WHERE BINARY name IN (" + _values(tags) + ")"
    for row in database._query(mysql, query):
        try:
            raw_id, raw_name = row.decode("ascii").split("\t")
            identifier = public_events.ghost_post_id(bytes.fromhex(raw_id).decode("ascii"))
            name = bytes.fromhex(raw_name).decode("utf-8")
        except (ValueError, UnicodeError):
            raise StageError("Invalid Ghost ownership tag") from None
        if name not in tags or name in result or identifier in result.values():
            raise StageError("Ambiguous Ghost ownership tag")
        result[name] = identifier
    return set(result.values())


def _remove(mysql, scope):
    """Remove only exact orphaned post records and unused case-owned tags."""
    ids, tags = set(scope["post_owners"]), scope["owner_tags"]
    if (
        not ids
        or scope["missing_id"]
        or scope["short_slug"]
        or any(len(owners) != 1 for owners in scope["post_owners"].values())
    ):
        raise StageError("Ghost ownership does not identify each selected post uniquely")
    if scope["assessment"].get("post_revisions_included") is not True:
        raise StageError("A revision-inclusive Ghost assessment is required")
    for candidate in scope["assessment"]["candidates"]:
        if candidate.get("exact_post_match") is not True or candidate.get("post_id") not in ids:
            raise StageError("Ghost assessment contains an ambiguous candidate")
    post_values = _values(ids)
    tag_ids = _tag_ids(mysql, tags)
    scan_identifiers = sorted(set(scope["identifiers"]) | tag_ids)
    if len(scan_identifiers) > database.MAX_IDENTIFIERS:
        raise StageError("Ghost database identifier limit exceeded")
    tag_values = _values(tag_ids)
    checks = " UNION ALL ".join(
        (
            f"SELECT COUNT(*) FROM posts WHERE BINARY id IN ({post_values})",
            f"SELECT COUNT(*) FROM posts_tags WHERE BINARY tag_id IN ({tag_values})",
            "SELECT COUNT(*) FROM information_schema.triggers WHERE TRIGGER_SCHEMA='ghost' "
            "AND EVENT_OBJECT_TABLE IN ('actions','post_revisions','mobiledoc_revisions','tags')",
            "SELECT COUNT(*) FROM information_schema.key_column_usage WHERE REFERENCED_TABLE_SCHEMA='ghost' "
            "AND REFERENCED_TABLE_NAME IN ('actions','post_revisions','mobiledoc_revisions')",
            "SELECT COUNT(*) FROM information_schema.key_column_usage WHERE REFERENCED_TABLE_SCHEMA='ghost' "
            "AND REFERENCED_TABLE_NAME='tags' AND NOT "
            "(TABLE_SCHEMA='ghost' AND TABLE_NAME='posts_tags' AND COLUMN_NAME='tag_id' "
            "AND REFERENCED_COLUMN_NAME='id')",
        )
    )
    if any(_numbers(mysql, checks, 5)):
        raise StageError("Ghost posts, shared tags, or unsupported database hooks remain")
    statements = (
        f"DELETE FROM actions WHERE BINARY resource_type=BINARY 'post' AND BINARY resource_id IN ({post_values})",
        f"DELETE FROM post_revisions WHERE BINARY post_id IN ({post_values})",
        f"DELETE FROM mobiledoc_revisions WHERE BINARY post_id IN ({post_values})",
        f"DELETE FROM actions WHERE BINARY resource_type=BINARY 'tag' AND BINARY resource_id IN ({tag_values})",
        f"DELETE FROM tags WHERE BINARY id IN ({tag_values}) AND BINARY name IN ({_values(tags)})",
    )
    sql = "START TRANSACTION; " + "; ".join(item + "; SELECT ROW_COUNT()" for item in statements) + "; COMMIT"
    removed = _numbers(mysql, sql, len(statements))
    if removed[-1] != len(tag_ids):
        raise StageError("Ghost ownership tags changed during staging")
    residual = database._scan(mysql, scope["terms"], scan_identifiers)
    if residual["matches"]:
        raise StageError("Ghost database still contains case references")
    return (
        {
            "post_actions": removed[0],
            "post_revisions": removed[1],
            "mobiledoc_revisions": removed[2],
            "tag_actions": removed[3],
            "tags": removed[4],
        },
        tag_ids,
    )


def _dump(mysql, destination):
    if not re.fullmatch(r"wtf-adsb-restore-[0-9a-f]{32}-mysql", mysql):
        raise StageError("Invalid isolated Ghost database")
    if shutil.disk_usage(destination.parent).free < MIN_FREE_BYTES:
        raise StageError("Insufficient space for the Ghost database export")
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        process = subprocess.Popen(
            ["docker", "exec", "-u", "0", mysql, "sh", "-eu", "-c", MYSQL_DUMP],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        deadline, total, last_space_check, tail = time.monotonic() + DUMP_TIMEOUT, 0, 0, b""
        try:
            with gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as compressed:
                compressed.write(HELD_SQL_PREFIX)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise StageError("Ghost database export timed out")
                    ready, _, _ = select.select([process.stdout], [], [], min(1, remaining))
                    if not ready:
                        continue
                    chunk = os.read(process.stdout.fileno(), 1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_DUMP_BYTES:
                        raise StageError("Ghost database export exceeds the size limit")
                    if total - last_space_check >= SPACE_CHECK_BYTES:
                        if shutil.disk_usage(destination.parent).free < MIN_FREE_BYTES:
                            raise StageError("Insufficient space for the Ghost database export")
                        last_space_check = total
                    tail = (tail + chunk)[-4096:]
                    compressed.write(chunk)
                if process.wait(timeout=max(1, deadline - time.monotonic())):
                    raise StageError("Ghost database export failed")
                if not tail.rstrip(b"\r\n").split(b"\n")[-1].startswith(b"-- Dump completed"):
                    raise StageError("Ghost database export is incomplete")
            output.flush()
            os.fsync(output.fileno())
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdout.close()


def _rehearsal_archive(backup, sql_dump, destination):
    """Assemble a private temporary Ghost backup solely for an isolated restore."""
    names = ("ghost.sql.gz", "content.tar.gz", "configuration.tar.gz")
    with tarfile.open(backup, "r:") as source:
        sizes = [source.getmember(name).size for name in names[1:]]
        estimate = sql_dump.stat().st_size
        estimate += max(SPACE_CHECK_BYTES, estimate // 100)
        if any(size < 0 for size in sizes) or estimate + sum(sizes) > MAX_REHEARSAL_BYTES:
            raise StageError("Ghost restore rehearsal exceeds the size limit")
        if shutil.disk_usage(destination.parent).free < 2 * estimate + sum(sizes) + MIN_FREE_BYTES:
            raise StageError("Insufficient space for the Ghost restore rehearsal")
    unheld = destination.with_name(destination.name + ".sql.gz")
    descriptor = os.open(unheld, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as output, gzip.open(sql_dump, "rb") as staged:
        if staged.read(len(HELD_SQL_PREFIX)) != HELD_SQL_PREFIX:
            raise StageError("Ghost SQL hold marker is missing or invalid")
        with gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as unheld_sql:
            total = 0
            while chunk := staged.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_DUMP_BYTES:
                    raise StageError("Ghost database export exceeds the size limit")
                unheld_sql.write(chunk)
        output.flush()
        os.fsync(output.fileno())
    with tarfile.open(backup, "r:") as source:
        sizes = {"ghost.sql.gz": unheld.stat().st_size}
        hashes = {"ghost.sql.gz": stage_privacy_replacement._digest(unheld)}
        for name in names[1:]:
            member = source.getmember(name)
            if not member.isfile() or member.size < 0:
                raise StageError("Invalid Ghost backup payload")
            sizes[name] = member.size
            with source.extractfile(member) as stream:
                hashes[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        total = sum(sizes.values())
        if total > MAX_REHEARSAL_BYTES or shutil.disk_usage(destination.parent).free < total + MIN_FREE_BYTES:
            raise StageError("Insufficient space for the Ghost restore rehearsal")
        checksums = "".join(f"{hashes[name]}  {name}\n" for name in names).encode("ascii")
        manifest = b"WTF ADS-B isolated Ghost staging rehearsal\n"
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            with tarfile.open(fileobj=output, mode="w:") as archive:
                for name in names:
                    item = tarfile.TarInfo(name)
                    item.size, item.mode = sizes[name], 0o600
                    stream = unheld.open("rb") if name == "ghost.sql.gz" else source.extractfile(name)
                    with stream:
                        archive.addfile(item, stream)
                for name, data in (("SHA256SUMS", checksums), ("manifest.txt", manifest)):
                    item = tarfile.TarInfo(name)
                    item.size, item.mode = len(data), 0o600
                    archive.addfile(item, io.BytesIO(data))
            output.flush()
            os.fsync(output.fileno())
    unheld.unlink()


def stage(backup, case, assessment, ownership, database_assessment, destination):
    backup, case, assessment, ownership, database_assessment, destination = (
        Path(path).absolute()
        for path in (backup, case, assessment, ownership, database_assessment, destination)
    )
    inputs = (backup, case, assessment, ownership, database_assessment)
    for path in inputs:
        stage_privacy_producer._private_file(path)
    before = {path: stage_privacy_ledger._signature(path) for path in inputs}
    scope = database._scope(case, assessment, ownership)
    for path in inputs:
        stage_privacy_producer._destination(path, destination, scope["terms"])
    if any(value.lower() in str(destination).lower() for value in scope["sensitive_ids"]):
        raise StageError("Destination path contains a selected identifier")
    source_digest = stage_privacy_replacement._digest(backup)
    report = stage_privacy_publisher._read_json(database_assessment)
    expected = {
        "case_sha256": stage_privacy_replacement._digest(case),
        "assessment_sha256": stage_privacy_replacement._digest(assessment),
        "ghost_ownership_sha256": stage_privacy_replacement._digest(ownership),
        "ghost_backup_sha256": source_digest,
    }
    if (
        not isinstance(report, dict)
        or type(report.get("version")) is not int
        or report["version"] != 1
        or report.get("held") is not True
        or report.get("sensitive") is not True
        or any(report.get(key) != value for key, value in expected.items())
        or not isinstance(report.get("database"), dict)
        or type(report["database"].get("columns")) is not int
        or report["database"]["columns"] < 1
        or not isinstance(report["database"].get("matches"), list)
    ):
        raise StageError("Ghost database assessment does not match the inputs")
    if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
        raise StageError("A Ghost staging input changed")
    parent = destination.parent
    with stage_privacy_publisher._file_lock(parent / database.LOCK):
        stage_marker = parent / database.STAGE_MARKER
        workspace = restore_ghost_backup._token_marker(stage_marker, parent)
        try:
            temporary = Path(workspace["workdir"])
            temporary.mkdir(mode=0o700)
            output = temporary / "held"
            output.mkdir(mode=0o700)
            sql_dump = output / "ghost.sql.gz"
            target_tag_ids = set()

            def prepare(mysql):
                removed, tag_ids = _remove(mysql, scope)
                target_tag_ids.update(tag_ids)
                _dump(mysql, sql_dump)
                return removed

            def inspect(mysql, ghost):
                restore_ghost_backup._command(["docker", "stop", "--time", "60", ghost], timeout=120)
                identifiers = sorted(set(scope["identifiers"]) | target_tag_ids)
                residual = database._scan(mysql, scope["terms"], identifiers)
                if residual["matches"]:
                    raise StageError("Restored Ghost database still contains case references")
                return {"columns": residual["columns"], "values": residual["values"]}

            result = restore_ghost_backup.restore(
                backup,
                parent / database.MARKER,
                parent,
                allowed_root=parent,
                prepare=prepare,
                inspect=inspect,
            )
            rehearsal = temporary / "rehearsal.tar"
            _rehearsal_archive(backup, sql_dump, rehearsal)
            restored = restore_ghost_backup.restore(
                rehearsal, parent / database.MARKER, parent, allowed_root=parent, inspect=inspect
            )
            if (restored["tables"], restored["published_posts"]) != (
                result["tables"],
                result["published_posts"],
            ):
                raise StageError("Staged Ghost database restore differs from its source")
            if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
                raise StageError("A Ghost staging input changed")
            receipt = {
                "version": 1,
                "held": True,
                "sensitive": True,
                **expected,
                "database_assessment_sha256": stage_privacy_replacement._digest(database_assessment),
                "staged_sql_sha256": stage_privacy_replacement._digest(sql_dump),
                "removed": result["preparation"],
                "restored_scan": restored["inspection"],
            }
            public_events.write_json_atomic(output / "receipt.json", receipt, private=True)
            if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
                raise StageError("A Ghost staging input changed")
            stage_privacy_replacement._publish_directory(output, destination)
        finally:
            database.cleanup_stage(parent)
    return {"held": True, "removed": result["preparation"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("backup", "case", "assessment", "ownership", "database-assessment", "destination"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    print(
        json.dumps(
            stage(
                args.backup,
                args.case,
                args.assessment,
                args.ownership,
                args.database_assessment,
                args.destination,
            ),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        main()
    except (
        OSError,
        ValueError,
        KeyError,
        tarfile.TarError,
        subprocess.SubprocessError,
        RecursionError,
    ) as error:
        print(f"Ghost database staging failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
