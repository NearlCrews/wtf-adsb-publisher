"""Verify trusted Ghost and static-site backups without extracting secrets."""

import gzip
import hashlib
import http.server
import json
import re
import subprocess
import tarfile
import threading
import urllib.request
from functools import partial
from pathlib import Path, PurePosixPath

GHOST_PAYLOADS = ("ghost.sql.gz", "content.tar.gz", "configuration.tar.gz")
MAX_FILES = 100_000
MAX_SITE_BYTES = 2 * 1024**3
MAX_GHOST_UNCOMPRESSED_BYTES = 20 * 1024**3


def _hash_stream(stream):
    return hashlib.file_digest(stream, "sha256").hexdigest()


def _gunzip_check(stream, *, sql=False):
    tail, total = b"", 0
    with gzip.GzipFile(fileobj=stream) as content:
        while chunk := content.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_GHOST_UNCOMPRESSED_BYTES:
                raise ValueError("Ghost backup payload exceeds its size limit")
            if sql:
                tail = (tail + chunk)[-4096:]
    if sql and not tail.rstrip(b"\r\n").split(b"\n")[-1].startswith(b"-- Dump completed"):
        raise ValueError("Ghost database dump is incomplete")


def verify_ghost(path):
    """Check the archive inventory, payload hashes, and compressed streams."""
    with tarfile.open(path, mode="r:") as archive:
        members = archive.getmembers()
        names = [member.name for member in members]
        if (
            len(names) != len(set(names))
            or set(names) != {*GHOST_PAYLOADS, "SHA256SUMS", "manifest.txt"}
            or any(not member.isfile() for member in members)
            or archive.getmember("SHA256SUMS").size > 8192
            or archive.getmember("manifest.txt").size > 8192
        ):
            raise ValueError("Unexpected Ghost backup inventory")
        checksums = {}
        checksum_file = archive.extractfile("SHA256SUMS")
        for line in checksum_file.read().decode("ascii").splitlines():
            match = re.fullmatch(r"([0-9a-f]{64})  ([a-z.]+)", line)
            if not match or match[2] in checksums:
                raise ValueError("Invalid Ghost backup checksum list")
            checksums[match[2]] = match[1]
        if set(checksums) != set(GHOST_PAYLOADS):
            raise ValueError("Incomplete Ghost backup checksum list")
        for name in GHOST_PAYLOADS:
            with archive.extractfile(name) as payload:
                if _hash_stream(payload) != checksums[name]:
                    raise ValueError("Ghost backup payload checksum differs")
            with archive.extractfile(name) as payload:
                _gunzip_check(payload, sql=name == "ghost.sql.gz")
    return {"payloads": len(GHOST_PAYLOADS)}


def verify_site(path):
    """Check a static-site archive without following links or extracting files."""
    names, total, index = set(), 0, False
    with tarfile.open(path, mode="r:") as archive:
        for member in archive:
            parts = PurePosixPath(member.name).parts
            if (
                not parts
                or parts[0] != "site"
                or any(part in {"..", "."} for part in parts)
                or member.name.startswith("/")
                or member.name.rstrip("/") != "/".join(parts)
                or not (member.isfile() or member.isdir())
                or parts in names
            ):
                raise ValueError("Unsafe static-site backup entry")
            names.add(parts)
            if len(names) > MAX_FILES:
                raise ValueError("Static-site backup contains too many entries")
            if member.isfile():
                total += member.size
                if total > MAX_SITE_BYTES:
                    raise ValueError("Static-site backup exceeds its size limit")
                if parts == ("site", "index.html"):
                    index = True
                with archive.extractfile(member) as content:
                    _hash_stream(content)
    if not index:
        raise ValueError("Static-site backup has no homepage")
    return {"entries": len(names), "bytes": total}


def digest(path):
    with Path(path).open("rb") as stream:
        return _hash_stream(stream)


def restore_images(archive_path, images, expected_sha256):
    """Load an untagged Docker image backup without changing existing tags."""
    archive_path = Path(archive_path)
    if archive_path.is_symlink() or not archive_path.is_file() or digest(archive_path) != expected_sha256:
        raise ValueError("Image backup is missing or changed")
    if (
        not images
        or len(images) != len(set(images))
        or any(
            not isinstance(image, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image) for image in images
        )
    ):
        raise ValueError("Invalid image backup identities")
    with tarfile.open(archive_path, "r:") as archive:
        names = [member.name for member in archive.getmembers()]
        if any(names.count(name) != 1 for name in ("index.json", "manifest.json")):
            raise ValueError("Invalid image backup inventory")
        for name in ("index.json", "manifest.json"):
            member = archive.getmember(name)
            if not member.isfile() or member.size > 1024 * 1024:
                raise ValueError("Invalid image backup inventory")
        index = json.load(archive.extractfile("index.json"))
        manifest = json.load(archive.extractfile("manifest.json"))
        if (
            not isinstance(index, dict)
            or not isinstance(index.get("manifests"), list)
            or not isinstance(manifest, list)
            or any(not isinstance(item, dict) for item in [*index["manifests"], *manifest])
        ):
            raise ValueError("Invalid image backup inventory")
        recorded = [item.get("digest") for item in index.get("manifests", [])]
        if (
            any(not isinstance(item, str) for item in recorded)
            or sorted(recorded) != sorted(images)
            or len(manifest) != len(images)
        ):
            raise ValueError("Image backup inventory differs")
        if any(item.get("RepoTags") for item in manifest):
            raise ValueError("Image backup must not overwrite image tags")
        for item in index["manifests"]:
            annotations = item.get("annotations", {})
            if not isinstance(annotations, dict) or "org.opencontainers.image.ref.name" in annotations:
                raise ValueError("Image backup must not overwrite image tags")
    subprocess.run(
        ["docker", "image", "load", "--input", str(archive_path)],
        check=True,
        timeout=3600,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for image in images:
        result = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", image],
            check=True,
            timeout=120,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if result.stdout.decode().strip() != image:
            raise ValueError("Restored image identity differs")
    if digest(archive_path) != expected_sha256:
        raise ValueError("Image backup changed during restore")
    return {"images": len(images)}


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


def restore_site(archive_path, destination):
    """Restore a trusted static archive to a new directory and serve its homepage locally."""
    archive_path, destination = Path(archive_path), Path(destination)
    if archive_path.is_symlink() or not archive_path.is_file() or destination.is_symlink():
        raise ValueError("Invalid site restore source or destination")
    expected = digest(archive_path)
    summary = verify_site(archive_path)
    destination.mkdir(mode=0o700)
    with tarfile.open(archive_path, mode="r:") as archive:
        archive.extractall(destination, filter="data")
        for member in archive:
            if member.isfile():
                with archive.extractfile(member) as source, (destination / member.name).open("rb") as target:
                    if _hash_stream(source) != _hash_stream(target):
                        raise ValueError("Restored static file differs from the archive")
    if digest(archive_path) != expected:
        raise ValueError("Site archive changed during restore")
    handler = partial(_QuietHandler, directory=str(destination / "site"))
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{server.server_port}/", timeout=10) as response:
                if (
                    response.status != 200
                    or response.read() != (destination / "site/index.html").read_bytes()
                ):
                    raise ValueError("Restored site homepage did not serve correctly")
        finally:
            server.shutdown()
            thread.join()
    return summary
