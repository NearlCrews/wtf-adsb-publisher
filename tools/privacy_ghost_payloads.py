"""Extract verified, case-bound Ghost replacements into a private held directory.

The caller must serialize the operation, journal the destination, keep the
matching local cutover held, and verify its transaction before and after using
these files. An interrupted extraction can leave a private temporary directory.
This module does not change live services.
"""

import ctypes
import gzip
import hashlib
import os
import re
import shutil
import tarfile
import tempfile
from pathlib import Path

from tools import (
    privacy_ghost_baseline,
    privacy_ghost_candidate,
    stage_privacy_ledger,
    stage_privacy_producer,
    stage_privacy_publisher,
    stage_privacy_replacement,
)
from tools import run_container_job as jobs
from tools import stage_privacy_ghost_database as ghost_database

FILES = {"staged.sql.gz": "ghost.sql.gz", "staged-content.tar.gz": "content.tar.gz"}
DIGEST = re.compile(r"[0-9a-f]{64}\Z")


def _receipt(manifest, package_sha256):
    return {
        "version": 1,
        "held": True,
        "package_sha256": package_sha256,
        "case_sha256": manifest["case_sha256"],
        "local_transaction_token": manifest["local_transaction_token"],
        "local_transaction_sha256": manifest["local_transaction_sha256"],
        "guard_sha256": manifest["guard_sha256"],
        "payloads": {destination: manifest["payloads"][source] for source, destination in FILES.items()},
    }


def verify(directory, manifest, package_sha256):
    """Recheck the extracted files against their verified package manifest."""
    directory = Path(directory).absolute()
    stage_privacy_publisher._private_directory(directory)
    if {path.name for path in directory.iterdir()} != {*FILES.values(), "receipt.json"}:
        raise ValueError("Invalid held Ghost payload inventory")
    for name in (*FILES.values(), "receipt.json"):
        stage_privacy_producer._private_file(directory / name)
    before_all = {
        name: stage_privacy_ledger._signature(directory / name) for name in (*FILES.values(), "receipt.json")
    }
    if stage_privacy_publisher._read_json(directory / "receipt.json") != _receipt(manifest, package_sha256):
        raise ValueError("Held Ghost payload receipt changed")
    for source, name in FILES.items():
        path = directory / name
        expected = manifest["payloads"][source]
        before = stage_privacy_ledger._signature(path)
        if (
            path.stat().st_size != expected["size"]
            or stage_privacy_replacement._digest(path) != expected["sha256"]
        ):
            raise ValueError("Held Ghost payload changed")
        if stage_privacy_ledger._signature(path) != before:
            raise ValueError("Held Ghost payload changed")
    with gzip.open(directory / "ghost.sql.gz", "rb") as stream:
        if stream.read(len(ghost_database.HELD_SQL_PREFIX)) != ghost_database.HELD_SQL_PREFIX:
            raise ValueError("Ghost replacement SQL is not held")
        privacy_ghost_baseline.sql_digest(stream)
    privacy_ghost_candidate._validate_content(directory / "content.tar.gz")
    if any(
        stage_privacy_ledger._signature(directory / name) != signature
        for name, signature in before_all.items()
    ):
        raise ValueError("Held Ghost payload changed")
    return {"held": True, "payloads": len(FILES)}


def _publish_directory(source, destination):
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameat2
    except AttributeError as error:
        raise ValueError("Atomic Ghost payload publication is unavailable") from error
    result = rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
    if result:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    jobs.sync_directory(destination.parent)


def extract(package, package_sha256, case_sha256, token, local_transaction_sha256, destination):
    """Copy only held replacement payloads after verifying all case bindings."""
    package, destination = Path(package).absolute(), Path(destination).absolute()
    if any(".." in path.parts for path in (package, destination)):
        raise ValueError("Ghost payload paths must not contain parent traversal")
    if any(
        not isinstance(value, str) or not DIGEST.fullmatch(value)
        for value in (package_sha256, case_sha256, local_transaction_sha256)
    ):
        raise ValueError("Invalid Ghost payload evidence digest")
    if not isinstance(token, str) or not privacy_ghost_candidate.TOKEN.fullmatch(token):
        raise ValueError("Invalid Ghost payload token")
    stage_privacy_producer._private_file(package)
    stage_privacy_publisher._private_directory(destination.parent)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Ghost payload destination already exists")
    before = stage_privacy_ledger._signature(package)
    manifest = privacy_ghost_baseline.inspect_package(package, package_sha256)
    if (
        manifest["case_sha256"] != case_sha256
        or manifest["local_transaction_token"] != token
        or manifest["local_transaction_sha256"] != local_transaction_sha256
    ):
        raise ValueError("Ghost package does not match the held local transaction")
    total = sum(manifest["payloads"][name]["size"] for name in FILES)
    if shutil.disk_usage(destination.parent).free < total + ghost_database.MIN_FREE_BYTES:
        raise ValueError("Insufficient space for held Ghost payloads")
    temporary = Path(tempfile.mkdtemp(prefix=".privacy-ghost-payloads-", dir=destination.parent))
    try:
        with tarfile.open(package, "r:") as archive:
            for source, name in FILES.items():
                expected = manifest["payloads"][source]
                descriptor = os.open(
                    temporary / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
                )
                checksum, count = hashlib.sha256(), 0
                with os.fdopen(descriptor, "wb") as output, archive.extractfile(source) as content:
                    while chunk := content.read(1024 * 1024):
                        count += len(chunk)
                        if count > expected["size"]:
                            raise ValueError("Ghost package payload exceeds its declared size")
                        checksum.update(chunk)
                        output.write(chunk)
                    output.flush()
                    os.fsync(output.fileno())
                if count != expected["size"] or checksum.hexdigest() != expected["sha256"]:
                    raise ValueError("Ghost package payload changed during extraction")
        jobs.private_json(temporary / "receipt.json", _receipt(manifest, package_sha256))
        verify(temporary, manifest, package_sha256)
        if stage_privacy_ledger._signature(package) != before:
            raise ValueError("Ghost cutover package changed during extraction")
        jobs.sync_directory(temporary)
        _publish_directory(temporary, destination)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return {"held": True, "payloads": len(FILES)}
