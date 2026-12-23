#!/usr/bin/env python3
"""Rehearse Ghost and MySQL startup fences with isolated synthetic data."""

import gzip
import hashlib
import io
import json
import secrets
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import (
    ghost_privacy_fixture,  # noqa: E402
    privacy_ghost_baseline,  # noqa: E402
    privacy_ghost_candidate,  # noqa: E402
    privacy_ghost_source,  # noqa: E402
    privacy_ghost_swap,  # noqa: E402
    stage_privacy_ghost_database,  # noqa: E402
    stage_privacy_publisher,  # noqa: E402
)
from tools import restore_ghost_backup as restore  # noqa: E402
from wtf_adsb_publisher import wire  # noqa: E402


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


def _discard_isolated(token):
    # This rehearsal never exchanges volumes, so token-labeled candidates
    # cannot hold production data even if the process was interrupted.
    for suffix in ("ghost", "server", "copy", "content-copy", "identity", "inspect", "anchor"):
        privacy_ghost_candidate._remove_container(privacy_ghost_candidate._name(token, suffix), token)
    for suffix in ("mysql", "content"):
        privacy_ghost_candidate._remove_volume(privacy_ghost_candidate._name(token, suffix), token)


def _package(path, token, case, local, source_sql, source_content, staged_sql, staged_content):
    payloads = {
        "source.sql.gz": source_sql,
        "source-content.tar.gz": source_content,
        "staged.sql.gz": staged_sql,
        "staged-content.tar.gz": staged_content,
    }
    manifest = {
        "version": 1,
        "held": True,
        "local_transaction_token": token,
        "case_sha256": case,
        "local_transaction_sha256": local,
        **{
            name: "b" * 64
            for name in (
                "ghost_backup_sha256",
                "assessment_sha256",
                "ghost_ownership_sha256",
                "database_receipt_sha256",
                "content_receipt_sha256",
                "guard_sha256",
            )
        },
        "payloads": {
            name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in payloads.items()
        },
    }
    with tarfile.open(path, "w:") as archive:
        for name, data in {**payloads, "manifest.json": wire.canonical(manifest) + b"\n"}.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    path.chmod(0o600)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _compose_guard_drill(work, token):
    project = "wtfprivacy" + token
    directory = work / "compose-guard"
    directory.mkdir(mode=0o700)
    control = directory / "control"
    control.mkdir(mode=0o755)
    control.chmod(0o755)
    guard = ROOT / "deploy/ghost/privacy-entrypoint.sh"
    label = {restore.LABEL: token}
    compose = ghost_privacy_fixture.compose(directory, guard, control, label)
    compose["services"]["mysql"]["healthcheck"] = {
        "test": [
            "CMD-SHELL",
            'MYSQL_PWD="$$(cat /run/secrets/mysql_password)" mysql --user=ghost --database=ghost --host=127.0.0.1 --execute="SELECT 1" >/dev/null',
        ],
        "interval": "3s",
        "timeout": "10s",
        "retries": 30,
        "start_period": "15s",
    }
    compose["services"]["ghost"]["healthcheck"] = {
        "test": [
            "CMD",
            "node",
            "-e",
            "fetch('http://127.0.0.1:2368/ghost/api/admin/site/').then(r=>process.exit(r.status===200?0:1)).catch(()=>process.exit(1))",
        ],
        "interval": "3s",
        "timeout": "15s",
        "retries": 30,
        "start_period": "90s",
    }
    compose["services"]["ghost"]["depends_on"] = {"mysql": {"condition": "service_healthy"}}
    path = directory / "compose.yaml"
    path.write_text(json.dumps(compose))
    path.chmod(0o600)
    command = [
        "docker",
        "compose",
        "--project-name",
        project,
        "--project-directory",
        str(directory),
        "--file",
        str(path),
    ]
    try:
        _command([*command, "create", "--pull", "never"], timeout=180)
        live = {"mysql": project + "_mysql_data", "content": project + "_ghost_content"}
        with patch.multiple(
            privacy_ghost_swap,
            PROJECT=project,
            COMPOSE_DIRECTORY=directory,
            LIVE=live,
            GUARD=guard,
            CONTROL=control,
        ):
            privacy_ghost_swap._service_guard()
            # The configuration contains only synthetic credentials. Ghost runs
            # as UID 1000, while a CI runner may own this file under another UID.
            configuration = directory / "secrets/ghost.production.json"
            configuration.chmod(0o644)
            try:
                _command([*command, "up", "--detach", "--wait", "--wait-timeout", "300"], timeout=360)
            finally:
                configuration.chmod(0o600)
            privacy_ghost_swap._service_guard({"mysql": "running", "ghost": "running"})
            _command([*command, "stop", "--timeout", "60", "ghost"], timeout=180)
            privacy_ghost_swap._service_guard({"mysql": "running", "ghost": "stopped"})
            _command([*command, "stop", "--timeout", "60", "mysql"], timeout=180)
            privacy_ghost_swap._service_guard()
            compose["services"]["ghost"]["volumes"] = compose["services"]["ghost"]["volumes"][1:]
            path.write_text(json.dumps(compose))
            _command([*command, "create", "--force-recreate", "--pull", "never", "ghost"], timeout=180)
            try:
                privacy_ghost_swap._service_guard()
            except ValueError:
                pass
            else:
                raise ValueError("Ghost service guard accepted a missing startup guard")
    finally:
        subprocess.run(
            [*command, "down", "--volumes", "--remove-orphans"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=180,
            check=False,
        )


def main():
    base = ROOT / "artifacts/.ghost-privacy-fence-check"
    if any(path.is_symlink() for path in (base, *base.parents)):
        raise ValueError("Invalid privacy fence test workspace")
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    stage_privacy_publisher._private_directory(base)
    marker = base / "restore.json"
    with stage_privacy_publisher._file_lock(base / "check.lock"):
        if marker.exists():
            old, _ = restore._checked_marker(marker, base)
            _discard_isolated(old["token"])
        restore.cleanup(marker, base)
        record = restore._token_marker(marker, base)
        token, work = record["token"], Path(record["workdir"])
        identities = {}
        label = f"{restore.LABEL}={token}"
        network, mysql, ghost, mysql_volume, ghost_volume = (
            f"wtf-adsb-restore-{token}-{name}" for name in ("network", "mysql", "ghost", "data", "content")
        )
        try:
            work.mkdir(mode=0o700)
            _compose_guard_drill(work, token)
            control = work / "control"
            control.mkdir(mode=0o755)
            control.chmod(0o755)
            password = secrets.token_urlsafe(24)
            ghost_password = secrets.token_urlsafe(24)
            (work / "password").write_text(password)
            (work / "mysql.env").write_text(
                f"MYSQL_ROOT_PASSWORD={password}\nMYSQL_ROOT_HOST=%\nMYSQL_DATABASE=ghost\n"
                f"MYSQL_USER=ghost\nMYSQL_PASSWORD={ghost_password}\n"
            )
            (work / "ghost.env").write_text(
                f"url=http://127.0.0.1:2368\ndatabase__client=mysql\ndatabase__connection__host={mysql}\n"
                f"database__connection__user=ghost\ndatabase__connection__password={ghost_password}\n"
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
                    "--mount",
                    f"type=bind,source={work / 'password'},target=/run/secrets/mysql_root_password,readonly",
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
            _command(
                [
                    "docker",
                    "exec",
                    "-u",
                    "0",
                    ghost,
                    "sh",
                    "-eu",
                    "-c",
                    "mkdir -p /var/lib/ghost/content/images && printf sensitive > /var/lib/ghost/content/images/privacy-fixture.txt",
                ]
            )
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
                    sql
                    + '"CREATE DATABASE retained_fixture; CREATE TABLE retained_fixture.item(id INT); INSERT INTO retained_fixture.item VALUES(42)"',
                ]
            )
            _command(["docker", "stop", "--time", "60", ghost], timeout=180)
            source_content = _command(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--pull=never",
                    "--network=none",
                    "--label",
                    label,
                    "--mount",
                    f"type=volume,source={ghost_volume},target=/source,readonly,volume-nocopy",
                    "--entrypoint",
                    "tar",
                    restore.MYSQL,
                    "--hard-dereference",
                    "-czf",
                    "-",
                    "-C",
                    "/source",
                    ".",
                ],
                timeout=180,
            )
            held_content = work / "candidate-content.tar.gz"
            removed = False
            with tarfile.open(fileobj=io.BytesIO(source_content), mode="r:gz") as source_archive:
                with tarfile.open(held_content, "w:gz") as destination_archive:
                    for member in source_archive:
                        if member.name == "./images/privacy-fixture.txt":
                            removed = True
                            continue
                        with source_archive.extractfile(member) if member.isfile() else io.BytesIO() as data:
                            destination_archive.addfile(member, data if member.isfile() else None)
            held_content.chmod(0o600)
            if not removed:
                raise ValueError("Synthetic Ghost content fixture was not found")
            dump = (
                'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; '
                "exec mysqldump --user=root --single-transaction --quick --no-tablespaces "
                "--set-gtid-purged=OFF --routines --events --triggers --hex-blob ghost"
            )
            dump_command = ["docker", "exec", "-u", "0", mysql, "sh", "-eu", "-c", dump]
            original = gzip.compress(_command(dump_command))
            current = gzip.compress(_command(dump_command))
            privacy_ghost_baseline.compare_sql(io.BytesIO(original), io.BytesIO(current))
            mysql_id = _command(["docker", "inspect", "--format", "{{.Id}}", mysql]).decode().strip()
            live_dump = work / "live-source.sql.gz"
            report = privacy_ghost_source.dump(mysql_id, live_dump)
            if not report["private"] or live_dump.stat().st_mode & 0o777 != 0o600:
                raise ValueError("Synthetic Ghost source dump is not private")
            with live_dump.open("rb") as source:
                privacy_ghost_baseline.compare_sql(source, io.BytesIO(original))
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
            held_sql = work / "candidate.sql.gz"
            held_sql.write_bytes(
                gzip.compress(stage_privacy_ghost_database.HELD_SQL_PREFIX + gzip.decompress(changed))
            )
            held_sql.chmod(0o600)
            package = work / "candidate-package.tar"
            case_sha, local_sha = "c" * 64, "d" * 64
            package_sha = _package(
                package,
                token,
                case_sha,
                local_sha,
                changed,
                source_content,
                held_sql.read_bytes(),
                held_content.read_bytes(),
            )
            try:
                privacy_ghost_candidate.prepare_mysql(
                    mysql_volume,
                    held_sql,
                    work / "password",
                    token,
                    source_package=package,
                    package_sha256=package_sha,
                    case_sha256=case_sha,
                    local_transaction_sha256=local_sha,
                    record_identity=identities.__setitem__,
                )
            except ValueError as error:
                if "changed since the backup" not in str(error):
                    raise
            else:
                raise ValueError("Changed synthetic MySQL source was accepted")
            if privacy_ghost_candidate._volume_exists(privacy_ghost_candidate._name(token, "mysql")):
                raise ValueError("Rejected synthetic MySQL candidate was not cleaned up")
            package_sha = _package(
                package,
                token,
                case_sha,
                local_sha,
                original,
                source_content,
                held_sql.read_bytes(),
                held_content.read_bytes(),
            )
            candidate = privacy_ghost_candidate.prepare_mysql(
                mysql_volume,
                held_sql,
                work / "password",
                token,
                source_package=package,
                package_sha256=package_sha,
                case_sha256=case_sha,
                local_transaction_sha256=local_sha,
                record_identity=identities.__setitem__,
            )
            content_candidate = privacy_ghost_candidate.prepare_content(
                held_content,
                token,
                source_package=package,
                package_sha256=package_sha,
                case_sha256=case_sha,
                local_transaction_sha256=local_sha,
                record_identity=identities.__setitem__,
            )
            if not candidate["held"]:
                raise ValueError("Synthetic MySQL candidate is not held")
            if candidate["root_password_signature"] != privacy_ghost_candidate._signature(work / "password"):
                raise ValueError("Synthetic MySQL root credential signature changed")
            candidate_server = privacy_ghost_candidate._name(token, "server")
            _command(
                [
                    "docker",
                    "run",
                    "--detach",
                    "--name",
                    candidate_server,
                    "--label",
                    label,
                    "--label",
                    privacy_ghost_candidate._label(token),
                    "--network",
                    network,
                    "--mount",
                    f"type=volume,source={candidate['volume']},target=/var/lib/mysql,volume-nocopy",
                    "--mount",
                    f"type=bind,source={work / 'password'},target=/run/restore-password,readonly",
                    restore.MYSQL,
                    "mysqld",
                    "--event-scheduler=OFF",
                ]
            )
            candidate_ping = 'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; exec mysqladmin --protocol=socket --user=root ping --silent'
            restore._wait(
                ["docker", "exec", "-u", "0", candidate_server, "sh", "-eu", "-c", candidate_ping],
                "Prepared MySQL did not start",
            )
            candidate_sql = 'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; exec mysql --protocol=socket --user=root ghost -N -e "SELECT id FROM fence_fixture"'
            if (
                _command(
                    ["docker", "exec", "-u", "0", candidate_server, "sh", "-eu", "-c", candidate_sql]
                ).strip()
                != b"8"
            ):
                raise ValueError("Prepared MySQL does not contain the sanitized synthetic database")
            retained = 'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; exec mysql --protocol=socket --user=root retained_fixture -N -e "SELECT id FROM item"'
            if (
                _command(["docker", "exec", "-u", "0", candidate_server, "sh", "-eu", "-c", retained]).strip()
                != b"42"
            ):
                raise ValueError("Prepared MySQL lost an unrelated database")
            candidate_env = work / "candidate-ghost.env"
            candidate_env.write_text(
                f"url=http://127.0.0.1:2368\ndatabase__client=mysql\ndatabase__connection__host={candidate_server}\n"
                f"database__connection__user=ghost\ndatabase__connection__password={ghost_password}\n"
                "database__connection__database=ghost\n"
            )
            candidate_env.chmod(0o600)
            candidate_ghost = privacy_ghost_candidate._name(token, "ghost")
            _command(
                [
                    "docker",
                    "run",
                    "--detach",
                    "--name",
                    candidate_ghost,
                    "--label",
                    label,
                    "--label",
                    privacy_ghost_candidate._label(token),
                    "--network",
                    network,
                    "--env-file",
                    str(candidate_env),
                    "--mount",
                    f"type=volume,source={content_candidate['volume']},target=/var/lib/ghost/content,volume-nocopy",
                    restore.GHOST,
                ]
            )
            restore._wait(
                ["docker", "exec", candidate_ghost, "node", "-e", probe],
                "Prepared Ghost did not start",
                timeout=300,
            )
            _command(
                [
                    "docker",
                    "exec",
                    candidate_ghost,
                    "sh",
                    "-eu",
                    "-c",
                    "test ! -e /var/lib/ghost/content/images/privacy-fixture.txt",
                ]
            )
            _command(["docker", "rm", "--force", candidate_ghost], timeout=180)
            _command(["docker", "rm", "--force", candidate_server], timeout=180)
            try:
                privacy_ghost_candidate.cleanup(token, identities={**identities, "mysql": "0:0"})
            except ValueError:
                pass
            else:
                raise ValueError("Privacy cleanup accepted a different volume identity")
            privacy_ghost_candidate.cleanup(token, identities=identities)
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
            _command(
                [
                    "docker",
                    "exec",
                    ghost,
                    "sh",
                    "-eu",
                    "-c",
                    "test -f /var/lib/ghost/content/images/privacy-fixture.txt",
                ]
            )
        finally:
            _discard_isolated(token)
            restore.cleanup(marker, base)
    print("Isolated Ghost and MySQL privacy fences and recovery passed.")


if __name__ == "__main__":
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Ghost privacy fence check failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
