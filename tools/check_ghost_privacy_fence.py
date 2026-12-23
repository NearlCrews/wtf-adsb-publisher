#!/usr/bin/env python3
"""Rehearse Ghost and MySQL startup fences with isolated synthetic data."""

import gzip
import io
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import (
    privacy_ghost_baseline,  # noqa: E402
    stage_privacy_publisher,  # noqa: E402
)
from tools import restore_ghost_backup as restore  # noqa: E402


def _command(arguments, *, timeout=120):
    return restore._command(arguments, timeout=timeout)


def _wait_stopped(container):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        result = _command(
            ["docker", "inspect", "--format", "{{.State.Status}} {{.State.ExitCode}}", container]
        )
        status = result.decode().strip().split()
        if status == ["exited", "75"]:
            return
        if status and status[0] in {"exited", "dead"}:
            raise ValueError("Privacy guard failed with an unexpected exit status")
        time.sleep(0.2)
    raise ValueError("Privacy guard did not stop the service")


def main():
    base = ROOT / "artifacts/.ghost-privacy-fence-check"
    if any(path.is_symlink() for path in (base, *base.parents)):
        raise ValueError("Invalid privacy fence test workspace")
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    stage_privacy_publisher._private_directory(base)
    marker = base / "restore.json"
    with stage_privacy_publisher._file_lock(base / "check.lock"):
        restore.cleanup(marker, base)
        record = restore._token_marker(marker, base)
        token, work = record["token"], Path(record["workdir"])
        label = f"{restore.LABEL}={token}"
        network, mysql, ghost, mysql_volume, ghost_volume = (
            f"wtf-adsb-restore-{token}-{name}" for name in ("network", "mysql", "ghost", "data", "content")
        )
        try:
            work.mkdir(mode=0o700)
            control = work / "control"
            control.mkdir(mode=0o755)
            control.chmod(0o755)
            password = secrets.token_urlsafe(24)
            (work / "password").write_text(password)
            (work / "mysql.env").write_text(
                f"MYSQL_ROOT_PASSWORD={password}\nMYSQL_ROOT_HOST=%\nMYSQL_DATABASE=ghost\n"
            )
            (work / "ghost.env").write_text(
                f"url=http://127.0.0.1:2368\ndatabase__client=mysql\ndatabase__connection__host={mysql}\n"
                f"database__connection__user=root\ndatabase__connection__password={password}\n"
                "database__connection__database=ghost\n"
            )
            for path in (work / "password", work / "mysql.env", work / "ghost.env"):
                path.chmod(0o600)
            _command(["docker", "network", "create", "--internal", "--label", label, network])
            for volume in (mysql_volume, ghost_volume):
                _command(["docker", "volume", "create", "--label", label, volume])
            guard = ROOT / "deploy/ghost/privacy-entrypoint.sh"
            shared = [
                "--network",
                network,
                "--label",
                label,
                "--mount",
                f"type=bind,source={guard},target=/run/wtf-adsb-privacy-entrypoint.sh,readonly",
                "--mount",
                f"type=bind,source={control},target=/run/wtf-adsb-privacy,readonly",
                "--entrypoint",
                "/bin/sh",
            ]
            _command(
                [
                    "docker",
                    "run",
                    "--detach",
                    "--name",
                    mysql,
                    *shared,
                    "--env-file",
                    str(work / "mysql.env"),
                    "--mount",
                    f"type=volume,source={mysql_volume},target=/var/lib/mysql",
                    "--mount",
                    f"type=bind,source={work / 'password'},target=/run/restore-password,readonly",
                    restore.MYSQL,
                    "/run/wtf-adsb-privacy-entrypoint.sh",
                    "mysqld",
                    "--event-scheduler=OFF",
                ]
            )
            mysql_shell = 'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; exec mysqladmin --host=127.0.0.1 --user=root ping --silent'
            restore._wait(
                ["docker", "exec", "-u", "0", mysql, "sh", "-eu", "-c", mysql_shell], "MySQL did not start"
            )
            _command(
                [
                    "docker",
                    "run",
                    "--detach",
                    "--name",
                    ghost,
                    *shared,
                    "--env-file",
                    str(work / "ghost.env"),
                    "--mount",
                    f"type=volume,source={ghost_volume},target=/var/lib/ghost/content",
                    restore.GHOST,
                    "/run/wtf-adsb-privacy-entrypoint.sh",
                    "node",
                    "current/index.js",
                ]
            )
            probe = "fetch('http://127.0.0.1:2368/ghost/api/admin/site/').then(r=>process.exit(r.status===200?0:1)).catch(()=>process.exit(1))"
            restore._wait(["docker", "exec", ghost, "node", "-e", probe], "Ghost did not start", timeout=300)
            sql = 'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; exec mysql --user=root ghost -N -e '
            _command(
                [
                    "docker",
                    "exec",
                    "-u",
                    "0",
                    mysql,
                    "sh",
                    "-eu",
                    "-c",
                    sql + '"CREATE TABLE fence_fixture(id INT); INSERT INTO fence_fixture VALUES(7)"',
                ]
            )
            _command(["docker", "stop", "--time", "60", ghost], timeout=180)
            dump = (
                'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; '
                "exec mysqldump --user=root --single-transaction --quick --no-tablespaces "
                "--set-gtid-purged=OFF --routines --events --triggers --hex-blob ghost"
            )
            dump_command = ["docker", "exec", "-u", "0", mysql, "sh", "-eu", "-c", dump]
            original = gzip.compress(_command(dump_command))
            current = gzip.compress(_command(dump_command))
            privacy_ghost_baseline.compare_sql(io.BytesIO(original), io.BytesIO(current))
            _command(
                [
                    "docker",
                    "exec",
                    "-u",
                    "0",
                    mysql,
                    "sh",
                    "-eu",
                    "-c",
                    sql + '"UPDATE fence_fixture SET id=8"',
                ]
            )
            changed = gzip.compress(_command(dump_command))
            try:
                privacy_ghost_baseline.compare_sql(io.BytesIO(original), io.BytesIO(changed))
            except ValueError:
                pass
            else:
                raise ValueError("Changed synthetic Ghost database was accepted")
            _command(
                [
                    "docker",
                    "exec",
                    "-u",
                    "0",
                    mysql,
                    "sh",
                    "-eu",
                    "-c",
                    sql + '"UPDATE fence_fixture SET id=7"',
                ]
            )
            _command(["docker", "stop", "--time", "60", mysql], timeout=180)
            (control / "cutover.hold").touch(mode=0o600)
            for container in (mysql, ghost):
                _command(["docker", "start", container])
                _wait_stopped(container)
            (control / "cutover.hold").unlink()
            _command(["docker", "start", mysql])
            restore._wait(
                ["docker", "exec", "-u", "0", mysql, "sh", "-eu", "-c", mysql_shell], "MySQL did not recover"
            )
            _command(["docker", "start", ghost])
            restore._wait(
                ["docker", "exec", ghost, "node", "-e", probe], "Ghost did not recover", timeout=300
            )
            result = _command(
                [
                    "docker",
                    "exec",
                    "-u",
                    "0",
                    mysql,
                    "sh",
                    "-eu",
                    "-c",
                    sql + '"SELECT id FROM fence_fixture"',
                ]
            )
            if result.strip() != b"7":
                raise ValueError("Synthetic database data did not survive recovery")
        finally:
            restore.cleanup(marker, base)
    print("Isolated Ghost and MySQL privacy fences and recovery passed.")


if __name__ == "__main__":
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Ghost privacy fence check failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
