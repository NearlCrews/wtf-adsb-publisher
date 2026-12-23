"""Compare a stopped Ghost instance with its original private backup.

The caller must fence writers and keep Ghost stopped throughout the comparison
and subsequent replacement. These checks do not stop services or install data.
"""

import argparse
import gzip
import hashlib
import json
import os
import re
import stat
import sys
import tarfile
from pathlib import Path, PurePosixPath

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import (
    prepare_privacy_ghost_cutover,
    stage_privacy_ghost_content,
    stage_privacy_ledger,
    stage_privacy_producer,
    stage_privacy_replacement,
    website_backup,
)

DUMP_TRAILER = re.compile(rb"-- Dump completed on [0-9][0-9 :\-]*\r?\n?\Z")


def sql_digest(stream):
    """Hash an uncompressed dump apart from its final completion timestamp."""
    digest = hashlib.sha256()
    tail = b""
    size = 0
    while chunk := stream.read(1024 * 1024):
        size += len(chunk)
        if size > website_backup.MAX_GHOST_UNCOMPRESSED_BYTES:
            raise ValueError("Ghost database dump exceeds its size limit")
        combined = tail + chunk
        if len(combined) > 4096:
            digest.update(combined[:-4096])
            tail = combined[-4096:]
        else:
            tail = combined
    marker = tail.rfind(b"\n-- Dump completed on ")
    if marker < 0 or not DUMP_TRAILER.fullmatch(tail[marker + 1 :]):
        raise ValueError("Ghost database dump has no valid completion line")
    digest.update(tail[: marker + 1])
    return digest.digest()


def compare_sql(source_gzip, live_gzip):
    with gzip.GzipFile(fileobj=source_gzip) as source, gzip.GzipFile(fileobj=live_gzip) as live:
        if sql_digest(source) != sql_digest(live):
            raise ValueError("Ghost database changed since the backup")


def _archive_name(name):
    if name == ".":
        return ""
    if not name.startswith("./"):
        raise ValueError("Ghost content archive has an invalid path")
    name = name[2:].rstrip("/")
    parts = PurePosixPath(name).parts
    if not parts or any(part in {".", ".."} for part in name.split("/")) or "/".join(parts) != name:
        raise ValueError("Ghost content archive has an invalid path")
    return name


def _content_live(root):
    root = Path(root)
    if any(path.is_symlink() for path in (root, *root.parents)) or not root.is_dir():
        raise ValueError("Ghost content directory is unavailable")
    info = root.stat()
    result, total = {"": ("directory", (stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid))}, 0

    def walk_error(_error):
        raise ValueError("Ghost content directory could not be scanned")

    for parent, directories, files in os.walk(root, followlinks=False, onerror=walk_error):
        for name in directories + files:
            path = Path(parent) / name
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            metadata = (stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid)
            if stat.S_ISLNK(info.st_mode):
                target = os.readlink(path)
                if stage_privacy_ghost_content.ALLOWED_LINKS.get(relative) != target:
                    raise ValueError("Ghost content has an unsupported symbolic link")
                item = ("link", metadata, target)
            elif stat.S_ISDIR(info.st_mode):
                item = ("directory", metadata)
            elif stat.S_ISREG(info.st_mode):
                total += info.st_size
                if total > website_backup.MAX_GHOST_UNCOMPRESSED_BYTES:
                    raise ValueError("Ghost content exceeds its size limit")
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as stream:
                    before = os.fstat(stream.fileno())
                    if (
                        not stat.S_ISREG(before.st_mode)
                        or (before.st_dev, before.st_ino)
                        != (
                            info.st_dev,
                            info.st_ino,
                        )
                        or (stat.S_IMODE(before.st_mode), before.st_uid, before.st_gid) != metadata
                        or any(
                            getattr(before, field) != getattr(info, field)
                            for field in ("st_size", "st_mtime_ns", "st_ctime_ns")
                        )
                    ):
                        raise ValueError("Ghost content changed during comparison")
                    digest = hashlib.file_digest(stream, "sha256").digest()
                    after = os.fstat(stream.fileno())
                fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
                if any(getattr(before, field) != getattr(after, field) for field in fields):
                    raise ValueError("Ghost content changed during comparison")
                item = ("file", metadata, before.st_size, digest)
            else:
                raise ValueError("Ghost content has an unsupported entry")
            result[relative] = item
            if len(result) > website_backup.MAX_FILES:
                raise ValueError("Ghost content exceeds its inventory limit")
    return result


def compare_content(source_gzip, live_root):
    expected, total, root_seen = {}, 0, False
    with tarfile.open(fileobj=source_gzip, mode="r:gz") as archive:
        for member in archive:
            name = _archive_name(member.name)
            if not name:
                if root_seen or not member.isdir():
                    raise ValueError("Ghost content archive has an invalid root")
                root_seen = True
                expected[""] = ("directory", (member.mode & 0o7777, member.uid, member.gid))
                continue
            if name in expected or len(expected) >= website_backup.MAX_FILES:
                raise ValueError("Ghost content archive has duplicate or excessive entries")
            metadata = (member.mode & 0o7777, member.uid, member.gid)
            if member.isdir():
                item = ("directory", metadata)
            elif member.issym() and stage_privacy_ghost_content.ALLOWED_LINKS.get(name) == member.linkname:
                item = ("link", metadata, member.linkname)
            elif member.isfile():
                total += member.size
                if member.size < 0 or total > website_backup.MAX_GHOST_UNCOMPRESSED_BYTES:
                    raise ValueError("Ghost content archive exceeds its size limit")
                with archive.extractfile(member) as stream:
                    item = ("file", metadata, member.size, hashlib.file_digest(stream, "sha256").digest())
            else:
                raise ValueError("Ghost content archive has an unsupported entry")
            expected[name] = item
    if not root_seen or expected != _content_live(live_root):
        raise ValueError("Ghost content changed since the backup")


def inspect_package(package, expected_sha256):
    """Verify a private package and return its case-bound manifest."""
    package = Path(package).absolute()
    if ".." in package.parts:
        raise ValueError("Ghost package path must not contain parent traversal")
    stage_privacy_producer._private_file(package)
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("Expected package digest is invalid")
    before = stage_privacy_ledger._signature(package)
    if package.stat().st_size > prepare_privacy_ghost_cutover.MAX_PACKAGE + 1024**2:
        raise ValueError("Ghost cutover package exceeds its limit")
    if stage_privacy_replacement._digest(package) != expected_sha256:
        raise ValueError("Ghost cutover package digest differs")
    with tarfile.open(package, "r:") as archive:
        member = archive.getmember("manifest.json")
        if not member.isfile() or member.size > 65536:
            raise ValueError("Ghost cutover package manifest is invalid")
        manifest = json.load(archive.extractfile(member))
        payloads = manifest.get("payloads") if isinstance(manifest, dict) else None
        digests = {
            "case_sha256",
            "ghost_backup_sha256",
            "assessment_sha256",
            "ghost_ownership_sha256",
            "database_receipt_sha256",
            "content_receipt_sha256",
            "local_transaction_sha256",
            "guard_sha256",
        }
        if (
            not isinstance(manifest, dict)
            or set(manifest) != digests | {"version", "held", "local_transaction_token", "payloads"}
            or type(manifest["version"]) is not int
            or manifest["version"] != 1
            or manifest["held"] is not True
            or not isinstance(manifest["local_transaction_token"], str)
            or not re.fullmatch(r"[0-9a-f]{32}", manifest["local_transaction_token"])
            or any(
                not isinstance(manifest[key], str) or not re.fullmatch(r"[0-9a-f]{64}", manifest[key])
                for key in digests
            )
            or not isinstance(payloads, dict)
            or set(payloads)
            != {"source.sql.gz", "source-content.tar.gz", "staged.sql.gz", "staged-content.tar.gz"}
            or any(
                not isinstance(value, dict)
                or set(value) != {"size", "sha256"}
                or type(value["size"]) is not int
                or value["size"] < 0
                or not isinstance(value["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", value["sha256"])
                for value in payloads.values()
            )
        ):
            raise ValueError("Ghost cutover package payloads are invalid")
        prepare_privacy_ghost_cutover.verify_package(package, manifest)
    if stage_privacy_ledger._signature(package) != before:
        raise ValueError("Ghost cutover package changed during inspection")
    return manifest


def compare_package(package, expected_sha256, live_sql, live_content):
    """Compare a verified package with a stopped, fenced Ghost source."""
    package, live_sql, live_content = (Path(value).absolute() for value in (package, live_sql, live_content))
    if any(".." in path.parts for path in (package, live_sql, live_content)):
        raise ValueError("Ghost comparison paths must not contain parent traversal")
    for path in (package, live_sql):
        stage_privacy_producer._private_file(path)
    before = {path: stage_privacy_ledger._signature(path) for path in (package, live_sql)}
    if before[package][:2] == before[live_sql][:2]:
        raise ValueError("Ghost comparison inputs are invalid")
    inspect_package(package, expected_sha256)
    with tarfile.open(package, "r:") as archive:
        with archive.extractfile("source.sql.gz") as source, live_sql.open("rb") as live:
            compare_sql(source, live)
        with archive.extractfile("source-content.tar.gz") as source:
            compare_content(source, live_content)
    if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
        raise ValueError("Ghost comparison inputs changed")
    return {"matches": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--expected-package-sha256", required=True)
    parser.add_argument("--live-sql", type=Path, required=True)
    parser.add_argument("--live-content", type=Path, required=True)
    args = parser.parse_args()
    print(
        json.dumps(
            compare_package(args.package, args.expected_package_sha256, args.live_sql, args.live_content)
        )
    )


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, EOFError, tarfile.TarError) as error:
        print(f"Ghost baseline comparison failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
