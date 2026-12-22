#!/usr/bin/env python3
"""Create a private, held inbox copy for explicit local privacy removals.

This never intentionally changes the source database, feeds, website, or
backups, and is not a complete erasure procedure. The staged copy must not be
activated on its own.
"""

import argparse
import json
import os
import sqlite3
import stat
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

from wtf_adsb_publisher import ingest, wire

if __package__:
    from . import privacy_inventory
else:
    import privacy_inventory

MAX_DATABASE_BYTES = 1024**3
BACKUP_TIMEOUT_SECONDS = 300


class StageError(ValueError):
    """A safe, content-free explanation of a staging refusal."""


TABLES = {
    "feed_stream",
    "feed_observations",
    "feed_changes",
    "feed_batches",
    "feed_schema_declarations",
    "feed_replacements",
}


def _case(path):
    path = Path(path).absolute()
    if ".." in path.parts:
        raise StageError("Case path must not contain parent traversal")
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise StageError("Case path must not contain symbolic links")
    parent = path.parent.stat()
    if parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
        raise StageError("Case directory must be private and owned by this user")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_size > 64 * 1024
        ):
            raise StageError("Case file must be private and owned by this user")
        raw = stream.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            raise StageError("Case file exceeds the size limit")
        case = wire.loads(raw)
    if not isinstance(case, dict) or set(case) != {"event_ids", "terms"}:
        raise StageError("Invalid privacy case")
    ids = case["event_ids"]
    if not isinstance(ids, list) or not 1 <= len(ids) <= 1000:
        raise StageError("Privacy case requires event IDs")
    ids = [wire.identifier(value) for value in ids]
    if len(ids) != len(set(ids)):
        raise StageError("Privacy case has duplicate event IDs")
    privacy_inventory._patterns(case["terms"])
    return ids, case["terms"]


def _schema(db, *, staged=False):
    objects = db.execute("SELECT type,name,sql FROM sqlite_schema").fetchall()
    allowed = TABLES | ({"privacy_local_staging"} if staged else set())
    if {name for kind, name, _ in objects if kind == "table"} != allowed:
        raise StageError("Inbox schema is not supported")
    for kind, name, sql in objects:
        if (
            kind == "table"
            and name in allowed
            and sql
            and not sql.lstrip().upper().startswith("CREATE VIRTUAL")
        ):
            continue
        if kind == "index" and name.startswith("sqlite_autoindex_") and sql is None:
            continue
        raise StageError("Inbox contains unsupported schema objects")


def _check_sidecars(path):
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise StageError("Staged inbox has unexpected SQLite sidecars")


def _stream(db):
    row = db.execute(
        "SELECT stream_id,generation,cursor,synthetic,health,updated_at FROM feed_stream WHERE singleton=1"
    ).fetchone()
    if row is None:
        raise StageError("Inbox has no established stream")
    stream, generation, cursor, synthetic, health, updated_at = row
    wire.identifier(stream)
    wire.identifier(generation)
    wire.integer(cursor, 1)
    wire.instant(updated_at)
    if type(synthetic) is not int or synthetic not in (0, 1):
        raise StageError("Inbox has an invalid evidence mode")
    health = wire.validate_health(json.loads(health))
    count, first, last = db.execute(
        "SELECT COUNT(*),MIN(sequence),MAX(sequence) FROM feed_changes"
    ).fetchone()
    if (count, first, last) != (cursor, 1, cursor):
        raise StageError("Inbox change history is incomplete")
    return health


def stage(source, destination, event_ids, terms):
    """Write a held, compacted copy; return counts, never evidence or identifiers."""
    source, destination = Path(source).absolute(), Path(destination).absolute()
    if ".." in source.parts or ".." in destination.parts:
        raise StageError("Paths must not contain parent traversal")
    if any(path.is_symlink() for path in (source, *source.parents)) or not source.is_file():
        raise StageError("Source inbox must be a regular file without symbolic links")
    for path in (source, source.parent):
        info = path.stat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise StageError("Source inbox and directory must be private and owned by this user")
    lock = Path(str(source) + ".ingest.lock")
    if lock.is_symlink() or (lock.exists() and not lock.is_file()):
        raise StageError("Source inbox lock is not a regular file")
    if lock.exists():
        info = lock.stat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise StageError("Source inbox lock must be private and owned by this user")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(source) + suffix)
        if sidecar.is_symlink() or (sidecar.exists() and not sidecar.is_file()):
            raise StageError("Source inbox has an invalid SQLite sidecar")
        if sidecar.exists():
            info = sidecar.stat()
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise StageError("Source inbox sidecars must be private and owned by this user")
    parent = destination.parent
    if any(path.is_symlink() for path in (parent, *parent.parents)) or not parent.is_dir():
        raise StageError("Destination requires a real private directory")
    info = parent.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise StageError("Destination directory must be private and owned by this user")
    if parent == source.parent or source.parent in parent.parents:
        raise StageError("Destination must be outside the source inbox directory")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Destination already exists")
    if not isinstance(event_ids, list) or not 1 <= len(event_ids) <= 1000:
        raise StageError("Privacy case requires event IDs")
    ids = [wire.identifier(value) for value in event_ids]
    if len(ids) != len(set(ids)):
        raise StageError("Privacy case has duplicate event IDs")
    patterns = privacy_inventory._patterns(terms)
    if privacy_inventory._named_matches(str(destination), patterns):
        raise StageError("Destination path contains a case term")

    with (
        ingest.inbox_lock(source),
        closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original,
    ):
        original.execute("PRAGMA trusted_schema=OFF")
        original.execute("BEGIN")
        pages = original.execute("PRAGMA page_count").fetchone()[0]
        page_size = original.execute("PRAGMA page_size").fetchone()[0]
        if pages * page_size > MAX_DATABASE_BYTES:
            raise StageError("Inbox exceeds the staging memory limit")
        if original.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise StageError("Source inbox failed integrity verification")
        _schema(original)
        with closing(sqlite3.connect(":memory:")) as copy:
            deadline = time.monotonic() + BACKUP_TIMEOUT_SECONDS

            def progress(_status, _remaining, _total):
                if time.monotonic() >= deadline:
                    raise TimeoutError("Inbox snapshot timed out")

            original.backup(copy, pages=256, progress=progress, sleep=0.1)
            copy.execute("PRAGMA trusted_schema=OFF")
            copy.execute("PRAGMA secure_delete=ON")
            copy.execute("PRAGMA temp_store=MEMORY")
            health = _stream(copy)
            copy.execute(
                "CREATE TABLE privacy_local_staging (event_id TEXT PRIMARY KEY, "
                "source_revision INTEGER NOT NULL, source_privacy_retraction INTEGER NOT NULL)"
            )
            for event_id in ids:
                row = copy.execute(
                    "SELECT active,reason_code,observation,digest,revision FROM feed_observations WHERE event_id=?",
                    (event_id,),
                ).fetchone()
                if (
                    row is None
                    or row[0] not in (0, 1)
                    or type(row[4]) is not int
                    or row[4] < 1
                    or (
                        row[0] == 0
                        and (
                            row[1]
                            not in {"invalid_evidence", "privacy_removal", "superseded", "out_of_scope"}
                            or row[2] is not None
                            or row[3] is not None
                        )
                    )
                    or (
                        row[0] == 1
                        and (row[1] is not None or not isinstance(row[2], str) or not isinstance(row[3], str))
                    )
                ):
                    raise StageError("Every event must exist with a consistent inbox state")
                source_retraction = int(row[0] == 0 and row[1] == "privacy_removal")
                copy.execute(
                    "INSERT INTO privacy_local_staging VALUES (?,?,?)", (event_id, row[4], source_retraction)
                )
                copy.execute(
                    "UPDATE feed_observations SET observation=NULL,digest=NULL,active=0,"
                    "reason_code='privacy_removal',quarantined=1 WHERE event_id=?",
                    (event_id,),
                )
                copy.execute("DELETE FROM feed_schema_declarations WHERE event_id=?", (event_id,))
                copy.execute("DELETE FROM feed_replacements WHERE event_id=?", (event_id,))
            health.update(ready=False, complete=False)
            copy.execute(
                "UPDATE feed_stream SET health=? WHERE singleton=1", (wire.canonical(health).decode(),)
            )
            copy.commit()
            descriptor, temporary = tempfile.mkstemp(prefix=".privacy-inbox-", dir=parent)
            os.close(descriptor)
            temporary = Path(temporary)
            try:
                copy.execute("VACUUM INTO ?", (str(temporary),))
                _check_sidecars(temporary)
                with closing(
                    sqlite3.connect(temporary.as_uri() + "?mode=ro&immutable=1", uri=True)
                ) as result:
                    if result.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                        raise StageError("Staged inbox failed integrity verification")
                    _schema(result, staged=True)
                    result_health = _stream(result)
                    if result_health["ready"] or result_health["complete"]:
                        raise StageError("Staged inbox is not held")
                report = privacy_inventory.inventory([temporary], terms)
                if report["matches"] or report["unresolved"]:
                    raise StageError("Staged inbox still has a match or unresolved content")
                _check_sidecars(temporary)
                descriptor = os.open(temporary, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                os.link(temporary, destination, follow_symlinks=False)
                descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            finally:
                temporary.unlink(missing_ok=True)
                descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
    return {"events": len(ids), "held": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--case", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    event_ids, terms = _case(args.case)
    print(json.dumps(stage(args.source, args.destination, event_ids, terms), sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except StageError as error:
        print(f"Privacy inbox staging stopped: {error}.", file=sys.stderr)
        raise SystemExit(1) from None
    except Exception as error:
        print(f"Privacy inbox staging stopped ({type(error).__name__}).", file=sys.stderr)
        raise SystemExit(1) from None
