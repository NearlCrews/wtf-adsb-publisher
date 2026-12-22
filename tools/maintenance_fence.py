"""Own and recover a publisher launch fence during offline maintenance."""

import json
import os
import re
import tempfile
import uuid
from pathlib import Path

from tools import run_container_job as jobs


def _exists(path):
    return path.exists() or path.is_symlink()


def _marker(path):
    value = jobs.read_json(path)
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "token", "running"}
        or type(value["version"]) is not int
        or value["version"] != 1
        or not isinstance(value["token"], str)
        or not re.fullmatch(r"[0-9a-f]{32}", value["token"])
        or not isinstance(value["running"], dict)
        or set(value["running"]) != {"engine", "discoveries"}
        or any(type(item) is not bool for item in value["running"].values())
    ):
        raise ValueError("Invalid maintenance recovery marker")
    return value


def begin(runner, marker, running):
    """Record the original state before exclusively installing a launch hold."""
    marker = Path(marker)
    hold = Path(runner.config["activation_hold"])
    if marker.absolute() == hold.absolute():
        raise ValueError("Recovery marker and launch hold must be distinct")
    if set(running) != {"engine", "discoveries"} or any(type(item) is not bool for item in running.values()):
        raise ValueError("Record both original service states")
    with jobs.locked(runner.directory / "launch.lock", wait=True):
        if _exists(marker) or _exists(hold):
            raise ValueError("Another maintenance operation or launch hold already exists")
        value = {"version": 1, "token": uuid.uuid4().hex, "running": dict(running)}
        jobs.private_json(marker, value)
        descriptor, name = tempfile.mkstemp(prefix=".maintenance-", dir=hold.parent)
        try:
            with os.fdopen(descriptor, "w") as stream:
                json.dump({"maintenance_token": value["token"]}, stream)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            # Linking publishes complete contents without replacing any other hold.
            os.link(name, hold, follow_symlinks=False)
            jobs.sync_directory(hold.parent)
        finally:
            Path(name).unlink(missing_ok=True)
        return value


def recover(runner, marker, restart):
    """Restore recorded services, then release only this operation's hold.

    The restart callback must fail if a service that was running cannot be
    restored. Failure leaves the durable marker and hold for another attempt.
    """
    marker = Path(marker)
    hold = Path(runner.config["activation_hold"])
    with jobs.locked(runner.directory / "launch.lock", wait=True):
        if not _exists(marker):
            return False
        if marker.is_symlink() or not marker.is_file():
            raise ValueError("Invalid maintenance recovery marker")
        value = _marker(marker)
        if _exists(hold):
            if hold.is_symlink() or not hold.is_file():
                raise ValueError("Maintenance hold belongs to another operation")
            if jobs.read_json(hold) != {"maintenance_token": value["token"]}:
                raise ValueError("Maintenance hold belongs to another operation")
        restart(value["running"])
        if _exists(hold):
            hold.unlink()
            jobs.sync_directory(hold.parent)
        marker.unlink()
        jobs.sync_directory(marker.parent)
        return True
