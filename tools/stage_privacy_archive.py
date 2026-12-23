#!/usr/bin/env python3
"""Stage a held saved-writing journal for a whole-address privacy case.

This does not replace the archive, remove its original, or complete erasure.
"""

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from wtf_adsb_publisher import wire

if __package__:
    from . import (
        privacy_inventory,
        stage_privacy_inbox,
        stage_privacy_journal,
        stage_privacy_producer,
        stage_privacy_replacement,
    )
else:
    import privacy_inventory
    import stage_privacy_inbox
    import stage_privacy_journal
    import stage_privacy_producer
    import stage_privacy_replacement

StageError = stage_privacy_inbox.StageError


def _check_source(archive):
    stage_privacy_producer._private_file(archive)
    if archive.stat().st_nlink != 1:
        raise StageError("Viewer archive must not have hard links")
    stage_privacy_producer._check_sidecars(archive)
    with archive.open("rb") as source:
        header = source.read(20)
    if not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x01\x01":
        raise StageError("Viewer archive must use the SQLite delete journal mode")


def _schema(db, *, held=False):
    """Accept the current journal or the older saved-writing schema exactly."""
    columns = [row[1] for row in db.execute('PRAGMA table_info("daily")')]
    speed = (
        db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='day_speed_samples'").fetchone()
        is not None
    )
    current = stage_privacy_journal.JOURNAL["daily"].split()
    legacy = ["day", "hex", "typecode"]
    if columns == current and speed:
        expected = stage_privacy_journal.JOURNAL
        optional = stage_privacy_journal.OPTIONAL
    elif columns == legacy and not speed:
        expected = {**stage_privacy_journal.JOURNAL, "daily": " ".join(legacy)}
        optional = stage_privacy_journal.OPTIONAL | {"day_speed_samples"}
    else:
        raise StageError("Saved-writing archive schema is not supported")
    return stage_privacy_journal._schema(db, expected, optional, held=held)


def stage(archive, destination, event_ids, terms, addresses, pipeline, detector):
    archive, destination = (Path(path).absolute() for path in (archive, destination))
    if not isinstance(event_ids, list) or not 1 <= len(event_ids) <= 1000:
        raise StageError("Privacy case requires event IDs")
    ids = [wire.identifier(value) for value in event_ids]
    if len(set(ids)) != len(ids):
        raise StageError("Privacy case has duplicate event IDs")
    if (
        not isinstance(addresses, list)
        or not 1 <= len(addresses) <= 50
        or any(
            not isinstance(value, str) or not stage_privacy_journal.ADDRESS.fullmatch(value)
            for value in addresses
        )
        or len(set(addresses)) != len(addresses)
    ):
        raise StageError("Invalid address scope")
    if any(
        not isinstance(value, str) or not stage_privacy_journal.INSTANCE.fullmatch(value)
        for value in (pipeline, detector)
    ):
        raise StageError("Invalid pipeline or detector instance")
    privacy_inventory._patterns(terms)
    _check_source(archive)
    stage_privacy_producer._destination(archive, destination, terms)
    patterns = privacy_inventory._patterns(addresses)
    if privacy_inventory._named_matches(str(destination), patterns) or any(
        item in str(destination).lower() for item in ids + addresses
    ):
        raise StageError("Destination path contains a case identifier")
    before = stage_privacy_replacement._identity(archive)
    with closing(sqlite3.connect(archive.as_uri() + "?mode=ro&immutable=1", uri=True)) as source:
        source.execute("PRAGMA trusted_schema=OFF")
        source.execute("BEGIN")
        size = (
            source.execute("PRAGMA page_count").fetchone()[0]
            * source.execute("PRAGMA page_size").fetchone()[0]
        )
        if size > stage_privacy_journal.MAX_DATABASE or source.execute("PRAGMA quick_check").fetchall() != [
            ("ok",)
        ]:
            raise StageError("Archive is too large or failed integrity verification")
        _schema(source)
        if shutil.disk_usage(destination.parent).free < 3 * size + 1024**3:
            raise StageError("Insufficient space for private staging")
        with tempfile.TemporaryDirectory(prefix=".privacy-archive-", dir=destination.parent) as temporary:
            root = Path(temporary)
            work = root / "archive-work.sqlite3"
            output = root / "held"
            output.mkdir(mode=0o700)
            stage_privacy_journal._backup(source, work)
            source_digest = stage_privacy_replacement._digest(work)
            with closing(sqlite3.connect(work)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA secure_delete=ON")
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute("BEGIN IMMEDIATE")
                tables = _schema(db)
                removed = stage_privacy_journal._remove_journal(db, addresses, tables, require_selected=False)
                db.execute("CREATE TABLE privacy_staging(held INTEGER NOT NULL CHECK(held=1))")
                db.execute("INSERT INTO privacy_staging VALUES (1)")
                db.commit()
                db.execute("VACUUM INTO ?", (str(output / "archive.sqlite3"),))
            staged = output / "archive.sqlite3"
            staged.chmod(0o600)
            stage_privacy_producer._check_sidecars(staged)
            with closing(sqlite3.connect(staged.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise StageError("Staged archive failed integrity verification")
                _schema(db, held=True)
                if db.execute("SELECT held FROM privacy_staging").fetchall() != [(1,)]:
                    raise StageError("Staged archive is not held")
            receipt = {
                "version": 1,
                "held": True,
                "case_scope_sha256": stage_privacy_journal._case_digest(
                    ids, terms, addresses, pipeline, detector
                ),
                "source_archive_snapshot_sha256": source_digest,
                "archive_sha256": stage_privacy_replacement._digest(staged),
                "addresses": len(addresses),
                "archive_events_removed": removed,
            }
            wire.atomic_bytes(output / "receipt.json", wire.canonical(receipt) + b"\n")
            for scan in (terms, addresses):
                report = privacy_inventory.inventory([output], scan)
                if report["matches"] or report["unresolved"]:
                    raise StageError("A staged artifact contains a case term or unresolved content")
            for path in (staged, output / "receipt.json"):
                stage_privacy_replacement._scan_ids(path, ids)
                with path.open("rb") as stream:
                    os.fsync(stream.fileno())
            _check_source(archive)
            if stage_privacy_replacement._identity(archive) != before:
                raise StageError("Source archive changed during staging")
            stage_privacy_replacement._publish_directory(output, destination)
    return {"addresses": len(addresses), "archive_events_removed": removed, "held": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("archive", "destination", "case", "scope"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--pipeline", required=True)
    parser.add_argument("--detector", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    ids, terms = stage_privacy_inbox._case(args.case)
    addresses = stage_privacy_journal._scope(args.scope)
    print(
        json.dumps(
            stage(args.archive, args.destination, ids, terms, addresses, args.pipeline, args.detector),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, sqlite3.Error, TimeoutError) as error:
        print(f"Privacy archive staging failed ({type(error).__name__})", file=sys.stderr)
        sys.exit(1)
