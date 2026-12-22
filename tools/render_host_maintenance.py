#!/usr/bin/env python3
"""Render private host maintenance scripts and units into a new directory."""

import argparse
import json
import os
import re
import stat
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "deploy/host/templates"
PATHS = {
    "engine_root",
    "publisher_root",
    "host_root",
    "systemd_root",
    "remote_ssh",
    "flightaware_key",
    "user_units",
}
NAMES = {"user", "ssh_user", "peer_hint"}
TOKEN = re.compile(r"@@([A-Z_]+)@@")


def _settings(value):
    if not isinstance(value, dict) or set(value) != PATHS | NAMES:
        raise ValueError("Host maintenance settings have missing or unexpected keys")
    for key in PATHS:
        path = value[key]
        if (
            not isinstance(path, str)
            or not re.fullmatch(r"/[A-Za-z0-9_./-]+", path)
            or path.endswith("/")
            or any(part in {".", ".."} for part in path.split("/"))
            or "//" in path
        ):
            raise ValueError("Host maintenance paths must be simple absolute paths")
    for key in NAMES:
        if not isinstance(value[key], str) or not re.fullmatch(r"[a-z_][a-z0-9_.-]{0,63}", value[key]):
            raise ValueError("Host maintenance names must be lowercase and contain no shell metacharacters")
    return value


def render(settings, destination):
    """Create reviewable private files without installing or starting services."""
    settings = _settings(settings)
    destination = Path(destination)
    if any(
        path.is_symlink() for path in (destination, *destination.parents)
    ) or destination.resolve().is_relative_to(ROOT.resolve()):
        raise ValueError("Render into a new private directory outside the checkout")
    destination.mkdir(mode=0o700)
    templates = sorted(TEMPLATES.rglob("*.in"))
    if not templates:
        raise ValueError("Host maintenance templates are missing")
    written = 0
    for template in templates:
        if template.is_symlink() or not template.is_file():
            raise ValueError("Invalid host maintenance template")
        relative = template.relative_to(TEMPLATES).with_suffix("")
        target = destination / relative
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

        def substitute(match):
            key = match[1].lower()
            if key not in settings:
                raise ValueError("Unknown host maintenance template token")
            return settings[key]

        content = TOKEN.sub(substitute, template.read_text())
        if "@@" in content:
            raise ValueError("Unresolved host maintenance template token")
        descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(content)
            if relative.parts[0] == "scripts":
                os.fchmod(stream.fileno(), 0o700)
            stream.flush()
            os.fsync(stream.fileno())
        written += 1
    for directory in sorted((path for path in destination.rglob("*") if path.is_dir()), reverse=True):
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    for directory in (destination, destination.parent):
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return {"files": written}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, required=True, help="Private JSON settings file")
    parser.add_argument(
        "--destination", type=Path, required=True, help="New private directory outside the checkout"
    )
    args = parser.parse_args()
    descriptor = os.open(args.settings, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "r") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_size > 64 * 1024
        ):
            parser.error("The settings file must belong to this user and be private")
        settings = json.load(stream)
    print(json.dumps(render(settings, args.destination)))


if __name__ == "__main__":
    main()
