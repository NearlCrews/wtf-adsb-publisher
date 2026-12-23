"""Coordinate held Ghost and static-site phases on the website.

The caller must authenticate the connection and verify the local transaction
before and after each remote operation. None of the phases releases a hold or
completes privacy erasure.
"""

import argparse
import hashlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from contextlib import contextmanager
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
from wtf_adsb_publisher import public_events, wire

STATIC_ROOT = Path("/opt/wtf-adsb/theme-preview")
SOURCE_ROOT = Path(__file__).resolve().parents[1]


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


def _static_receiver():
    """Load only the matching, root-owned receiver and its reviewed dependencies."""
    files = {
        "receive-autopilot.py": SOURCE_ROOT / "deploy/ghost-preview/receive-autopilot.py",
        "privacy_site_retire.py": SOURCE_ROOT / "deploy/ghost-preview/privacy_site_retire.py",
        "privacy_inventory.py": SOURCE_ROOT / "tools/privacy_inventory.py",
    }
    swap._secure_read(STATIC_ROOT, private=False, directory=True)
    for name, reference in files.items():
        installed = swap._secure_read(STATIC_ROOT / name, private=False)
        expected = swap._secure_read(reference, private=False)
        if installed != expected:
            raise ValueError("Static receiver does not match the held Ghost source")
    for name in ("privacy_site_retire", "privacy_inventory"):
        if name in sys.modules:
            module_file = getattr(sys.modules[name], "__file__", "")
            if Path(module_file).resolve() != STATIC_ROOT / (name + ".py"):
                raise ValueError("Static receiver dependency was loaded from another location")
    sys.path.insert(0, str(STATIC_ROOT))
    spec = importlib.util.spec_from_file_location(
        "privacy_static_receiver", STATIC_ROOT / "receive-autopilot.py"
    )
    receiver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(receiver)
    return receiver


class _SiteStream:
    def __init__(self, request, source):
        self.request, self.source = request, source

    def readline(self, limit):
        if self.request is None or len(self.request) > limit:
            raise ValueError("Invalid static privacy request")
        request, self.request = self.request, None
        return request

    def read(self, length):
        return self.source.read(length)


def install_site(transaction, token, package_sha256, case_sha256, local_sha256, stream):
    """Install a checked site while the matching Ghost exchange stays held."""
    header = stream.readline(512 * 1024 + 1)
    if not header.endswith(b"\n") or len(header) > 512 * 1024:
        raise ValueError("Invalid static privacy request framing")
    value = public_events.loads_strict(header)
    if (
        not isinstance(value, dict)
        or set(value) != {"request", "release_sha256"}
        or not isinstance(value["request"], dict)
        or not swap._check_hash(value["release_sha256"])
    ):
        raise ValueError("Invalid static privacy installation")
    request = wire.canonical(value["request"]) + b"\n"
    if len(request) > 512 * 1024:
        raise ValueError("Static privacy request exceeds its limit")
    with exchange.held_exchange(transaction, token, package_sha256, case_sha256, local_sha256):
        receiver = _static_receiver()
        result = receiver.receive_privacy(_SiteStream(request, stream), value["release_sha256"])
    return result


def retire_site(transaction, token, package_sha256, case_sha256, local_sha256, stream, *, assess):
    """Assess or retire the rollback while both Ghost and the installed site stay held."""
    raw = stream.read(512 * 1024 + 1)
    if len(raw) > 512 * 1024:
        raise ValueError("Static privacy request exceeds its limit")
    value = public_events.loads_strict(raw)
    if (
        not isinstance(value, dict)
        or set(value) != {"request", "release_sha256", "site_sha256"}
        or not isinstance(value["request"], dict)
        or not swap._check_hash(value["release_sha256"])
        or not swap._check_hash(value["site_sha256"])
    ):
        raise ValueError("Invalid static privacy retirement")
    mode = "--privacy-assess" if assess else "--privacy-retire"
    encoded = wire.canonical(value["request"])
    with exchange.held_exchange(transaction, token, package_sha256, case_sha256, local_sha256):
        receiver = _static_receiver()
        import privacy_site_retire as privacy

        request = privacy._read(io.BytesIO(encoded), mode)
        request_case = privacy._digest(
            {key: sorted(request[key]) for key in ("terms", "record_ids", "identifiers")}
        )
        if not assess and request["site_sha256"] != value["site_sha256"]:
            raise ValueError("Static retirement site differs from its installation")

        def check_hold():
            marker = privacy._private_json(receiver.ROOT / "privacy-release.hold")
            receipt = privacy._private_json(receiver.ROOT / "autopilot-release.json")
            if (
                not isinstance(marker, dict)
                or set(marker) != {"version", "case_sha256", "release_sha256", "source_site_sha256"}
                or type(marker["version"]) is not int
                or marker["version"] != 1
                or marker["case_sha256"] != request_case
                or marker["release_sha256"] != value["release_sha256"]
                or not swap._check_hash(marker["source_site_sha256"])
                or (not assess and request["backup_sha256"] != marker["source_site_sha256"])
                or not isinstance(receipt, dict)
                or receipt.get("healthy") is not True
                or receipt.get("sha256") != value["release_sha256"]
                or receipt.get("privacy_case_sha256") != request_case
                or receipt.get("privacy_site_sha256") != value["site_sha256"]
            ):
                raise ValueError("Static privacy installation is not held for this case")
            return marker, receipt

        held_source = []

        @contextmanager
        def guarded_lock():
            with receiver.writer_lock():
                before = check_hold()
                held_source.append(before[0]["source_site_sha256"])
                try:
                    yield
                finally:
                    if check_hold() != before:
                        raise ValueError("Static privacy installation changed during retirement")

        result = privacy.run(
            receiver.ROOT,
            mode,
            io.BytesIO(encoded),
            guarded_lock,
            receiver.inventory,
            receiver.production_site,
            receiver.published_events,
            receiver.write_json,
            receiver.sync_directory,
            require_match=False,
        )
        if result.get("site_sha256") != value["site_sha256"]:
            raise ValueError("Static privacy site differs from its installation")
        if assess and result.get("backup_present") is True and result.get("backup_sha256") != held_source[0]:
            raise ValueError("Static rollback differs from the held source site")
        return result


def run_phase(phase, token, package_sha256, case_sha256, local_sha256, stream):
    """Execute one held phase for an authenticated, locally verified caller."""
    if phase == "receive":
        return receive(stream, token, package_sha256, case_sha256, local_sha256)
    phases = {
        "begin": quiesce.begin,
        "quiesce": quiesce.quiesce,
        "prepare": prepare.prepare,
        "exchange": exchange.exchange,
        "verify-exchange": exchange.verify,
    }
    if (
        phase not in {*phases, "site-install", "site-assess", "site-retire"}
        or not isinstance(token, str)
        or not candidate.TOKEN.fullmatch(token)
    ):
        raise ValueError("Invalid Ghost receiver phase or token")
    if any(not swap._check_hash(value) for value in (package_sha256, case_sha256, local_sha256)):
        raise ValueError("Invalid Ghost receiver evidence")
    transaction = swap.TRANSACTIONS / ("privacy-cutover-" + token)
    if phase == "site-install":
        return install_site(transaction, token, package_sha256, case_sha256, local_sha256, stream)
    if phase in {"site-assess", "site-retire"}:
        return retire_site(
            transaction,
            token,
            package_sha256,
            case_sha256,
            local_sha256,
            stream,
            assess=phase == "site-assess",
        )
    return phases[phase](transaction, token, package_sha256, case_sha256, local_sha256)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "phase",
        choices=(
            "receive",
            "begin",
            "quiesce",
            "prepare",
            "exchange",
            "verify-exchange",
            "site-install",
            "site-assess",
            "site-retire",
        ),
    )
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
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        ImportError,
        RecursionError,
        tarfile.TarError,
        subprocess.SubprocessError,
    ):
        print("Ghost privacy coordination is held; inspect the private transaction.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
