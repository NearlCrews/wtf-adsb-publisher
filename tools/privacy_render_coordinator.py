"""Render and retain a case-bound static release in a networkless container."""

import os
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from tools import run_container_job as jobs
from tools import (
    stage_privacy_ledger,
    stage_privacy_producer,
    stage_privacy_publisher,
    stage_privacy_replacement,
)
from tools import verify_privacy_static_release as static_release
from wtf_adsb_publisher import public_events, reference, wire

TARGETS = ("/config/publisher.json", "/config/private-terms.txt", "/config/about.md", "/references")


def _input_digest(mounts):
    """Bind the small configured presentation inputs without recording their contents."""
    values = {}
    for target, path in mounts.items():
        if target == "/state":
            continue  # The held local transaction validates this entire tree.
        if target == "/references":
            if not path.is_dir():
                raise ValueError("Publisher reference input is invalid")
            for name, _ in reference.FILES.values():
                file = path / name
                if file.is_symlink():
                    raise ValueError("Publisher reference input is invalid")
                if not file.exists():
                    values[target + "/" + name] = None
                    continue
                if not file.is_file() or file.stat().st_size > reference.MAX_BYTES:
                    raise ValueError("Publisher reference input is invalid")
                before = stage_privacy_ledger._signature(file)
                values[target + "/" + name] = stage_privacy_replacement._digest(file)
                if stage_privacy_ledger._signature(file) != before:
                    raise ValueError("Publisher reference input changed")
        elif path.is_char_device() and os.path.samefile(path, "/dev/null"):
            values[target] = "null"
        else:
            if not path.is_file() or path.stat().st_size > 1024 * 1024:
                raise ValueError("Publisher presentation input is invalid")
            before = stage_privacy_ledger._signature(path)
            values[target] = stage_privacy_replacement._digest(path)
            if stage_privacy_ledger._signature(path) != before:
                raise ValueError("Publisher presentation input changed")
    return wire.digest(values)


def _mounts(runner, state):
    service = runner.docker.configuration()["services"]["publish"]
    expected_user = f"{os.geteuid()}:{os.getegid()}"
    if service.get("user") != expected_user or service.get("read_only") is not True:
        raise ValueError("Publisher render user or filesystem differs from the supported configuration")
    values = service.get("volumes")
    if not isinstance(values, list):
        raise ValueError("Publisher render mounts are invalid")
    mounts = {}
    for value in values:
        if not isinstance(value, dict) or value.get("target") not in (*TARGETS, "/state"):
            continue
        target = value["target"]
        if (
            target in mounts
            or value.get("type") != "bind"
            or (target != "/state" and not value.get("read_only"))
        ):
            raise ValueError("Publisher render mounts are invalid")
        source = Path(value.get("source", ""))
        if (
            not source.is_absolute()
            or not source.exists()
            or any(path.is_symlink() for path in (source, *source.parents))
        ):
            raise ValueError("Publisher render input is unavailable")
        if "," in str(source):
            raise ValueError("Publisher render input path is unsupported")
        mounts[target] = source
    if "/config/publisher.json" not in mounts or mounts.get("/state") != state:
        raise ValueError("Publisher render inputs do not match the held state")
    return mounts


def _read_existing(destination, expected, request, hold):
    stage_privacy_publisher._private_directory(destination)
    if {path.name for path in destination.iterdir()} != {"release.tar.gz", "receipt.json"}:
        raise ValueError("Held render inventory is invalid")
    receipt_path, archive = destination / "receipt.json", destination / "release.tar.gz"
    for path in (receipt_path, archive):
        stage_privacy_producer._private_file(path)
    receipt = stage_privacy_publisher._read_json(receipt_path)
    if (
        not isinstance(receipt, dict)
        or set(receipt) != set(expected) | {"release_sha256"}
        or any(
            type(receipt.get(key)) is not type(value) or receipt.get(key) != value
            for key, value in expected.items()
        )
        or not isinstance(receipt.get("release_sha256"), str)
    ):
        raise ValueError("Held render belongs to different privacy evidence")
    static_release.verify(request, hold, archive, receipt["release_sha256"])
    return archive, receipt["release_sha256"]


def build(runner, transaction, state, source_archive, source_sha256, snapshot_id, case_sha256, request, hold):
    """Build once, then atomically retain an identical archive for retries."""
    transaction, state, source_archive, request, hold = (
        Path(path).absolute() for path in (transaction, state, source_archive, request, hold)
    )
    stage_privacy_publisher._private_directory(transaction)
    image, runtime = runner.signature()
    mounts = _mounts(runner, state)
    inputs_sha256 = _input_digest(mounts)
    expected = {
        "version": 1,
        "held": True,
        "case_sha256": case_sha256,
        "snapshot_id": snapshot_id,
        "source_release_sha256": source_sha256,
        "publisher_image": image,
        "runtime_sha256": runtime,
        "presentation_inputs_sha256": inputs_sha256,
    }
    destination = transaction / "rendered-site"
    with stage_privacy_publisher._file_lock(transaction / "privacy-render.lock"):
        if any(transaction.glob(".privacy-render-*")):
            raise ValueError("An interrupted privacy renderer needs cleanup")
        if destination.exists() or destination.is_symlink():
            return _read_existing(destination, expected, request, hold)
        work = Path(tempfile.mkdtemp(prefix=".privacy-render-", dir=transaction))
        name = "wtf-adsb-privacy-render-" + uuid.uuid4().hex
        container_checked = True
        try:
            jobs.private_json(work / "container.json", {"version": 1, "container": name})
            incoming = work / "incoming"
            incoming.mkdir(mode=0o700)
            with source_archive.open("rb") as source:
                site = static_release.receiver.read_release(source, source_sha256, incoming)
            snapshot_path = site / "event-snapshot.json"
            if not snapshot_path.is_file() or snapshot_path.stat().st_size > 64 * 1024**2:
                raise ValueError("Privacy render snapshot is invalid")
            snapshot = public_events.loads_strict(snapshot_path.read_bytes())
            if public_events.validate_snapshot(snapshot)["snapshot_id"] != snapshot_id:
                raise ValueError("Privacy render snapshot differs from verified evidence")
            inputs = work / "input"
            inputs.mkdir(mode=0o700)
            public_events.write_json_atomic(inputs / "snapshot.json", snapshot, private=True)
            uid, gid = os.geteuid(), os.getegid()
            command = [
                "docker",
                "run",
                "--name",
                name,
                "--rm",
                "--pull=never",
                "--init",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--pids-limit=256",
                "--memory=4g",
                "--shm-size=256m",
                "--user",
                f"{uid}:{gid}",
                "--tmpfs",
                "/tmp:rw,nosuid,nodev,size=512m,mode=1777",
                "--tmpfs",
                f"/config:rw,nosuid,nodev,size=1m,uid={uid},gid={gid},mode=0700",
                "--mount",
                f"type=bind,source={work},target=/app/artifacts/ghost-theme",
            ]
            for target, source in mounts.items():
                command.extend(("--mount", f"type=bind,source={source},target={target},readonly"))
            command.extend(
                (
                    "--entrypoint",
                    "python",
                    image,
                    "/app/tools/render_privacy_release.py",
                    "--ledger",
                    "/state/ledger.json",
                    "--snapshot",
                    "/app/artifacts/ghost-theme/input/snapshot.json",
                    "--config",
                    "/config/publisher.json",
                    "--output",
                    "/app/artifacts/ghost-theme/rendered",
                )
            )
            container_checked = False
            try:
                result = subprocess.run(command, capture_output=True, timeout=1800, check=True)
            finally:
                subprocess.run(
                    ["docker", "rm", "--force", name], capture_output=True, timeout=30, check=False
                )
                probe = subprocess.run(
                    ["docker", "inspect", name], capture_output=True, timeout=30, check=False
                )
                if probe.returncode != 1 or b"no such object" not in probe.stderr.lower():
                    raise ValueError("Privacy renderer cleanup requires inspection")
                container_checked = True
            if len(result.stdout) > 65536:
                raise ValueError("Privacy renderer returned an oversized receipt")
            report = public_events.loads_strict(result.stdout)
            if (
                not isinstance(report, dict)
                or set(report) != {"release_sha256", "snapshot_id", "files"}
                or report["snapshot_id"] != snapshot_id
                or type(report["files"]) is not int
                or report["files"] < 1
                or not isinstance(report["release_sha256"], str)
            ):
                raise ValueError("Privacy renderer returned an invalid receipt")
            archive = work / "rendered/release.tar.gz"
            stage_privacy_producer._private_file(archive)
            static_release.verify(request, hold, archive, report["release_sha256"])
            output_check = work / "output-check"
            output_check.mkdir(mode=0o700)
            with archive.open("rb") as stream:
                output_site = static_release.receiver.read_release(
                    stream, report["release_sha256"], output_check
                )
            output_snapshot = output_site / "event-snapshot.json"
            if (
                not output_snapshot.is_file()
                or output_snapshot.stat().st_size > 64 * 1024**2
                or public_events.loads_strict(output_snapshot.read_bytes()) != snapshot
            ):
                raise ValueError("Rendered snapshot differs from verified evidence")
            if runner.signature() != (image, runtime) or _input_digest(mounts) != inputs_sha256:
                raise ValueError("Publisher runtime changed during privacy rendering")
            staged = work / "published"
            staged.mkdir(mode=0o700)
            shutil.copyfile(archive, staged / "release.tar.gz")
            (staged / "release.tar.gz").chmod(0o600)
            with (staged / "release.tar.gz").open("rb") as stream:
                os.fsync(stream.fileno())
            jobs.private_json(
                staged / "receipt.json", {**expected, "release_sha256": report["release_sha256"]}
            )
            _read_existing(staged, expected, request, hold)
            stage_privacy_replacement._publish_directory(staged, destination)
        finally:
            if container_checked:
                shutil.rmtree(work)
        return _read_existing(destination, expected, request, hold)
