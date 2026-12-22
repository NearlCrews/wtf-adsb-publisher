#!/usr/bin/env python3
"""Compact a stopped engine feed after verifying every configured inbox checkpoint."""

import argparse
import hashlib
import json
import os
import sqlite3
from contextlib import ExitStack, closing
from pathlib import Path

from wtf_adsb_engine import wire
from wtf_adsb_engine.runtime import state_lock
from wtf_adsb_engine.storage import Store

from wtf_adsb_publisher import checkpoint, ingest

SCHEMA = "wtf-adsb.local-retention"


def _read_manifest(feed):
    return wire.validate_manifest(wire.loads(wire.read_file(feed, "manifest.json")))


def _locked(state_directory, feed, output, consumers):
    """Lock every known writer and verify its durable identity and progress."""
    stack = ExitStack()
    try:
        state_directory = Path(state_directory)
        database = state_directory / "engine.sqlite3"
        if database.is_symlink() or not database.is_file():
            raise ValueError("Engine state is missing")
        stack.enter_context(state_lock(state_directory))
        if any(Path(inbox).is_symlink() for inbox, _ in consumers):
            raise ValueError("Consumer inbox cannot be a symbolic link")
        paths = [Path(inbox).resolve() for inbox, _ in consumers]
        if not paths or len(paths) != len(set(paths)):
            raise ValueError("Every consumer inbox must be named once")
        if any(not path.is_file() for path in paths):
            raise ValueError("A consumer inbox is missing")
        for path in sorted(paths):
            stack.enter_context(ingest.inbox_lock(path))
        manifest = _read_manifest(feed)
        engine = Store.inspect(database)
        if any(engine[key] != manifest[key] for key in ("stream_id", "generation")):
            raise ValueError("Engine and feed identities differ")
        delivery = [item for item in engine["outputs"] if item["name"] == output]
        if (
            len(delivery) != 1
            or delivery[0]["status"] != "ready"
            or delivery[0]["cursor"] != manifest["head_sequence"]
            or engine["head_sequence"] < manifest["head_sequence"]
        ):
            raise ValueError("Engine output is not ready or its cursor differs from the feed head")
        cursors = []
        for inbox, directory in consumers:
            saved = checkpoint.inspect(directory, feed)
            uri = Path(inbox).resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db:
                row = db.execute(
                    "SELECT stream_id,generation,cursor,health,synthetic FROM feed_stream WHERE singleton=1"
                ).fetchone()
                if (
                    row is None
                    or row[:2] != (saved["stream_id"], saved["generation"])
                    or type(row[2]) is not int
                    or not saved["cursor"] <= row[2] <= manifest["head_sequence"]
                    or row[4] != int(saved["synthetic"])
                ):
                    raise ValueError("Consumer is behind its checkpoint or belongs to another stream")
                health = wire.validate_health(json.loads(row[3]))
                if not health["ready"] or not health["complete"]:
                    raise ValueError("Consumer is not ready")
                if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise ValueError("Consumer database integrity check failed")
                for entry in manifest["batches"]:
                    if entry["sequence_end"] <= saved["cursor"]:
                        known = db.execute(
                            "SELECT sha256 FROM feed_batches WHERE path=?",
                            (entry["path"],),
                        ).fetchone()
                        if known is None or known[0] != entry["sha256"]:
                            raise ValueError("Consumer inventory differs from the feed")
            cursors.append(saved["cursor"])
        return stack, manifest, min(cursors)
    except BaseException:
        stack.close()
        raise


def _verify_batch(feed, entry):
    data = wire.read_file(feed, entry["path"])
    if len(data) != entry["bytes"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise ValueError("A retired batch is missing or changed")


def _remove_batch(feed, entry):
    (Path(feed) / entry["path"]).unlink()


def _write_receipt(path, receipt):
    data = wire.canonical(receipt) + b"\n"
    if len(data) > wire.MAX_BYTES:
        raise ValueError("Retention receipt exceeds the size limit")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.stat().st_mode & 0o077:
        raise ValueError("Retention receipts require a private directory")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _cleanup(feed, manifest, receipt):
    if any(receipt[key] != manifest[key] for key in ("stream_id", "generation")):
        raise ValueError("Retention receipt belongs to another stream")
    if str(Path(feed).resolve()) != receipt["feed"] or manifest["first_sequence"] < receipt["first_after"]:
        raise ValueError("Retention receipt has not been committed to this feed")
    entries = receipt["removed"]
    prefix = {
        **manifest,
        "first_sequence": receipt["first_before"],
        "head_sequence": receipt["first_after"] - 1,
        "batches": entries,
    }
    wire.validate_manifest(prefix)
    retained_paths = {entry["path"] for entry in manifest["batches"]}
    if any(entry["path"] in retained_paths for entry in entries):
        raise ValueError("Retention receipt names a batch still in the manifest")
    for entry in entries:
        path = Path(feed) / entry["path"]
        if path.exists() or path.is_symlink():
            _verify_batch(feed, entry)
            _remove_batch(feed, entry)
    directory = os.open(Path(feed) / "batches", os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def compact(state_directory, feed, output, consumers, *, keep, receipt_path):
    """Compact a verified prefix. The receipt permits safe cleanup after interruption."""
    if type(keep) is not int or keep < 1:
        raise ValueError("At least one batch must remain in the feed")
    receipt_path = Path(receipt_path)
    if receipt_path.exists() or receipt_path.is_symlink():
        raise ValueError("Retention receipt already exists")
    stack, manifest, cursor = _locked(state_directory, feed, output, consumers)
    with stack:
        candidates = manifest["batches"][:-keep]
        removed = [entry for entry in candidates if entry["sequence_end"] <= cursor]
        if not removed:
            return {"removed": 0, "first_sequence": manifest["first_sequence"]}
        for entry in removed:
            _verify_batch(feed, entry)
        first_after = removed[-1]["sequence_end"] + 1
        receipt = {
            "schema": SCHEMA,
            "version": 1,
            "feed": str(Path(feed).resolve()),
            "stream_id": manifest["stream_id"],
            "generation": manifest["generation"],
            "first_before": manifest["first_sequence"],
            "first_after": first_after,
            "removed": removed,
        }
        _write_receipt(receipt_path, receipt)
        retained = {
            **manifest,
            "first_sequence": first_after,
            "batches": manifest["batches"][len(removed) :],
        }
        wire.validate_manifest(retained)
        wire.atomic_bytes(Path(feed) / "manifest.json", wire.canonical(retained) + b"\n")
        _cleanup(feed, retained, receipt)
        return {"removed": len(removed), "first_sequence": first_after}


def resume(state_directory, feed, output, consumers, *, receipt_path):
    """Resume deleting a committed prefix after an interrupted compaction."""
    receipt_path = Path(receipt_path)
    receipt = wire.loads(wire.read_file(receipt_path.parent, receipt_path.name))
    wire.keys(
        receipt,
        (
            "schema",
            "version",
            "feed",
            "stream_id",
            "generation",
            "first_before",
            "first_after",
            "removed",
        ),
    )
    if receipt["schema"] != SCHEMA or type(receipt["version"]) is not int or receipt["version"] != 1:
        raise ValueError("Unsupported retention receipt")
    stack, manifest, cursor = _locked(state_directory, feed, output, consumers)
    with stack:
        if cursor < receipt["first_after"] - 1:
            raise ValueError("A consumer checkpoint is behind the retired prefix")
        _cleanup(feed, manifest, receipt)
        return {"cleaned": True, "first_sequence": manifest["first_sequence"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-directory", required=True, type=Path)
    parser.add_argument("--feed", required=True, type=Path)
    parser.add_argument("--output-name", required=True)
    parser.add_argument(
        "--consumer",
        required=True,
        action="append",
        nargs=2,
        metavar=("INBOX", "CHECKPOINT"),
    )
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--keep", type=int, default=5000)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    options = (args.state_directory, args.feed, args.output_name, args.consumer)
    result = (
        resume(*options, receipt_path=args.receipt)
        if args.resume
        else compact(*options, keep=args.keep, receipt_path=args.receipt)
    )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
