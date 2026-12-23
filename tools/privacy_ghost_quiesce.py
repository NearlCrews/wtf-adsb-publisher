"""Fence and stop a case-bound Ghost source without activating a replacement.

The calling coordinator must verify the matching local hold before and after
these operations. A successful quiesce intentionally leaves both services
stopped and the website hold in place; it is not a privacy erasure.
"""

import hashlib
import os
import re

from tools import privacy_ghost_baseline as baseline
from tools import privacy_ghost_candidate as candidate
from tools import privacy_ghost_payloads as payloads
from tools import privacy_ghost_source as source
from tools import privacy_ghost_swap as swap
from tools import privacy_ghost_volume as volume
from tools import stage_privacy_publisher as publisher


def _docker_guard():
    if any(name.startswith(("DOCKER_", "COMPOSE_")) for name in os.environ):
        raise ValueError("Ghost cutover requires the default local Docker environment")
    context = candidate._run(["docker", "context", "show"]).decode("utf-8").strip()
    root = candidate._run(["docker", "info", "--format", "{{.DockerRootDir}}"]).decode("utf-8").strip()
    if context != "default" or root != str(swap.VOLUME_ROOT.parent):
        raise ValueError("Ghost cutover requires the default local Docker daemon")


def _manifest(transaction, token, package_sha256, case_sha256, local_sha256):
    package = transaction / "package.tar"
    manifest = baseline.inspect_package(package, package_sha256)
    if (
        manifest["local_transaction_token"] != token
        or manifest["case_sha256"] != case_sha256
        or manifest["local_transaction_sha256"] != local_sha256
    ):
        raise ValueError("Ghost package does not match the held local transaction")
    return manifest


def _volume_identities():
    return {kind: volume.identity(swap._mount(name, kind=kind)) for kind, name in swap.LIVE.items()}


def _record(transaction, token, package_sha256, case_sha256, local_sha256, manifest):
    value = publisher._read_json(transaction / "quiesce.json")
    if (
        not isinstance(value, dict)
        or set(value)
        != {
            "version",
            "token",
            "package_sha256",
            "case_sha256",
            "local_transaction_sha256",
            "guard_sha256",
            "configuration",
            "services",
            "volumes",
        }
        or type(value["version"]) is not int
        or value["version"] != 1
        or value["token"] != token
        or value["package_sha256"] != package_sha256
        or value["case_sha256"] != case_sha256
        or value["local_transaction_sha256"] != local_sha256
        or value["guard_sha256"] != manifest["guard_sha256"]
        or not isinstance(value["configuration"], dict)
        or set(value["configuration"]) != set(swap.CONFIGURATION_FILES)
        or not isinstance(value["services"], dict)
        or set(value["services"]) != {"mysql", "ghost"}
        or any(
            not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{64}", item)
            for item in value["services"].values()
        )
        or not isinstance(value["volumes"], dict)
        or set(value["volumes"]) != set(swap.LIVE)
        or any(
            not isinstance(item, str) or not swap.IDENTITY.fullmatch(item)
            for item in value["volumes"].values()
        )
    ):
        raise ValueError("Invalid Ghost quiesce record")
    return value


def _verify(transaction, token, package_sha256, case_sha256, local_sha256):
    manifest = _manifest(transaction, token, package_sha256, case_sha256, local_sha256)
    payloads.verify(transaction / "payloads", manifest, package_sha256)
    record = _record(transaction, token, package_sha256, case_sha256, local_sha256, manifest)
    swap._control(transaction, token, package_sha256, case_sha256, manifest["guard_sha256"])
    if swap._configuration() != record["configuration"] or _volume_identities() != record["volumes"]:
        raise ValueError("Ghost source configuration or volume identity changed")
    return record


def begin(transaction, token, package_sha256, case_sha256, local_sha256):
    """Validate private inputs, then durably install the website startup hold."""
    swap._require_root()
    transaction = swap._transaction(transaction, token)
    if any(not swap._check_hash(value) for value in (package_sha256, case_sha256, local_sha256)):
        raise ValueError("Invalid Ghost quiesce evidence digest")
    with publisher._file_lock(transaction / "coordinator.lock"):
        _docker_guard()
        manifest = _manifest(transaction, token, package_sha256, case_sha256, local_sha256)
        destination = transaction / "payloads"
        if destination.exists():
            payloads.verify(destination, manifest, package_sha256)
        else:
            payloads.extract(
                transaction / "package.tar", package_sha256, case_sha256, token, local_sha256, destination
            )
        with publisher._file_lock(swap.BACKUP_LOCK):
            swap._secure_read(swap.CONTROL, private=False, directory=True)
            guard = swap._secure_read(swap.GUARD, private=False)
            if hashlib.sha256(guard).hexdigest() != manifest["guard_sha256"]:
                raise ValueError("Ghost startup guard changed")
            services = swap._service_guard({"mysql": "running", "ghost": "running"})
            configuration, identities = swap._configuration(), _volume_identities()
            record_path = transaction / "quiesce.json"
            if record_path.exists():
                record = _record(transaction, token, package_sha256, case_sha256, local_sha256, manifest)
                if (record["services"], record["configuration"], record["volumes"]) != (
                    services,
                    configuration,
                    identities,
                ):
                    raise ValueError("Ghost source changed after quiesce preparation")
            else:
                record = {
                    "version": 1,
                    "token": token,
                    "package_sha256": package_sha256,
                    "case_sha256": case_sha256,
                    "local_transaction_sha256": local_sha256,
                    "guard_sha256": manifest["guard_sha256"],
                    "services": services,
                    "configuration": configuration,
                    "volumes": identities,
                }
                swap._write_new(record_path, record)
            hold = swap.CONTROL / "cutover.hold"
            if not hold.exists() and not hold.is_symlink():
                swap._write_new(
                    hold,
                    {
                        "version": 1,
                        "token": token,
                        "transaction": str(transaction),
                        "package_sha256": package_sha256,
                        "case_sha256": case_sha256,
                    },
                )
            _verify(transaction, token, package_sha256, case_sha256, local_sha256)
    return {"held": True, "prepared": True}


def _states(record):
    states = {}
    for service, container in record["services"].items():
        result = (
            candidate._run(["docker", "inspect", "--format", "{{.State.Running}}", container])
            .decode("ascii")
            .strip()
        )
        if result not in {"true", "false"}:
            raise ValueError("Ghost source container state is invalid")
        states[service] = "running" if result == "true" else "stopped"
    if states == {"mysql": "stopped", "ghost": "running"}:
        raise ValueError("Ghost is running without its MySQL source")
    if swap._service_guard(states) != record["services"]:
        raise ValueError("Ghost source containers changed")
    return states


def quiesce(transaction, token, package_sha256, case_sha256, local_sha256):
    """Stop Ghost, compare its source, and stop MySQL, preserving the hold."""
    swap._require_root()
    transaction = swap._transaction(transaction, token)
    with publisher._file_lock(transaction / "coordinator.lock"), publisher._file_lock(swap.BACKUP_LOCK):
        _docker_guard()
        record = _verify(transaction, token, package_sha256, case_sha256, local_sha256)
        states = _states(record)
        if states["ghost"] == "running":
            candidate._run(["docker", "stop", "--time", "60", record["services"]["ghost"]], timeout=180)
            states = _states(record)
        if states["ghost"] != "stopped":
            raise ValueError("Ghost did not stop")
        dump = transaction / "source.sql.gz"
        if not dump.exists() and not dump.is_symlink():
            if states["mysql"] != "running":
                raise ValueError("Ghost source dump is missing after MySQL stopped")
            source.dump(record["services"]["mysql"], dump)
        baseline.compare_package(
            transaction / "package.tar",
            package_sha256,
            dump,
            swap._mount(swap.LIVE["content"], kind="content"),
        )
        _verify(transaction, token, package_sha256, case_sha256, local_sha256)
        states = _states(record)
        if states["mysql"] == "running":
            candidate._run(["docker", "stop", "--time", "60", record["services"]["mysql"]], timeout=180)
        if _states(record) != {"mysql": "stopped", "ghost": "stopped"}:
            raise ValueError("Ghost source did not stop")
        _verify(transaction, token, package_sha256, case_sha256, local_sha256)
    return {"held": True, "stopped": True}
