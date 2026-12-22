"""Private, operator-managed inbox checkpoints for explicit feed recovery.

The checkpoint is a trusted local backup, not a transport for untrusted SQLite
files. Its checksum detects accidental changes; it is not an authentication tag.
"""

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from . import ingest, wire

SCHEMA = "wtf-adsb.publisher-inbox-checkpoint"
VERSION = 1


def _database(path, *, checkpoint=False):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("Inbox database must be an existing regular file")
    sidecars = [Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")]
    if checkpoint and any(item.exists() or item.is_symlink() for item in sidecars):
        raise ValueError("Checkpoint database has unexpected SQLite sidecars")
    options = "?mode=ro&immutable=1" if checkpoint else "?mode=ro"
    return sqlite3.connect(path.resolve().as_uri() + options, uri=True, timeout=30)


def _state(db):
    if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
        raise ValueError("Inbox database integrity check failed")
    if ingest._has_privacy_staging(db):
        raise ValueError("Inbox has unresolved privacy staging")
    row = db.execute(
        "SELECT stream_id,generation,cursor,synthetic,health,updated_at FROM feed_stream WHERE singleton=1"
    ).fetchone()
    if row is None:
        raise ValueError("Inbox has no established stream")
    stream, generation, cursor, synthetic, health, updated_at = row
    wire.identifier(stream)
    wire.identifier(generation)
    wire.integer(cursor, 1)
    wire.instant(updated_at)
    if type(synthetic) is not int or synthetic not in (0, 1):
        raise ValueError("Inbox has no established evidence mode")
    health = wire.validate_health(json.loads(health))
    if not health["ready"] or not health["complete"]:
        raise ValueError("Inbox must have a complete imported prefix")
    if db.execute(
        "SELECT 1 FROM feed_observations WHERE active=0 AND reason_code='privacy_removal' "
        "AND quarantined!=0 LIMIT 1"
    ).fetchone():
        raise ValueError("Inbox has an unresolved privacy retraction conflict")
    count, first, last = db.execute(
        "SELECT COUNT(*),MIN(sequence),MAX(sequence) FROM feed_changes"
    ).fetchone()
    if (count, first, last) != (cursor, 1, cursor):
        raise ValueError("Inbox change history is incomplete")
    return {
        "stream_id": stream,
        "generation": generation,
        "cursor": cursor,
        "synthetic": bool(synthetic),
        "updated_at": updated_at,
    }


def _feed(feed, state, db):
    manifest = wire.validate_manifest(wire.loads(wire.read_file(feed, "manifest.json")))
    if any(manifest[key] != state[key] for key in ("stream_id", "generation")):
        raise ValueError("Checkpoint belongs to another stream or generation")
    if not manifest["first_sequence"] - 1 <= state["cursor"] <= manifest["head_sequence"]:
        raise ValueError("Checkpoint does not cover the retained feed")
    if wire.instant(manifest["updated_at"]) < wire.instant(state["updated_at"]):
        raise ValueError("Feed health timestamp predates the checkpoint")
    for entry in manifest["batches"]:
        if entry["sequence_start"] <= state["cursor"] < entry["sequence_end"]:
            raise ValueError("Checkpoint cursor falls inside a batch")
        if entry["sequence_end"] <= state["cursor"]:
            known = db.execute("SELECT sha256 FROM feed_batches WHERE path=?", (entry["path"],)).fetchone()
            if known is None or known[0] != entry["sha256"]:
                raise ValueError("Feed inventory differs from the checkpoint inbox")


def _digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _sync(path):
    descriptor = os.open(path, os.O_RDONLY | (os.O_DIRECTORY if Path(path).is_dir() else 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def create(database, feed, directory):
    """Create a private consistent inbox checkpoint in a new directory."""
    database, directory = Path(database), Path(directory)
    if database.is_symlink() or not database.is_file():
        raise ValueError("Inbox database must be an existing regular file")
    with ingest.inbox_lock(database), closing(_database(database)) as source:
        source.execute("BEGIN")
        state = _state(source)
        _feed(feed, state, source)
        directory.mkdir(mode=0o700)
        target = directory / "inbox.sqlite3"
        descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        with closing(sqlite3.connect(target)) as copy:
            source.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
            if _state(copy) != state:
                raise ValueError("Checkpoint differs from its source inbox")
        _sync(target)
        receipt = {
            "schema": SCHEMA,
            "version": VERSION,
            **state,
            "bytes": target.stat().st_size,
            "sha256": _digest(target),
        }
        wire.atomic_bytes(directory / "checkpoint.json", wire.canonical(receipt) + b"\n")
        _sync(directory.parent)
        return receipt


def inspect(directory, feed):
    """Validate a trusted local checkpoint and its compatibility with a feed."""
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Checkpoint must be a real directory")
    receipt = wire.loads(wire.read_file(directory, "checkpoint.json"))
    keys = (
        "schema",
        "version",
        "stream_id",
        "generation",
        "cursor",
        "synthetic",
        "updated_at",
        "bytes",
        "sha256",
    )
    wire.keys(receipt, keys)
    if receipt["schema"] != SCHEMA or type(receipt["version"]) is not int or receipt["version"] != VERSION:
        raise ValueError("Unsupported inbox checkpoint")
    if type(receipt["synthetic"]) is not bool or not isinstance(receipt["sha256"], str):
        raise ValueError("Invalid checkpoint metadata")
    target = directory / "inbox.sqlite3"
    if (
        target.is_symlink()
        or not target.is_file()
        or target.stat().st_size != wire.integer(receipt["bytes"], 1)
    ):
        raise ValueError("Checkpoint database is missing or changed")
    if _digest(target) != receipt["sha256"]:
        raise ValueError("Checkpoint checksum differs")
    with closing(_database(target, checkpoint=True)) as db:
        state = _state(db)
        _feed(feed, state, db)
    if any(receipt[key] != value for key, value in state.items()):
        raise ValueError("Checkpoint metadata differs from its database")
    if _digest(target) != receipt["sha256"]:
        raise ValueError("Checkpoint changed during inspection")
    return receipt


def restore(directory, feed, database, *, allow_synthetic=False):
    """Restore to a new, incomplete inbox that must catch up before publication."""
    database = Path(database)
    with ingest.inbox_lock(database):
        if database.exists() or database.is_symlink():
            raise FileExistsError("Restore destination already exists")
        receipt = inspect(directory, feed)
        if receipt["synthetic"] and not allow_synthetic:
            raise ValueError("Synthetic checkpoint is not enabled")
        descriptor, temporary = tempfile.mkstemp(prefix=".inbox-restore-", dir=database.parent)
        os.close(descriptor)
        temporary = Path(temporary)
        try:
            source_path = Path(directory) / "inbox.sqlite3"
            with (
                closing(_database(source_path, checkpoint=True)) as source,
                closing(sqlite3.connect(temporary)) as target,
            ):
                source.backup(target)
                target.execute("PRAGMA journal_mode=DELETE")
                state = _state(target)
                if (
                    any(receipt[key] != value for key, value in state.items())
                    or _digest(source_path) != receipt["sha256"]
                ):
                    raise ValueError("Checkpoint changed during restore")
                health = json.loads(
                    target.execute("SELECT health FROM feed_stream WHERE singleton=1").fetchone()[0]
                )
                health.update(ready=False, complete=False)
                target.execute(
                    "UPDATE feed_stream SET health=? WHERE singleton=1", (wire.canonical(health).decode(),)
                )
                target.commit()
            _sync(temporary)
            os.link(temporary, database, follow_symlinks=False)
            _sync(database.parent)
            return receipt
        finally:
            temporary.unlink(missing_ok=True)
            _sync(database.parent)
