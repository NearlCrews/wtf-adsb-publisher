#!/usr/bin/env python3
"""Assess a private Ghost backup in an isolated restore, without changing Ghost.

The report locates selected terms and identifiers in database text and binary
fields. It is sensitive and does not prove that every copy has been erased.
"""

import argparse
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
import tempfile
import time
from pathlib import Path

from wtf_adsb_publisher import autopilot, public_events, wire

if __package__:
    from . import (
        privacy_inventory,
        restore_ghost_backup,
        stage_privacy_inbox,
        stage_privacy_ledger,
        stage_privacy_producer,
        stage_privacy_publisher,
        stage_privacy_replacement,
    )
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import privacy_inventory
    import restore_ghost_backup
    import stage_privacy_inbox
    import stage_privacy_ledger
    import stage_privacy_producer
    import stage_privacy_publisher
    import stage_privacy_replacement

StageError = stage_privacy_inbox.StageError
MAX_COLUMNS = 5000
MAX_IDENTIFIERS = 1000
MAX_VALUES = 2_000_000
MAX_FINGERPRINTS = 100_000
MAX_CELL_BYTES = 8 * 1024**2
MAX_OUTPUT_BYTES = 1024**3
MAX_MATCH_WORK = 64 * 1024**3
MAX_JSON_NODES = 100_000
MAX_ENCODED_JSON_DEPTH = 3
QUERY_COLUMNS = 50
QUERY_TIMEOUT = 900
MARKER = ".ghost-privacy-restore.json"
STAGE_MARKER = ".ghost-privacy-stage.json"
LOCK = ".ghost-privacy-restore.lock"
NAME = re.compile(r"[A-Za-z0-9_]{1,64}\Z")
MYSQL_COMMAND = (
    'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; '
    "exec mysql --user=root --batch --raw --skip-column-names ghost"
)


def _query(mysql, sql):
    """Stream bounded MySQL output without exposing database contents in errors."""
    if not re.fullmatch(r"wtf-adsb-restore-[0-9a-f]{32}-mysql", mysql):
        raise StageError("Invalid isolated Ghost database")
    with tempfile.TemporaryFile() as query:
        query.write(sql.encode("ascii") + b";\n")
        query.seek(0)
        process = subprocess.Popen(
            ["docker", "exec", "-i", "-u", "0", mysql, "sh", "-eu", "-c", MYSQL_COMMAND],
            stdin=query,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + QUERY_TIMEOUT
        pending, total = bytearray(), 0
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise StageError("Ghost database scan timed out")
                ready, _, _ = select.select([process.stdout], [], [], min(1, remaining))
                if not ready:
                    continue
                chunk = os.read(process.stdout.fileno(), 1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_OUTPUT_BYTES:
                    raise StageError("Ghost database scan exceeds the byte limit")
                pending.extend(chunk)
                while (end := pending.find(b"\n")) >= 0:
                    if end > MAX_CELL_BYTES * 2 + 256:
                        raise StageError("Ghost database value exceeds the size limit")
                    line = bytes(pending[:end])
                    del pending[: end + 1]
                    yield line
                if len(pending) > MAX_CELL_BYTES * 2 + 256:
                    raise StageError("Ghost database value exceeds the size limit")
            if pending or process.wait(timeout=max(1, deadline - time.monotonic())):
                raise StageError("Ghost database query failed or was incomplete")
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdout.close()


def _columns(mysql):
    query = (
        "SELECT c.TABLE_NAME,c.COLUMN_NAME FROM information_schema.columns c "
        "JOIN information_schema.tables t ON t.TABLE_SCHEMA=c.TABLE_SCHEMA AND t.TABLE_NAME=c.TABLE_NAME "
        "WHERE c.TABLE_SCHEMA='ghost' AND t.TABLE_TYPE='BASE TABLE' AND c.DATA_TYPE IN "
        "('char','varchar','tinytext','text','mediumtext','longtext','json',"
        "'binary','varbinary','tinyblob','blob','mediumblob','longblob') "
        "ORDER BY c.TABLE_NAME,c.ORDINAL_POSITION"
    )
    columns, seen = [], set()
    for line in _query(mysql, query):
        try:
            table, column = line.decode("ascii").split("\t")
        except (UnicodeError, ValueError):
            raise StageError("Unsupported Ghost database schema") from None
        if not NAME.fullmatch(table) or not NAME.fullmatch(column) or (table, column) in seen:
            raise StageError("Unsupported Ghost database schema")
        columns.append((table, column))
        seen.add((table, column))
        if len(columns) > MAX_COLUMNS:
            raise StageError("Ghost database exceeds the column limit")
    if not columns:
        raise StageError("Ghost database has no inspectable columns")
    return columns


def _representations(raw):
    """Scan raw cells and strings decoded from nested JSON documents."""
    yield raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return

    def decode(value):
        if not value.lstrip().startswith(("{", "[", '"')):
            return None

        def unique(pairs):
            result = {}
            for key, item in pairs:
                if key in result:
                    raise StageError("Ghost database JSON contains duplicate keys")
                result[key] = item
            return result

        try:
            return json.loads(value, object_pairs_hook=unique)
        except json.JSONDecodeError:
            return None

    parsed = decode(text)
    if parsed is None:
        return
    pending, visited = [(parsed, 1)], 0
    while pending:
        value, depth = pending.pop()
        visited += 1
        if visited > MAX_JSON_NODES:
            raise StageError("Ghost database JSON exceeds the node limit")
        if isinstance(value, dict):
            if len(pending) + visited + 2 * len(value) > MAX_JSON_NODES:
                raise StageError("Ghost database JSON exceeds the node limit")
            pending.extend((part, depth) for pair in value.items() for part in pair)
        elif isinstance(value, list):
            if len(pending) + visited + len(value) > MAX_JSON_NODES:
                raise StageError("Ghost database JSON exceeds the node limit")
            pending.extend((part, depth) for part in value)
        elif isinstance(value, str):
            yield value.encode("utf-8")
            nested = decode(value)
            if nested is not None:
                if depth >= MAX_ENCODED_JSON_DEPTH:
                    raise StageError("Ghost database JSON exceeds the encoding depth limit")
                pending.append((nested, depth + 1))


def _scan(mysql, terms, identifiers):
    columns = _columns(mysql)
    term_patterns = privacy_inventory._patterns(terms)
    identifier_patterns = [
        privacy_inventory._patterns(identifiers[offset : offset + 50])
        for offset in range(0, len(identifiers), 50)
    ]
    allowed = set(columns)
    matches, scanned, output_bytes, work, fingerprints = {}, 0, 0, 0, 0

    def lines():
        for offset in range(0, len(columns), QUERY_COLUMNS):
            queries = [
                f"SELECT '{table}','{column}',IF(OCTET_LENGTH(`{column}`)>{MAX_CELL_BYTES},'!',HEX(`{column}`)) "
                f"FROM `{table}` WHERE `{column}` IS NOT NULL"
                for table, column in columns[offset : offset + QUERY_COLUMNS]
            ]
            yield from _query(mysql, " UNION ALL ".join(queries))

    for line in lines():
        output_bytes += len(line) + 1
        if output_bytes > MAX_OUTPUT_BYTES:
            raise StageError("Ghost database scan exceeds the byte limit")
        parts = line.split(b"\t")
        if len(parts) != 3:
            raise StageError("Invalid Ghost database scan result")
        try:
            table, column = (part.decode("ascii") for part in parts[:2])
            if (table, column) not in allowed or parts[2] == b"!":
                raise ValueError
            raw = bytes.fromhex(parts[2].decode("ascii"))
        except (UnicodeError, ValueError):
            raise StageError("Ghost database contains an unsupported value") from None
        scanned += 1
        if scanned > MAX_VALUES or len(raw) > MAX_CELL_BYTES:
            raise StageError("Ghost database exceeds the value limit")
        term_hits, identifier_hit = set(), False
        for representation in _representations(raw):
            work += (len(representation) + 128) * (len(terms) + len(identifiers))
            if work > MAX_MATCH_WORK:
                raise StageError("Ghost database scan exceeds the comparison limit")
            term_hits.update(privacy_inventory._matches(io.BytesIO(representation), term_patterns))
            if not identifier_hit:
                identifier_hit = any(
                    privacy_inventory._matches(io.BytesIO(representation), patterns)
                    for patterns in identifier_patterns
                )
        if term_hits or identifier_hit:
            item = matches.setdefault(
                (table, column),
                {
                    "table": table,
                    "column": column,
                    "values": 0,
                    "terms": set(),
                    "identifier": False,
                    "fingerprints": set(),
                },
            )
            item["values"] += 1
            item["terms"].update(index + 1 for index in term_hits)
            item["identifier"] |= bool(identifier_hit)
            fingerprint = hashlib.sha256(raw).hexdigest()
            if fingerprint not in item["fingerprints"]:
                item["fingerprints"].add(fingerprint)
                fingerprints += 1
                if fingerprints > MAX_FINGERPRINTS:
                    raise StageError("Ghost database exceeds the match limit")
    result = []
    for item in matches.values():
        item["terms"] = sorted(item["terms"])
        item["fingerprints"] = sorted(item["fingerprints"])
        result.append(item)
    return {
        "columns": len(columns),
        "values": scanned,
        "matches": sorted(result, key=lambda item: (item["table"], item["column"])),
    }


def _scope(case, assessment, ownership):
    """Validate the case-bound ownership and derive the identifiers to inspect."""
    event_ids, terms = stage_privacy_inbox._case(case)
    saved = stage_privacy_publisher._read_json(assessment)
    if (
        not isinstance(saved, dict)
        or type(saved.get("version")) is not int
        or saved["version"] != 1
        or saved.get("held") is not True
        or saved.get("sensitive") is not True
        or saved.get("case_sha256") != stage_privacy_replacement._digest(case)
        or saved.get("ghost_ownership_sha256") != stage_privacy_replacement._digest(ownership)
        or not isinstance(saved.get("candidates"), list)
    ):
        raise StageError("Ghost assessment does not match the case")
    hints = stage_privacy_publisher._read_json(ownership, stage_privacy_ledger.MAX_LEDGER_BYTES)
    if (
        not isinstance(hints, dict)
        or set(hints) != {"version", "sensitive", "records"}
        or type(hints["version"]) is not int
        or hints["version"] != 1
        or hints["sensitive"] is not True
        or not isinstance(hints["records"], list)
    ):
        raise StageError("Ghost ownership is invalid")
    identifiers, sensitive_ids, owners, tags, claims = set(event_ids), set(event_ids), {}, set(), {}
    missing_id, short_slug = False, False
    for record in hints["records"]:
        if not isinstance(record, dict) or set(record) != {"record_id", "owner_tag", "claims"}:
            raise StageError("Ghost ownership is invalid")
        record_id = wire.identifier(record["record_id"])
        if record["owner_tag"] != autopilot.owner_tag(record_id) or not isinstance(record["claims"], list):
            raise StageError("Ghost ownership is invalid")
        identifiers.update((record_id, record["owner_tag"]))
        tags.add(record["owner_tag"])
        sensitive_ids.add(record_id)
        if len(identifiers) > MAX_IDENTIFIERS:
            raise StageError("Ghost database identifier limit exceeded")
        for claim in record["claims"]:
            if (
                not isinstance(claim, dict)
                or set(claim) != {"path", "ghost_id", "released"}
                or type(claim["released"]) is not bool
            ):
                raise StageError("Ghost ownership is invalid")
            path = public_events.public_path(claim["path"])
            if not 4 <= len(path) <= 256:
                raise StageError("Ghost ownership path cannot be scanned safely")
            identifiers.add(path)
            slug = path.strip("/").split("/")[-1]
            if len(slug) >= 4:
                identifiers.add(slug)
            else:
                short_slug = True
            if claim["ghost_id"] is not None:
                ghost_id = public_events.ghost_post_id(claim["ghost_id"])
                identifiers.add(ghost_id)
                sensitive_ids.add(ghost_id)
                owners.setdefault(ghost_id, set()).add(record_id)
                claims.setdefault(ghost_id, []).append({"path": path, "owner_tag": record["owner_tag"]})
            else:
                missing_id = True
            if len(identifiers) > MAX_IDENTIFIERS:
                raise StageError("Ghost database identifier limit exceeded")
    for candidate in saved["candidates"]:
        if not isinstance(candidate, dict):
            raise StageError("Ghost assessment has invalid candidates")
        ghost_id = public_events.ghost_post_id(candidate.get("post_id"))
        identifiers.add(ghost_id)
        sensitive_ids.add(ghost_id)
        if len(identifiers) > MAX_IDENTIFIERS:
            raise StageError("Ghost database identifier limit exceeded")
    return {
        "terms": terms,
        "identifiers": sorted(identifiers),
        "sensitive_ids": sensitive_ids,
        "post_owners": owners,
        "post_claims": claims,
        "owner_tags": tags,
        "missing_id": missing_id,
        "short_slug": short_slug,
        "assessment": saved,
    }


def assess(backup, case, assessment, ownership, destination):
    backup, case, assessment, ownership, destination = (
        Path(path).absolute() for path in (backup, case, assessment, ownership, destination)
    )
    inputs = (backup, case, assessment, ownership)
    for path in inputs:
        stage_privacy_producer._private_file(path)
    before = {path: stage_privacy_ledger._signature(path) for path in inputs}
    scope = _scope(case, assessment, ownership)
    terms, identifiers, saved = scope["terms"], scope["identifiers"], scope["assessment"]
    for path in inputs:
        stage_privacy_producer._destination(path, destination, terms)
    if any(value.lower() in str(destination).lower() for value in scope["sensitive_ids"]):
        raise StageError("Destination path contains a selected identifier")
    if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
        raise StageError("A Ghost assessment input changed")
    marker = destination.parent / MARKER
    with stage_privacy_publisher._file_lock(destination.parent / LOCK):
        stage_marker = destination.parent / STAGE_MARKER
        if stage_marker.exists() or stage_marker.is_symlink():
            raise StageError("An interrupted Ghost staging workspace needs cleanup")

        def inspect(mysql, ghost):
            restore_ghost_backup._command(["docker", "stop", "--time", "60", ghost], timeout=120)
            for _ in _query(mysql, "SET GLOBAL event_scheduler=OFF"):
                raise StageError("Unexpected event scheduler response")
            return _scan(mysql, terms, identifiers)

        backup_digest = stage_privacy_replacement._digest(backup)
        result = restore_ghost_backup.restore(
            backup, marker, destination.parent, allowed_root=destination.parent, inspect=inspect
        )
        if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
            raise StageError("A Ghost assessment input changed")
        report = {
            "version": 1,
            "held": True,
            "sensitive": True,
            "case_sha256": stage_privacy_replacement._digest(case),
            "assessment_sha256": stage_privacy_replacement._digest(assessment),
            "ghost_ownership_sha256": stage_privacy_replacement._digest(ownership),
            "ghost_backup_sha256": backup_digest,
            "database": result["inspection"],
        }
        if (
            report["case_sha256"] != saved["case_sha256"]
            or report["ghost_ownership_sha256"] != saved["ghost_ownership_sha256"]
            or any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items())
        ):
            raise StageError("A Ghost assessment input changed")
        with tempfile.TemporaryDirectory(
            prefix=".privacy-ghost-database-", dir=destination.parent
        ) as temporary:
            output = Path(temporary) / "held"
            output.mkdir(mode=0o700)
            public_events.write_json_atomic(output / "assessment.json", report, private=True)
            if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
                raise StageError("A Ghost assessment input changed")
            stage_privacy_replacement._publish_directory(output, destination)
    return {
        "held": True,
        "columns": report["database"]["columns"],
        "values": report["database"]["values"],
        "matching_columns": len(report["database"]["matches"]),
    }


def cleanup_stage(parent):
    """Remove only the private staging workspace named by its validated marker."""
    marker = Path(parent) / STAGE_MARKER
    if not marker.exists() and not marker.is_symlink():
        return False
    _, work = restore_ghost_backup._checked_marker(marker, parent)
    if work.exists() or work.is_symlink():
        if work.is_symlink() or not work.is_dir():
            raise StageError("Invalid Ghost staging workspace")
        shutil.rmtree(work)
        restore_ghost_backup.jobs.sync_directory(work.parent)
    marker.unlink()
    restore_ghost_backup.jobs.sync_directory(marker.parent)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    scan = commands.add_parser("assess")
    for name in ("backup", "case", "assessment", "ownership", "destination"):
        scan.add_argument("--" + name, type=Path, required=True)
    cleanup = commands.add_parser("cleanup")
    cleanup.add_argument("--parent", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "assess":
        print(
            json.dumps(
                assess(args.backup, args.case, args.assessment, args.ownership, args.destination),
                sort_keys=True,
            )
        )
    else:
        parent = args.parent.absolute()
        stage_privacy_publisher._private_directory(parent)
        with stage_privacy_publisher._file_lock(parent / LOCK):
            removed = restore_ghost_backup.cleanup(parent / MARKER, parent)
            removed_stage = cleanup_stage(parent)
        print(json.dumps({"cleaned": removed or removed_stage}))


if __name__ == "__main__":
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        main()
    except (OSError, ValueError, subprocess.SubprocessError, RecursionError) as error:
        print(f"Ghost database assessment failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
