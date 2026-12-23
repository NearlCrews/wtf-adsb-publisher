"""Receive a verified held Ghost package into a private website transaction.

The caller must authenticate the connection and verify the local transaction
before and after the remote operation. Receiving a package does not install it,
stop services, activate a replacement, or complete privacy erasure.
"""

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

if not __package__:
    root = Path(__file__).resolve().parents[1]
    vendor = root / "vendor"
    if os.geteuid() == 0:
        try:
            info = vendor.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError("Unsafe receiver dependencies")
        except (OSError, ValueError):
            print("Private Ghost receiver dependencies are unavailable.", file=sys.stderr)
            raise SystemExit(1) from None
    sys.path.insert(0, str(root / "src"))
    sys.path.insert(0, str(root))
    sys.path.insert(0, str(vendor))

from tools import prepare_privacy_ghost_cutover as cutover
from tools import privacy_ghost_baseline as baseline
from tools import privacy_ghost_candidate as candidate
from tools import privacy_ghost_exchange as exchange
from tools import privacy_ghost_prepare as prepare
from tools import privacy_ghost_quiesce as quiesce
from tools import privacy_ghost_swap as swap
from tools import run_container_job as jobs
from tools import stage_privacy_ghost_database as database
from tools import stage_privacy_publisher as publisher


def _directories(token):
    swap._secure_read(swap.CONTROL, private=False, directory=True)
    if not isinstance(token, str) or not candidate.TOKEN.fullmatch(token):
        raise ValueError("Invalid Ghost transaction token")
    try:
        swap.TRANSACTIONS.mkdir(mode=0o700)
        jobs.sync_directory(swap.CONTROL)
    except FileExistsError:
        pass
    swap._secure_read(swap.TRANSACTIONS, private=True, directory=True)
    transaction = swap.TRANSACTIONS / ("privacy-cutover-" + token)
    try:
        transaction.mkdir(mode=0o700)
        jobs.sync_directory(swap.TRANSACTIONS)
    except FileExistsError:
        pass
    return swap._transaction(transaction, token)


def _bindings(package, package_sha256, case_sha256, token, local_sha256):
    manifest = baseline.inspect_package(package, package_sha256)
    if (
        manifest["case_sha256"] != case_sha256
        or manifest["local_transaction_token"] != token
        or manifest["local_transaction_sha256"] != local_sha256
    ):
        raise ValueError("Received Ghost package does not match its held case")
    return manifest


def receive(stream, token, package_sha256, case_sha256, local_sha256):
    """Stream, verify, and atomically publish a private case-bound package."""
    swap._require_root()
    if any(not swap._check_hash(value) for value in (package_sha256, case_sha256, local_sha256)):
        raise ValueError("Invalid Ghost package evidence digest")
    transaction = _directories(token)
    with publisher._file_lock(transaction / "coordinator.lock"):
        destination = transaction / "package.tar"
        if destination.exists() or destination.is_symlink():
            _bindings(destination, package_sha256, case_sha256, token, local_sha256)
            return {"held": True, "received": True, "existing": True}
        if shutil.disk_usage(transaction).free < database.MIN_FREE_BYTES:
            raise ValueError("Insufficient space to receive the Ghost package")
        descriptor, name = tempfile.mkstemp(prefix=".ghost-package-", dir=transaction)
        temporary = Path(name)
        digest, total, last_check = hashlib.sha256(), 0, 0
        try:
            with os.fdopen(descriptor, "wb") as output:
                while chunk := stream.read(1024 * 1024):
                    if not isinstance(chunk, bytes):
                        raise ValueError("Invalid Ghost package stream")
                    total += len(chunk)
                    if total > cutover.MAX_PACKAGE + 1024**2:
                        raise ValueError("Ghost package exceeds its size limit")
                    if total - last_check >= database.SPACE_CHECK_BYTES:
                        if shutil.disk_usage(transaction).free < database.MIN_FREE_BYTES:
                            raise ValueError("Insufficient space to receive the Ghost package")
                        last_check = total
                    digest.update(chunk)
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            if digest.hexdigest() != package_sha256:
                raise ValueError("Received Ghost package digest differs")
            _bindings(temporary, package_sha256, case_sha256, token, local_sha256)
            os.link(temporary, destination, follow_symlinks=False)
            jobs.sync_directory(transaction)
        finally:
            temporary.unlink(missing_ok=True)
    return {"held": True, "received": True, "existing": False}


def run_phase(phase, token, package_sha256, case_sha256, local_sha256, stream):
    """Execute one held phase for an authenticated, locally verified caller."""
    if phase == "receive":
        return receive(stream, token, package_sha256, case_sha256, local_sha256)
    phases = {
        "begin": quiesce.begin,
        "quiesce": quiesce.quiesce,
        "prepare": prepare.prepare,
        "exchange": exchange.exchange,
    }
    if phase not in phases or not isinstance(token, str) or not candidate.TOKEN.fullmatch(token):
        raise ValueError("Invalid Ghost receiver phase or token")
    if any(not swap._check_hash(value) for value in (package_sha256, case_sha256, local_sha256)):
        raise ValueError("Invalid Ghost receiver evidence")
    transaction = swap.TRANSACTIONS / ("privacy-cutover-" + token)
    return phases[phase](transaction, token, package_sha256, case_sha256, local_sha256)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("receive", "begin", "quiesce", "prepare", "exchange"))
    parser.add_argument("token")
    parser.add_argument("package_sha256")
    parser.add_argument("case_sha256")
    parser.add_argument("local_sha256")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        result = run_phase(
            args.phase, args.token, args.package_sha256, args.case_sha256, args.local_sha256, sys.stdin.buffer
        )
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        print("Ghost privacy coordination is held; inspect the private transaction.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
