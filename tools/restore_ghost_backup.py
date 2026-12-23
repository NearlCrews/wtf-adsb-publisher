"""Rehearse a trusted Ghost backup on an isolated, temporary Docker network."""

import gzip
import json
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import time
import uuid
from pathlib import Path, PurePosixPath

from tools import run_container_job as jobs
from tools import website_backup

MYSQL = "mysql:8.0@sha256:7dcddc01f13bab2f15cde676d44d01f61fc9f99fe7785e86196dfc07d358ae2b"
GHOST = "ghost:6-alpine@sha256:da2b390ea846189117828a85531ce9720ae25823e179815c1e2dbe6241945ceb"
LABEL = "org.wtf-adsb.restore-drill"
HELD_SQL_MARKER = b"-- WTF ADS-B held privacy staging v1\n"


def _allowed_roots(value):
    roots = (value,) if isinstance(value, (str, Path)) else tuple(value)
    if not roots:
        raise ValueError("At least one restore root is required")
    return tuple(Path(root).resolve() for root in roots)


def _command(arguments, *, timeout=120, input=None):
    return subprocess.run(
        arguments,
        check=True,
        timeout=timeout,
        input=input,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ).stdout


def _token_marker(marker, work):
    marker, work = Path(marker), Path(work)
    if marker.exists() or marker.is_symlink():
        raise ValueError("Another Ghost restore drill needs cleanup")
    token = uuid.uuid4().hex
    directory = work / (".ghost-restore-" + token)
    value = {"version": 1, "token": token, "workdir": str(directory.absolute())}
    descriptor, temporary = tempfile.mkstemp(prefix=".ghost-restore-", dir=marker.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, marker, follow_symlinks=False)
        jobs.sync_directory(marker.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return value


def _checked_marker(marker, allowed_root):
    marker, allowed_roots = Path(marker), _allowed_roots(allowed_root)
    if marker.is_symlink() or not marker.is_file():
        raise ValueError("Invalid Ghost restore marker")
    value = jobs.read_json(marker)
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "token", "workdir"}
        or type(value["version"]) is not int
        or value["version"] != 1
        or not isinstance(value["token"], str)
        or not re.fullmatch(r"[0-9a-f]{32}", value["token"])
        or not isinstance(value["workdir"], str)
    ):
        raise ValueError("Invalid Ghost restore marker")
    work = Path(value["workdir"])
    if (
        not work.is_absolute()
        or work.name != ".ghost-restore-" + value["token"]
        or not any(work.parent.resolve().is_relative_to(root) for root in allowed_roots)
        or any(path.is_symlink() for path in (work, work.parent))
    ):
        raise ValueError("Invalid Ghost restore workspace")
    return value, work


def cleanup(marker, allowed_root):
    """Remove only the labeled temporary resources named by a trusted marker."""
    marker = Path(marker)
    if not marker.exists() and not marker.is_symlink():
        return False
    value, work = _checked_marker(marker, allowed_root)
    selector = f"{LABEL}={value['token']}"
    containers = _command(["docker", "ps", "-aq", "--filter", "label=" + selector]).decode().split()
    if containers:
        _command(["docker", "rm", "-f", "-v", *containers], timeout=180)
    volumes = _command(["docker", "volume", "ls", "-q", "--filter", "label=" + selector]).decode().split()
    if volumes:
        _command(["docker", "volume", "rm", *volumes], timeout=180)
    networks = _command(["docker", "network", "ls", "-q", "--filter", "label=" + selector]).decode().split()
    if networks:
        _command(["docker", "network", "rm", *networks], timeout=180)
    if work.exists():
        if not work.is_dir() or work.is_symlink():
            raise ValueError("Invalid Ghost restore workspace")
        shutil.rmtree(work)
        jobs.sync_directory(work.parent)
    marker.unlink()
    jobs.sync_directory(marker.parent)
    return True


def _extract_content(archive_path, destination):
    allowed_links = {
        ("themes", "source"): "/var/lib/ghost/current/content/themes/source",
        ("themes", "casper"): "/var/lib/ghost/current/content/themes/casper",
    }
    with tarfile.open(archive_path, "r:") as bundle:
        with tarfile.open(fileobj=bundle.extractfile("content.tar.gz"), mode="r:gz") as content:
            members, names, links = [], set(), {}
            for item in content:
                parts = PurePosixPath(item.name).parts
                if not parts:
                    continue
                if item.name.startswith("/") or ".." in parts or parts in names:
                    raise ValueError("Unsafe Ghost content path")
                names.add(parts)
                if item.issym() and parts in allowed_links and item.linkname == allowed_links[parts]:
                    links[parts] = item.linkname
                elif item.isfile() or item.isdir():
                    members.append(item)
                else:
                    raise ValueError("Unsafe Ghost content entry")
            if len(names) > website_backup.MAX_FILES:
                raise ValueError("Ghost content has too many entries")
            if any(any(parts[:index] in links for index in range(1, len(parts))) for parts in names):
                raise ValueError("Ghost content enters a symbolic link")
            content.extractall(destination, members=members, filter="data")
            for parts, target in links.items():
                path = destination.joinpath(*parts)
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                path.symlink_to(target)


def _wait(arguments, description, *, timeout=240):
    deadline = time.monotonic() + timeout
    while True:
        try:
            _command(arguments, timeout=15)
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if time.monotonic() >= deadline:
                raise ValueError(description) from None
            time.sleep(2)


def _import_sql(archive_path, container):
    arguments = [
        "docker",
        "exec",
        "-i",
        "-u",
        "0",
        container,
        "sh",
        "-eu",
        "-c",
        'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; exec mysql --user=root ghost',
    ]
    with (
        tarfile.open(archive_path, "r:") as bundle,
        gzip.GzipFile(fileobj=bundle.extractfile("ghost.sql.gz")) as sql,
    ):
        prefix = sql.read(len(HELD_SQL_MARKER))
        if prefix == HELD_SQL_MARKER:
            raise ValueError("Held Ghost privacy data cannot be restored directly")
        process = subprocess.Popen(
            arguments, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        try:
            process.stdin.write(prefix)
            shutil.copyfileobj(sql, process.stdin, length=1024 * 1024)
            process.stdin.close()
            if process.wait(timeout=600) != 0:
                raise ValueError("Ghost database import failed")
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.wait()
            raise


def restore(archive_path, marker, backup_root, *, allowed_root, prepare=None, inspect=None):
    """Import the database and content, then start Ghost without external networking."""
    archive_path, backup_root = Path(archive_path), Path(backup_root)
    if (
        backup_root.is_symlink()
        or not backup_root.is_dir()
        or not any(backup_root.resolve().is_relative_to(root) for root in _allowed_roots(allowed_root))
    ):
        raise ValueError("Invalid Ghost restore root")
    website_backup.verify_ghost(archive_path)
    original = website_backup.digest(archive_path)
    value = _token_marker(marker, backup_root)
    token, work = value["token"], Path(value["workdir"])
    try:
        work.mkdir(mode=0o700)
        content = work / "content"
        content.mkdir(mode=0o700)
        _extract_content(archive_path, content)
        password = secrets.token_urlsafe(24)
        (work / "password").write_text(password)
        (work / "password").chmod(0o600)
        (work / "mysql.env").write_text(
            f"MYSQL_ROOT_PASSWORD={password}\nMYSQL_ROOT_HOST=%\nMYSQL_DATABASE=ghost\n"
        )
        (work / "ghost.env").write_text(
            f"url=http://127.0.0.1:2368\ndatabase__client=mysql\ndatabase__connection__host=wtf-adsb-restore-{token}-mysql\n"
            f"database__connection__user=root\ndatabase__connection__password={password}\ndatabase__connection__database=ghost\n"
        )
        for path in (work / "mysql.env", work / "ghost.env"):
            path.chmod(0o600)
        network, mysql, ghost, volume = (
            f"wtf-adsb-restore-{token}-{name}" for name in ("network", "mysql", "ghost", "data")
        )
        label = f"{LABEL}={token}"
        _command(["docker", "network", "create", "--internal", "--label", label, network])
        _command(["docker", "volume", "create", "--label", label, volume])
        _command(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--name",
                mysql,
                "--network",
                network,
                "--label",
                label,
                "--env-file",
                str(work / "mysql.env"),
                "-v",
                f"{volume}:/var/lib/mysql",
                "-v",
                f"{work / 'password'}:/run/restore-password:ro",
                MYSQL,
                "--event-scheduler=OFF",
            ]
        )
        mysql_shell = 'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; exec mysqladmin --host=127.0.0.1 --user=root ping --silent'
        _wait(
            ["docker", "exec", "-u", "0", mysql, "sh", "-eu", "-c", mysql_shell],
            "Restored MySQL did not start",
        )
        _import_sql(archive_path, mysql)
        query = "MYSQL_PWD=\"$(cat /run/restore-password)\"; export MYSQL_PWD; exec mysql --user=root --batch --skip-column-names ghost -e \"SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='ghost'; SELECT COUNT(*) FROM posts WHERE status='published';\""
        values = _command(["docker", "exec", "-u", "0", mysql, "sh", "-eu", "-c", query]).decode().split()
        if len(values) != 2 or any(not value.isdecimal() for value in values) or int(values[0]) < 1:
            raise ValueError("Restored Ghost database failed its checks")
        prepared = prepare(mysql) if prepare is not None else None
        _command(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--name",
                ghost,
                "--network",
                network,
                "--label",
                label,
                "--env-file",
                str(work / "ghost.env"),
                "-v",
                f"{content}:/var/lib/ghost/content",
                GHOST,
            ]
        )
        probe = "fetch('http://127.0.0.1:2368/ghost/api/admin/site/').then(r=>process.exit(r.status===200?0:1)).catch(()=>process.exit(1))"
        _wait(
            ["docker", "exec", ghost, "node", "-e", probe], "Restored Ghost did not become ready", timeout=300
        )
        result = {"tables": int(values[0]), "published_posts": int(values[1])}
        if prepare is not None:
            result["preparation"] = prepared
        if inspect is not None:
            result["inspection"] = inspect(mysql, ghost)
        if website_backup.digest(archive_path) != original:
            raise ValueError("Ghost archive changed during restore")
        return result
    finally:
        cleanup(marker, allowed_root)
