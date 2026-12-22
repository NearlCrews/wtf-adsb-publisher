#!/usr/bin/env python3
"""Inventory literal privacy terms in explicitly supplied private copies.

This is a discovery aid, not an erasure tool or proof that all copies are gone.
"""

import argparse
import bz2
import gzip
import html
import json
import lzma
import os
import stat
import sys
import tarfile
import tempfile
import unicodedata
import zipfile
import zlib
from pathlib import Path
from urllib.parse import quote

try:
    from compression import zstd
except ImportError:  # Python versions before 3.14
    zstd = None

CHUNK = 1024 * 1024
MAX_EXPANDED = 20 * 1024**3
MAX_DECODER_MEMORY = 256 * 1024**2
MAX_DEPTH = 5
MAX_ARCHIVE_ENTRIES = 100_000
ARCHIVE_ERRORS = (
    OSError,
    ValueError,
    tarfile.TarError,
    zipfile.BadZipFile,
    RuntimeError,
    EOFError,
    zlib.error,
    lzma.LZMAError,
) + ((zstd.ZstdError,) if zstd is not None else ())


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
    result = []
    for term in terms:
        forms = set()
        for normalization in ("NFC", "NFD"):
            normalized = unicodedata.normalize(normalization, term)
            for text in (normalized, normalized.lower(), normalized.upper(), normalized.title()):
                forms.update(
                    (text, json.dumps(text, ensure_ascii=True)[1:-1], html.escape(text), quote(text, safe=""))
                )
        result.append(
            {
                form.encode(encoding).lower()
                for form in forms
                for encoding in ("utf-8", "utf-16le", "utf-16be")
            }
        )
    return result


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
    # Anonymous temporary files avoid leaving named expanded artifacts.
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


def _expanded_bounded(source, budget, kind):
    # Decode concatenated streams explicitly. LZMAFile does not expose its
    # memory limit, and BZ2File can silently ignore trailing invalid data.
    copy = tempfile.TemporaryFile(mode="w+b", dir="/var/tmp")
    try:

        def decoder_for_kind():
            if kind == "xz":
                return lzma.LZMADecompressor(memlimit=MAX_DECODER_MEMORY)
            if kind == "bzip2":
                return bz2.BZ2Decompressor()
            raise ValueError("Unsupported bounded decoder")

        decoder = decoder_for_kind()
        data = b""
        while True:
            if decoder.eof:
                data = decoder.unused_data or source.read(CHUNK)
                if not data:
                    break
                decoder = decoder_for_kind()
            elif decoder.needs_input:
                data = source.read(CHUNK)
                if not data:
                    raise EOFError("Incomplete compressed stream")
            else:
                data = b""
            chunk = decoder.decompress(data, max_length=CHUNK)
            budget[0] += len(chunk)
            if budget[0] > MAX_EXPANDED:
                raise ValueError("Expanded archive limit reached")
            copy.write(chunk)
        copy.seek(0)
        return copy
    except BaseException:
        copy.close()
        raise


def _archive_kind(name, stream):
    """Recognize archives by content as well as by their filename."""
    stream.seek(0)
    header = stream.read(512)
    stream.seek(0)
    if header.startswith((b"7z\xbc\xaf\x27\x1c", b"Rar!")):
        return "unsupported"
    if header.startswith(b"\x1f\x8b"):
        return "gzip"
    if header.startswith(b"BZh"):
        return "bzip2"
    if header.startswith(b"\xfd7zXZ\x00"):
        return "xz"
    if header.startswith(b"\x28\xb5\x2f\xfd"):
        return "zstd"
    if header.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "zip"
    if header[257:262] == b"ustar":
        return "tar"
    lower = name.lower()
    if lower.endswith((".7z", ".rar")):
        return "unsupported"
    if lower.endswith((".gz", ".tgz")):
        return "gzip"
    if lower.endswith((".bz2", ".tbz2")):
        return "bzip2"
    if lower.endswith((".xz", ".txz")):
        return "xz"
    if lower.endswith((".zst", ".zstd", ".tzst")):
        return "zstd"
    if lower.endswith(".tar"):
        return "tar"
    if lower.endswith(".zip"):
        return "zip"
    return None


def _decompressor(kind, stream):
    if kind == "gzip":
        return gzip.GzipFile(fileobj=stream, mode="rb")
    if kind == "zstd" and zstd is not None:
        return zstd.ZstdFile(stream, options={zstd.DecompressionParameter.window_log_max: 28})
    raise ValueError("Unsupported compression")


def _scan(name, stream, patterns, report, budget, depth=0):
    stream.seek(0)
    _record(report, name, _named_matches(name, patterns) | _matches(stream, patterns))
    kind = _archive_kind(name, stream)
    if kind == "unsupported" or (kind == "zstd" and zstd is None):
        report["unresolved"].append({"path": name, "reason": "unsupported archive format"})
        return
    if kind is None:
        return
    if depth >= MAX_DEPTH:
        report["unresolved"].append({"path": name, "reason": "archive nesting limit"})
        return
    stream.seek(0)
    try:
        if kind in {"gzip", "bzip2", "xz", "zstd"}:
            if kind in {"xz", "bzip2"}:
                expanded = _expanded_bounded(stream, budget, kind)
            else:
                with _decompressor(kind, stream) as compressed:
                    expanded = _expanded(compressed, budget)
            with expanded as inner:
                tar_suffixes = (
                    ".tar.gz",
                    ".tgz",
                    ".tar.bz2",
                    ".tbz2",
                    ".tar.xz",
                    ".txz",
                    ".tar.zst",
                    ".tar.zstd",
                    ".tzst",
                )
                child = name + "!" + kind + (".tar" if name.lower().endswith(tar_suffixes) else "")
                _scan(child, inner, patterns, report, budget, depth + 1)
        elif kind == "tar":
            with tarfile.open(fileobj=stream, mode="r:") as archive:
                names = set()
                for index, member in enumerate(archive):
                    if index >= MAX_ARCHIVE_ENTRIES:
                        raise ValueError("Archive entry limit reached")
                    child = name + "!" + member.name
                    if member.name in names:
                        report["unresolved"].append(
                            {"path": child, "reason": "duplicate archive member name"}
                        )
                    names.add(member.name)
                    if "!" in member.name:
                        report["unresolved"].append(
                            {"path": child, "reason": "ambiguous archive member name"}
                        )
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
                names = set()
                for index, member in enumerate(archive.infolist()):
                    if index >= MAX_ARCHIVE_ENTRIES:
                        raise ValueError("Archive entry limit reached")
                    child = name + "!" + member.filename
                    if member.filename in names:
                        report["unresolved"].append(
                            {"path": child, "reason": "duplicate archive member name"}
                        )
                    names.add(member.filename)
                    if "!" in member.filename:
                        report["unresolved"].append(
                            {"path": child, "reason": "ambiguous archive member name"}
                        )
                    _record(report, child, _named_matches(member.filename, patterns))
                    mode = (member.external_attr >> 16) & 0o170000
                    if mode == stat.S_IFLNK:
                        report["unresolved"].append({"path": child, "reason": "archive link"})
                    elif mode not in (0, stat.S_IFREG, stat.S_IFDIR):
                        report["unresolved"].append({"path": child, "reason": "archive special entry"})
                    elif (mode == stat.S_IFDIR) != member.is_dir() and mode != 0:
                        report["unresolved"].append(
                            {"path": child, "reason": "inconsistent archive directory"}
                        )
                    if member.is_dir() and member.file_size:
                        report["unresolved"].append(
                            {"path": child, "reason": "archive directory contains data"}
                        )
                    if not member.is_dir() or member.file_size:
                        with archive.open(member) as source, _expanded(source, budget) as inner:
                            _scan(child, inner, patterns, report, budget, depth + 1)
    except ARCHIVE_ERRORS:
        report["unresolved"].append({"path": name, "reason": "archive could not be fully inspected"})


def _walk(root, report):
    """Yield entries without following links, reporting unreadable directories."""
    pending = [root]
    while pending:
        path = pending.pop()
        try:
            info = path.lstat()
        except OSError:
            report["unresolved"].append({"path": str(path), "reason": "entry could not be inspected"})
            continue
        yield path
        if not stat.S_ISDIR(info.st_mode):
            continue
        try:
            with os.scandir(path) as entries:
                children = sorted((Path(entry.path) for entry in entries), reverse=True)
        except OSError:
            report["unresolved"].append({"path": str(path), "reason": "directory could not be read"})
            continue
        pending.extend(children)


def _inventory(roots, patterns):
    """Scan named roots using prevalidated patterns."""
    if not roots:
        raise ValueError("At least one private root is required")
    report = {"version": 1, "files_scanned": 0, "matches": {}, "unresolved": []}
    budget = [0]
    for raw in roots:
        root = Path(raw)
        if any(path.is_symlink() for path in (root, *root.parents)) or not root.exists():
            report["unresolved"].append({"path": str(root), "reason": "missing root or symbolic link"})
            continue
        for path in _walk(root, report):
            name = str(path)
            if "!" in name:
                report["unresolved"].append({"path": name, "reason": "ambiguous filesystem path"})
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


def inventory(roots, terms):
    """Scan only the named roots; report paths and term numbers, never matching contents."""
    return _inventory(roots, _patterns(terms))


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
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_size > 64 * 1024
        ):
            parser.error("The terms file must belong to this user and be private")
        raw = stream.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            parser.error("The terms file exceeds the size limit")
        terms = json.loads(raw)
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
    return 2 if report["unresolved"] else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print(f"Privacy inventory stopped ({type(error).__name__}).", file=sys.stderr)
        raise SystemExit(1) from None
