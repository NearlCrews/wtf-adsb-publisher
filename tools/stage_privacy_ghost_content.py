#!/usr/bin/env python3
"""Stage a held Ghost content copy for an explicitly scoped privacy case.

This does not change the live site or remove any backup or external copy.
"""

import argparse
import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
from pathlib import Path, PurePosixPath

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import assess_privacy_ghost_database as database
from tools import (
    privacy_inventory,
    restore_ghost_backup,
    stage_privacy_ghost_database,
    stage_privacy_ledger,
    stage_privacy_producer,
    stage_privacy_publisher,
    stage_privacy_replacement,
    website_backup,
)
from wtf_adsb_publisher import public_events

StageError = database.StageError
MAX_SELECTION = 1000
MAX_SELECTION_BYTES = 256 * 1024
ALLOWED_ROOTS = {"images", "files", "media"}
ALLOWED_LINKS = {
    "themes/source": "/var/lib/ghost/current/content/themes/source",
    "themes/casper": "/var/lib/ghost/current/content/themes/casper",
}


def _selection(path, expected):
    value = stage_privacy_publisher._read_json(path, MAX_SELECTION_BYTES)
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "case_sha256", "ghost_backup_sha256", "staged_sql_sha256", "files"}
        or type(value["version"]) is not int
        or value["version"] != 1
        or any(value[key] != digest for key, digest in expected.items())
        or not isinstance(value["files"], list)
        or len(value["files"]) > MAX_SELECTION
    ):
        raise StageError("Ghost content selection does not match the staged case")
    paths = []
    for name in value["files"]:
        if not isinstance(name, str) or not name or len(name) > 256 or len(name.encode("utf-8")) > 1024:
            raise StageError("Invalid selected Ghost content path")
        path = PurePosixPath(name)
        if (
            name.startswith("/")
            or "!" in name
            or any(ord(char) < 32 or ord(char) == 127 for char in name)
            or any(part in {".", ".."} for part in name.split("/"))
            or str(path) != name
            or len(path.parts) < 2
            or path.parts[0] not in ALLOWED_ROOTS
            or len(path.name) < 4
        ):
            raise StageError("Invalid selected Ghost content path")
        paths.append(name)
    if len(set(paths)) != len(paths):
        raise StageError("Duplicate Ghost content selection")
    return paths


def _patterns(scope):
    patterns = privacy_inventory._patterns(scope["terms"])
    identifiers = scope["identifiers"]
    for offset in range(0, len(identifiers), 50):
        patterns.extend(privacy_inventory._patterns(identifiers[offset : offset + 50]))
    return patterns


def _check_space(backup, sql, parent):
    total, entries = 0, 0
    with tarfile.open(backup, "r:") as bundle:
        with tarfile.open(fileobj=bundle.extractfile("content.tar.gz"), mode="r:gz") as content:
            for index, member in enumerate(content):
                if index >= website_backup.MAX_FILES or member.size < 0:
                    raise StageError("Ghost content exceeds its inventory limit")
                entries += 1
                if member.isfile():
                    total += member.size
                    if total > website_backup.MAX_GHOST_UNCOMPRESSED_BYTES:
                        raise StageError("Ghost content exceeds its size limit")
    required = 4 * total + entries * 16 * 1024 + 2 * (backup.stat().st_size + sql.stat().st_size)
    if shutil.disk_usage(parent).free < required + stage_privacy_ghost_database.MIN_FREE_BYTES:
        raise StageError("Insufficient space for Ghost content staging")


def _scan_content(root, patterns, forbidden_digests=frozenset()):
    report = {"matches": {}, "unresolved": []}
    budget, count = [0], 0

    def walk_error(_error):
        raise StageError("Ghost content directory could not be scanned")

    for parent, directories, files in os.walk(root, followlinks=False, onerror=walk_error):
        for name in sorted(directories + files):
            path = Path(parent) / name
            relative = path.relative_to(root).as_posix()
            count += 1
            if count > website_backup.MAX_FILES or "!" in relative:
                raise StageError("Ghost content inventory is ambiguous or too large")
            info = path.lstat()
            privacy_inventory._record(report, relative, privacy_inventory._named_matches(relative, patterns))
            if stat.S_ISLNK(info.st_mode):
                if ALLOWED_LINKS.get(relative) != os.readlink(path):
                    raise StageError("Ghost content has an unsupported symbolic link")
            elif stat.S_ISREG(info.st_mode):
                descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(descriptor, "rb") as stream:
                    before = os.fstat(stream.fileno())
                    if not stat.S_ISREG(before.st_mode):
                        raise StageError("Ghost content changed while scanning")
                    privacy_inventory._scan(relative, stream, patterns, report, budget)
                    if forbidden_digests:
                        stream.seek(0)
                        if hashlib.file_digest(stream, "sha256").digest() in forbidden_digests:
                            raise StageError("Remaining Ghost content duplicates a selected file")
                    after = os.fstat(stream.fileno())
                    if any(
                        getattr(before, field) != getattr(after, field)
                        for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
                    ):
                        raise StageError("Ghost content changed while scanning")
            elif not stat.S_ISDIR(info.st_mode):
                raise StageError("Ghost content has an unsupported entry")
    if report["matches"] or report["unresolved"]:
        raise StageError("Remaining Ghost content has case references or unresolved entries")
    return count


def _remove_content(root, selected):
    digests = set()
    for name in selected:
        path = root.joinpath(*PurePosixPath(name).parts)
        if any(parent.is_symlink() for parent in (path, *path.parents) if parent != root.parent):
            raise StageError("Selected Ghost content crosses a symbolic link")
        if not path.is_file() or not stat.S_ISREG(path.lstat().st_mode):
            raise StageError("Selected Ghost content file is missing or invalid")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise StageError("Selected Ghost content file changed")
            digests.add(hashlib.file_digest(stream, "sha256").digest())
            after = os.fstat(stream.fileno())
            if any(
                getattr(before, field) != getattr(after, field)
                for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
            ):
                raise StageError("Selected Ghost content file changed")
        path.unlink()
    # Remove now-empty directories left by removed files, without removing the
    # standard top-level content directories.
    for name in selected:
        parent = root.joinpath(*PurePosixPath(name).parts).parent
        while parent != root and parent.parent != root:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    return digests


def stage(backup, case, assessment, ownership, held_database, selection, destination):
    backup, case, assessment, ownership, held_database, selection, destination = (
        Path(value).absolute()
        for value in (backup, case, assessment, ownership, held_database, selection, destination)
    )
    stage_privacy_publisher._private_directory(held_database)
    if {item.name for item in held_database.iterdir()} != {"ghost.sql.gz", "receipt.json"}:
        raise StageError("Invalid held Ghost database directory")
    sql, receipt_path = held_database / "ghost.sql.gz", held_database / "receipt.json"
    inputs = (backup, case, assessment, ownership, sql, receipt_path, selection)
    for path in inputs:
        stage_privacy_producer._private_file(path)
    before = {path: stage_privacy_ledger._signature(path) for path in inputs}
    if len({signature[:2] for signature in before.values()}) != len(inputs):
        raise StageError("Ghost content inputs must be distinct")
    scope = database._scope(case, assessment, ownership)
    for path in inputs:
        stage_privacy_producer._destination(path, destination, scope["terms"])
    for offset in range(0, len(scope["identifiers"]), 50):
        if privacy_inventory._named_matches(
            str(destination), privacy_inventory._patterns(scope["identifiers"][offset : offset + 50])
        ):
            raise StageError("Destination contains a selected identifier")
    expected = {
        "case_sha256": stage_privacy_replacement._digest(case),
        "ghost_backup_sha256": stage_privacy_replacement._digest(backup),
        "staged_sql_sha256": stage_privacy_replacement._digest(sql),
    }
    receipt = stage_privacy_publisher._read_json(receipt_path)
    if (
        not isinstance(receipt, dict)
        or type(receipt.get("version")) is not int
        or receipt["version"] != 1
        or receipt.get("held") is not True
        or receipt.get("sensitive") is not True
        or receipt.get("assessment_sha256") != stage_privacy_replacement._digest(assessment)
        or receipt.get("ghost_ownership_sha256") != stage_privacy_replacement._digest(ownership)
        or any(receipt.get(key) != value for key, value in expected.items())
    ):
        raise StageError("Held Ghost database does not match the case and backup")
    selected = _selection(selection, expected)
    website_backup.verify_ghost(backup)
    parent = destination.parent
    _check_space(backup, sql, parent)
    with stage_privacy_publisher._file_lock(parent / database.LOCK):
        workspace = restore_ghost_backup._token_marker(parent / database.STAGE_MARKER, parent)
        try:
            root = Path(workspace["workdir"])
            root.mkdir(mode=0o700)
            content = root / "content"
            content.mkdir(mode=0o700)
            output = root / "held"
            output.mkdir(mode=0o700)
            restore_ghost_backup._extract_content(backup, content)
            removed_digests = _remove_content(content, selected)
            count = _scan_content(content, _patterns(scope), removed_digests)
            content_archive = output / "content.tar.gz"
            with content_archive.open("xb") as raw:
                os.fchmod(raw.fileno(), 0o600)
                with tarfile.open(fileobj=raw, mode="w:gz", dereference=False) as archive:
                    archive.add(content, arcname=".", recursive=True)
                raw.flush()
                os.fsync(raw.fileno())
            rehearsal = root / "rehearsal.tar"
            stage_privacy_ghost_database._rehearsal_archive(
                backup, sql, rehearsal, content_override=content_archive
            )

            def inspect(mysql, ghost):
                restore_ghost_backup._command(["docker", "stop", "--time", "60", ghost], timeout=120)
                # Filenames also catch Ghost's resized image URLs, which insert
                # a size component between images/ and the original path. A
                # shared filename conservatively stops staging for review.
                references = set(selected) | {PurePosixPath(name).name for name in selected}
                scan = database._scan(mysql, scope["terms"], sorted(set(scope["identifiers"]) | references))
                if scan["matches"]:
                    raise StageError("Ghost database still refers to the case or selected content")
                return {"columns": scan["columns"], "values": scan["values"]}

            result = restore_ghost_backup.restore(
                rehearsal, parent / database.MARKER, parent, allowed_root=parent, inspect=inspect
            )
            if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
                raise StageError("A Ghost content staging input changed")
            report = {
                "version": 1,
                "held": True,
                "sensitive": True,
                **expected,
                "assessment_sha256": stage_privacy_replacement._digest(assessment),
                "ghost_ownership_sha256": stage_privacy_replacement._digest(ownership),
                "database_receipt_sha256": stage_privacy_replacement._digest(receipt_path),
                "selection_sha256": stage_privacy_replacement._digest(selection),
                "content_sha256": stage_privacy_replacement._digest(content_archive),
                "files_removed": len(selected),
                "entries_scanned": count,
                "restored_scan": result["inspection"],
            }
            public_events.write_json_atomic(output / "receipt.json", report, private=True)
            if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
                raise StageError("A Ghost content staging input changed")
            stage_privacy_replacement._publish_directory(output, destination)
        finally:
            database.cleanup_stage(parent)
    return {"held": True, "files_removed": len(selected), "entries_scanned": count}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("backup", "case", "assessment", "ownership", "held-database", "selection", "destination"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    print(
        json.dumps(
            stage(
                args.backup,
                args.case,
                args.assessment,
                args.ownership,
                args.held_database,
                args.selection,
                args.destination,
            ),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        main()
    except (
        OSError,
        ValueError,
        KeyError,
        tarfile.TarError,
        subprocess.SubprocessError,
        RecursionError,
    ) as error:
        print(f"Ghost content staging failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
