"""Inspect stopped Ghost volumes for a recoverable held cutover.

The caller must hold the website backup lock and fence every writer throughout
inspection and installation. Digests cover file bytes, paths, ownership, modes,
and the few Ghost/MySQL links supported by the current deployment.
"""

import hashlib
import os
import re
import stat
from pathlib import Path

from tools import stage_privacy_ghost_content, website_backup

MYSQL_LINKS = {"mysql.sock": "/var/run/mysqld/mysqld.sock"}
MAX_BYTES = website_backup.MAX_GHOST_UNCOMPRESSED_BYTES
MAX_ENTRIES = website_backup.MAX_FILES
FIELDS = (
    "st_dev",
    "st_ino",
    "st_mode",
    "st_uid",
    "st_gid",
    "st_nlink",
    "st_size",
    "st_mtime_ns",
    "st_ctime_ns",
)
MOUNT_LIMIT = 16 * 1024 * 1024


def _mountpoints():
    with open("/proc/self/mountinfo", "rb") as stream:
        raw = stream.read(MOUNT_LIMIT + 1)
    if len(raw) > MOUNT_LIMIT:
        raise ValueError("Ghost host mount table exceeds its limit")
    mounts = []
    for line in raw.splitlines():
        fields = line.split(b" ")
        if len(fields) < 10 or b"-" not in fields:
            raise ValueError("Ghost host mount table is invalid")
        name = re.sub(rb"\\([0-7]{3})", lambda match: bytes([int(match[1], 8)]), fields[4])
        path = Path(os.fsdecode(name))
        if not path.is_absolute():
            raise ValueError("Ghost host mount table is invalid")
        mounts.append(path)
    return mounts


def _no_nested_mounts(root):
    if any(path == root or root in path.parents for path in _mountpoints()):
        raise ValueError("Ghost volume contains a nested mount")


def identity(path):
    """Return an inode identity without following a symbolic link."""
    path = Path(path).absolute()
    if ".." in path.parts or any(item.is_symlink() for item in (path, *path.parents)):
        raise ValueError("Invalid Ghost volume path")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("Ghost volume is not a directory")
    return f"{info.st_dev}:{info.st_ino}"


def _same(left, right):
    return all(getattr(left, field) == getattr(right, field) for field in FIELDS)


def _frame(digest, value):
    digest.update(len(value).to_bytes(8, "big"))
    digest.update(value)


def digest_tree(root, kind):
    """Hash a stable volume tree without following links or crossing filesystems."""
    root = Path(root).absolute()
    identity(root)
    _no_nested_mounts(root)
    links = {"mysql": MYSQL_LINKS, "content": stage_privacy_ghost_content.ALLOWED_LINKS}.get(kind)
    if links is None:
        raise ValueError("Invalid Ghost volume kind")
    initial = root.lstat()
    entries, total = {root: initial}, 0
    digest = hashlib.sha256()
    _frame(digest, b"wtf-adsb-ghost-volume-v1")
    _frame(digest, kind.encode("ascii"))

    def add(path, info, content):
        relative = os.fsencode(str(path.relative_to(root)))
        _frame(digest, relative)
        _frame(digest, str(stat.S_IMODE(info.st_mode)).encode("ascii"))
        _frame(digest, str(info.st_uid).encode("ascii"))
        _frame(digest, str(info.st_gid).encode("ascii"))
        _frame(digest, content)

    def walk_error(_error):
        raise ValueError("Ghost volume could not be inspected")

    add(root, initial, b"directory")
    for parent, directories, files in os.walk(root, topdown=True, followlinks=False, onerror=walk_error):
        directories.sort(key=os.fsencode)
        files.sort(key=os.fsencode)
        for name in sorted(directories + files, key=os.fsencode):
            path = Path(parent) / name
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            if info.st_dev != initial.st_dev or len(entries) >= MAX_ENTRIES:
                raise ValueError("Ghost volume has a nested filesystem or too many entries")
            entries[path] = info
            if stat.S_ISDIR(info.st_mode):
                add(path, info, b"directory")
            elif stat.S_ISLNK(info.st_mode):
                target = os.readlink(path)
                if links.get(relative) != target:
                    raise ValueError("Ghost volume has an unsupported symbolic link")
                add(path, info, b"link\0" + os.fsencode(target))
            elif stat.S_ISREG(info.st_mode):
                if info.st_nlink != 1:
                    raise ValueError("Ghost volume has a hard-linked file")
                total += info.st_size
                if total > MAX_BYTES:
                    raise ValueError("Ghost volume exceeds its size limit")
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as stream:
                    before = os.fstat(stream.fileno())
                    if not _same(info, before) or not stat.S_ISREG(before.st_mode):
                        raise ValueError("Ghost volume changed during inspection")
                    checksum, count = hashlib.sha256(), 0
                    while chunk := stream.read(1024 * 1024):
                        count += len(chunk)
                        if count > before.st_size:
                            raise ValueError("Ghost volume changed during inspection")
                        checksum.update(chunk)
                    after = os.fstat(stream.fileno())
                if count != before.st_size or not _same(before, after):
                    raise ValueError("Ghost volume changed during inspection")
                add(path, info, b"file\0" + str(info.st_size).encode("ascii") + b"\0" + checksum.digest())
            else:
                raise ValueError("Ghost volume contains an unsupported entry")
    for path, before in entries.items():
        if not _same(before, path.lstat()):
            raise ValueError("Ghost volume changed during inspection")
    _no_nested_mounts(root)
    return digest.hexdigest()
