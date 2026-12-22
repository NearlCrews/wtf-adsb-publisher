#!/usr/bin/env python3
"""Build a held replacement feed and inbox for a coordinated privacy case.

Inputs are trusted, private, stopped local snapshots. This does not sanitize
input journals, publisher ledgers, website content, backups, or external copies.
"""

import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from wtf_adsb_publisher import ingest, wire

if __package__:
    from . import privacy_inventory, stage_privacy_inbox, stage_privacy_producer
else:
    import privacy_inventory
    import stage_privacy_inbox
    import stage_privacy_producer

StageError = stage_privacy_inbox.StageError
MAX_BATCH_CHANGES = 100
MAX_BATCH_CONTENT = 4 * 1024 * 1024


@contextmanager
def _inbox_lock(path):
    lock = Path(str(path) + ".ingest.lock")
    if lock.is_symlink() or (lock.exists() and not lock.is_file()):
        raise StageError("Inbox lock is not a regular file")
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+") as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise StageError("Inbox lock must be private and owned by this user")
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise StageError("The staged inbox is in use") from error
        yield


def _meta(db):
    return {key: wire.loads(value) for key, value in db.execute("SELECT key,value FROM meta")}


def _same_rows(source, staged, query, *, event_index=None, selected=frozenset()):
    left, right = iter(source.execute(query)), iter(staged.execute(query))
    for row in left:
        if event_index is not None and row[event_index] in selected:
            continue
        if row != next(right, None):
            raise StageError("Staged producer differs from the original producer")
    if next(right, None) is not None:
        raise StageError("Staged producer contains unexpected records")


def _check_producers(source, staged, selected):
    for db in (source, staged):
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise StageError("Producer failed integrity verification")
        stage_privacy_producer._schema(db)
    old, new = _meta(source), _meta(staged)
    if "privacy_staging" in old or new.get("privacy_staging") is not True:
        raise StageError("Expected an original producer and a held staged producer")
    for meta in (old, new):
        wire.identifier(meta["stream_id"])
        wire.identifier(meta["generation"])
        if type(meta.get("synthetic")) is not bool:
            raise StageError("Producer evidence mode is invalid")
    if old["generation"] == new["generation"]:
        raise StageError("Replacement generation must differ from the original")
    if wire.canonical({k: v for k, v in old.items() if k != "generation"}) != wire.canonical(
        {k: v for k, v in new.items() if k not in {"generation", "privacy_staging"}}
    ):
        raise StageError("Producer metadata differs beyond the replacement generation")
    for event_id in selected:
        if (
            source.execute("SELECT 1 FROM records WHERE event_id=?", (event_id,)).fetchone() is None
            or source.execute("SELECT 1 FROM identities WHERE event_id=?", (event_id,)).fetchone() is None
        ):
            raise StageError("Selected event is absent from the original producer")
    _same_rows(
        source,
        staged,
        "SELECT source_key,event_id FROM identities ORDER BY source_key",
        event_index=1,
        selected=selected,
    )
    _same_rows(
        source,
        staged,
        "SELECT event_id,revision,digest,observation,active FROM records ORDER BY event_id",
        event_index=0,
        selected=selected,
    )
    _same_rows(source, staged, "SELECT namespace,version,sha256 FROM schemas ORDER BY namespace,version")
    _same_rows(source, staged, "SELECT name,fingerprint FROM bindings ORDER BY name")
    original_inputs = iter(source.execute("SELECT name,checkpoint,health FROM inputs ORDER BY name"))
    staged_inputs = iter(staged.execute("SELECT name,checkpoint,health FROM inputs ORDER BY name"))
    for name, checkpoint, health in original_inputs:
        held = next(staged_inputs, None)
        expected = wire.validate_health(wire.loads(health))
        expected.update(ready=False, complete=False)
        if (
            held is None
            or held[:2] != (name, checkpoint)
            or wire.canonical(wire.validate_health(wire.loads(held[2]))) != wire.canonical(expected)
        ):
            raise StageError("Staged producer input state differs from the original")
    if next(staged_inputs, None) is not None:
        raise StageError("Staged producer contains unexpected inputs")
    source_outputs = [row[0] for row in source.execute("SELECT name FROM deliveries ORDER BY name")]
    held_outputs = staged.execute("SELECT name,cursor,status,error FROM deliveries ORDER BY name").fetchall()
    if held_outputs != [(name, 0, "waiting", None) for name in source_outputs]:
        raise StageError("Staged producer deliveries are not held at the beginning")
    if (
        staged.execute("SELECT COUNT(*) FROM batches").fetchone()[0]
        or staged.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]
    ):
        raise StageError("Staged producer contains retained delivery artifacts")
    return old, new


def _check_inbox(db, selected, old):
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise StageError("Staged inbox failed integrity verification")
    stage_privacy_inbox._schema(db, staged=True)
    health = stage_privacy_inbox._stream(db)
    if health["ready"] or health["complete"]:
        raise StageError("Staged inbox is not held")
    stream, generation, cursor, synthetic, _, updated_at = db.execute(
        "SELECT stream_id,generation,cursor,synthetic,health,updated_at FROM feed_stream WHERE singleton=1"
    ).fetchone()
    if stream != old["stream_id"] or generation != old["generation"] or bool(synthetic) != old["synthetic"]:
        raise StageError("Staged inbox belongs to another producer")
    provenance = db.execute(
        "SELECT event_id,source_revision,source_privacy_retraction FROM privacy_local_staging ORDER BY event_id"
    ).fetchall()
    if {row[0] for row in provenance} != selected or len(provenance) != len(selected):
        raise StageError("Staged inbox belongs to a different privacy case")
    for event_id, revision, source_retraction in provenance:
        row = db.execute(
            "SELECT revision,digest,observation,active,reason_code,quarantined FROM feed_observations WHERE event_id=?",
            (event_id,),
        ).fetchone()
        if (
            type(revision) is not int
            or revision < 1
            or type(source_retraction) is not int
            or source_retraction not in (0, 1)
            or row != (revision, None, None, 0, "privacy_removal", 1)
            or db.execute("SELECT 1 FROM feed_schema_declarations WHERE event_id=?", (event_id,)).fetchone()
            or db.execute("SELECT 1 FROM feed_replacements WHERE event_id=?", (event_id,)).fetchone()
        ):
            raise StageError("Staged inbox has an invalid local privacy tombstone")
    return cursor, health, updated_at, provenance


class _BatchWriter:
    def __init__(self, root, meta, health, updated_at, schemas):
        self.root = root
        self.root.mkdir(mode=0o700)
        self.meta = meta
        self.health = health
        self.updated_at = updated_at
        self.schemas = schemas
        self.entries = []
        self.changes = []
        self.producer = None
        self.producer_key = None
        self.versions = {}
        self.declarations = {}
        self.size = 0

    def append(self, change, producer, *, producer_key=None):
        if producer_key is None:
            producer_key = wire.canonical(producer).decode()
        if not isinstance(producer_key, str) or wire.canonical(wire.loads(producer_key)) != wire.canonical(
            producer
        ):
            raise StageError("Retained producer representation is invalid")
        observation = change.get("observation", {})
        extensions = observation.get("extensions", []) if isinstance(observation, dict) else []
        if not isinstance(extensions, list):
            raise StageError("Retained change has invalid extensions")
        version_pairs = []
        for extension in extensions:
            if not isinstance(extension, dict):
                raise StageError("Retained change has invalid extensions")
            key = (extension.get("namespace"), extension.get("schema_version"))
            if key not in self.schemas:
                raise StageError("Retained change lacks an extension schema")
            version_pairs.append(key)
        encoded = wire.canonical(change)
        if self.changes and (
            len(self.changes) >= MAX_BATCH_CHANGES
            or self.size + len(encoded) > MAX_BATCH_CONTENT
            or producer_key != self.producer_key
            or any(self.versions.get(name, version) != version for name, version in version_pairs)
        ):
            self.flush()
        self.producer = producer
        self.producer_key = producer_key
        self.changes.append(change)
        self.size += len(encoded)
        for name, version in version_pairs:
            self.versions[name] = version
            self.declarations[name] = {
                "namespace": name,
                "schema_version": version,
                "sha256": self.schemas[(name, version)],
            }

    def flush(self):
        if not self.changes:
            return
        batch = {
            "schema": "wtf-adsb.observations",
            "schema_version": wire.VERSION,
            "profile": wire.PROFILE,
            "stream_id": self.meta["stream_id"],
            "generation": self.meta["generation"],
            "generated_at": self.changes[-1]["updated_at"],
            "producer": self.producer,
            "sequence_start": self.changes[0]["sequence"],
            "sequence_end": self.changes[-1]["sequence"],
            "synthetic": self.meta["synthetic"],
            "changes": self.changes,
            **({"extension_schemas": list(self.declarations.values())} if self.declarations else {}),
        }
        wire.validate_batch(batch, allow_synthetic=self.meta["synthetic"])
        data = wire.canonical(batch) + b"\n"
        if len(data) > wire.MAX_BYTES:
            raise StageError("Replacement batch exceeds the transport limit")
        start, end = batch["sequence_start"], batch["sequence_end"]
        relative = f"batches/{start:020d}-{end:020d}.json"
        wire.atomic_bytes(self.root / relative, data)
        self.entries.append(
            {
                "path": relative,
                "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data),
                "sequence_start": start,
                "sequence_end": end,
            }
        )
        self.changes = []
        self.producer = None
        self.producer_key = None
        self.versions = {}
        self.declarations = {}
        self.size = 0

    def finish(self, head):
        self.flush()
        manifest = {
            "schema": "wtf-adsb.manifest",
            "schema_version": wire.VERSION,
            "profile": wire.PROFILE,
            "stream_id": self.meta["stream_id"],
            "generation": self.meta["generation"],
            "head_sequence": head,
            "first_sequence": 1,
            "updated_at": self.updated_at,
            "health": self.health,
            "batches": self.entries,
        }
        wire.validate_manifest(manifest)
        data = wire.canonical(manifest) + b"\n"
        if len(data) > wire.MAX_BYTES:
            raise StageError("Replacement manifest exceeds the transport limit")
        wire.atomic_bytes(self.root / "manifest.json", data)
        return hashlib.sha256(data).hexdigest()


def _replay_history(source, staged, inbox, cursor, selected, provenance, writer):
    original = iter(source.execute("SELECT sequence,change,producer FROM changes ORDER BY sequence"))
    held = iter(staged.execute("SELECT sequence,change,producer FROM changes ORDER BY sequence"))
    imported = iter(inbox.execute("SELECT sequence,digest FROM feed_changes ORDER BY sequence"))
    seen = set()
    selected_revisions = {}
    selected_state = {}
    privacy_retracted = set()
    expected, retained = 1, 0
    for sequence, raw, origin in original:
        change = wire.loads(raw)
        if (
            not isinstance(change, dict)
            or type(change.get("sequence")) is not int
            or change["sequence"] != sequence
            or sequence != expected
        ):
            raise StageError("Original producer history is incomplete")
        event_id = wire.identifier(change.get("event_id"))
        if next(imported, None) != (sequence, wire.digest(change)):
            raise StageError("Original producer history differs from the staged inbox")
        expected += 1
        if event_id in selected:
            revision = change.get("revision")
            if type(revision) is not int or revision != selected_revisions.get(event_id, 0) + 1:
                raise StageError("Selected producer revisions are incomplete")
            selected_revisions[event_id] = revision
            if change.get("operation") == "upsert":
                selected_state[event_id] = (change.get("evidence_digest"), 1)
            elif change.get("operation") == "retract" and event_id in selected_state:
                selected_state[event_id] = (selected_state[event_id][0], 0)
                if change.get("reason_code") == "privacy_removal":
                    privacy_retracted.add(event_id)
            else:
                raise StageError("Selected producer history has an invalid operation")
            seen.add(event_id)
            continue
        retained += 1
        row = next(held, None)
        change["sequence"] = retained
        if (
            row is None
            or row[0] != retained
            or wire.canonical(wire.loads(row[1])) != wire.canonical(change)
            or wire.canonical(wire.loads(row[2])) != wire.canonical(wire.loads(origin))
        ):
            raise StageError("Staged producer history differs from the original")
        writer.append(change, wire.loads(row[2]), producer_key=row[2])
    if expected - 1 != cursor or next(imported, None) is not None:
        raise StageError("Staged inbox does not cover the complete original producer")
    if seen != selected or next(held, None) is not None:
        raise StageError("Staged producer does not match the selected privacy case")
    for event_id, revision, source_retraction in provenance:
        record = source.execute(
            "SELECT revision,digest,observation,active FROM records WHERE event_id=?", (event_id,)
        ).fetchone()
        if (
            selected_revisions.get(event_id) != revision
            or record is None
            or record[0] != revision
            or selected_state.get(event_id) != (record[1], record[3])
            or not isinstance(record[2], str)
            or wire.digest(wire.loads(record[2])) != record[1]
            or source_retraction != int(event_id in privacy_retracted)
        ):
            raise StageError("Staged inbox privacy provenance differs from producer history")
    sequence_row = staged.execute("SELECT seq FROM sqlite_sequence WHERE name='changes'").fetchone()
    if sequence_row != (retained,):
        raise StageError("Staged producer sequence allocator is inconsistent")
    return retained


def _event_schemas(db, event_id, observation, active):
    row = db.execute(
        "SELECT declarations FROM feed_schema_declarations WHERE event_id=?", (event_id,)
    ).fetchone()
    if not active:
        if row is not None:
            raise StageError("Inactive inbox event has extension declarations")
        return {}
    if row is None or not isinstance(observation, str):
        raise StageError("Active inbox event lacks extension declarations")
    value = wire.loads(observation)
    extensions = value.get("extensions", []) if isinstance(value, dict) else None
    declarations = wire.loads(row[0])
    if not isinstance(extensions, list) or not isinstance(declarations, list):
        raise StageError("Inbox extension metadata is invalid")
    by_name = {}
    for declaration in declarations:
        if not isinstance(declaration, dict) or set(declaration) != {"namespace", "schema_version", "sha256"}:
            raise StageError("Inbox extension metadata is invalid")
        name = declaration["namespace"]
        if not isinstance(name, str) or name in by_name:
            raise StageError("Inbox extension metadata is invalid")
        by_name[name] = declaration
    relevant = {}
    for extension in extensions:
        if not isinstance(extension, dict):
            raise StageError("Inbox extension metadata is invalid")
        name, version = extension.get("namespace"), extension.get("schema_version")
        if name not in by_name or by_name[name]["schema_version"] != version or name in relevant:
            raise StageError("Inbox extension metadata differs from the observation")
        relevant[name] = by_name[name]
    return relevant


def _reconcile_inbox(previous, database, selected, provenance, synthetic):
    with ingest.connect(database) as current:
        old_rows = previous.execute(
            "SELECT event_id,revision,digest,observation,active,reason_code,quarantined "
            "FROM feed_observations ORDER BY event_id"
        )
        new_rows = iter(
            current.execute(
                "SELECT event_id,revision,digest,observation,active,reason_code,quarantined "
                "FROM feed_observations ORDER BY event_id"
            )
        )
        quarantine = []
        for old in old_rows:
            if old[0] in selected:
                continue
            new = next(new_rows, None)
            if (
                new is None
                or tuple(new[:6]) != tuple(old[:6])
                or type(old[6]) is not int
                or old[6] not in (0, 1)
                or type(new[6]) is not int
                or new[6] not in (0, 1)
            ):
                raise StageError("Rebuilt inbox differs from unrelated retained observations")
            if _event_schemas(previous, old[0], old[3], old[4]) != _event_schemas(
                current, new[0], new[3], new[4]
            ):
                raise StageError("Rebuilt inbox extension declarations differ")
            old_replacements = previous.execute(
                "SELECT replacements FROM feed_replacements WHERE event_id=?", (old[0],)
            ).fetchone()
            new_replacements = current.execute(
                "SELECT replacements FROM feed_replacements WHERE event_id=?", (new[0],)
            ).fetchone()
            if old_replacements != (tuple(new_replacements) if new_replacements is not None else None):
                raise StageError("Rebuilt inbox replacement identities differ")
            quarantine.append((max(old[6], new[6]), old[0]))
        if next(new_rows, None) is not None:
            raise StageError("Rebuilt inbox contains unexpected observations")
        current.executemany("UPDATE feed_observations SET quarantined=? WHERE event_id=?", quarantine)
        current.execute(
            "CREATE TABLE privacy_local_staging (event_id TEXT PRIMARY KEY, "
            "source_revision INTEGER NOT NULL, source_privacy_retraction INTEGER NOT NULL)"
        )
        for event_id, revision, source_retraction in provenance:
            current.execute(
                "INSERT INTO privacy_local_staging VALUES (?,?,?)", (event_id, revision, source_retraction)
            )
            current.execute(
                "INSERT INTO feed_observations VALUES (?,?,NULL,NULL,0,'privacy_removal',1)",
                (event_id, revision),
            )
        current.execute("UPDATE feed_stream SET synthetic=? WHERE singleton=1", (int(synthetic),))


def _publish_directory(source, destination):
    """Atomically publish a new directory without replacing an existing path."""
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameat2
    except AttributeError as error:
        raise StageError("Atomic no-replace directory publication is unavailable") from error
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1):
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise FileExistsError("Destination already exists")
        raise OSError(code, "Atomic directory publication failed")
    descriptor = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _scan_ids(path, event_ids):
    with path.open("rb") as stream:
        if privacy_inventory._matches(stream, [{event_id.encode()} for event_id in event_ids]):
            raise StageError("A replacement artifact still refers to a selected event")


def stage(original, staged_producer, staged_inbox, destination, event_ids, terms):
    """Create a separately held replacement feed and inbox; return counts only."""
    original, staged_producer, staged_inbox, destination = (
        Path(path).absolute() for path in (original, staged_producer, staged_inbox, destination)
    )
    if not isinstance(event_ids, list) or not 1 <= len(event_ids) <= 1000:
        raise StageError("Privacy case requires event IDs")
    ids = [wire.identifier(value) for value in event_ids]
    if len(ids) != len(set(ids)):
        raise StageError("Privacy case has duplicate event IDs")
    selected = set(ids)
    privacy_inventory._patterns(terms)
    for path in (original, staged_producer, staged_inbox):
        stage_privacy_producer._private_file(path)
        stage_privacy_producer._destination(path, destination, terms)
    if len({_identity(path)[:2] for path in (original, staged_producer, staged_inbox)}) != 3:
        raise StageError("Replacement inputs must be distinct files")
    if any(event_id in str(destination).lower() for event_id in ids):
        raise StageError("Destination path contains a selected event ID")
    if staged_producer.stat().st_size > stage_privacy_producer.MAX_DATABASE_BYTES:
        raise StageError("Staged producer exceeds the size limit")
    if staged_inbox.stat().st_size > stage_privacy_inbox.MAX_DATABASE_BYTES:
        raise StageError("Staged inbox exceeds the size limit")
    needed = staged_producer.stat().st_size + 2 * staged_inbox.stat().st_size + 1024**3
    if shutil.disk_usage(destination.parent).free < needed:
        raise StageError("Insufficient space for the replacement staging copy")
    for path in (staged_producer, staged_inbox):
        stage_privacy_inbox._check_sidecars(path)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(original) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            stage_privacy_producer._private_file(sidecar)
    with ExitStack() as stack:
        stack.enter_context(stage_privacy_producer._engine_lock(original))
        stack.enter_context(_inbox_lock(staged_inbox))
        identities = {path: _identity(path) for path in (original, staged_producer, staged_inbox)}
        source_db = stack.enter_context(closing(sqlite3.connect(original.as_uri() + "?mode=ro", uri=True)))
        producer_db = stack.enter_context(
            closing(sqlite3.connect(staged_producer.as_uri() + "?mode=ro&immutable=1", uri=True))
        )
        inbox_db = stack.enter_context(
            closing(sqlite3.connect(staged_inbox.as_uri() + "?mode=ro&immutable=1", uri=True))
        )
        for db in (source_db, producer_db, inbox_db):
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
        for db in (source_db, producer_db):
            size = (
                db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
            )
            if size > stage_privacy_producer.MAX_DATABASE_BYTES:
                raise StageError("Producer exceeds the size limit")
        report = privacy_inventory.inventory([staged_producer], terms)
        if report["matches"] or report["unresolved"]:
            raise StageError("Staged producer still has a match or unresolved content")
        _scan_ids(staged_producer, ids)
        old, new = _check_producers(source_db, producer_db, selected)
        cursor, health, updated_at, provenance = _check_inbox(inbox_db, selected, old)
        schemas = {
            (namespace, version): digest
            for namespace, version, digest in producer_db.execute(
                "SELECT namespace,version,sha256 FROM schemas"
            )
        }
        with tempfile.TemporaryDirectory(prefix=".privacy-replacement-", dir=destination.parent) as directory:
            root = Path(directory)
            feed = root / "feed"
            writer = _BatchWriter(feed, new, health, updated_at, schemas)
            head = _replay_history(source_db, producer_db, inbox_db, cursor, selected, provenance, writer)
            manifest_sha256 = writer.finish(head)
            database = root / "inbox.sqlite3"
            ingest.ingest_directory(feed, database, allow_synthetic=new["synthetic"])
            _reconcile_inbox(inbox_db, database, selected, provenance, new["synthetic"])
            stage_privacy_inbox._check_sidecars(database)
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as result:
                if result.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise StageError("Replacement inbox failed integrity verification")
                stage_privacy_inbox._schema(result, staged=True)
                row = result.execute(
                    "SELECT stream_id,generation,cursor,synthetic,health FROM feed_stream"
                ).fetchone()
                if (
                    row[:4] != (new["stream_id"], new["generation"], head, int(new["synthetic"]))
                    or wire.validate_health(wire.loads(row[4]))["ready"]
                    or wire.loads(row[4])["complete"]
                ):
                    raise StageError("Replacement inbox is not held on the expected generation")
            receipt = {
                "version": 1,
                "source_stream": old["stream_id"],
                "source_generation": old["generation"],
                "source_head": cursor,
                "replacement_generation": new["generation"],
                "replacement_head": head,
                "manifest_sha256": manifest_sha256,
                "producer_sha256": _digest(staged_producer),
                "inbox_sha256": _digest(database),
                "events": len(ids),
                "held": True,
            }
            wire.atomic_bytes(root / "receipt.json", wire.canonical(receipt) + b"\n")
            report = privacy_inventory.inventory([root], terms)
            if report["matches"] or report["unresolved"]:
                raise StageError("Replacement still has a match or unresolved content")
            for path in feed.rglob("*"):
                if path.is_file():
                    _scan_ids(path, ids)
            for path, before in identities.items():
                if _identity(path) != before:
                    raise StageError("A staging input changed during replacement construction")
            for path in (staged_producer, staged_inbox):
                stage_privacy_inbox._check_sidecars(path)
            descriptor = os.open(database, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            _publish_directory(root, destination)
    return {"events": len(ids), "retained_changes": head, "held": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--original-producer", type=Path, required=True)
    parser.add_argument("--staged-producer", type=Path, required=True)
    parser.add_argument("--staged-inbox", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--case", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    event_ids, terms = stage_privacy_inbox._case(args.case)
    print(
        json.dumps(
            stage(
                args.original_producer,
                args.staged_producer,
                args.staged_inbox,
                args.destination,
                event_ids,
                terms,
            ),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    try:
        main()
    except StageError as error:
        print(f"Privacy replacement staging stopped: {error}.", file=sys.stderr)
        raise SystemExit(1) from None
    except Exception as error:
        print(f"Privacy replacement staging stopped ({type(error).__name__}).", file=sys.stderr)
        raise SystemExit(1) from None
