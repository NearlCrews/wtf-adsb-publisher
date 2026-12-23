#!/usr/bin/env python3
"""Stage held journal and identity copies for an explicit whole-address privacy case.

This is only one part of recovery. It does not erase the original state, archive,
website, provider, or backup copies and cannot make the staged state safe to run.
"""

import argparse
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
from collections import defaultdict, deque
from contextlib import ExitStack, closing
from pathlib import Path

from wtf_adsb_publisher import wire

if __package__:
    from . import privacy_inventory, stage_privacy_inbox, stage_privacy_producer, stage_privacy_replacement
else:
    import privacy_inventory
    import stage_privacy_inbox
    import stage_privacy_producer
    import stage_privacy_replacement

StageError = stage_privacy_inbox.StageError
ADDRESS = re.compile(r"~?[0-9a-f]{6}\Z")
INSTANCE = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
MAX_DATABASE = 16 * 1024**3
MAX_AFFECTED = 10000
MAX_IDENTITY_ROWS = 500000
MAX_GRAPH_LINKS = 1000000

# Known column order is part of the accepted private journal format. Optional
# tables came from older collector and archive versions and are never created.
JOURNAL = {
    "ai_runs": "id started_at completed_at status input_tokens output_tokens estimated_cost reserved_cost event_count purpose",
    "aircraft": "hex registration typecode description year first_seen last_seen observations last_json max_gs max_alt max_range",
    "anomaly_observations": "hex ts source tag",
    "coverage": "day seconds polls",
    "daily": "day hex typecode designator",
    "day_speed_samples": "day hex direction gs first_ts ts samples values_json",
    "encounter_state": "hex started last_seen ground registration",
    "event_reviews": "event_id hex kind event_first verdict reviewed_at",
    "events": "id hex kind category title value unit why explanation score confidence first_seen last_seen hits evidence origin",
    "flightaware_cache": "cache_key fetched_at expires_at payload",
    "flightaware_requests": "id requested_at completed_at cache_key status cost_microusd http_status",
    "meta": "key value",
    "notes": "event_id created_at model content evidence",
    "performance_samples": "hex encounter typecode phase altitude_band updated_at values_json",
    "replay_imports": "path imported_at points",
    "replay_pattern_fingerprints": "fingerprint hex kind endpoint event_id imported_at detector_version",
    "season_speeds": "season typecode hex max_gs updated_at",
    "story_drafts": "event_id created_at model content evidence",
    "telemetry_samples": "hex ts sample",
    "track_samples": "hex ts sample",
    "type_checks": "hex source type_code registration fetched_at",
    "wind_cache": "lat lon day fetched_at payload",
    "wind_retries": "event_id attempts retry_at observed_at",
}
OPTIONAL = {"ai_runs", "notes", "replay_imports", "replay_pattern_fingerprints", "story_drafts"}
IDENTITY = {
    "finding_slots": "source local_id identity address kind origin first_seen last_seen active",
    "membership": "finding_id group_id",
    "aliases": "source anchor group_id",
    "supersessions": "source group_id replacements",
    "replacement_payloads": "source group_id observation",
    "type_norms": "source finding_id inputs norm",
}
INDEXES = {
    "anomaly_observations_time",
    "daily_designator",
    "daily_type",
    "day_speed_samples_day",
    "day_speed_samples_time",
    "events_aircraft_kind",
    "events_time",
    "flightaware_request_time",
    "story_drafts_created",
    "telemetry_samples_time",
    "track_samples_time",
}
ADDRESS_TABLES = (
    "aircraft",
    "anomaly_observations",
    "daily",
    "day_speed_samples",
    "encounter_state",
    "event_reviews",
    "events",
    "performance_samples",
    "replay_pattern_fingerprints",
    "season_speeds",
    "telemetry_samples",
    "track_samples",
    "type_checks",
)
EVENT_TABLES = ("notes", "story_drafts", "wind_retries", "event_reviews", "replay_pattern_fingerprints")


def _scope(path):
    path = Path(path).absolute()
    stage_privacy_producer._private_file(path)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise StageError("Address scope must be a private regular file")
        raw = stream.read(65537)
        if len(raw) > 65536:
            raise StageError("Address scope exceeds the size limit")
        after = os.fstat(stream.fileno())
        if any(
            getattr(info, field) != getattr(after, field)
            for field in ("st_size", "st_mtime_ns", "st_ctime_ns")
        ):
            raise StageError("Address scope changed while reading")
        value = wire.loads(raw)
    if not isinstance(value, dict) or set(value) != {"addresses", "scope"}:
        raise StageError("Invalid address scope")
    addresses = value["addresses"]
    if (
        value["scope"] != "all_history_for_addresses"
        or not isinstance(addresses, list)
        or not 1 <= len(addresses) <= 50
    ):
        raise StageError("Explicit whole-address scope is required")
    if any(not isinstance(address, str) or not ADDRESS.fullmatch(address) for address in addresses):
        raise StageError("Addresses must be lowercase exact receiver addresses")
    if len(set(addresses)) != len(addresses):
        raise StageError("Address scope contains duplicates")
    return addresses


def _schema(db, expected, optional=frozenset(), *, held=False):
    objects = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema").fetchall()
    tables = {name for kind, name, _, _ in objects if kind == "table"}
    required = set(expected) - set(optional)
    allowed = set(expected) | {"sqlite_sequence"} | ({"privacy_staging"} if held else set())
    if not required <= tables or not tables <= allowed or (held and "privacy_staging" not in tables):
        raise StageError("Journal or identity schema is not supported")
    for kind, name, table, sql in objects:
        if (
            kind == "table"
            and name in allowed
            and sql
            and not sql.lstrip().upper().startswith("CREATE VIRTUAL")
        ):
            continue
        if kind == "index" and table in allowed:
            if name.startswith("sqlite_autoindex_") and sql is None:
                continue
            if name in INDEXES and sql:
                continue
        raise StageError("Journal or identity contains unsupported schema objects")
    for name in tables & set(expected):
        columns = [row[1] for row in db.execute(f'PRAGMA table_info("{name}")')]
        if columns != expected[name].split():
            raise StageError("Journal or identity columns are not supported")
    return tables


def _groups(producer, journal, identity, selected, addresses, pipeline, detector):
    """Find the complete connected identity groups and reject mixed scope."""
    if not INSTANCE.fullmatch(pipeline) or not INSTANCE.fullmatch(detector):
        raise StageError("Invalid pipeline or detector instance")
    meta = stage_privacy_replacement._meta(producer)
    source = meta.get("source_instance")
    if not isinstance(source, str) or not INSTANCE.fullmatch(source):
        raise StageError("Producer source identity is invalid")
    source += ":" + pipeline
    prefix = pipeline + ":" + detector + ":"
    if producer.execute("SELECT COUNT(*) FROM identities").fetchone()[0] > MAX_IDENTITY_ROWS:
        raise StageError("Producer identity count exceeds the safety limit")
    for table in IDENTITY:
        if identity.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] > MAX_IDENTITY_ROWS:
            raise StageError("Identity sidecar count exceeds the safety limit")
    by_event = dict(producer.execute("SELECT event_id,source_key FROM identities"))
    target_groups = set()
    for event_id in selected:
        key = by_event.get(event_id)
        if not isinstance(key, str) or not key.startswith(prefix):
            raise StageError("Selected event is not from the specified collection detector")
        target_groups.add(wire.identifier(key[len(prefix) :]))
    findings = {}
    for src, local_id, finding_id, address, kind, first, last, active in identity.execute(
        "SELECT source,local_id,identity,address,kind,first_seen,last_seen,active FROM finding_slots"
    ):
        wire.identifier(finding_id)
        if finding_id in findings:
            raise StageError("Identity sidecar has duplicate finding identities")
        findings[finding_id] = (src, local_id, address, kind, first, last, active)
    selected_findings = {key for key, row in findings.items() if row[2] in addresses}
    if any(findings[key][0] != source for key in selected_findings):
        raise StageError("A selected address belongs to another source")
    found_events, linked_events = set(), set()
    for (raw,) in producer.execute("SELECT change FROM changes"):
        change = wire.loads(raw)
        if not isinstance(change, dict):
            raise StageError("Producer change is invalid")
        if change.get("event_id") not in selected or change.get("operation") != "upsert":
            continue
        found_events.add(change["event_id"])
        observation = change.get("observation")
        group = observation.get("group") if isinstance(observation, dict) else None
        if not isinstance(group, dict) or not isinstance(group.get("events"), list) or not group["events"]:
            raise StageError("Selected observation is invalid")
        if group.get("id") != by_event[change["event_id"]][len(prefix) :]:
            raise StageError("Selected observation does not match its producer identity")
        for event in group["events"]:
            if not isinstance(event, dict):
                raise StageError("Selected finding is invalid")
            finding_id = wire.identifier(event.get("id"))
            if event.get("hex") not in addresses:
                raise StageError("A selected group contains an address outside the explicit scope")
            if finding_id in findings and findings[finding_id][2] not in addresses:
                raise StageError("Selected finding has an inconsistent address")
            if finding_id in findings:
                src, local_id, address, kind, first, last, active = findings[finding_id]
                if src != source:
                    raise StageError("Selected finding belongs to another source")
                if kind != event.get("kind") or active not in (0, 1):
                    raise StageError("Selected finding identity is inconsistent")
                if active:
                    row = journal.execute(
                        "SELECT hex,kind,first_seen,last_seen FROM events WHERE id=?", (local_id,)
                    ).fetchone()
                    if row is not None:
                        times = (first, last, row[2], row[3])
                        if (
                            row[:2] != (address, kind)
                            or any(
                                type(value) not in (int, float) or not math.isfinite(value) for value in times
                            )
                            or first > last
                            or row[2] > row[3]
                            or first > row[3]
                            or row[2] > last
                        ):
                            raise StageError("Selected identity does not match the journal")
                        linked_events.add(change["event_id"])
            selected_findings.add(finding_id)
    if found_events != selected or linked_events != selected:
        raise StageError("Selected events lack traceable observation history")
    membership = list(identity.execute("SELECT finding_id,group_id FROM membership"))
    for finding_id, group_id in membership:
        wire.identifier(finding_id)
        wire.identifier(group_id)
        if finding_id in selected_findings:
            target_groups.add(group_id)
    aliases = list(identity.execute("SELECT source,anchor,group_id FROM aliases"))
    alias_addresses = []
    for src, anchor, group_id in aliases:
        wire.identifier(group_id)
        if not isinstance(anchor, str) or len(anchor) > 2048:
            raise StageError("Identity anchor is invalid")
        try:
            value, end = json.JSONDecoder().raw_decode(anchor)
        except (ValueError, TypeError) as error:
            raise StageError("Identity anchor is invalid") from error
        suffix = anchor[end:]
        if not isinstance(value, list) or len(value) != 3 or value[0] != src or not isinstance(value[1], str):
            raise StageError("Identity anchor is invalid")
        if suffix:
            if not suffix.startswith(":"):
                raise StageError("Identity anchor suffix is invalid")
            wire.identifier(suffix[1:])
        alias_addresses.append((src, value[1], group_id))
        if value[1] in addresses:
            if src != source:
                raise StageError("A selected address belongs to another source")
            target_groups.add(group_id)
    links, links_by_group, directed = [], defaultdict(list), {}
    link_count = 0
    for src, group_id, raw in identity.execute("SELECT source,group_id,replacements FROM supersessions"):
        wire.identifier(group_id)
        replacements = wire.loads(raw)
        if not isinstance(replacements, list) or not 1 <= len(replacements) <= 100:
            raise StageError("Identity supersession is invalid")
        replacements = [wire.identifier(item) for item in replacements]
        if len(set(replacements)) != len(replacements) or group_id in directed:
            raise StageError("Identity supersession is invalid")
        directed[group_id] = replacements
        linked = {group_id, *replacements}
        link_count += len(linked)
        if link_count > MAX_GRAPH_LINKS:
            raise StageError("Identity supersessions exceed the safety limit")
        for group in linked:
            links_by_group[group].append(len(links))
        links.append((src, linked))
    if len(target_groups) > MAX_AFFECTED:
        raise StageError("Identity closure exceeds the safety limit")
    pending, visited = deque(target_groups), set()
    while pending:
        for index in links_by_group[pending.popleft()]:
            if index in visited:
                continue
            visited.add(index)
            src, linked = links[index]
            if src != source:
                raise StageError("A selected group belongs to another source")
            unseen = linked - target_groups
            target_groups.update(unseen)
            pending.extend(unseen)
            if len(target_groups) > MAX_AFFECTED:
                raise StageError("Identity closure exceeds the safety limit")
    complete, visiting = set(), set()
    for group in target_groups:
        pending = [(group, False)]
        while pending:
            current, exiting = pending.pop()
            if current in complete:
                continue
            if exiting:
                visiting.remove(current)
                complete.add(current)
            else:
                if current in visiting:
                    raise StageError("Identity supersession contains a cycle")
                visiting.add(current)
                pending.append((current, True))
                pending.extend((child, False) for child in directed.get(current, ()))
    for finding_id, group_id in membership:
        if group_id in target_groups:
            row = findings.get(finding_id)
            if row is None or row[0] != source or row[2] not in addresses:
                raise StageError("A connected group contains an unselected or unknown finding")
            selected_findings.add(finding_id)
    for src, address, group_id in alias_addresses:
        if group_id in target_groups and (src != source or address not in addresses):
            raise StageError("A selected group has an unselected or foreign encounter alias")
    for src, group_id, raw in identity.execute(
        "SELECT source,group_id,observation FROM replacement_payloads"
    ):
        if group_id not in target_groups:
            continue
        if src != source:
            raise StageError("A selected replacement belongs to another source")
        observation = wire.loads(raw)
        try:
            group = observation["group"]
            events = group["events"]
            if group["id"] != group_id or not isinstance(events, list) or not events:
                raise ValueError
            for event in events:
                if event["hex"] not in addresses or event["id"] not in selected_findings:
                    raise ValueError
        except (TypeError, KeyError, ValueError) as error:
            raise StageError("A selected replacement has unselected or unknown findings") from error
    matching_events = set()
    for event_id, key in by_event.items():
        if isinstance(key, str) and key.startswith(prefix) and key[len(prefix) :] in target_groups:
            matching_events.add(event_id)
    if matching_events != selected:
        raise StageError("Connected producer groups require a different event selection")
    if len(selected_findings) > MAX_AFFECTED:
        raise StageError("Finding closure exceeds the safety limit")
    return source, target_groups, selected_findings


def _remove_journal(journal, addresses, tables, *, require_selected):
    journal.execute("CREATE TEMP TABLE privacy_addresses(value TEXT PRIMARY KEY)")
    journal.executemany("INSERT INTO privacy_addresses VALUES (?)", [(value,) for value in addresses])
    if journal.execute(
        "SELECT 1 FROM events WHERE hex IN (SELECT value FROM privacy_addresses) "
        "AND (id IS NULL OR typeof(id) != 'integer') LIMIT 1"
    ).fetchone():
        raise StageError("A selected journal event has an invalid identifier")
    journal.execute("CREATE TEMP TABLE privacy_events(value INTEGER PRIMARY KEY)")
    journal.execute(
        "INSERT INTO privacy_events SELECT id FROM events WHERE hex IN (SELECT value FROM privacy_addresses)"
    )
    event_count = journal.execute("SELECT COUNT(*) FROM privacy_events").fetchone()[0]
    if event_count > MAX_IDENTITY_ROWS:
        raise StageError("Journal event count exceeds the safety limit")
    if not event_count and require_selected:
        raise StageError("No selected address is present in the journal or identities")
    if journal.execute(
        "SELECT 1 FROM events e JOIN privacy_events p ON e.id=p.value "
        "WHERE e.hex IS NULL OR e.hex NOT IN (SELECT value FROM privacy_addresses) LIMIT 1"
    ).fetchone():
        raise StageError("A journal event identifier belongs to multiple addresses")
    for name in ("event_reviews", "replay_pattern_fingerprints"):
        if (
            name in tables
            and journal.execute(
                f'SELECT 1 FROM "{name}" r JOIN events e ON r.event_id=e.id '
                "WHERE (r.hex IN (SELECT value FROM privacy_addresses)) "
                "IS NOT (e.hex IN (SELECT value FROM privacy_addresses)) LIMIT 1"
            ).fetchone()
        ):
            raise StageError("A linked journal record has an inconsistent address")
    for name in EVENT_TABLES:
        if name in tables:
            journal.execute(f'DELETE FROM "{name}" WHERE event_id IN (SELECT value FROM privacy_events)')
    for name in ADDRESS_TABLES:
        if name in tables:
            journal.execute(f'DELETE FROM "{name}" WHERE hex IN (SELECT value FROM privacy_addresses)')
    # These are derived caches. The collector rebuilds them from the retained
    # daily and sample rows; preserving them would carry the removed subject.
    journal.execute("DELETE FROM meta WHERE key IN ('baseline','first_sighting_baseline')")
    return event_count


def _remove(journal, identity, groups, findings, addresses):
    tables = _schema(journal, JOURNAL, OPTIONAL)
    _schema(identity, IDENTITY)
    event_count = _remove_journal(journal, addresses, tables, require_selected=not findings)
    identity.execute("CREATE TEMP TABLE privacy_groups(value TEXT PRIMARY KEY)")
    identity.executemany("INSERT INTO privacy_groups VALUES (?)", [(value,) for value in groups])
    identity.execute("CREATE TEMP TABLE privacy_findings(value TEXT PRIMARY KEY)")
    identity.executemany("INSERT INTO privacy_findings VALUES (?)", [(value,) for value in findings])
    for name, column in (
        ("membership", "finding_id"),
        ("type_norms", "finding_id"),
        ("finding_slots", "identity"),
    ):
        identity.execute(f'DELETE FROM "{name}" WHERE "{column}" IN (SELECT value FROM privacy_findings)')
    for name in ("aliases", "supersessions", "replacement_payloads"):
        identity.execute(f'DELETE FROM "{name}" WHERE group_id IN (SELECT value FROM privacy_groups)')
    for db in (journal, identity):
        db.execute("CREATE TABLE privacy_staging(held INTEGER NOT NULL CHECK(held=1))")
        db.execute("INSERT INTO privacy_staging VALUES (1)")
    return event_count


def _backup(source, destination):
    with closing(sqlite3.connect(destination)) as copy:
        os.chmod(destination, 0o600)
        deadline = time.monotonic() + 1800

        def progress(_status, _remaining, _total):
            if time.monotonic() >= deadline:
                raise TimeoutError("Source snapshot timed out")

        source.backup(copy, pages=256, progress=progress, sleep=0.1)


def _case_digest(event_ids, terms, addresses, pipeline, detector):
    return wire.digest(
        {
            "event_ids": sorted(event_ids),
            "terms": sorted(terms),
            "addresses": sorted(addresses),
            "pipeline": pipeline,
            "detector": detector,
        }
    )


def stage(
    producer, staged_producer, journal, identity, destination, event_ids, terms, addresses, pipeline, detector
):
    paths = [Path(p).absolute() for p in (producer, staged_producer, journal, identity)]
    producer, staged_producer, journal, identity = paths
    destination = Path(destination).absolute()
    ids = [wire.identifier(item) for item in event_ids]
    if not 1 <= len(ids) <= 1000 or len(set(ids)) != len(ids):
        raise StageError("Privacy case requires unique event IDs")
    if not isinstance(addresses, list) or not 1 <= len(addresses) <= 50:
        raise StageError("Explicit address scope is required")
    if any(not isinstance(item, str) or not ADDRESS.fullmatch(item) for item in addresses):
        raise StageError("Invalid address scope")
    if len(set(addresses)) != len(addresses):
        raise StageError("Address scope contains duplicates")
    privacy_inventory._patterns(terms)
    for path in paths:
        stage_privacy_producer._private_file(path)
        stage_privacy_producer._destination(path, destination, terms)
    if privacy_inventory._named_matches(str(destination), privacy_inventory._patterns(addresses)):
        raise StageError("Destination path contains a scoped address")
    if any(producer.parent not in path.parents for path in (journal, identity)):
        raise StageError("Journal and identity must belong to the producer state directory")
    if len({stage_privacy_replacement._identity(path)[:2] for path in paths}) != 4:
        raise StageError("Source databases must be distinct")
    if any(value in str(destination).lower() for value in ids + addresses):
        raise StageError("Destination path contains a case identifier")
    stage_privacy_producer._check_sidecars(staged_producer)
    for path in (producer, journal, identity):
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(path) + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                stage_privacy_producer._private_file(sidecar)
    with ExitStack() as stack:
        stack.enter_context(stage_privacy_producer._engine_lock(producer))
        snapshots = {path: stage_privacy_replacement._identity(path) for path in paths}
        sidecars = {}
        for path in (producer, journal, identity):
            for suffix in ("-wal", "-journal"):
                sidecar = Path(str(path) + suffix)
                sidecars[sidecar] = stage_privacy_replacement._identity(sidecar) if sidecar.exists() else None
        databases = [
            stack.enter_context(closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)))
            for path in paths
        ]
        original, staged, journal_db, identity_db = databases
        sizes = []
        versions = []
        for db in databases:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            sizes.append(
                db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0]
            )
            versions.append(db.execute("PRAGMA data_version").fetchone()[0])
            if sizes[-1] > MAX_DATABASE or db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise StageError("A source database is too large or failed integrity verification")
        if shutil.disk_usage(destination.parent).free < 3 * sum(sizes[2:]) + 1024**3:
            raise StageError("Insufficient space for private staging")
        old, _ = stage_privacy_replacement._check_producers(original, staged, set(ids))
        _schema(journal_db, JOURNAL, OPTIONAL)
        _schema(identity_db, IDENTITY)
        _, groups, findings = _groups(
            original, journal_db, identity_db, set(ids), set(addresses), pipeline, detector
        )
        for scan in (terms, addresses):
            report = privacy_inventory.inventory([staged_producer], scan)
            if report["matches"] or report["unresolved"]:
                raise StageError("Staged producer contains a case term or unresolved content")
        stage_privacy_replacement._scan_ids(staged_producer, ids + list(groups) + list(findings))
        with tempfile.TemporaryDirectory(prefix=".privacy-journal-", dir=destination.parent) as temporary:
            root = Path(temporary)
            work_journal, work_identity = root / "journal-work.sqlite3", root / "identity-work.sqlite3"
            output = root / "held"
            output.mkdir(mode=0o700)
            _backup(journal_db, work_journal)
            _backup(identity_db, work_identity)
            source_journal_sha256 = stage_privacy_replacement._digest(work_journal)
            source_identity_sha256 = stage_privacy_replacement._digest(work_identity)
            with closing(sqlite3.connect(work_journal)) as j, closing(sqlite3.connect(work_identity)) as i:
                for db in (j, i):
                    db.execute("PRAGMA trusted_schema=OFF")
                    db.execute("PRAGMA secure_delete=ON")
                    db.execute("PRAGMA temp_store=MEMORY")
                    db.execute("BEGIN IMMEDIATE")
                removed = _remove(j, i, groups, findings, addresses)
                for db in (j, i):
                    db.commit()
                j.execute("VACUUM INTO ?", (str(output / "journal.sqlite3"),))
                i.execute("VACUUM INTO ?", (str(output / "identities.sqlite3"),))
            for name, expected, optional in (
                ("journal.sqlite3", JOURNAL, OPTIONAL),
                ("identities.sqlite3", IDENTITY, set()),
            ):
                path = output / name
                path.chmod(0o600)
                stage_privacy_producer._check_sidecars(path)
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                        raise StageError("A staged source failed integrity verification")
                    _schema(db, expected, optional, held=True)
                    if db.execute("SELECT held FROM privacy_staging").fetchall() != [(1,)]:
                        raise StageError("A staged source is not held")
                for scan in (terms, addresses):
                    report = privacy_inventory.inventory([path], scan)
                    if report["matches"] or report["unresolved"]:
                        raise StageError("A staged source contains a case term or unresolved content")
                stage_privacy_replacement._scan_ids(path, ids + list(groups) + list(findings))
                with path.open("rb") as stream:
                    os.fsync(stream.fileno())
            receipt = {
                "version": 2,
                "held": True,
                "case_scope_sha256": _case_digest(ids, terms, addresses, pipeline, detector),
                "source_stream": old["stream_id"],
                "source_generation": old["generation"],
                "source_journal_snapshot_sha256": source_journal_sha256,
                "source_identity_snapshot_sha256": source_identity_sha256,
                "staged_producer_sha256": stage_privacy_replacement._digest(staged_producer),
                "journal_sha256": stage_privacy_replacement._digest(output / "journal.sqlite3"),
                "identity_sha256": stage_privacy_replacement._digest(output / "identities.sqlite3"),
                "events": len(ids),
                "addresses": len(addresses),
                "journal_events_removed": removed,
            }
            wire.atomic_bytes(output / "receipt.json", wire.canonical(receipt) + b"\n")
            for scan in (terms, addresses):
                report = privacy_inventory.inventory([output], scan)
                if report["matches"] or report["unresolved"]:
                    raise StageError("A staged artifact contains a case term or unresolved content")
            stage_privacy_replacement._scan_ids(output / "receipt.json", ids + list(groups) + list(findings))
            for db, version in zip(databases, versions, strict=True):
                if db.execute("PRAGMA data_version").fetchone()[0] != version:
                    raise StageError("A source database changed during staging")
            for path, before in snapshots.items():
                if stage_privacy_replacement._identity(path) != before:
                    raise StageError("A source file changed during staging")
            for path, before in sidecars.items():
                current = stage_privacy_replacement._identity(path) if path.exists() else None
                if current != before:
                    raise StageError("A source sidecar changed during staging")
            stage_privacy_producer._check_sidecars(staged_producer)
            stage_privacy_replacement._publish_directory(output, destination)
    return {"events": len(ids), "addresses": len(addresses), "journal_events_removed": removed, "held": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("producer", "staged-producer", "journal", "identity", "destination", "case", "scope"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--pipeline", required=True)
    parser.add_argument("--detector", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    ids, terms = stage_privacy_inbox._case(args.case)
    addresses = _scope(args.scope)
    print(
        json.dumps(
            stage(
                args.producer,
                args.staged_producer,
                args.journal,
                args.identity,
                args.destination,
                ids,
                terms,
                addresses,
                args.pipeline,
                args.detector,
            ),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, sqlite3.Error, TimeoutError) as error:
        print(f"Privacy journal staging failed ({type(error).__name__})", file=sys.stderr)
        sys.exit(1)
