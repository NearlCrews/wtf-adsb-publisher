#!/usr/bin/env python3
"""Build a held replacement producer database for a coordinated privacy case.

This stages only the core outbox. It does not alter source state, rebuild the
feed, sanitize input journals, reconcile consumers, or erase other copies.
"""

import argparse
import fcntl
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from wtf_adsb_publisher import wire

if __package__:
    from . import privacy_inventory, stage_privacy_inbox
else:
    import privacy_inventory
    import stage_privacy_inbox

StageError = stage_privacy_inbox.StageError
TABLES = {
    "meta",
    "inputs",
    "identities",
    "records",
    "changes",
    "schemas",
    "batches",
    "artifacts",
    "bindings",
    "deliveries",
    "sqlite_sequence",
}
MAX_DATABASE_BYTES = 16 * 1024**3
BACKUP_TIMEOUT_SECONDS = 1800


def _private_file(path):
    if any(item.is_symlink() for item in (path, *path.parents)) or not path.is_file():
        raise StageError("Source must be a regular file without symbolic links")
    for item in (path, path.parent):
        info = item.stat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise StageError("Source and directory must be private and owned by this user")


def _destination(source, destination, terms):
    if ".." in source.parts or ".." in destination.parts:
        raise StageError("Paths must not contain parent traversal")
    parent = destination.parent
    if any(item.is_symlink() for item in (parent, *parent.parents)) or not parent.is_dir():
        raise StageError("Destination requires a real private directory")
    info = parent.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise StageError("Destination directory must be private and owned by this user")
    if parent == source.parent or source.parent in parent.parents:
        raise StageError("Destination must be outside the source state directory")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Destination already exists")
    if privacy_inventory._named_matches(str(destination), privacy_inventory._patterns(terms)):
        raise StageError("Destination path contains a case term")


@contextmanager
def _engine_lock(source):
    path = source.parent / "engine.lock"
    _private_file(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "r") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise StageError("The producer state is in use") from error
        yield


def _schema(db):
    objects = db.execute("SELECT type,name,sql FROM sqlite_schema").fetchall()
    if {name for kind, name, _ in objects if kind == "table"} != TABLES:
        raise StageError("Producer schema is not supported")
    for kind, name, sql in objects:
        if (
            kind == "table"
            and name in TABLES
            and sql
            and not sql.lstrip().upper().startswith("CREATE VIRTUAL")
        ):
            continue
        if kind == "index" and name.startswith("sqlite_autoindex_") and sql is None:
            continue
        raise StageError("Producer contains unsupported schema objects")


def _check_sidecars(path):
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise StageError("Staged producer has unexpected SQLite sidecars")


def _rebase(db, event_ids):
    """Remove selected events, compact change sequences, and fence the new generation."""
    _schema(db)
    meta = {key: wire.loads(value) for key, value in db.execute("SELECT key,value FROM meta")}
    if "privacy_staging" in meta:
        raise StageError("A previously staged producer cannot be staged again")
    for key in ("stream_id", "generation"):
        wire.identifier(meta[key])
    if type(meta.get("synthetic")) is not bool:
        raise StageError("Producer evidence mode is invalid")
    selected = set(event_ids)
    for event_id in selected:
        if db.execute("SELECT 1 FROM records WHERE event_id=?", (event_id,)).fetchone() is None:
            raise StageError("Every event must exist in the producer")
        if db.execute("SELECT 1 FROM identities WHERE event_id=?", (event_id,)).fetchone() is None:
            raise StageError("Every event must have a producer identity")
    db.execute(
        "CREATE TABLE privacy_rebase_work(sequence INTEGER PRIMARY KEY, change TEXT NOT NULL, producer TEXT NOT NULL)"
    )
    schemas = {
        (namespace, version): digest
        for namespace, version, digest in db.execute("SELECT namespace,version,sha256 FROM schemas")
    }
    revisions = {}
    current = {}
    seen = set()
    expected, kept = 1, 0
    for sequence, raw, producer in db.execute(
        "SELECT sequence,change,producer FROM changes ORDER BY sequence"
    ):
        change = wire.loads(raw)
        if (
            not isinstance(change, dict)
            or type(change.get("sequence")) is not int
            or change["sequence"] != sequence
            or sequence != expected
        ):
            raise StageError("Producer change history is incomplete or invalid")
        event_id = wire.identifier(change.get("event_id"))
        revision = change.get("revision")
        if type(revision) is not int or revision != revisions.get(event_id, 0) + 1:
            raise StageError("Producer change revisions are incomplete or invalid")
        revisions[event_id] = revision
        expected += 1
        if event_id in selected:
            seen.add(event_id)
            continue
        replacements = change.get("superseded_by", [])
        if not isinstance(replacements, list) or selected.intersection(replacements):
            raise StageError("An unselected change depends on a selected event")
        kept += 1
        change["sequence"] = kept
        observation = change.get("observation", {})
        extensions = observation.get("extensions", []) if isinstance(observation, dict) else []
        if not isinstance(extensions, list):
            raise StageError("Retained change has invalid extensions")
        declarations = []
        for extension in extensions:
            if not isinstance(extension, dict):
                raise StageError("Retained change has invalid extensions")
            key = (extension.get("namespace"), extension.get("schema_version"))
            if key not in schemas:
                raise StageError("Retained change lacks an extension schema")
            declarations.append({"namespace": key[0], "schema_version": key[1], "sha256": schemas[key]})
        batch = {
            "schema": "wtf-adsb.observations",
            "schema_version": wire.VERSION,
            "profile": wire.PROFILE,
            "stream_id": meta["stream_id"],
            "generation": meta["generation"],
            "generated_at": change.get("updated_at"),
            "producer": wire.loads(producer),
            "sequence_start": kept,
            "sequence_end": kept,
            "synthetic": meta["synthetic"],
            "changes": [change],
            **({"extension_schemas": declarations} if declarations else {}),
        }
        wire.validate_batch(batch, allow_synthetic=meta["synthetic"])
        if change["operation"] == "upsert":
            current[event_id] = (change["evidence_digest"], 1)
        else:
            if event_id not in current:
                raise StageError("Retained retraction has no preceding observation")
            current[event_id] = (current[event_id][0], 0)
        db.execute(
            "INSERT INTO privacy_rebase_work VALUES (?,?,?)",
            (kept, wire.canonical(change).decode(), producer),
        )
    if seen != selected:
        raise StageError("Selected events have incomplete producer history")
    record_ids = set()
    for event_id, revision, digest, observation, active in db.execute(
        "SELECT event_id,revision,digest,observation,active FROM records"
    ):
        record_ids.add(event_id)
        if revisions.get(event_id) != revision:
            raise StageError("Producer records do not match change history")
        if event_id not in selected and (
            current.get(event_id) != (digest, active)
            or not isinstance(observation, str)
            or wire.digest(wire.loads(observation)) != digest
        ):
            raise StageError("Retained producer record differs from its change history")
    if record_ids != set(revisions):
        raise StageError("Producer records do not match change history")
    if {row[0] for row in db.execute("SELECT event_id FROM identities")} != record_ids:
        raise StageError("Producer identities do not match change history")
    for event_id in selected:
        db.execute("DELETE FROM records WHERE event_id=?", (event_id,))
        db.execute("DELETE FROM identities WHERE event_id=?", (event_id,))
    db.execute("DELETE FROM changes")
    db.execute(
        "INSERT INTO changes SELECT sequence,change,producer FROM privacy_rebase_work ORDER BY sequence"
    )
    db.execute("DROP TABLE privacy_rebase_work")
    db.execute("DELETE FROM sqlite_sequence WHERE name='changes'")
    db.execute("INSERT INTO sqlite_sequence(name,seq) VALUES ('changes',?)", (kept,))
    db.execute("DELETE FROM batches")
    db.execute("DELETE FROM artifacts")
    db.execute("UPDATE deliveries SET cursor=0,status='waiting',error=NULL")
    for name, health in db.execute("SELECT name,health FROM inputs").fetchall():
        health = wire.validate_health(wire.loads(health))
        health.update(ready=False, complete=False)
        db.execute("UPDATE inputs SET health=? WHERE name=?", (wire.canonical(health).decode(), name))
    generation = str(uuid.uuid4())
    if generation == meta["generation"]:
        raise StageError("Replacement generation did not change")
    db.execute("UPDATE meta SET value=? WHERE key='generation'", (wire.canonical(generation).decode(),))
    db.execute("INSERT INTO meta VALUES ('privacy_staging','true')")
    return kept


def stage(source, destination, event_ids, terms):
    """Stage a compacted producer database and return counts only."""
    source, destination = Path(source).absolute(), Path(destination).absolute()
    _private_file(source)
    _destination(source, destination, terms)
    if not isinstance(event_ids, list) or not 1 <= len(event_ids) <= 1000:
        raise StageError("Privacy case requires event IDs")
    ids = [wire.identifier(value) for value in event_ids]
    if len(ids) != len(set(ids)):
        raise StageError("Privacy case has duplicate event IDs")
    if any(event_id in str(destination).lower() for event_id in ids):
        raise StageError("Destination path contains a selected event ID")
    privacy_inventory._patterns(terms)
    for suffix in ("-wal", "-shm", "-journal"):
        path = Path(str(source) + suffix)
        if path.exists() or path.is_symlink():
            _private_file(path)
    with _engine_lock(source), closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
        original.execute("PRAGMA trusted_schema=OFF")
        original.execute("BEGIN")
        size = (
            original.execute("PRAGMA page_count").fetchone()[0]
            * original.execute("PRAGMA page_size").fetchone()[0]
        )
        if size > MAX_DATABASE_BYTES:
            raise StageError("Producer exceeds the staging size limit")
        if shutil.disk_usage(destination.parent).free < size * 3 + 1024**3:
            raise StageError("Insufficient space for a private producer staging copy")
        if original.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise StageError("Producer failed integrity verification")
        _schema(original)
        with tempfile.TemporaryDirectory(prefix=".privacy-producer-", dir=destination.parent) as temporary:
            work = Path(temporary) / "working.sqlite3"
            staged = Path(temporary) / "staged.sqlite3"
            with closing(sqlite3.connect(work)) as copy:
                os.chmod(work, 0o600)
                deadline = time.monotonic() + BACKUP_TIMEOUT_SECONDS

                def progress(_status, _remaining, _total):
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Producer snapshot timed out")

                original.backup(copy, pages=256, progress=progress, sleep=0.1)
                copy.execute("PRAGMA trusted_schema=OFF")
                copy.execute("PRAGMA secure_delete=ON")
                copy.execute("BEGIN IMMEDIATE")
                retained = _rebase(copy, ids)
                copy.commit()
                copy.execute("VACUUM INTO ?", (str(staged),))
            os.chmod(staged, 0o600)
            _check_sidecars(staged)
            with closing(sqlite3.connect(staged.as_uri() + "?mode=ro&immutable=1", uri=True)) as result:
                if result.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise StageError("Staged producer failed integrity verification")
                _schema(result)
                if result.execute("SELECT value FROM meta WHERE key='privacy_staging'").fetchone() != (
                    "true",
                ):
                    raise StageError("Staged producer is not held")
            report = privacy_inventory.inventory([staged], terms)
            if report["matches"] or report["unresolved"]:
                raise StageError("Staged producer still has a match or unresolved content")
            with staged.open("rb") as stream:
                if privacy_inventory._matches(stream, [{value.encode()} for value in ids]):
                    raise StageError("Staged producer still refers to a selected event")
            _check_sidecars(staged)
            descriptor = os.open(staged, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            os.link(staged, destination, follow_symlinks=False)
            descriptor = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    return {"events": len(ids), "retained_changes": retained, "held": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--case", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    event_ids, terms = stage_privacy_inbox._case(args.case)
    print(json.dumps(stage(args.source, args.destination, event_ids, terms), sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except StageError as error:
        print(f"Privacy producer staging stopped: {error}.", file=sys.stderr)
        raise SystemExit(1) from None
    except Exception as error:
        print(f"Privacy producer staging stopped ({type(error).__name__}).", file=sys.stderr)
        raise SystemExit(1) from None
