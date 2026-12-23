#!/usr/bin/env python3
"""Build a held publisher recovery bundle from a stopped, fenced local state.

The bundle includes a rebuilt feed and inbox, a held ledger, sanitized known
receipts, a held spending store, and a sensitive Ghost ownership inventory.
It is not an erasure or authorization to activate the bundle.
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
from contextlib import ExitStack, closing, contextmanager
from copy import deepcopy
from pathlib import Path

from wtf_adsb_publisher import cli, ingest, public_events, wire

if __package__:
    from . import (
        privacy_inventory,
        stage_privacy_inbox,
        stage_privacy_journal,
        stage_privacy_ledger,
        stage_privacy_producer,
        stage_privacy_replacement,
    )
else:
    import privacy_inventory
    import stage_privacy_inbox
    import stage_privacy_journal
    import stage_privacy_ledger
    import stage_privacy_producer
    import stage_privacy_replacement

StageError = stage_privacy_inbox.StageError
MAX_STATE_BYTES = 32 * 1024**3
MAX_STATE_FILES = 100000
MAX_STATUS_BYTES = 64 * 1024**2
MAX_SCAN_IDENTIFIERS = 1000
BUDGET_COLUMNS = {
    "meta": ["key", "value"],
    "ai_runs": [
        "id",
        "started_at",
        "completed_at",
        "status",
        "input_tokens",
        "output_tokens",
        "estimated_cost",
        "reserved_cost",
        "event_count",
        "purpose",
    ],
}
HISTORY = re.compile(r"ledger\.json\.before-[0-9]{8}T[0-9]{6}Z\Z")


def _private_directory(path):
    if ".." in path.parts or any(item.is_symlink() for item in (path, *path.parents)) or not path.is_dir():
        raise StageError("State directory must be real and without symbolic links")
    info = path.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise StageError("State directory must be private and owned by this user")


def _preflight_tree(root):
    pending, count, size = [root], 0, 0
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise StageError("Publisher state entries must be private and owned by this user")
                count += 1
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))
                elif stat.S_ISREG(info.st_mode):
                    size += info.st_size
                else:
                    raise StageError("Publisher state contains unsupported filesystem entries")
                if count > MAX_STATE_FILES or size > MAX_STATE_BYTES:
                    raise StageError("Publisher state exceeds the safety limit")
    return size


def _verify_bundle(bundle, receipt, ids, terms):
    if (
        not isinstance(receipt, dict)
        or type(receipt.get("version")) is not int
        or receipt["version"] != 2
        or receipt.get("held") is not True
        or receipt.get("case_scope_sha256") != wire.digest({"event_ids": sorted(ids), "terms": sorted(terms)})
    ):
        raise StageError("Publisher bundle does not match the case")
    for name in ("feed", "state"):
        directory = bundle / name
        _private_directory(directory)
        _preflight_tree(directory)
        if receipt.get(name + "_tree_sha256") != wire.digest(cli.state_manifest(directory)):
            raise StageError("Publisher bundle tree changed after staging")


def _read_json(path, maximum=MAX_STATUS_BYTES):
    stage_privacy_producer._private_file(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid() or before.st_mode & 0o077:
            raise StageError("State file must be private and owned by this user")
        raw = stream.read(maximum + 1)
        after = os.fstat(stream.fileno())
        if len(raw) > maximum:
            raise StageError("State file exceeds its size limit")
        if any(
            getattr(before, field) != getattr(after, field)
            for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        ):
            raise StageError("State file changed while reading")
    return public_events.loads_strict(raw)


@contextmanager
def _file_lock(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise StageError("State lock is invalid")
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(descriptor, "r+") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise StageError("State lock must be private and owned by this user")
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise StageError("A publisher state lock is in use") from error
        yield


def _relative(value):
    path = Path(value)
    if path.is_absolute() or not path.parts or any(part in {".", ".."} for part in path.parts):
        raise StageError("State paths must be relative without traversal")
    return path


def _check_held_ledger(directory, source_ledger, source_digest, producer_digest, old, selected, identity):
    _private_directory(directory)
    if {item.name for item in directory.iterdir()} != {"ledger.json", "ghost-ownership.json", "receipt.json"}:
        raise StageError("Held ledger directory contains unexpected files")
    candidate = _read_json(directory / "ledger.json", stage_privacy_ledger.MAX_LEDGER_BYTES)
    ownership = _read_json(directory / "ghost-ownership.json", stage_privacy_ledger.MAX_LEDGER_BYTES)
    receipt = _read_json(directory / "receipt.json")
    findings, groups, triples, ambiguous = identity
    removed, retained = stage_privacy_ledger._partition(
        source_ledger, old["stream_id"], selected, findings, triples, ambiguous
    )
    expected_ownership, identifiers = stage_privacy_ledger._ownership(removed)
    expected = deepcopy(source_ledger)
    expected["records"] = deepcopy(retained)
    expected["privacy_ledger_staging"] = True
    if candidate != expected or ownership != {"version": 1, "sensitive": True, "records": expected_ownership}:
        raise StageError("Held ledger differs from the selected source records")
    expected_receipt = {
        "version": 1,
        "held": True,
        "source_stream": old["stream_id"],
        "source_generation": old["generation"],
        "source_ledger_sha256": source_digest,
        "staged_producer_sha256": producer_digest,
        "ledger_sha256": stage_privacy_replacement._digest(directory / "ledger.json"),
        "ghost_ownership_sha256": stage_privacy_replacement._digest(directory / "ghost-ownership.json"),
        "events": len(selected),
        "records_removed": len(removed),
    }
    if receipt != expected_receipt:
        raise StageError("Held ledger receipt does not match its inputs")
    return candidate, removed, expected_ownership, identifiers


def _same_rows(source, staged, table, columns, *, selected=frozenset(), first_is_event=False):
    query = f'SELECT {columns} FROM "{table}" ORDER BY 1'
    left = (row for row in source.execute(query) if not first_is_event or row[0] not in selected)
    right = (row for row in staged.execute(query) if not first_is_event or row[0] not in selected)
    for row in left:
        if row != next(right, None):
            raise StageError("Held inbox differs from publisher state")
    if next(right, None) is not None:
        raise StageError("Held inbox differs from publisher state")


def _compare_inbox(source, staged, producer, selected, old):
    if source.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise StageError("Publisher inbox failed integrity verification")
    stage_privacy_inbox._schema(source)
    source_health = stage_privacy_inbox._stream(source)
    cursor, health, updated_at, provenance = stage_privacy_replacement._check_inbox(staged, selected, old)
    source_stream = source.execute(
        "SELECT stream_id,generation,cursor,synthetic,updated_at FROM feed_stream WHERE singleton=1"
    ).fetchone()
    if source_stream != (old["stream_id"], old["generation"], cursor, int(old["synthetic"]), updated_at):
        raise StageError("Publisher inbox differs from held inbox")
    source_health.update(ready=False, complete=False)
    if wire.canonical(source_health) != wire.canonical(health):
        raise StageError("Publisher inbox health differs from held inbox")
    for table, columns, filter_events in (
        ("feed_changes", "sequence,digest", False),
        ("feed_batches", "path,sha256", False),
        ("feed_observations", "event_id,revision,digest,observation,active,reason_code,quarantined", True),
        ("feed_schema_declarations", "event_id,declarations", True),
        ("feed_replacements", "event_id,replacements", True),
    ):
        _same_rows(source, staged, table, columns, selected=selected, first_is_event=filter_events)
    for event_id, revision, source_retraction in provenance:
        row = source.execute(
            "SELECT revision,digest,observation,active,reason_code,quarantined "
            "FROM feed_observations WHERE event_id=?",
            (event_id,),
        ).fetchone()
        original = producer.execute(
            "SELECT revision,digest,observation,active FROM records WHERE event_id=?", (event_id,)
        ).fetchone()
        if (
            row is None
            or original is None
            or row[0] != revision
            or row[0] != original[0]
            or row[3] not in (0, 1)
            or row[3] != original[3]
            or row[5] not in (0, 1)
            or int(row[3] == 0 and row[4] == "privacy_removal") != source_retraction
        ):
            raise StageError("Held inbox provenance differs from publisher state")
        if row[3] == 1:
            if (
                row[4] is not None
                or not isinstance(row[1], str)
                or not isinstance(row[2], str)
                or row[1] != original[1]
                or wire.digest(wire.loads(row[2])) != row[1]
            ):
                raise StageError("Publisher inbox selected observation is inconsistent")
        elif (
            row[1] is not None
            or row[2] is not None
            or row[4] not in {"invalid_evidence", "privacy_removal", "superseded", "out_of_scope"}
        ):
            raise StageError("Publisher inbox selected retraction is inconsistent")
    return cursor, health, updated_at, provenance


def _budget_schema(db):
    objects = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema").fetchall()
    if {name for kind, name, _, _ in objects if kind == "table"} != set(BUDGET_COLUMNS):
        raise StageError("Publisher budget schema is not supported")
    for kind, name, table, sql in objects:
        if (
            kind == "table"
            and name in BUDGET_COLUMNS
            and sql
            and not sql.lstrip().upper().startswith("CREATE VIRTUAL")
        ):
            continue
        if (
            kind == "index"
            and table in BUDGET_COLUMNS
            and name.startswith("sqlite_autoindex_")
            and sql is None
        ):
            continue
        raise StageError("Publisher budget contains unsupported schema objects")
    for name, columns in BUDGET_COLUMNS.items():
        info = db.execute(f'PRAGMA table_info("{name}")').fetchall()
        primary = "key" if name == "meta" else "id"
        if [row[1] for row in info] != columns or any(row[5] != int(row[1] == primary) for row in info):
            raise StageError("Publisher budget columns are not supported")


def _rows_digest(db):
    digest = hashlib.sha256()
    count = 0
    for row in db.execute("SELECT * FROM ai_runs ORDER BY id"):
        digest.update(wire.canonical(list(row)) + b"\n")
        count += 1
    return count, digest.hexdigest()


def _hold_budget(path, temporary):
    staged = temporary / "budget-held.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        _budget_schema(db)
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise StageError("Publisher budget failed integrity verification")
        before_rows = _rows_digest(db)
        meta = {key: value for key, value in db.execute("SELECT key,value FROM meta")}
        if "privacy_budget_staging" in meta:
            raise StageError("Publisher budget is already held")
        paused = wire.loads(meta["ai_paused"]) if "ai_paused" in meta else False
        if type(paused) is not bool:
            raise StageError("Publisher budget pause state is invalid")
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR REPLACE INTO meta VALUES ('ai_paused','true')")
        db.execute("INSERT INTO meta VALUES ('privacy_budget_staging','true')")
        db.commit()
        if _rows_digest(db) != before_rows:
            raise StageError("Publisher spending records changed during staging")
        db.execute("VACUUM INTO ?", (str(staged),))
    staged.chmod(0o600)
    stage_privacy_inbox._check_sidecars(staged)
    with closing(sqlite3.connect(staged.as_uri() + "?mode=ro&immutable=1", uri=True)) as check:
        _budget_schema(check)
        if check.execute("PRAGMA quick_check").fetchall() != [("ok",)] or _rows_digest(check) != before_rows:
            raise StageError("Held budget failed verification")
        final = {key: value for key, value in check.execute("SELECT key,value FROM meta")}
        expected = {**meta, "ai_paused": "true", "privacy_budget_staging": "true"}
        if final != expected:
            raise StageError("Held budget metadata differs from the original")
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    os.replace(staged, path)
    with path.open("rb") as stream:
        os.fsync(stream.fileno())
    return paused, before_rows


def _sanitize_ledgers(state, original, selected, old, identity):
    findings, groups, triples, ambiguous = identity
    removed, retained = stage_privacy_ledger._partition(
        original, old["stream_id"], selected, findings, triples, ambiguous
    )
    ownership, identifiers = stage_privacy_ledger._ownership(removed)
    result = deepcopy(original)
    result["records"] = deepcopy(retained)
    public_events._validate_ledger(result)
    result["privacy_ledger_staging"] = True
    public_events.write_json_atomic(state / "ledger.json", result, private=True)
    records = {record["id"] for record in removed}
    episode_keys = {record["episode_key"] for record in removed}
    extra = []
    for path in sorted(state.iterdir()):
        if not HISTORY.fullmatch(path.name):
            continue
        old_ledger, _ = stage_privacy_ledger._read_ledger(path)
        removed_old, kept_old = stage_privacy_ledger._partition(
            old_ledger, old["stream_id"], selected, findings, triples, ambiguous
        )
        old_ownership, old_identifiers = stage_privacy_ledger._ownership(removed_old)
        identifiers.update(old_identifiers)
        extra.extend(old_ownership)
        records.update(record["id"] for record in removed_old)
        episode_keys.update(record["episode_key"] for record in removed_old)
        old_ledger["records"] = kept_old
        public_events._validate_ledger(old_ledger)
        old_ledger["privacy_ledger_staging"] = True
        public_events.write_json_atomic(path, old_ledger, private=True)
    return ownership, extra, identifiers, records, episode_keys


def _merge_ownership(primary, extra):
    merged = {}
    for entry in [*primary, *extra]:
        identifier = entry["record_id"]
        previous = merged.setdefault(
            identifier, {"record_id": identifier, "owner_tag": entry["owner_tag"], "claims": []}
        )
        if previous["owner_tag"] != entry["owner_tag"]:
            raise StageError("Historical Ghost ownership is inconsistent")
        for claim in entry["claims"]:
            if claim not in previous["claims"]:
                previous["claims"].append(claim)
    for entry in merged.values():
        entry["claims"].sort(key=lambda claim: (claim["path"], claim["ghost_id"] or "", claim["released"]))
    return [merged[key] for key in sorted(merged)]


def _sanitize_status(state, record_ids, episode_keys):
    counts = {"writer_records": 0, "weekly_weeks": 0, "writer_receipts": 0, "weekly_receipts": 0}
    writer_path, weekly_path, status_path = (
        state / "writer/status.json",
        state / "weekly/status.json",
        state / "status.json",
    )
    writer, weekly, status = (_read_json(path) for path in (writer_path, weekly_path, status_path))
    if not all(isinstance(item, dict) for item in (writer, weekly, status)):
        raise StageError("Publisher status structure is invalid")
    records, weeks = writer.get("records"), weekly.get("weeks")
    if not isinstance(records, dict) or not isinstance(weeks, dict):
        raise StageError("Publisher status structure is invalid")
    for identifier in record_ids:
        if identifier in records:
            del records[identifier]
            counts["writer_records"] += 1
    for week, entry in list(weeks.items()):
        if not isinstance(entry, dict):
            raise StageError("Weekly status structure is invalid")
        if entry.get("event_id") in record_ids:
            del weeks[week]
            counts["weekly_weeks"] += 1
    staged = status.get("staged")
    if staged is not None:
        if not isinstance(staged, dict):
            raise StageError("Publisher status structure is invalid")
        failures = staged.get("editorial_failures")
        if failures is not None:
            if not isinstance(failures, list) or any(not isinstance(item, dict) for item in failures):
                raise StageError("Publisher status failures are invalid")
            staged["editorial_failures"] = [item for item in failures if item.get("key") not in episode_keys]
    # The previous snapshot is removed below. A later coordinated recovery
    # must rebuild it even if the remaining publication happens to hash to
    # the same value as the old release.
    status.pop("release_fingerprint", None)
    status.pop("snapshot_id", None)
    status["release_pending"] = True
    for path, value in ((writer_path, writer), (weekly_path, weekly), (status_path, status)):
        public_events.refuse_staged_ledger(value)
        value["privacy_ledger_staging"] = True
        public_events.write_json_atomic(path, value, private=True)
    for root, kind in ((state / "writer/receipts", "writer"), (state / "weekly", "weekly")):
        if not root.is_dir() or root.is_symlink():
            raise StageError("Publisher receipt directory is invalid")
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            if kind == "writer":
                matched = any(path.name.startswith(identifier + "-") for identifier in record_ids)
            else:
                matched = any(
                    re.match(r"^\d{4}-\d{2}-\d{2}-" + re.escape(identifier) + r"-", path.name)
                    for identifier in record_ids
                )
            if matched:
                path.unlink()
                counts[kind + "_receipts"] += 1
    snapshot = state / "snapshot.json"
    if snapshot.is_symlink() or not snapshot.is_file():
        raise StageError("Publisher snapshot is missing or invalid")
    snapshot.unlink()
    return counts


def _scan_tree(root, inbox, terms, identifiers, selected):
    patterns = privacy_inventory._patterns(terms)
    roots = []
    for path in root.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise StageError("Held state contains unsupported filesystem entries")
        if privacy_inventory._named_matches(str(path), patterns):
            raise StageError("Held state path contains a case term")
        lower = str(path).lower()
        if any(value.lower() in lower for value in identifiers + selected):
            raise StageError("Held state path contains a case identifier")
        if path.is_file() and path != inbox:
            roots.append(path)
    report = privacy_inventory.inventory(roots, terms)
    if report["matches"] or report["unresolved"]:
        raise StageError("Held publisher state contains a case term or unresolved content")
    _scan_identifiers(roots, identifiers + selected)
    report = privacy_inventory.inventory([inbox], terms)
    if report["matches"] or report["unresolved"]:
        raise StageError("Held inbox contains a case term or unresolved content")
    _scan_identifiers([inbox], identifiers)


def _scan_identifiers(paths, identifiers):
    values = sorted(set(identifiers))
    if len(values) > MAX_SCAN_IDENTIFIERS:
        raise StageError("Privacy identifier scan exceeds the safety limit")
    for offset in range(0, len(values), 50):
        report = privacy_inventory.inventory(paths, values[offset : offset + 50])
        if report["matches"] or report["unresolved"]:
            raise StageError("Held artifact contains a case identifier or unresolved content")


def _budget_path(state, relative):
    value = state / _relative(relative)
    if value.is_symlink() or not value.is_file():
        raise StageError("Publisher budget is missing or invalid")
    return value


def stage(
    producer,
    staged_producer,
    staged_inbox,
    held_ledger,
    source_state,
    publisher_hold,
    destination,
    event_ids,
    terms,
    *,
    inbox_relative="inbox.sqlite3",
    budget_relative="budget.sqlite3",
):
    producer, staged_producer, staged_inbox, held_ledger, source_state, publisher_hold, destination = (
        Path(value).absolute()
        for value in (
            producer,
            staged_producer,
            staged_inbox,
            held_ledger,
            source_state,
            publisher_hold,
            destination,
        )
    )
    if not isinstance(event_ids, list) or not 1 <= len(event_ids) <= 1000:
        raise StageError("Privacy case requires event IDs")
    ids = [wire.identifier(value) for value in event_ids]
    if len(set(ids)) != len(ids):
        raise StageError("Privacy case has duplicate event IDs")
    selected = set(ids)
    privacy_inventory._patterns(terms)
    _private_directory(source_state)
    _private_directory(held_ledger)
    if publisher_hold.name != "activation.hold":
        raise StageError("The publisher activation hold is required")
    stage_privacy_producer._private_file(publisher_hold)
    source_inbox = source_state / _relative(inbox_relative)
    source_budget = _budget_path(source_state, budget_relative)
    source_ledger = source_state / "ledger.json"
    held_ledger_files = tuple(
        held_ledger / name for name in ("ledger.json", "ghost-ownership.json", "receipt.json")
    )
    inputs = (
        producer,
        staged_producer,
        staged_inbox,
        source_inbox,
        source_budget,
        source_ledger,
        publisher_hold,
        *held_ledger_files,
    )
    if source_state in held_ledger.parents or held_ledger in source_state.parents:
        raise StageError("Held ledger must be outside publisher state")
    if any(
        source_state in path.parents for path in (producer, staged_producer, staged_inbox, publisher_hold)
    ):
        raise StageError("External staging inputs must be outside publisher state")
    for path in inputs:
        stage_privacy_producer._private_file(path)
        stage_privacy_producer._destination(path, destination, terms)
    if len({stage_privacy_ledger._signature(path)[:2] for path in inputs}) != len(inputs):
        raise StageError("Publisher staging inputs must be distinct files")
    if source_state in destination.parents or destination in source_state.parents:
        raise StageError("Destination must be outside publisher state")
    if any(value in str(destination).lower() for value in ids):
        raise StageError("Destination path contains a selected event ID")
    stage_privacy_inbox._check_sidecars(staged_producer)
    stage_privacy_inbox._check_sidecars(staged_inbox)
    for path in (producer, source_inbox, source_budget):
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(path) + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                stage_privacy_producer._private_file(sidecar)
    with ExitStack() as stack:
        stack.enter_context(stage_privacy_producer._engine_lock(producer))
        stack.enter_context(stage_privacy_replacement._inbox_lock(staged_inbox))
        for path in (source_state / "writer/status.json", source_state / "weekly/status.json", source_ledger):
            stack.enter_context(stage_privacy_ledger._ledger_lock(path))
        stack.enter_context(_file_lock(source_budget.with_suffix(".ai.lock")))
        stack.enter_context(stage_privacy_replacement._inbox_lock(source_inbox))
        before = {
            path: stage_privacy_ledger._signature(path)
            for path in (producer, staged_producer, staged_inbox, publisher_hold, *held_ledger_files)
        }
        producer_sidecars = {}
        for suffix in ("-wal", "-journal"):
            path = Path(str(producer) + suffix)
            producer_sidecars[path] = stage_privacy_ledger._signature(path) if path.exists() else None
        _preflight_tree(source_state)
        source_manifest = cli.state_manifest(source_state)
        files = [entry for entry in source_manifest.values() if not entry["directory"]]
        total = sum(entry["size"] for entry in files)
        if len(files) > MAX_STATE_FILES or total > MAX_STATE_BYTES:
            raise StageError("Publisher state exceeds the safety limit")
        if shutil.disk_usage(destination.parent).free < 3 * total + staged_producer.stat().st_size + 1024**3:
            raise StageError("Insufficient space for private publisher staging")
        with tempfile.TemporaryDirectory(prefix=".privacy-publisher-", dir=destination.parent) as temporary:
            root = Path(temporary)
            output, state = root / "held", root / "held/state"
            output.mkdir(mode=0o700)
            cli.copy_private_tree(source_state, state)
            source_db = stack.enter_context(
                closing(sqlite3.connect(producer.as_uri() + "?mode=ro", uri=True))
            )
            held_db = stack.enter_context(
                closing(sqlite3.connect(staged_producer.as_uri() + "?mode=ro&immutable=1", uri=True))
            )
            staged_db = stack.enter_context(
                closing(sqlite3.connect(staged_inbox.as_uri() + "?mode=ro&immutable=1", uri=True))
            )
            source_copy = stack.enter_context(
                closing(sqlite3.connect((state / _relative(inbox_relative)).as_uri() + "?mode=ro", uri=True))
            )
            databases = (source_db, held_db, staged_db, source_copy)
            versions = []
            for db in databases:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN")
                versions.append(db.execute("PRAGMA data_version").fetchone()[0])
            old, new = stage_privacy_replacement._check_producers(source_db, held_db, selected)
            source_producer_snapshot = root / "source-producer.sqlite3"
            stage_privacy_journal._backup(source_db, source_producer_snapshot)
            source_producer_sha256 = stage_privacy_replacement._digest(source_producer_snapshot)
            source_producer_snapshot.unlink()
            identity = stage_privacy_ledger._history(source_db, selected)
            report = privacy_inventory.inventory([staged_producer], terms)
            if report["matches"] or report["unresolved"]:
                raise StageError("Held producer contains a case term or unresolved content")
            stage_privacy_replacement._scan_ids(staged_producer, ids + list(identity[0]) + list(identity[1]))
            original_ledger, source_digest = stage_privacy_ledger._read_ledger(source_ledger)
            producer_digest = stage_privacy_replacement._digest(staged_producer)
            candidate, removed, ownership, identifiers = _check_held_ledger(
                held_ledger, original_ledger, source_digest, producer_digest, old, selected, identity
            )
            cursor, health, updated_at, provenance = _compare_inbox(
                source_copy, staged_db, source_db, selected, old
            )
            schemas = {
                (namespace, version): digest
                for namespace, version, digest in held_db.execute(
                    "SELECT namespace,version,sha256 FROM schemas"
                )
            }
            writer = stage_privacy_replacement._BatchWriter(output / "feed", new, health, updated_at, schemas)
            head = stage_privacy_replacement._replay_history(
                source_db, held_db, staged_db, cursor, selected, provenance, writer
            )
            manifest_digest = writer.finish(head)
            rebuilt = root / "inbox-rebuilt.sqlite3"
            ingest.ingest_directory(output / "feed", rebuilt, allow_synthetic=new["synthetic"])
            stage_privacy_replacement._reconcile_inbox(
                staged_db, rebuilt, selected, provenance, new["synthetic"]
            )
            stage_privacy_inbox._check_sidecars(rebuilt)
            with closing(sqlite3.connect(rebuilt.as_uri() + "?mode=ro&immutable=1", uri=True)) as check:
                if check.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise StageError("Rebuilt inbox failed integrity verification")
                stage_privacy_inbox._schema(check, staged=True)
                stream, generation, current, synthetic, raw_health = check.execute(
                    "SELECT stream_id,generation,cursor,synthetic,health FROM feed_stream WHERE singleton=1"
                ).fetchone()
                checked_health = wire.validate_health(wire.loads(raw_health))
                if (
                    (stream, generation, current, synthetic)
                    != (new["stream_id"], new["generation"], head, int(new["synthetic"]))
                    or checked_health["ready"]
                    or checked_health["complete"]
                ):
                    raise StageError("Rebuilt inbox is not held on the expected generation")
            source_copy.close()
            target_inbox = state / _relative(inbox_relative)
            for suffix in ("", "-wal", "-shm", "-journal"):
                Path(str(target_inbox) + suffix).unlink(missing_ok=True)
            os.replace(rebuilt, target_inbox)
            target_inbox.chmod(0o600)
            with target_inbox.open("rb") as stream:
                os.fsync(stream.fileno())
            current_ownership, older_ownership, all_identifiers, record_ids, episode_keys = _sanitize_ledgers(
                state, original_ledger, selected, old, identity
            )
            if current_ownership != ownership:
                raise StageError("Held ledger ownership differs during staging")
            if public_events.loads_strict((state / "ledger.json").read_text()) != candidate:
                raise StageError("Held ledger differs during staging")
            all_identifiers.update(identifiers)
            status_counts = _sanitize_status(state, record_ids, episode_keys)
            paused, budget_rows = _hold_budget(state / _relative(budget_relative), root)
            sensitive = {
                "version": 1,
                "sensitive": True,
                "records": _merge_ownership(ownership, older_ownership),
            }
            public_events.write_json_atomic(output / "ghost-ownership.json", sensitive, private=True)
            scan_ids = list(identity[0] | identity[1] | all_identifiers)
            _scan_tree(state, target_inbox, terms, scan_ids, ids)
            report = privacy_inventory.inventory([output / "feed"], terms)
            if report["matches"] or report["unresolved"]:
                raise StageError("Held feed contains a case term or unresolved content")
            _scan_identifiers([output / "feed"], ids + scan_ids)
            receipt = {
                "version": 2,
                "held": True,
                "case_scope_sha256": wire.digest({"event_ids": sorted(ids), "terms": sorted(terms)}),
                "source_stream": old["stream_id"],
                "source_generation": old["generation"],
                "replacement_generation": new["generation"],
                "replacement_head": head,
                "source_ledger_sha256": source_digest,
                "source_state_sha256": wire.digest(source_manifest),
                "source_producer_snapshot_sha256": source_producer_sha256,
                "staged_producer_sha256": producer_digest,
                "feed_manifest_sha256": manifest_digest,
                "feed_tree_sha256": wire.digest(cli.state_manifest(output / "feed")),
                "state_tree_sha256": wire.digest(cli.state_manifest(state)),
                "inbox_sha256": stage_privacy_replacement._digest(target_inbox),
                "ledger_sha256": stage_privacy_replacement._digest(state / "ledger.json"),
                "budget_sha256": stage_privacy_replacement._digest(state / _relative(budget_relative)),
                "budget_rows": budget_rows[0],
                "budget_rows_sha256": budget_rows[1],
                "budget_was_paused": paused,
                "ghost_ownership_sha256": stage_privacy_replacement._digest(output / "ghost-ownership.json"),
                "events": len(ids),
                "ledger_records": len(removed),
                "status_cleanup": status_counts,
                "snapshot_removed": True,
            }
            public_events.write_json_atomic(output / "receipt.json", receipt, private=True)
            report = privacy_inventory.inventory([output / "receipt.json"], terms)
            if report["matches"] or report["unresolved"]:
                raise StageError("Bundle receipt contains a case term or unresolved content")
            stage_privacy_replacement._scan_ids(output / "receipt.json", ids + scan_ids)
            for db, version in zip(databases[:3], versions[:3], strict=True):
                if db.execute("PRAGMA data_version").fetchone()[0] != version:
                    raise StageError("A source database changed during staging")
            if cli.state_manifest(source_state) != source_manifest:
                raise StageError("Publisher state changed during staging")
            for path, signature in before.items():
                try:
                    current = stage_privacy_ledger._signature(path)
                except OSError as error:
                    raise StageError("A staging input or activation hold changed") from error
                if current != signature:
                    raise StageError("A staging input or activation hold changed")
            for path, signature in producer_sidecars.items():
                if (stage_privacy_ledger._signature(path) if path.exists() else None) != signature:
                    raise StageError("A producer sidecar changed during staging")
            stage_privacy_inbox._check_sidecars(staged_producer)
            stage_privacy_inbox._check_sidecars(staged_inbox)
            stage_privacy_replacement._publish_directory(output, destination)
    return {
        "events": len(ids),
        "ledger_records": len(removed),
        "retained_changes": head,
        "ghost_ownership_records": len(sensitive["records"]),
        "held": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (
        "producer",
        "staged-producer",
        "staged-inbox",
        "held-ledger",
        "source-state",
        "publisher-hold",
        "destination",
        "case",
    ):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--inbox-relative", default="inbox.sqlite3")
    parser.add_argument("--budget-relative", default="budget.sqlite3")
    args = parser.parse_args()
    os.umask(0o077)
    ids, terms = stage_privacy_inbox._case(args.case)
    print(
        json.dumps(
            stage(
                args.producer,
                args.staged_producer,
                args.staged_inbox,
                args.held_ledger,
                args.source_state,
                args.publisher_hold,
                args.destination,
                ids,
                terms,
                inbox_relative=args.inbox_relative,
                budget_relative=args.budget_relative,
            ),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    try:
        main()
    except (*public_events.DATA_ERRORS, OSError, sqlite3.Error, RecursionError) as error:
        print(f"Privacy publisher staging failed ({type(error).__name__})", file=sys.stderr)
        sys.exit(1)
