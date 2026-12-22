#!/usr/bin/env python3
"""Create a held publisher ledger and private ownership inventory for a privacy case.

This stages local copies only. The ownership inventory contains sensitive case
identifiers and is not permission to change Ghost or the published website.
"""

import argparse
import fcntl
import hashlib
import json
import math
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from contextlib import ExitStack, closing, contextmanager
from copy import deepcopy
from pathlib import Path

from wtf_adsb_publisher import autopilot, public_events, wire

if __package__:
    from . import privacy_inventory, stage_privacy_inbox, stage_privacy_producer, stage_privacy_replacement
else:
    import privacy_inventory
    import stage_privacy_inbox
    import stage_privacy_producer
    import stage_privacy_replacement

StageError = stage_privacy_inbox.StageError
MAX_LEDGER_BYTES = 256 * 1024**2
MAX_IDENTITIES = 10000


@contextmanager
def _ledger_lock(path):
    lock = Path(str(path) + ".lock")
    if lock.is_symlink() or (lock.exists() and not lock.is_file()):
        raise StageError("Ledger lock is not a regular file")
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(descriptor, "r+") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise StageError("Ledger lock must be private and owned by this user")
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise StageError("The ledger is in use") from error
        yield


def _read_ledger(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid() or before.st_mode & 0o077:
            raise StageError("Ledger must be a private regular file")
        raw = stream.read(MAX_LEDGER_BYTES + 1)
        after = os.fstat(stream.fileno())
        if len(raw) > MAX_LEDGER_BYTES:
            raise StageError("Ledger exceeds the staging size limit")
        if any(
            getattr(before, field) != getattr(after, field)
            for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        ):
            raise StageError("Ledger changed while reading")
    try:
        ledger = public_events.loads_strict(raw)
        public_events._validate_ledger(ledger)
    except (*public_events.DATA_ERRORS, RecursionError) as error:
        raise StageError("Ledger is invalid or already held") from error
    return ledger, hashlib.sha256(raw).hexdigest()


def _source_key(value):
    if not isinstance(value, dict):
        return None
    address, kind, first = (value.get(name) for name in ("hex", "kind", "first_seen"))
    if (
        not isinstance(address, str)
        or not 1 <= len(address) <= 160
        or not isinstance(kind, str)
        or not 1 <= len(kind) <= 160
        or type(first) not in (int, float)
    ):
        return None
    try:
        if not math.isfinite(first):
            return None
    except OverflowError:
        return None
    return address, kind, first


def _upsert(change):
    if not isinstance(change, dict):
        raise StageError("Producer change is invalid")
    if change.get("operation") != "upsert":
        return None
    observation = change.get("observation")
    group = observation.get("group") if isinstance(observation, dict) else None
    if not isinstance(group, dict) or not isinstance(group.get("events"), list):
        raise StageError("Producer observation is invalid")
    group_id = wire.identifier(group.get("id"))
    findings = []
    for event in group["events"]:
        if not isinstance(event, dict):
            raise StageError("Producer finding identity is invalid")
        findings.append((wire.identifier(event.get("id")), _source_key(event)))
    return group_id, findings


def _history(db, selected):
    findings, groups, triples, found = set(), set(), {}, set()
    for (raw,) in db.execute("SELECT change FROM changes ORDER BY sequence"):
        change = wire.loads(raw)
        if not isinstance(change, dict):
            raise StageError("Producer change is invalid")
        event_id = change.get("event_id")
        if event_id not in selected:
            continue
        if change.get("operation") == "retract":
            replacements = change.get("superseded_by", [])
            reason = change.get("reason_code")
            if not isinstance(replacements, list) or reason not in {
                "invalid_evidence",
                "privacy_removal",
                "superseded",
                "out_of_scope",
            }:
                raise StageError("Selected retraction is invalid")
            replacements = [wire.identifier(value) for value in replacements]
            if (
                len(set(replacements)) != len(replacements)
                or (reason == "superseded") != bool(replacements)
                or len(replacements) > 100
            ):
                raise StageError("Selected retraction is invalid")
            if any(value not in selected for value in replacements):
                raise StageError("A selected event has an unselected replacement")
            continue
        if change.get("operation") != "upsert":
            raise StageError("Selected producer change is invalid")
        found.add(event_id)
        group_id, items = _upsert(change)
        if not items:
            raise StageError("Selected observation has no traceable findings")
        groups.add(group_id)
        for finding, key in items:
            if key is None:
                raise StageError("A selected finding lacks a traceable source identity")
            findings.add(finding)
            triples.setdefault(key, set()).add(finding)
        if len(findings) > MAX_IDENTITIES or len(groups) > MAX_IDENTITIES or len(triples) > MAX_IDENTITIES:
            raise StageError("Privacy identity closure exceeds the safety limit")
    if found != selected:
        raise StageError("Selected events lack complete producer observations")
    ambiguous = {key for key, values in triples.items() if len(values) != 1}
    for (raw,) in db.execute("SELECT change FROM changes ORDER BY sequence"):
        change = wire.loads(raw)
        if not isinstance(change, dict):
            raise StageError("Producer change is invalid")
        if change.get("event_id") in selected or change.get("operation") != "upsert":
            continue
        _, items = _upsert(change)
        for finding, key in items:
            if finding in findings:
                raise StageError("A selected finding also belongs to an unselected producer event")
            if key in triples:
                ambiguous.add(key)
    return findings, groups, triples, ambiguous


def _revision_match(revision, stream, selected, findings, triples, ambiguous):
    if not isinstance(revision, dict):
        raise StageError("Ledger revision is invalid")
    automatic = revision.get("automation")
    if automatic is None:
        return False
    if not isinstance(automatic, dict):
        raise StageError("Ledger automation is invalid")
    event_id = automatic.get("engine_event_id")
    finding = automatic.get("engine_finding_id")
    source_stream = automatic.get("engine_stream_id")
    if any(value is not None and not isinstance(value, str) for value in (event_id, finding, source_stream)):
        raise StageError("Ledger binding is invalid")
    key = _source_key(automatic.get("source"))
    direct = event_id in selected or finding in findings
    legacy = key in triples if key is not None else False
    if direct:
        if source_stream != stream or event_id not in selected or finding not in findings:
            raise StageError("Ledger binding crosses the selected producer scope")
        if key is None or finding not in triples.get(key, set()):
            raise StageError("Ledger source conflicts with its selected producer finding")
        return True
    if legacy:
        if key in ambiguous:
            raise StageError("A legacy ledger source has ambiguous producer identities")
        if any(value is not None for value in (event_id, finding, source_stream)):
            raise StageError("A legacy source conflicts with an existing producer binding")
        return True
    return False


def _partition(ledger, stream, selected, findings, triples, ambiguous):
    removed, retained = [], []
    for record in ledger["records"]:
        history = record.get("history", [])
        if not isinstance(history, list) or any(
            not isinstance(item, dict) or "history" in item for item in history
        ):
            raise StageError("Ledger revision history is invalid")
        revisions = [record, *history]
        matches = [
            _revision_match(item, stream, selected, findings, triples, ambiguous) for item in revisions
        ]
        if any(matches):
            if not all(matches):
                raise StageError("A ledger record has revisions outside the selected scope")
            removed.append(record)
        else:
            retained.append(record)
    return removed, retained


def _ownership(records):
    """Produce an intentionally sensitive inventory, not a Ghost mutation plan."""
    rows, identifiers = [], set()
    for record in records:
        record_id = wire.identifier(record["id"])
        claims = set()
        tag = autopilot.owner_tag(record_id)
        for revision in (record, *record.get("history", [])):
            editorial = revision.get("editorial")
            if not isinstance(editorial, dict):
                raise StageError("Selected ledger revision lacks publication metadata")
            path = editorial.get("article_path")
            if not isinstance(path, str) or public_events.public_path(path) != path:
                raise StageError("Selected ledger revision has an invalid article path")
            ghost_id = editorial.get("ghost_id")
            if ghost_id is not None:
                ghost_id = public_events.ghost_post_id(ghost_id)
            automatic = revision.get("automation") or {}
            if not isinstance(automatic, dict):
                raise StageError("Selected ledger revision has invalid automation")
            released_at = automatic.get("released_at")
            if released_at is not None:
                public_events._instant(released_at)
            claims.add((path, ghost_id or "", released_at is not None))
            identifiers.add(path)
            if ghost_id is not None:
                identifiers.add(ghost_id)
        rows.append(
            {
                "record_id": record_id,
                "owner_tag": tag,
                "claims": [
                    {"path": path, "ghost_id": ghost_id or None, "released": released}
                    for path, ghost_id, released in sorted(claims)
                ],
            }
        )
        identifiers.update((record_id, tag))
    return rows, identifiers


def _signature(path):
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def stage(producer, staged_producer, ledger_path, destination, event_ids, terms):
    producer, staged_producer, ledger_path, destination = (
        Path(path).absolute() for path in (producer, staged_producer, ledger_path, destination)
    )
    if not isinstance(event_ids, list) or not 1 <= len(event_ids) <= 1000:
        raise StageError("Privacy case requires event IDs")
    ids = [wire.identifier(item) for item in event_ids]
    if len(set(ids)) != len(ids):
        raise StageError("Privacy case has duplicate event IDs")
    privacy_inventory._patterns(terms)
    for path in (producer, staged_producer, ledger_path):
        stage_privacy_producer._private_file(path)
        stage_privacy_producer._destination(path, destination, terms)
    if len({_signature(path)[:2] for path in (producer, staged_producer, ledger_path)}) != 3:
        raise StageError("Staging inputs must be distinct files")
    if any(event_id in str(destination).lower() for event_id in ids):
        raise StageError("Destination path contains a selected event ID")
    stage_privacy_producer._check_sidecars(staged_producer)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(producer) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            stage_privacy_producer._private_file(sidecar)
    with ExitStack() as stack:
        stack.enter_context(stage_privacy_producer._engine_lock(producer))
        stack.enter_context(_ledger_lock(ledger_path))
        paths = (producer, staged_producer, ledger_path)
        before = {path: _signature(path) for path in paths}
        if before[ledger_path][2] > MAX_LEDGER_BYTES:
            raise StageError("Ledger exceeds the staging size limit")
        if shutil.disk_usage(destination.parent).free < 3 * before[ledger_path][2] + 256 * 1024**2:
            raise StageError("Insufficient space for private ledger staging")
        sidecars = {}
        for suffix in ("-wal", "-journal"):
            path = Path(str(producer) + suffix)
            sidecars[path] = _signature(path) if path.exists() else None
        source = stack.enter_context(closing(sqlite3.connect(producer.as_uri() + "?mode=ro", uri=True)))
        held = stack.enter_context(
            closing(sqlite3.connect(staged_producer.as_uri() + "?mode=ro&immutable=1", uri=True))
        )
        versions = []
        for db in (source, held):
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            size = (
                db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
            )
            if size > stage_privacy_producer.MAX_DATABASE_BYTES:
                raise StageError("Producer exceeds the staging size limit")
            versions.append(db.execute("PRAGMA data_version").fetchone()[0])
        old, _ = stage_privacy_replacement._check_producers(source, held, set(ids))
        findings, groups, triples, ambiguous = _history(source, set(ids))
        report = privacy_inventory.inventory([staged_producer], terms)
        if report["matches"] or report["unresolved"]:
            raise StageError("Held producer contains a case term or unresolved content")
        stage_privacy_replacement._scan_ids(staged_producer, ids + list(findings) + list(groups))
        ledger, source_digest = _read_ledger(ledger_path)
        removed, retained = _partition(ledger, old["stream_id"], set(ids), findings, triples, ambiguous)
        inventory, private_identifiers = _ownership(removed)
        candidate = deepcopy(ledger)
        candidate["records"] = deepcopy(retained)
        public_events._validate_ledger(candidate)
        candidate["privacy_ledger_staging"] = True
        with tempfile.TemporaryDirectory(prefix=".privacy-ledger-", dir=destination.parent) as temporary:
            output = Path(temporary) / "held"
            output.mkdir(mode=0o700)
            ledger_output = output / "ledger.json"
            plan_output = output / "ghost-ownership.json"
            public_events.write_json_atomic(ledger_output, candidate, private=True)
            public_events.write_json_atomic(
                plan_output, {"version": 1, "sensitive": True, "records": inventory}, private=True
            )
            raw = public_events.loads_strict(ledger_output.read_text())
            if raw.get("privacy_ledger_staging") is not True:
                raise StageError("Staged ledger is not held")
            public_events._validate_ledger(
                {key: value for key, value in raw.items() if key != "privacy_ledger_staging"}
            )
            report = privacy_inventory.inventory([ledger_output], terms)
            if report["matches"] or report["unresolved"]:
                raise StageError("Held ledger contains a case term or unresolved content")
            identifiers = ids + list(findings) + list(groups) + list(private_identifiers)
            stage_privacy_replacement._scan_ids(ledger_output, identifiers)
            receipt = {
                "version": 1,
                "held": True,
                "source_stream": old["stream_id"],
                "source_generation": old["generation"],
                "source_ledger_sha256": source_digest,
                "staged_producer_sha256": stage_privacy_replacement._digest(staged_producer),
                "ledger_sha256": stage_privacy_replacement._digest(ledger_output),
                "ghost_ownership_sha256": stage_privacy_replacement._digest(plan_output),
                "events": len(ids),
                "records_removed": len(removed),
            }
            receipt_path = output / "receipt.json"
            public_events.write_json_atomic(receipt_path, receipt, private=True)
            report = privacy_inventory.inventory([receipt_path], terms)
            if report["matches"] or report["unresolved"]:
                raise StageError("Receipt contains a case term or unresolved content")
            stage_privacy_replacement._scan_ids(receipt_path, identifiers)
            for db, version in zip((source, held), versions, strict=True):
                if db.execute("PRAGMA data_version").fetchone()[0] != version:
                    raise StageError("A producer changed during staging")
            for path, signature in before.items():
                if _signature(path) != signature:
                    raise StageError("A staging input changed")
            for path, signature in sidecars.items():
                if (_signature(path) if path.exists() else None) != signature:
                    raise StageError("A producer sidecar changed during staging")
            stage_privacy_producer._check_sidecars(staged_producer)
            stage_privacy_replacement._publish_directory(output, destination)
    return {
        "events": len(ids),
        "records_removed": len(removed),
        "ghost_ownership_records": len(inventory),
        "held": True,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("producer", "staged-producer", "ledger", "destination", "case"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    ids, terms = stage_privacy_inbox._case(args.case)
    print(
        json.dumps(
            stage(args.producer, args.staged_producer, args.ledger, args.destination, ids, terms),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    try:
        main()
    except (*public_events.DATA_ERRORS, OSError, sqlite3.Error, RecursionError) as error:
        print(f"Privacy ledger staging failed ({type(error).__name__})", file=sys.stderr)
        sys.exit(1)
