#!/usr/bin/env python3
"""Rehearse a held exclusion transition against isolated local Docker images."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import test_install_privacy_local as fixtures  # noqa: E402
import test_stage_privacy_exclusion_transition as stage_fixtures  # noqa: E402
from test_install_privacy_exclusion_transition import ExclusionInstallTests  # noqa: E402

from tools import install_privacy_exclusion_transition as binding  # noqa: E402
from tools import install_privacy_local as local  # noqa: E402
from tools import run_container_job as jobs  # noqa: E402


def _image(name):
    value = subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{.Id}}", name], text=True, timeout=30
    ).strip()
    if not local.IMAGE.fullmatch(value):
        raise ValueError("Invalid local image identity")
    return value


def run(engine_image, publisher_image):
    """Create and clean up only a uniquely named, network-disabled test project."""
    engine, publisher = _image(engine_image), _image(publisher_image)
    project = "wtfadsb-binding-test-" + uuid.uuid4().hex[:12]
    old_project = os.environ.get("COMPOSE_PROJECT_NAME")
    os.environ["COMPOSE_PROJECT_NAME"] = project
    case = ExclusionInstallTests("test_installs_verified_policy_and_keeps_original_transaction_held")
    base = None
    created = False
    try:
        case.setUp()
        base = case.fixture.fixture.root
        record_path = case.transaction / "transaction.json"
        record = json.loads(record_path.read_text())
        state = case.fixture.fixture.state
        for index, name in ((1, "wtf_adsb-receiver_service"), (2, "wtf_adsb-collection")):
            item = record["targets"][index]
            parent = state / "plugins" / "native" / name
            parent.mkdir(parents=True, mode=0o700)
            for directory in (state / "plugins", state / "plugins" / "native", parent):
                directory.chmod(0o700)
            old, original = Path(item["live"]), Path(item["scratch"])
            if old.parent != state or original.parent != state:
                raise ValueError("Unexpected synthetic journal location")
            new, scratch = parent / old.name, parent / original.name
            os.replace(old, new)
            os.replace(original, scratch)
            item["live"], item["scratch"] = str(new), str(scratch)

        def bind(source, target):
            return {"type": "bind", "source": str(source), "target": target}

        composition = {
            "services": {
                "engine": {
                    "image": engine,
                    "pull_policy": "never",
                    "network_mode": "none",
                    "command": ["run", "--config", "/config/receiver.toml"],
                    "volumes": [
                        bind(state, "/state"),
                        bind(case.fixture.fixture.feed, "/feed"),
                        bind(case.config.parent, "/config"),
                    ],
                },
                "discoveries": {
                    "image": engine,
                    "pull_policy": "never",
                    "network_mode": "none",
                    "command": ["serve", "--config", "/config/receiver.toml"],
                    "volumes": [bind(state, "/state"), bind(case.config.parent, "/config")],
                },
            }
        }
        compose = base / "compose.yaml"
        compose.write_text(json.dumps(composition))
        compose.chmod(0o600)
        job = {
            "volumes": [{"target": "/feed", "source": str(case.fixture.fixture.feed), "read_only": True}],
            "environment": {"PUBLISHER_ACTIVATION_HOLD": "/control/activation.hold"},
        }
        case.runner.signature = lambda: (publisher, "synthetic-publisher-signature")
        case.runner.docker = SimpleNamespace(
            configuration=lambda: {"services": {role: job for role in local.jobs.ROLES}},
            containers=lambda: [],
        )
        local._runtime_preflight.side_effect = fixtures.RUNTIME_PREFLIGHT
        binding.transition._engine_config.side_effect = stage_fixtures.REAL_ENGINE_CONFIG
        jobs.private_json(record_path, record)
        created = True
        subprocess.run(
            ["docker", "compose", "--project-name", project, "create", "--no-build", "engine", "discoveries"],
            cwd=base,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=180,
        )
        record["runtime_sha256"] = local._runtime_for_record(case.runner, record)
        jobs.private_json(record_path, record)
        case.transaction_before = record_path.read_bytes()
        if case.candidate != case.fixture.output_parent / "held" or base not in case.candidate.parents:
            raise ValueError("Unexpected synthetic candidate location")
        shutil.rmtree(case.candidate)
        case.fixture.stage()
        exchange = local._exchange

        def interrupt_after_exchange(left, right):
            exchange(left, right)
            raise RuntimeError("synthetic interruption")

        with patch.object(local, "_exchange", side_effect=interrupt_after_exchange):
            try:
                binding.install(case.runner, case.transaction, case.bundle, case.candidate)
            except RuntimeError as error:
                if str(error) != "synthetic interruption":
                    raise
            else:
                raise ValueError("Synthetic transition did not reach its interruption")
        try:
            local.resume(case.runner, case.transaction, verify_only=True)
        except ValueError as error:
            if "requires recovery" not in str(error):
                raise
        else:
            raise ValueError("Incomplete synthetic transition was accepted")
        if not binding.resume(case.runner, case.transaction)["held"]:
            raise ValueError("Synthetic transition recovery failed")
        case.check_held()
    finally:
        try:
            if created:
                result = subprocess.run(
                    ["docker", "compose", "--project-name", project, "down", "--remove-orphans"],
                    cwd=base,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=120,
                    check=False,
                )
                if result.returncode:
                    raise RuntimeError("Synthetic Compose cleanup failed")
        finally:
            case.doCleanups()
            if old_project is None:
                os.environ.pop("COMPOSE_PROJECT_NAME", None)
            else:
                os.environ["COMPOSE_PROJECT_NAME"] = old_project
    return {"isolated": True, "held": True, "recovery": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine-image", required=True)
    parser.add_argument("--publisher-image", required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.engine_image, args.publisher_image), sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError, RuntimeError) as error:
        print(f"Isolated exclusion transition check failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
