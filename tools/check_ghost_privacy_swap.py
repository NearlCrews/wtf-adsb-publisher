#!/usr/bin/env python3
"""Exercise the held exchange on disposable Docker volumes; requires root."""

import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import ghost_privacy_fixture  # noqa: E402
from tools import privacy_ghost_candidate as candidate  # noqa: E402
from tools import privacy_ghost_exchange as coordinator  # noqa: E402
from tools import privacy_ghost_quiesce as quiesce  # noqa: E402
from tools import privacy_ghost_swap as swap  # noqa: E402
from tools import privacy_ghost_volume as volume  # noqa: E402
from tools import restore_ghost_backup as restore  # noqa: E402
from tools import run_container_job as jobs  # noqa: E402


def run(arguments, *, timeout=180):
    return subprocess.run(
        arguments, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout
    ).stdout


def quiesce_drill():
    token = uuid.uuid4().hex
    project = "wtfprivacy" + token
    with tempfile.TemporaryDirectory(prefix="wtf-adsb-privacy-stop-") as temporary:
        work = Path(temporary)
        control = work / "control"
        control.mkdir(mode=0o755)
        control.chmod(0o755)
        transactions = control / "transactions"
        transactions.mkdir(mode=0o700)
        transaction = transactions / ("privacy-cutover-" + token)
        transaction.mkdir(mode=0o700)
        (transaction / "package.tar").write_bytes(b"synthetic package")
        (transaction / "package.tar").chmod(0o600)
        guard = work / "privacy-entrypoint.sh"
        guard.write_bytes((ROOT / "deploy/ghost/privacy-entrypoint.sh").read_bytes())
        guard.chmod(0o755)
        guard_sha = hashlib.sha256(guard.read_bytes()).hexdigest()
        package_sha, case_sha, local_sha = "a" * 64, "b" * 64, "c" * 64
        manifest = {
            "local_transaction_token": token,
            "case_sha256": case_sha,
            "local_transaction_sha256": local_sha,
            "guard_sha256": guard_sha,
        }
        compose = ghost_privacy_fixture.compose(work, guard, control, {restore.LABEL: token})
        # Ghost runs as UID 1000 and must be able to read its private bind mount.
        os.chown(work / "secrets/ghost.production.json", 1000, 1000)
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
        path = work / "compose.yaml"
        path.write_text(json.dumps(compose))
        path.chmod(0o600)
        command = [
            "docker",
            "compose",
            "--project-name",
            project,
            "--project-directory",
            str(work),
            "--file",
            str(path),
        ]
        patches = {
            "CONTROL": control,
            "TRANSACTIONS": transactions,
            "BACKUP_LOCK": work / "backup.lock",
            "GUARD": guard,
            "COMPOSE_DIRECTORY": work,
            "PROJECT": project,
            "LIVE": {"mysql": project + "_mysql_data", "content": project + "_ghost_content"},
        }
        try:
            run(
                [*command, "up", "--detach", "--wait", "--wait-timeout", "300", "--pull", "never"],
                timeout=360,
            )
            with (
                patch.multiple(swap, **patches),
                patch.object(quiesce.baseline, "inspect_package", return_value=manifest),
                patch.object(quiesce.baseline, "compare_package"),
                patch.object(quiesce.payloads, "verify"),
                patch.object(
                    quiesce.payloads,
                    "extract",
                    side_effect=lambda *_: (transaction / "payloads").mkdir(mode=0o700),
                ),
            ):
                quiesce.begin(transaction, token, package_sha, case_sha, local_sha)
                saved_run = candidate._run
                interrupted = set()

                def interrupt_stop(arguments, **kwargs):
                    result = saved_run(arguments, **kwargs)
                    if arguments[:2] == ["docker", "stop"] and arguments[-1] not in interrupted:
                        interrupted.add(arguments[-1])
                        raise RuntimeError("simulated stop interruption")
                    return result

                with patch.object(candidate, "_run", side_effect=interrupt_stop):
                    for _ in range(2):
                        try:
                            quiesce.quiesce(transaction, token, package_sha, case_sha, local_sha)
                        except RuntimeError as error:
                            if str(error) != "simulated stop interruption":
                                raise
                        else:
                            raise ValueError("Synthetic stop interruption was not observed")
                    result = quiesce.quiesce(transaction, token, package_sha, case_sha, local_sha)
                if result != {"held": True, "stopped": True} or len(interrupted) != 2:
                    raise ValueError("Synthetic Ghost stop recovery failed")
                if not (control / "cutover.hold").is_file() or not (transaction / "source.sql.gz").is_file():
                    raise ValueError("Synthetic Ghost hold or source dump is missing")
        finally:
            subprocess.run(
                [*command, "down", "--volumes", "--remove-orphans"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=180,
                check=False,
            )


def main():
    if os.geteuid() != 0:
        raise ValueError("The isolated Ghost volume swap check requires root")
    token = uuid.uuid4().hex
    project = "wtfprivacy" + token
    label = {restore.LABEL: token}
    with tempfile.TemporaryDirectory(prefix="wtf-adsb-privacy-swap-") as temporary:
        work = Path(temporary)
        control = work / "control"
        control.mkdir(mode=0o755)
        control.chmod(0o755)
        transactions = control / "transactions"
        transactions.mkdir(mode=0o700)
        transaction = transactions / ("privacy-cutover-" + token)
        transaction.mkdir(mode=0o700)
        guard = work / "privacy-entrypoint.sh"
        guard.write_bytes((ROOT / "deploy/ghost/privacy-entrypoint.sh").read_bytes())
        guard.chmod(0o755)
        guard_sha = hashlib.sha256(guard.read_bytes()).hexdigest()
        package_sha, case_sha = "a" * 64, "b" * 64
        jobs.private_json(
            control / "cutover.hold",
            {
                "version": 1,
                "token": token,
                "transaction": str(transaction),
                "package_sha256": package_sha,
                "case_sha256": case_sha,
            },
        )
        compose = ghost_privacy_fixture.compose(work, guard, control, label)
        (work / "compose.yaml").write_text(json.dumps(compose))
        (work / "compose.yaml").chmod(0o600)
        command = [
            "docker",
            "compose",
            "--project-name",
            project,
            "--project-directory",
            str(work),
            "--file",
            str(work / "compose.yaml"),
        ]
        live = {"mysql": project + "_mysql_data", "content": project + "_ghost_content"}
        docker_root = Path(run(["docker", "info", "--format", "{{.DockerRootDir}}"]).decode().strip())
        identities, records = {}, None
        try:
            run([*command, "create", "--pull", "never"])
            for kind in ("mysql", "content"):
                name = candidate._name(token, kind)
                candidate._create_volume(name, token)
                identities[kind] = candidate._volume_identity(name, token)
                for resource, value in ((live[kind], "original-" + kind), (name, "replacement-" + kind)):
                    run(
                        [
                            "docker",
                            "run",
                            "--rm",
                            "--pull=never",
                            "--network=none",
                            "--label",
                            restore.LABEL + "=" + token,
                            "--mount",
                            f"type=volume,source={resource},target=/data,volume-nocopy",
                            "--entrypoint",
                            "sh",
                            restore.MYSQL,
                            "-eu",
                            "-c",
                            'printf "%s" "$1" > /data/fixture',
                            "--",
                            value,
                        ]
                    )
            patches = {
                "CONTROL": control,
                "TRANSACTIONS": transactions,
                "BACKUP_LOCK": work / "backup.lock",
                "GUARD": guard,
                "VOLUME_ROOT": docker_root / "volumes",
                "COMPOSE_DIRECTORY": work,
                "PROJECT": project,
                "LIVE": live,
            }
            with patch.multiple(swap, **patches):
                root_password_signature = candidate._signature(work / "secrets/mysql_root_password")
                with patch.object(
                    swap, "_write_new", side_effect=RuntimeError("simulated journal interruption")
                ):
                    try:
                        swap.prepare(
                            transaction,
                            token,
                            package_sha,
                            case_sha,
                            guard_sha,
                            identities,
                            root_password_signature,
                        )
                    except RuntimeError as error:
                        if str(error) != "simulated journal interruption":
                            raise
                    else:
                        raise ValueError("Synthetic journal interruption was not observed")
                if not candidate._container_exists(candidate._name(token, "anchor")):
                    raise ValueError("Synthetic quarantine protection did not survive interruption")
                run(["docker", "stop", "--time", "10", candidate._name(token, "anchor")], timeout=60)
                swap.prepare(
                    transaction, token, package_sha, case_sha, guard_sha, identities, root_password_signature
                )
                plan = json.loads((transaction / "volume-swap.json").read_text())
                records = plan["components"]
                source = {
                    "configuration": plan["configuration"],
                    "volumes": {kind: item["original_identity"] for kind, item in records.items()},
                }
                candidates = {
                    "phase": "ready",
                    "root_password_signature": root_password_signature,
                    "identities": identities,
                    "digests": {kind: item["candidate_sha256"] for kind, item in records.items()},
                }
                exchange = swap.install_privacy_local._exchange
                calls = 0

                def interrupt_after_exchange(left, right):
                    nonlocal calls
                    exchange(left, right)
                    calls += 1
                    if calls == 1:
                        raise RuntimeError("simulated interruption")

                with (
                    patch.object(
                        coordinator,
                        "_evidence",
                        return_value=({"guard_sha256": guard_sha}, source, candidates),
                    ),
                    patch.object(coordinator.quiesce, "_docker_guard"),
                ):
                    with patch.object(
                        swap.install_privacy_local, "_exchange", side_effect=interrupt_after_exchange
                    ):
                        try:
                            coordinator.exchange(transaction, token, package_sha, case_sha, "d" * 64)
                        except RuntimeError as error:
                            if str(error) != "simulated interruption":
                                raise
                        else:
                            raise ValueError("Synthetic interruption was not observed")
                    run(["docker", "rm", "--force", candidate._name(token, "anchor")], timeout=60)
                    coordinator.exchange(transaction, token, package_sha, case_sha, "d" * 64)
                if not (control / "cutover.hold").is_file():
                    raise ValueError("Synthetic hold was lost")
                for kind in ("mysql", "content"):
                    for resource, expected in (
                        (live[kind], "replacement-" + kind),
                        (candidate._name(token, kind), "original-" + kind),
                    ):
                        found = run(
                            [
                                "docker",
                                "run",
                                "--rm",
                                "--pull=never",
                                "--network=none",
                                "--label",
                                restore.LABEL + "=" + token,
                                "--mount",
                                f"type=volume,source={resource},target=/data,readonly,volume-nocopy",
                                "--entrypoint",
                                "cat",
                                restore.MYSQL,
                                "/data/fixture",
                            ]
                        ).decode()
                        if found != expected:
                            raise ValueError("Synthetic Ghost volume contents differ")
                run(["docker", "restart", "--time", "10", candidate._name(token, "anchor")], timeout=60)
                swap._anchor(token, create=False)
                try:
                    candidate.cleanup(token, identities=identities)
                except ValueError:
                    pass
                else:
                    raise ValueError("Candidate cleanup accepted original data")
                run(
                    [
                        "docker",
                        "container",
                        "prune",
                        "--force",
                        "--filter",
                        "label=" + candidate._label(token),
                    ]
                )
                if not candidate._container_exists(candidate._name(token, "anchor")):
                    raise ValueError("Ghost quarantine protection was removed")
                result = subprocess.run(
                    ["docker", "volume", "rm", candidate._name(token, "mysql")],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                    check=False,
                )
                if result.returncode == 0:
                    raise ValueError("Ghost quarantine protection did not retain the volume")
        finally:
            if records:
                for item in records.values():
                    left = docker_root / "volumes" / item["live"] / "_data"
                    right = docker_root / "volumes" / item["candidate"] / "_data"
                    pair = (volume.identity(left), volume.identity(right))
                    before = (item["original_identity"], item["candidate_identity"])
                    if pair == before[::-1]:
                        swap.install_privacy_local._exchange(left, right)
                    elif pair != before:
                        raise ValueError("Synthetic volume identities changed; resources retained")
            try:
                run([*command, "down", "--volumes", "--remove-orphans"], timeout=180)
            finally:
                candidate.cleanup(token, identities=identities)
        selector = restore.LABEL + "=" + token
        if any(
            run(command).strip()
            for command in (
                ["docker", "ps", "-aq", "--filter", "label=" + selector],
                ["docker", "volume", "ls", "-q", "--filter", "label=" + selector],
                ["docker", "network", "ls", "-q", "--filter", "label=" + selector],
            )
        ):
            raise ValueError("Synthetic Ghost swap resources remain")
    quiesce_drill()
    print("Isolated Docker Ghost stop, volume swap, and interrupted recovery passed.")


if __name__ == "__main__":
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Ghost volume swap check failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
