#!/usr/bin/env python3
"""Capture and rehearse an offline engine, feed, and publisher state bundle."""

import argparse
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from wtf_adsb_engine.storage import Store

from tools import compact_local_feed
from wtf_adsb_publisher import checkpoint, cli, public_events, wire

SCHEMA = "wtf-adsb.offline-local-backup"


@contextmanager
def _inspectable_database(path):
    """Keep SQLite from creating or changing sidecars inside a saved bundle."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("Backup database is missing or invalid")
    sidecars = [Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")]
    if any(item.is_symlink() for item in sidecars):
        raise ValueError("Backup database has a symbolic-link sidecar")
    if any(item.exists() and not item.is_file() for item in sidecars):
        raise ValueError("Backup database has an invalid sidecar")
    # A shared-memory index or an empty WAL contains no committed pages.
    if all(not sidecars[index].exists() or sidecars[index].stat().st_size == 0 for index in (0, 2)):
        yield path, True
        return
    with tempfile.TemporaryDirectory(prefix="wtf-adsb-backup-check-") as temporary:
        target = Path(temporary) / path.name
        shutil.copy2(path, target)
        for sidecar in sidecars:
            if sidecar.exists():
                shutil.copy2(sidecar, Path(str(target) + sidecar.name[len(path.name) :]))
        yield target, False


class _ImmutableStore(Store):
    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.row_factory = sqlite3.Row
            yield db


def _engine_state(path):
    with _inspectable_database(path) as (database, immutable):
        _quick_check(database, immutable)
        if immutable:
            store = _ImmutableStore.__new__(_ImmutableStore)
            store.path = database
            return store.state()
        return Store.inspect(database)


def _quick_check(path, immutable):
    options = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    with closing(sqlite3.connect(path.resolve().as_uri() + options, uri=True)) as db:
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Backup database integrity check failed")


def _relative_inbox(publisher, inbox):
    publisher, inbox = Path(publisher).resolve(), Path(inbox).resolve()
    if inbox == publisher or not inbox.is_relative_to(publisher):
        raise ValueError("Inbox must be inside publisher state")
    return inbox.relative_to(publisher).as_posix()


def _check_bundle(directory, inbox, output):
    directory = Path(directory)
    feed = directory / "feed"
    manifest = compact_local_feed._read_manifest(feed)
    engine = _engine_state(directory / "engine" / "engine.sqlite3")
    if any(engine[key] != manifest[key] for key in ("stream_id", "generation")):
        raise ValueError("Backup engine and feed identities differ")
    deliveries = [item for item in engine["outputs"] if item["name"] == output]
    if (
        len(deliveries) != 1
        or deliveries[0]["status"] != "ready"
        or deliveries[0]["cursor"] != manifest["head_sequence"]
        or engine["head_sequence"] < manifest["head_sequence"]
    ):
        raise ValueError("Backup engine and feed are not synchronized")
    for entry in manifest["batches"]:
        compact_local_feed._verify_batch(feed, entry)
    saved = checkpoint.inspect(directory / "checkpoint", feed)
    with _inspectable_database(directory / "publisher" / inbox) as (database, immutable):
        options = "?mode=ro&immutable=1" if immutable else "?mode=ro"
        with closing(sqlite3.connect(database.resolve().as_uri() + options, uri=True)) as db:
            state = checkpoint._state(db)
            checkpoint._feed(feed, state, db)
    for tree in (directory / "engine", directory / "publisher"):
        for database in tree.rglob("*"):
            if database.suffix in {".sqlite", ".sqlite3", ".db"} and database.is_file():
                if database in {directory / "engine/engine.sqlite3", directory / "publisher" / inbox}:
                    continue
                with _inspectable_database(database) as (path, immutable):
                    _quick_check(path, immutable)
    if state != {key: saved[key] for key in state}:
        raise ValueError("Publisher inbox differs from its checkpoint")
    ledger = public_events.read_json(directory / "publisher" / "ledger.json")
    public_events._validate_ledger(ledger)
    return {
        "stream_id": saved["stream_id"],
        "generation": saved["generation"],
        "cursor": saved["cursor"],
        "feed_head": manifest["head_sequence"],
        "engine_head": engine["head_sequence"],
    }


def capture(engine, feed, publisher, inbox, saved_checkpoint, extras, destination, *, output):
    """Copy stopped state; callers must independently fence every publisher and site writer."""
    engine, feed, publisher, inbox = map(Path, (engine, feed, publisher, inbox))
    destination = Path(destination)
    relative_inbox = _relative_inbox(publisher, inbox)
    sources = {"engine": engine, "feed": feed, "publisher": publisher, "checkpoint": Path(saved_checkpoint)}
    for name, path in extras.items():
        if not name.isidentifier() or name in sources:
            raise ValueError("Invalid extra backup directory name")
        sources[name] = Path(path)
    resolved = [path.resolve() for path in sources.values()]
    target = destination.resolve()
    if destination.is_symlink() or any(
        target == path or target in path.parents or path in target.parents for path in resolved
    ):
        raise ValueError("Backup destination must be separate from its sources")
    stack, _, _ = compact_local_feed._locked(engine, feed, output, [(inbox, saved_checkpoint)])
    with stack:
        destination.mkdir(mode=0o700)
        inventories = {}
        for name, path in sources.items():
            inventories[name] = cli.copy_private_tree(path, destination / name)
        state = _check_bundle(destination, relative_inbox, output)
        receipt = {
            "schema": SCHEMA,
            "version": 1,
            "inbox": relative_inbox,
            "output": output,
            "state": state,
            "trees": inventories,
        }
        wire.atomic_bytes(destination / "backup.json", wire.canonical(receipt) + b"\n")
        checkpoint._sync(destination.parent)
        return state


def inspect(directory):
    """Check a trusted local bundle's full tree inventory and cross-project state."""
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Backup must be a real directory")
    receipt = wire.loads(wire.read_file(directory, "backup.json", maximum=64 * 1024 * 1024))
    if (
        not isinstance(receipt, dict)
        or set(receipt) != {"schema", "version", "inbox", "output", "state", "trees"}
        or receipt["schema"] != SCHEMA
        or type(receipt["version"]) is not int
        or receipt["version"] != 1
        or not isinstance(receipt["trees"], dict)
        or not {"engine", "feed", "publisher", "checkpoint"} <= receipt["trees"].keys()
    ):
        raise ValueError("Invalid local backup receipt")
    inbox = Path(receipt["inbox"])
    if inbox.is_absolute() or ".." in inbox.parts or not inbox.parts:
        raise ValueError("Invalid inbox path in backup receipt")
    if {entry.name for entry in directory.iterdir()} != {*receipt["trees"], "backup.json"}:
        raise ValueError("Backup has missing or unexpected files")
    for name, inventory in receipt["trees"].items():
        if (
            not isinstance(name, str)
            or not name.isidentifier()
            or cli.state_manifest(directory / name) != inventory
        ):
            raise ValueError("Backup tree differs from its receipt")
    state = _check_bundle(directory, str(inbox), receipt["output"])
    if state != receipt["state"]:
        raise ValueError("Backup state differs from its receipt")
    return state


def restore(directory, destination):
    """Rehearse restoration into a new private directory, never over live state."""
    expected = inspect(directory)
    cli.copy_private_tree(directory, destination)
    if inspect(destination) != expected:
        raise ValueError("Restored state differs from the backup")
    return expected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("capture")
    for name in ("engine", "feed", "publisher", "inbox", "checkpoint", "destination"):
        create.add_argument("--" + name, type=Path, required=True)
    create.add_argument("--output-name", required=True)
    create.add_argument("--extra", action="append", default=[], nargs=2, metavar=("NAME", "DIRECTORY"))
    for name in ("inspect", "restore"):
        command = commands.add_parser(name)
        command.add_argument("directory", type=Path)
        if name == "restore":
            command.add_argument("destination", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "capture":
        extras = dict(args.extra)
        if len(extras) != len(args.extra):
            parser.error("Extra directory names must be unique")
        result = capture(
            args.engine,
            args.feed,
            args.publisher,
            args.inbox,
            args.checkpoint,
            extras,
            args.destination,
            output=args.output_name,
        )
    elif args.command == "inspect":
        result = inspect(args.directory)
    else:
        result = restore(args.directory, args.destination)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
