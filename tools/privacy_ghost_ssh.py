"""Pinned SSH transport for a held, case-bound Ghost receiver."""

import os
import re
import select
import subprocess
import time
from pathlib import Path

from tools import privacy_ghost_coordinator as coordinator
from tools import stage_privacy_producer as producer
from wtf_adsb_publisher import public_events

RECEIVER = "/usr/local/lib/wtf-adsb/privacy-source/tools/privacy_ghost_receive.py"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}\Z")
USER = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,31}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
TOKEN = re.compile(r"[0-9a-f]{32}\Z")
MAX_REPLY = 65536
TIMEOUT = 7200


def _name(value):
    return isinstance(value, str) and NAME.fullmatch(value) and ".." not in value and not value.endswith(".")


def _path(value):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or any(character.isspace() for character in str(path)):
        raise ValueError("SSH credential paths must be absolute private paths")
    producer._private_file(path)
    return path


class Transport:
    def __init__(self, target, identity, known_hosts, host_key_alias):
        if not isinstance(target, str) or target.count("@") != 1:
            raise ValueError("SSH target must name a user and host")
        user, host = target.split("@")
        if not USER.fullmatch(user) or not _name(host) or not _name(host_key_alias):
            raise ValueError("SSH target or host key alias is invalid")
        self.target, self.alias = target, host_key_alias
        self.identity, self.known_hosts = _path(identity), _path(known_hosts)

    def __call__(self, phase, evidence, stream):
        if (
            phase not in coordinator.PHASES | {"site-install", "site-assess", "site-retire"}
            or not isinstance(evidence, dict)
            or set(evidence) != {"token", "package_sha256", "case_sha256", "local_sha256"}
            or not isinstance(evidence["token"], str)
            or not TOKEN.fullmatch(evidence["token"])
            or any(
                not isinstance(evidence[key], str) or not DIGEST.fullmatch(evidence[key])
                for key in ("package_sha256", "case_sha256", "local_sha256")
            )
            or (phase in {"receive", "site-install", "site-assess", "site-retire"}) != (stream is not None)
        ):
            raise ValueError("Invalid Ghost SSH operation")
        _path(self.identity)
        _path(self.known_hosts)
        command = [
            "ssh",
            "-F",
            "/dev/null",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=15",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "GlobalKnownHostsFile=/dev/null",
            "-o",
            "UpdateHostKeys=no",
            "-o",
            "VerifyHostKeyDNS=no",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "ClearAllForwardings=yes",
            "-o",
            "ForwardAgent=no",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ServerAliveCountMax=3",
            "-o",
            "UserKnownHostsFile=" + str(self.known_hosts),
            "-o",
            "HostKeyAlias=" + self.alias,
            "-i",
            str(self.identity),
            self.target,
            "sudo",
            "-n",
            "/usr/bin/python3",
            RECEIVER,
            phase,
            evidence["token"],
            evidence["package_sha256"],
            evidence["case_sha256"],
            evidence["local_sha256"],
        ]
        process = subprocess.Popen(
            command,
            stdin=stream if stream is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        deadline, chunks, size = time.monotonic() + TIMEOUT, [], 0
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Ghost receiver timed out")
                ready, _, _ = select.select([process.stdout], [], [], min(1, remaining))
                if not ready:
                    continue
                chunk = os.read(process.stdout.fileno(), 8192)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_REPLY:
                    raise ValueError("Ghost receiver reply exceeds its limit")
                chunks.append(chunk)
            remaining = deadline - time.monotonic()
            if remaining <= 0 or process.wait(timeout=remaining) != 0:
                raise ValueError("Ghost receiver failed; the transaction remains held")
            return public_events.loads_strict(b"".join(chunks))
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdout.close()
