"""Prepare isolated Ghost replacement volumes without changing source volumes.

This module is a building block for a held cutover. Callers must fence writers,
verify the package and source baseline, and journal the token before calling it.
The resulting volumes contain sensitive data and are not activated by this module.
"""

import gzip
import hashlib
import json
import os
import re
import select
import stat
import subprocess
import tarfile
import time
from pathlib import Path, PurePosixPath

from tools import privacy_ghost_baseline, website_backup
from tools import restore_ghost_backup as restore
from tools import stage_privacy_ghost_content as ghost_content
from tools import stage_privacy_ghost_database as ghost_database

LABEL = "org.wtf-adsb.privacy-candidate"
TOKEN = re.compile(r"[0-9a-f]{32}\Z")
VOLUME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{1,254}\Z")
MAX_SQL = ghost_database.MAX_DUMP_BYTES
IMPORT_TIMEOUT = 1800
MIN_FREE_KIB = ghost_database.MIN_FREE_BYTES // 1024
SIGNATURE_FIELDS = (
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
MYSQL_COPY_SCRIPT = (
    'test -d /source/mysql; test -d /source/ghost; test -z "$(ls -A /destination)"; '
    "needed=$(du --apparent-size -skx /source | cut -f1); "
    "free=$(df -Pk /destination | awk 'NR==2 {print $4}'); "
    'case "$needed:$free" in *[!0-9:]*|:*) exit 1;; esac; '
    f'test "$needed" -le {MAX_SQL // 1024}; test "$free" -ge "$((needed + {MIN_FREE_KIB}))"; '
    "cp -a /source/. /destination/"
)


def _name(token, suffix):
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ValueError("Invalid privacy candidate token")
    if suffix not in {
        "mysql",
        "copy",
        "server",
        "content",
        "content-copy",
        "identity",
        "inspect",
        "ghost",
        "anchor",
    }:
        raise ValueError("Invalid privacy candidate resource")
    return f"wtf-adsb-privacy-{token}-{suffix}"


def _run(arguments, *, timeout=120):
    return subprocess.run(
        arguments, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout
    ).stdout


def _volume(name):
    if not isinstance(name, str) or not VOLUME.fullmatch(name):
        raise ValueError("Invalid Ghost source volume")
    value = json.loads(_run(["docker", "volume", "inspect", name]))
    if len(value) != 1 or value[0].get("Name") != name or value[0].get("Driver") != "local":
        raise ValueError("Ghost source volume is not a local named volume")
    if value[0].get("Options"):
        raise ValueError("Ghost source volume has unsupported driver options")
    return value[0]


def _unused(name):
    if _run(["docker", "ps", "-q", "--filter", "volume=" + name]).strip():
        raise ValueError("Ghost source volume is still in use")


def _private_file(path, *, secret=False):
    path = Path(path).absolute()
    if ".." in path.parts or "," in str(path) or any(item.is_symlink() for item in (path, *path.parents)):
        raise ValueError("Invalid Ghost candidate input")
    info, parent = path.stat(), path.parent.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or parent.st_mode & 0o077:
        raise ValueError("Ghost candidate inputs must be private regular files")
    if not secret and (info.st_uid != os.geteuid() or parent.st_uid != os.geteuid()):
        raise ValueError("Ghost candidate inputs must be owned by the caller")
    return path


def _label(token):
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ValueError("Invalid privacy candidate token")
    return f"{LABEL}={token}"


def _unchanged(path, before):
    after = path.stat()
    return all(getattr(before, field) == getattr(after, field) for field in SIGNATURE_FIELDS)


def _signature(path):
    info = path.stat()
    return [getattr(info, field) for field in SIGNATURE_FIELDS]


def _container_exists(name):
    names = (
        _run(["docker", "ps", "-a", "--filter", "name=" + name, "--format", "{{.Names}}"])
        .decode()
        .splitlines()
    )
    return name in names


def _volume_exists(name):
    names = (
        _run(["docker", "volume", "ls", "--filter", "name=" + name, "--format", "{{.Name}}"])
        .decode()
        .splitlines()
    )
    return name in names


def _require_container_absent(name):
    if _container_exists(name):
        raise FileExistsError("Ghost candidate container already exists")


def _remove_container(name, token):
    if not _container_exists(name):
        return
    label = (
        _run(["docker", "inspect", "--format", '{{ index .Config.Labels "' + LABEL + '" }}', name])
        .decode()
        .strip()
    )
    if label != token:
        raise ValueError("Privacy candidate container identity changed")
    _run(["docker", "rm", "--force", name], timeout=180)


def _remove_volume(name, token):
    if not _volume_exists(name):
        return
    value = json.loads(_run(["docker", "volume", "inspect", name]))
    if len(value) != 1 or value[0].get("Name") != name or (value[0].get("Labels") or {}).get(LABEL) != token:
        raise ValueError("Privacy candidate volume identity changed")
    _unused(name)
    _run(["docker", "volume", "rm", name], timeout=180)


def _volume_identity(volume, token):
    name = _name(token, "inspect")
    _require_container_absent(name)
    try:
        value = (
            _run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--pull=never",
                    "--name",
                    name,
                    "--label",
                    _label(token),
                    "--network=none",
                    "--read-only",
                    "--mount",
                    f"type=volume,source={volume},target=/volume,readonly,volume-nocopy",
                    "--entrypoint",
                    "stat",
                    restore.MYSQL,
                    "-c",
                    "%d:%i",
                    "/volume",
                ]
            )
            .decode("ascii")
            .strip()
        )
    finally:
        _remove_container(name, token)
    if not re.fullmatch(r"[0-9]+:[0-9]+", value):
        raise ValueError("Invalid Ghost candidate volume identity")
    return value


def cleanup(token, *, identities=None):
    """Discard only uninstalled candidates whose recorded identities still match.

    After a volume exchange, candidate names hold the original data. Their
    identities will no longer match and this function refuses to delete them.
    """
    _label(token)
    if identities is None:
        identities = {}
    if not isinstance(identities, dict) or set(identities) - {"mysql", "content"}:
        raise ValueError("Invalid Ghost candidate identities")
    for suffix in ("ghost", "server", "copy", "content-copy", "identity", "inspect"):
        _remove_container(_name(token, suffix), token)
    for suffix in ("mysql", "content"):
        name = _name(token, suffix)
        if not _volume_exists(name):
            continue
        value = json.loads(_run(["docker", "volume", "inspect", name]))
        if (
            len(value) != 1
            or value[0].get("Name") != name
            or (value[0].get("Labels") or {}).get(LABEL) != token
        ):
            raise ValueError("Privacy candidate volume identity changed")
        if not isinstance(identities.get(suffix), str) or _volume_identity(name, token) != identities[suffix]:
            raise ValueError("Ghost candidate volume may contain original data")
    _remove_container(_name(token, "anchor"), token)
    for suffix in ("mysql", "content"):
        _remove_volume(_name(token, suffix), token)


def _create_volume(volume, token):
    if _volume_exists(volume):
        raise FileExistsError("Ghost candidate volume already exists")
    _run(["docker", "volume", "create", "--label", _label(token), volume])
    value = _volume(volume)
    if (value.get("Labels") or {}).get(LABEL) != token:
        raise ValueError("Ghost candidate volume identity changed")


def _mysql_command(container, sql):
    shell = (
        'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; '
        'exec mysql --protocol=socket --user=root --batch --skip-column-names "$@"'
    )
    return _run(["docker", "exec", "-u", "0", container, "sh", "-eu", "-c", shell, "--", "-e", sql])


def _import_sql(container, source):
    shell = (
        'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; '
        "exec mysql --protocol=socket --user=root ghost"
    )
    process = subprocess.Popen(
        ["docker", "exec", "-i", "-u", "0", container, "sh", "-eu", "-c", shell],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline, total = time.monotonic() + IMPORT_TIMEOUT, 0
    try:
        os.set_blocking(process.stdin.fileno(), False)
        with gzip.open(source, "rb") as stream:
            if stream.read(len(ghost_database.HELD_SQL_PREFIX)) != ghost_database.HELD_SQL_PREFIX:
                raise ValueError("Ghost candidate SQL is not held")
            while chunk := stream.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_SQL:
                    raise ValueError("Ghost candidate SQL exceeds its limit")
                view = memoryview(chunk)
                while view:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Ghost candidate SQL import timed out")
                    _, ready, _ = select.select([], [process.stdin], [], min(remaining, 1))
                    if ready:
                        view = view[os.write(process.stdin.fileno(), view) :]
                    elif process.poll() is not None:
                        raise ValueError("Ghost candidate SQL import stopped")
        process.stdin.close()
        remaining = deadline - time.monotonic()
        if remaining <= 0 or process.wait(timeout=remaining) != 0:
            raise ValueError("Ghost candidate SQL import failed")
    except BaseException:
        if process.poll() is None:
            process.kill()
        process.wait()
        raise


class _DeadlineReader:
    def __init__(self, process, deadline):
        self.process, self.deadline = process, deadline

    def read(self, size):
        while True:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Ghost source verification timed out")
            ready, _, _ = select.select([self.process.stdout], [], [], min(1, remaining))
            if ready:
                return os.read(self.process.stdout.fileno(), size)
            if self.process.poll() is not None:
                return b""


def _verify_source(container, package):
    with tarfile.open(package, "r:") as archive:
        with gzip.GzipFile(fileobj=archive.extractfile("source.sql.gz")) as source:
            expected = privacy_ghost_baseline.sql_digest(source)
    process = subprocess.Popen(
        ["docker", "exec", "-u", "0", container, "sh", "-eu", "-c", ghost_database.MYSQL_DUMP],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + ghost_database.DUMP_TIMEOUT
    try:
        actual = privacy_ghost_baseline.sql_digest(_DeadlineReader(process, deadline))
        remaining = deadline - time.monotonic()
        if remaining <= 0 or process.wait(timeout=remaining) != 0:
            raise ValueError("Ghost source verification failed")
        if actual != expected:
            raise ValueError("Cloned Ghost database changed since the backup")
    except BaseException:
        if process.poll() is None:
            process.kill()
        process.wait()
        raise
    finally:
        process.stdout.close()


def _bound_package(source_package, package_sha256, token, case_sha256, local_transaction_sha256):
    _label(token)
    source_package = _private_file(source_package)
    before = source_package.stat()
    manifest = privacy_ghost_baseline.inspect_package(source_package, package_sha256)
    if (
        manifest["local_transaction_token"] != token
        or manifest["case_sha256"] != case_sha256
        or manifest["local_transaction_sha256"] != local_transaction_sha256
        or not _unchanged(source_package, before)
    ):
        raise ValueError("Ghost candidate does not match its held case")
    return source_package, before, manifest


def _bound_payload(path, before, expected):
    if before.st_size != expected["size"]:
        raise ValueError("Ghost candidate payload does not match its package")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected["sha256"]:
            raise ValueError("Ghost candidate payload does not match its package")
    if not _unchanged(path, before):
        raise ValueError("Ghost candidate payload changed")


def prepare_mysql(
    source_volume,
    held_sql,
    root_password,
    token,
    *,
    source_package,
    package_sha256,
    case_sha256,
    local_transaction_sha256,
    record_identity,
):
    """Clone stopped MySQL data, then replace only Ghost's database in isolation.

    The caller journals the allocation before invoking this function and must
    durably record the volume identity in `record_identity` before it returns.
    Cleanup requires those identities and refuses exchanged original volumes.
    """
    held_sql, root_password = _private_file(held_sql), _private_file(root_password, secret=True)
    before_sql = held_sql.stat()
    before_password = root_password.stat()
    password_signature = [getattr(before_password, field) for field in SIGNATURE_FIELDS]
    source_package, before_package, manifest = _bound_package(
        source_package, package_sha256, token, case_sha256, local_transaction_sha256
    )
    _bound_payload(held_sql, before_sql, manifest["payloads"]["staged.sql.gz"])
    with gzip.open(held_sql, "rb") as stream:
        if stream.read(len(ghost_database.HELD_SQL_PREFIX)) != ghost_database.HELD_SQL_PREFIX:
            raise ValueError("Ghost candidate SQL is not held")
    source = _volume(source_volume)
    _unused(source_volume)
    volume, copy, server = (_name(token, suffix) for suffix in ("mysql", "copy", "server"))
    if volume == source_volume:
        raise ValueError("Ghost candidate cannot use the source volume")
    for name in (copy, server):
        _require_container_absent(name)
    # A deterministic preexisting name might contain another operation's data.
    # Never adopt or remove it without the caller's explicit recovery step.
    label = _label(token)
    created = False
    identity = None
    try:
        _create_volume(volume, token)
        created = True
        identity = _volume_identity(volume, token)
        record_identity("mysql", identity)
        _unused(source_volume)
        _run(
            [
                "docker",
                "run",
                "--rm",
                "--pull=never",
                "--name",
                copy,
                "--label",
                label,
                "--network=none",
                "--read-only",
                "--mount",
                f"type=volume,source={source_volume},target=/source,readonly,volume-nocopy",
                "--mount",
                f"type=volume,source={volume},target=/destination,volume-nocopy",
                "--entrypoint",
                "sh",
                restore.MYSQL,
                "-eu",
                "-c",
                MYSQL_COPY_SCRIPT,
            ],
            timeout=1800,
        )
        if _volume(source_volume) != source:
            raise ValueError("Ghost source volume changed during cloning")
        _unused(source_volume)
        _run(
            [
                "docker",
                "run",
                "--detach",
                "--pull=never",
                "--name",
                server,
                "--label",
                label,
                "--network=none",
                "--mount",
                f"type=volume,source={volume},target=/var/lib/mysql,volume-nocopy",
                "--mount",
                f"type=bind,source={root_password},target=/run/restore-password,readonly",
                restore.MYSQL,
                "mysqld",
                "--skip-networking",
                "--event-scheduler=OFF",
            ]
        )
        ping = 'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; exec mysqladmin --protocol=socket --user=root ping --silent'
        restore._wait(
            ["docker", "exec", "-u", "0", server, "sh", "-eu", "-c", ping], "Candidate MySQL did not start"
        )
        _verify_source(server, source_package)
        if not _unchanged(source_package, before_package) or not _unchanged(held_sql, before_sql):
            raise ValueError("Ghost candidate input changed during source verification")
        charset = (
            _mysql_command(
                server,
                "SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME FROM INFORMATION_SCHEMA.SCHEMATA WHERE SCHEMA_NAME='ghost'",
            )
            .decode("ascii")
            .strip()
            .split()
        )
        if len(charset) != 2 or any(not re.fullmatch(r"[A-Za-z0-9_]+", value) for value in charset):
            raise ValueError("Candidate Ghost database settings are invalid")
        _mysql_command(
            server,
            f"DROP DATABASE `ghost`; CREATE DATABASE `ghost` CHARACTER SET {charset[0]} COLLATE {charset[1]}",
        )
        _import_sql(server, held_sql)
        if (
            not _unchanged(held_sql, before_sql)
            or not _unchanged(root_password, before_password)
            or not _unchanged(source_package, before_package)
        ):
            raise ValueError("Ghost candidate input changed during preparation")
        if (
            _mysql_command(
                server, "SELECT 1 FROM INFORMATION_SCHEMA.SCHEMATA WHERE SCHEMA_NAME='ghost'"
            ).strip()
            != b"1"
        ):
            raise ValueError("Prepared Ghost database is missing")
        _run(["docker", "stop", "--time", "60", server], timeout=180)
        _remove_container(server, token)
        _unused(volume)
        if _volume_identity(volume, token) != identity:
            raise ValueError("Ghost candidate volume changed during preparation")
        if (
            not _unchanged(held_sql, before_sql)
            or not _unchanged(root_password, before_password)
            or not _unchanged(source_package, before_package)
        ):
            raise ValueError("Ghost candidate input changed during preparation")
        return {
            "volume": volume,
            "identity": identity,
            "root_password_signature": password_signature,
            "held": True,
        }
    except BaseException:
        if created:
            _remove_container(server, token)
            _remove_container(copy, token)
            if identity is not None:
                if _volume_identity(volume, token) != identity:
                    raise ValueError("Ghost candidate volume may contain original data") from None
                _remove_volume(volume, token)
        raise


def _validate_content(path):
    names, links, total = {}, set(), 0
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            if member.name == ".":
                name = ""
            elif member.name.startswith("./"):
                name = member.name[2:].rstrip("/")
                if not name or any(part in {".", ".."} for part in name.split("/")):
                    raise ValueError("Invalid Ghost candidate content path")
                if str(PurePosixPath(name)) != name:
                    raise ValueError("Invalid Ghost candidate content path")
            else:
                raise ValueError("Invalid Ghost candidate content path")
            if name in names or len(names) >= website_backup.MAX_FILES:
                raise ValueError("Duplicate or excessive Ghost candidate content")
            if member.isdir():
                kind = "directory"
            elif member.isfile():
                total += member.size
                if member.size < 0 or total > website_backup.MAX_GHOST_UNCOMPRESSED_BYTES:
                    raise ValueError("Ghost candidate content exceeds its size limit")
                with archive.extractfile(member) as stream:
                    hashlib.file_digest(stream, "sha256")
                kind = "file"
            elif member.issym() and ghost_content.ALLOWED_LINKS.get(name) == member.linkname:
                links.add(name)
                kind = "link"
            else:
                raise ValueError("Unsupported Ghost candidate content entry")
            names[name] = kind
    if names.get("") != "directory":
        raise ValueError("Ghost candidate content has no root directory")
    for name in names:
        parts = PurePosixPath(name).parts
        if any("/".join(parts[:index]) in links for index in range(1, len(parts))):
            raise ValueError("Ghost candidate content enters a symbolic link")
        if any(
            names.get("/".join(parts[:index]), "directory") != "directory" for index in range(1, len(parts))
        ):
            raise ValueError("Ghost candidate content has a non-directory parent")
    return total


def prepare_content(
    held_content,
    token,
    *,
    source_package,
    package_sha256,
    case_sha256,
    local_transaction_sha256,
    record_identity,
):
    """Extract held content after the caller journals the pending allocation.

    The identity callback must durably record its arguments before returning.
    """
    held_content = _private_file(held_content)
    before = held_content.stat()
    source_package, before_package, manifest = _bound_package(
        source_package, package_sha256, token, case_sha256, local_transaction_sha256
    )
    _bound_payload(held_content, before, manifest["payloads"]["staged-content.tar.gz"])
    required_kib = (_validate_content(held_content) + 1023) // 1024 + MIN_FREE_KIB
    volume, copy, identity = (_name(token, suffix) for suffix in ("content", "content-copy", "identity"))
    label = _label(token)
    created = False
    volume_identity = None
    for name in (copy, identity):
        _require_container_absent(name)
    checking_identity = False
    try:
        checking_identity = True
        user = (
            _run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--pull=never",
                    "--name",
                    identity,
                    "--label",
                    label,
                    "--network=none",
                    "--entrypoint",
                    "sh",
                    restore.GHOST,
                    "-eu",
                    "-c",
                    "id -u node; id -g node",
                ]
            )
            .decode("ascii")
            .split()
        )
        checking_identity = False
        if user != ["1000", "1000"]:
            raise ValueError("Ghost image content ownership changed")
        _create_volume(volume, token)
        created = True
        volume_identity = _volume_identity(volume, token)
        record_identity("content", volume_identity)
        _run(
            [
                "docker",
                "run",
                "--rm",
                "--pull=never",
                "--name",
                copy,
                "--label",
                label,
                "--network=none",
                "--read-only",
                "--mount",
                f"type=volume,source={volume},target=/destination,volume-nocopy",
                "--mount",
                f"type=bind,source={held_content},target=/held.tar.gz,readonly",
                "--entrypoint",
                "sh",
                restore.MYSQL,
                "-eu",
                "-c",
                'test -z "$(ls -A /destination)"; '
                "free=$(df -Pk /destination | awk 'NR==2 {print $4}'); "
                "case \"$free\" in *[!0-9]*|'') exit 1;; esac; "
                f'test "$free" -ge {required_kib}; '
                "tar -xzf /held.tar.gz --no-same-owner --no-same-permissions -C /destination; "
                "chown -hR 1000:1000 /destination",
            ],
            timeout=1800,
        )
        if not _unchanged(held_content, before) or not _unchanged(source_package, before_package):
            raise ValueError("Ghost candidate input changed during preparation")
        _unused(volume)
        if _volume_identity(volume, token) != volume_identity:
            raise ValueError("Ghost candidate volume changed during preparation")
        if not _unchanged(held_content, before) or not _unchanged(source_package, before_package):
            raise ValueError("Ghost candidate input changed during preparation")
        return {"volume": volume, "identity": volume_identity, "held": True}
    except BaseException:
        if checking_identity:
            _remove_container(identity, token)
        if created:
            _remove_container(copy, token)
            if volume_identity is not None:
                if _volume_identity(volume, token) != volume_identity:
                    raise ValueError("Ghost candidate volume may contain original data") from None
                _remove_volume(volume, token)
        raise
