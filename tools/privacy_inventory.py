#!/usr/bin/env python3
"""Inventory literal privacy terms in explicitly supplied private copies.

This is a discovery aid, not an erasure tool or proof that all copies are gone.
"""

import argparse
import gzip
import json
import os
import stat
import sys
import tarfile
import tempfile
import zipfile
import zlib
from pathlib import Path

CHUNK = 1024 * 1024
MAX_EXPANDED = 20 * 1024**3
MAX_DEPTH = 5
MAX_ARCHIVE_ENTRIES = 100_000


def _patterns(terms):
    if (
        not isinstance(terms, list)
        or not 1 <= len(terms) <= 50
        or any(
            not isinstance(term, str) or not 4 <= len(term) <= 256 or any(ord(char) < 32 for char in term)
            for term in terms
        )
    ):
        raise ValueError("Privacy terms must be a nonempty bounded list of literal strings")
    return [
        {term.encode(encoding).lower() for encoding in ("utf-8", "utf-16le", "utf-16be")} for term in terms
    ]


def _matches(stream, patterns):
    longest = max(len(value) for variants in patterns for value in variants)
    overlap, found = b"", set()
    while chunk := stream.read(CHUNK):
        sample = overlap + chunk.lower()
        found.update(
            index for index, variants in enumerate(patterns) if any(value in sample for value in variants)
        )
        overlap = sample[-(longest - 1) :]
    return found


def _named_matches(name, patterns):
    data = name.encode("utf-8", errors="replace").lower()
    return {index for index, variants in enumerate(patterns) if any(value in data for value in variants)}


def _record(report, name, indices):
    if indices:
        report["matches"].setdefault(name, set()).update(index + 1 for index in indices)


def _expanded(source, budget):
    # Anonymous temporary files avoid leaving expanded private evidence on disk.
    copy = tempfile.TemporaryFile(mode="w+b", dir="/var/tmp")
    try:
        while chunk := source.read(CHUNK):
            budget[0] += len(chunk)
            if budget[0] > MAX_EXPANDED:
                raise ValueError("Expanded archive limit reached")
            copy.write(chunk)
        copy.seek(0)
        return copy
    except BaseException:
        copy.close()
        raise


def _scan(name, stream, patterns, report, budget, depth=0):
    stream.seek(0)
    _record(report, name, _named_matches(name, patterns) | _matches(stream, patterns))
    lower = name.lower()
    if lower.endswith((".7z", ".bz2", ".rar", ".xz", ".zst")):
        report["unresolved"].append({"path": name, "reason": "unsupported archive format"})
        return
    if not lower.endswith((".gz", ".tgz", ".tar", ".zip")):
        return
    if depth >= MAX_DEPTH:
        report["unresolved"].append({"path": name, "reason": "archive nesting limit"})
        return
    stream.seek(0)
    try:
        if lower.endswith((".gz", ".tgz")):
            with gzip.GzipFile(fileobj=stream) as compressed, _expanded(compressed, budget) as inner:
                child = name[:-4] + ".tar" if lower.endswith(".tgz") else name[:-3]
                _scan(child, inner, patterns, report, budget, depth + 1)
        elif lower.endswith(".tar"):
            with tarfile.open(fileobj=stream, mode="r:") as archive:
                for index, member in enumerate(archive):
                    if index >= MAX_ARCHIVE_ENTRIES:
                        raise ValueError("Archive entry limit reached")
                    child = name + "!" + member.name
                    _record(report, child, _named_matches(member.name, patterns))
                    if member.isfile():
                        with archive.extractfile(member) as source, _expanded(source, budget) as inner:
                            _scan(child, inner, patterns, report, budget, depth + 1)
                    elif not member.isdir():
                        report["unresolved"].append(
                            {"path": child, "reason": "archive link or special entry"}
                        )
        else:
            with zipfile.ZipFile(stream) as archive:
                for index, member in enumerate(archive.infolist()):
                    if index >= MAX_ARCHIVE_ENTRIES:
                        raise ValueError("Archive entry limit reached")
                    child = name + "!" + member.filename
                    _record(report, child, _named_matches(member.filename, patterns))
                    mode = (member.external_attr >> 16) & 0o170000
                    if mode == stat.S_IFLNK:
                        report["unresolved"].append({"path": child, "reason": "archive link"})
                    elif not member.is_dir():
                        with archive.open(member) as source, _expanded(source, budget) as inner:
                            _scan(child, inner, patterns, report, budget, depth + 1)
    except (
        OSError,
        ValueError,
        tarfile.TarError,
        zipfile.BadZipFile,
        RuntimeError,
        EOFError,
        zlib.error,
    ):
        report["unresolved"].append({"path": name, "reason": "archive could not be fully inspected"})


def inventory(roots, terms):
    """Scan only the named roots; report paths and term numbers, never matching contents."""
    patterns = _patterns(terms)
    if not roots:
        raise ValueError("At least one private root is required")
    report = {"version": 1, "files_scanned": 0, "matches": {}, "unresolved": []}
    budget = [0]
    for raw in roots:
        root = Path(raw)
        if any(path.is_symlink() for path in (root, *root.parents)) or not root.exists():
            report["unresolved"].append({"path": str(root), "reason": "missing root or symbolic link"})
            continue
        paths = [root, *sorted(root.rglob("*"))] if root.is_dir() else [root]
        for path in paths:
            name = str(path)
            if path.is_symlink():
                report["unresolved"].append({"path": name, "reason": "symbolic link"})
            elif path.is_dir():
                _record(report, name, _named_matches(name, patterns))
            elif path.is_file():
                try:
                    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(descriptor, "rb") as stream:
                        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                            raise OSError("Not a regular file")
                        _scan(name, stream, patterns, report, budget)
                    report["files_scanned"] += 1
                except OSError:
                    report["unresolved"].append({"path": name, "reason": "file could not be read"})
            else:
                report["unresolved"].append({"path": name, "reason": "special file"})
    report["matches"] = [
        {"path": name, "terms": sorted(indices)} for name, indices in sorted(report["matches"].items())
    ]
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--terms", required=True, type=Path, help="Private JSON file containing a terms array"
    )
    parser.add_argument("--root", action="append", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help="New private report file")
    args = parser.parse_args()
    if (
        any(path.is_symlink() for path in (args.output.parent, *args.output.parent.parents))
        or not args.output.parent.is_dir()
    ):
        parser.error("The report directory must be a real private directory")
    parent = args.output.parent.stat()
    if parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
        parser.error("The report directory must belong to this user and be private")
    descriptor = os.open(args.terms, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "r") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_size > 64 * 1024
        ):
            parser.error("The terms file must belong to this user and be private")
        terms = json.load(stream)
    report = inventory(args.root, terms)
    descriptor = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(report, stream, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    descriptor = os.open(args.output.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    print(
        json.dumps(
            {
                "files_scanned": report["files_scanned"],
                "matches": len(report["matches"]),
                "unresolved": len(report["unresolved"]),
            }
        )
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"Privacy inventory stopped ({type(error).__name__}).", file=sys.stderr)
        raise SystemExit(1) from None
