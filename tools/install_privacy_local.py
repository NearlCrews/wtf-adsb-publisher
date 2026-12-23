#!/usr/bin/env python3
"""Install case-bound local privacy replacements while keeping all writers held.

The original state is retained in private quarantine paths. This is one step in
coordinated recovery, not permission to start the engine or publish the site.
"""

import argparse
import copy
import ctypes
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import tomllib
import uuid
from contextlib import ExitStack, closing
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import (
    privacy_inventory,
    stage_privacy_archive,
    stage_privacy_inbox,
    stage_privacy_journal,
    stage_privacy_ledger,
    stage_privacy_producer,
    stage_privacy_publisher,
    stage_privacy_replacement,
)
from tools import run_container_job as jobs
from wtf_adsb_publisher import cli, wire

StageError = stage_privacy_inbox.StageError
NAMES = ("producer", "journal", "identity", "feed", "state")
UNSPECIFIED_ARCHIVE = object()
TOKEN = re.compile(r"[0-9a-f]{32}\Z")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
IMAGE = re.compile(r"sha256:[0-9a-f]{64}\Z")
ENGINE_PRIVACY_PROBE_V1 = """import tempfile
from pathlib import Path
from unittest.mock import patch
from wtf_adsb_engine import maintenance, viewer
from wtf_adsb_engine.storage import Store
with tempfile.TemporaryDirectory() as root:
    path = Path(root)
    (path / 'privacy-cutover.hold').touch()
    try:
        Store(path / 'engine.sqlite3', synthetic=True)
    except ValueError as error:
        assert 'privacy cutover' in str(error)
    else:
        raise SystemExit(1)
    with patch('wtf_adsb_engine.runtime.configuration', return_value={'state_directory': root}):
        try:
            viewer.serve('unused')
        except ValueError as error:
            assert 'privacy cutover' in str(error)
        else:
            raise SystemExit(1)
    with patch.object(maintenance, 'configuration', return_value={'state_directory': root}):
        try:
            maintenance.health('unused', readiness=True)
        except ValueError as error:
            assert 'privacy cutover' in str(error)
        else:
            raise SystemExit(1)
"""
ENGINE_PRIVACY_PROBE = """import http.client, sqlite3, tempfile, threading
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from wtf_adsb_engine import maintenance, viewer
from wtf_adsb_engine.analysis import app
from wtf_adsb_engine.storage import Store

def rejected(operation, text):
    try:
        operation()
    except ValueError as error:
        assert text in str(error)
    else:
        raise SystemExit(1)

with tempfile.TemporaryDirectory() as root:
    path = Path(root)
    hold = path / 'privacy-cutover.hold'
    hold.touch()
    rejected(lambda: Store(path / 'engine.sqlite3', synthetic=True), 'privacy cutover')
    with patch('wtf_adsb_engine.runtime.configuration', return_value={'state_directory': root}):
        rejected(lambda: viewer.serve('unused'), 'privacy cutover')
    with patch.object(maintenance, 'configuration', return_value={'state_directory': root}):
        rejected(lambda: maintenance.health('unused', readiness=True), 'privacy cutover')
    hold.unlink()
    journal = path / 'journal.sqlite3'
    app.initialize(journal)
    with viewer.ViewerServer(('127.0.0.1', 0), journal, state_directory=path) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def health():
                connection = http.client.HTTPConnection(*server.server_address, timeout=5)
                try:
                    connection.request('GET', '/wtf/health')
                    response = connection.getresponse()
                    response.read()
                    return response.status
                finally:
                    connection.close()
            assert health() == 200
            hold.touch()
            assert health() == 500
            hold.unlink()
        finally:
            server.shutdown()
            thread.join(5)
    with closing(sqlite3.connect(journal)) as db, db:
        db.execute('CREATE TABLE privacy_staging(held INTEGER)')
    def open_view():
        with viewer.connect(journal):
            pass
    rejected(lambda: maintenance.journal_info(journal), 'staged privacy database')
    rejected(open_view, 'staged privacy database')
    rejected(lambda: viewer.ViewerServer(('127.0.0.1', 0), journal), 'staged privacy database')
    backup = path / 'refused.sqlite3'
    rejected(lambda: maintenance.backup_journal(journal, backup), 'staged privacy database')
    assert not backup.exists()
"""


def _command(arguments, *, cwd=None, check=True):
    return subprocess.run(
        arguments, cwd=cwd, check=check, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120
    ).stdout


def _viewer_runtime(viewer):
    """Bind the viewer command and mounts, including any saved-writing archive."""
    if not isinstance(viewer, dict):
        raise StageError("Viewer runtime configuration is invalid")
    command = viewer.get("command")
    volumes = viewer.get("volumes", [])
    if (
        not isinstance(command, list)
        or any(not isinstance(item, str) for item in command)
        or not isinstance(volumes, list)
        or any(not isinstance(item, dict) for item in volumes)
    ):
        raise StageError("Viewer runtime configuration is invalid")
    mounts = []
    for item in volumes:
        target, kind, source, read_only = (
            item.get("target"),
            item.get("type"),
            item.get("source"),
            item.get("read_only", False),
        )
        if (
            not isinstance(target, str)
            or not target.startswith("/")
            or ".." in Path(target).parts
            or not isinstance(kind, str)
            or (source is not None and not isinstance(source, str))
            or (kind == "bind" and (not source or not Path(source).is_absolute()))
            or type(read_only) is not bool
        ):
            raise StageError("Viewer runtime configuration is invalid")
        mounts.append(item)
    if len({item["target"] for item in mounts}) != len(mounts):
        raise StageError("Viewer runtime configuration has duplicate mounts")
    return {"command": command, "mounts": sorted(mounts, key=lambda item: item["target"])}


def _viewer_archive(viewer_runtime):
    """Resolve a supported archive argument through the viewer's bind mounts."""
    command = viewer_runtime["command"]
    allowed = {"--config", "--pipeline", "--archive", "--captured-at", "--host", "--port", "--map-url"}
    options = {}
    index = 1
    while index < len(command):
        option, separator, value = command[index].partition("=")
        if option not in allowed or option in options:
            raise StageError("Viewer command has unsupported or duplicate arguments")
        if not separator:
            index += 1
            if index >= len(command) or command[index].startswith("--"):
                raise StageError("Viewer command has unsupported or duplicate arguments")
            value = command[index]
        if not value:
            raise StageError("Viewer command has unsupported or duplicate arguments")
        options[option] = value
        index += 1
    if "--archive" not in options:
        return None
    archive = options["--archive"]
    if not archive.startswith("/") or ".." in Path(archive).parts:
        raise StageError("Viewer archive argument is invalid")
    archive = Path(archive)
    mounts = []
    for item in viewer_runtime["mounts"]:
        target = Path(item["target"])
        if target == archive or target in archive.parents:
            mounts.append((len(target.parts), item, target))
    if not mounts:
        raise StageError("Viewer archive is not on a supported bind mount")
    _, mount, target = max(mounts, key=lambda item: item[0])
    if mount["type"] != "bind" or mount.get("read_only", False) is not True:
        raise StageError("Viewer archive must use a read-only bind mount")
    return Path(mount["source"]) / archive.relative_to(target)


def _runtime_preflight(
    runner,
    compose_directory,
    producer,
    journal,
    identity,
    feed,
    pipeline,
    detector,
    output_name,
    *,
    legacy=False,
    expected_archive=UNSPECIFIED_ARCHIVE,
    capture=None,
):
    """Verify the stopped services, configured mounts, and actual image guards."""
    if (
        any(path.is_symlink() for path in (compose_directory, *compose_directory.parents))
        or not compose_directory.is_dir()
    ):
        raise StageError("Invalid engine Compose directory")
    composition = json.loads(
        _command(["docker", "compose", "config", "--format", "json"], cwd=compose_directory)
    )
    services = composition.get("services", {})
    if not isinstance(services, dict) or not {"engine", "discoveries"} <= set(services):
        raise StageError("Engine and viewer services are required")
    engine = services["engine"]
    mounts = {item.get("target"): item for item in engine.get("volumes", [])}
    for target, expected in (("/state", producer.parent), ("/feed", feed)):
        item = mounts.get(target, {})
        if item.get("type") != "bind" or Path(item.get("source", "")).resolve() != expected.resolve():
            raise StageError("Engine mounts do not match the privacy targets")
    config_mount = mounts.get("/config", {})
    if (
        config_mount.get("type") != "bind"
        or engine.get("entrypoint") is not None
        or engine.get("command") != ["run", "--config", "/config/receiver.toml"]
    ):
        raise StageError("Engine service does not use the supported configuration")
    viewer = services["discoveries"]
    viewer_runtime = None if legacy else _viewer_runtime(viewer)
    if expected_archive is not UNSPECIFIED_ARCHIVE:
        actual_archive = _viewer_archive(viewer_runtime)
        if actual_archive != expected_archive:
            raise StageError("Viewer archive differs from the privacy cutover target")
    viewer_mounts = {item.get("target"): item for item in viewer.get("volumes", [])}
    if (
        viewer.get("entrypoint") is not None
        or not isinstance(viewer.get("command"), list)
        or viewer["command"][:3] != ["serve", "--config", "/config/receiver.toml"]
        or any(
            viewer_mounts.get(target, {}).get("type") != "bind"
            or Path(viewer_mounts.get(target, {}).get("source", "")).resolve()
            != Path(mounts[target]["source"]).resolve()
            for target in ("/state", "/config")
        )
    ):
        raise StageError("Viewer service does not use the supported engine state and configuration")
    config_path = Path(config_mount.get("source", "")) / "receiver.toml"
    stage_privacy_producer._private_file(config_path)
    config_before = stage_privacy_replacement._identity(config_path)
    with config_path.open("rb") as stream:
        config = tomllib.load(stream)
    pipelines, outputs = config.get("pipelines"), config.get("outputs")
    if (
        config.get("state_directory") != "/state"
        or not isinstance(pipelines, list)
        or len(pipelines) != 1
        or not isinstance(outputs, list)
        or len(outputs) != 1
        or not isinstance(pipelines[0], dict)
        or not isinstance(outputs[0], dict)
    ):
        raise StageError("Engine configuration exceeds the supported privacy scope")
    source = pipelines[0].get("input", {})
    detectors = pipelines[0].get("detectors", [])
    output = outputs[0]
    output_options = output.get("options", {})
    if (
        pipelines[0].get("name") != pipeline
        or not isinstance(source, dict)
        or source.get("plugin") != "wtf_adsb.receiver_service"
        or not isinstance(detectors, list)
        or len(detectors) != 1
        or not isinstance(detectors[0], dict)
        or detectors[0].get("plugin") != "wtf_adsb.collection"
        or detectors[0].get("name", "wtf_adsb-collection") != detector
        or pipelines[0].get("enrichers", [])
        or output.get("name") != output_name
        or output.get("plugin") != "wtf_adsb.files"
        or not isinstance(output_options, dict)
        or output_options.get("directory") != "/feed"
    ):
        raise StageError("Engine pipeline or output differs from the staged case")
    input_name = source.get("name", "wtf_adsb-receiver_service")
    if (
        not isinstance(input_name, str)
        or not stage_privacy_journal.INSTANCE.fullmatch(input_name)
        or journal != producer.parent / "plugins" / pipeline / input_name / "journal.sqlite3"
        or identity != producer.parent / "plugins" / pipeline / detector / "identities.sqlite3"
        or stage_privacy_replacement._identity(config_path) != config_before
    ):
        raise StageError("Engine journal, identity, or configuration changed")
    config_sha256 = _file_digest(config_path)
    image = _command(["docker", "image", "inspect", "--format", "{{.Id}}", engine["image"]]).decode().strip()
    if not IMAGE.fullmatch(image):
        raise StageError("Engine image identity is invalid")
    for service in ("engine", "discoveries"):
        identifier = (
            _command(["docker", "compose", "ps", "--all", "--quiet", service], cwd=compose_directory)
            .decode()
            .split()
        )
        if len(identifier) != 1:
            raise StageError("Engine and viewer containers must exist and be stopped")
        container = json.loads(_command(["docker", "inspect", identifier[0]]))[0]
        actual_mounts = {item.get("Destination"): item for item in container.get("Mounts", [])}
        expected_mounts = mounts if service == "engine" else viewer_mounts
        required_mounts = (
            ("/state", "/feed", "/config")
            if service == "engine"
            else ("/state", "/config")
            if legacy
            else tuple(target for target, item in viewer_mounts.items() if item.get("type") == "bind")
        )
        if (
            container["State"]["Running"]
            or container["State"].get("Status") not in {"created", "exited"}
            or container["Image"] != image
            or container.get("Config", {}).get("Entrypoint") != ["wtf-adsb-engine"]
            or container.get("Config", {}).get("Cmd") != services[service]["command"]
            or any(
                actual_mounts.get(target, {}).get("Type") != "bind"
                or Path(actual_mounts.get(target, {}).get("Source", "")).resolve()
                != Path(expected_mounts[target]["source"]).resolve()
                or (
                    not legacy
                    and actual_mounts.get(target, {}).get("RW")
                    is not (not expected_mounts[target].get("read_only", False))
                )
                for target in required_mounts
            )
        ):
            raise StageError("Engine or viewer container differs from the stopped Compose configuration")
    publisher_image, signature = runner.signature()
    if not IMAGE.fullmatch(publisher_image):
        raise StageError("Publisher image identity is invalid")
    for role, service in runner.docker.configuration()["services"].items():
        if role not in jobs.ROLES:
            continue
        publisher_mounts = {item.get("target"): item for item in service.get("volumes", [])}
        item = publisher_mounts.get("/feed", {})
        if Path(item.get("source", "")).resolve() != feed.resolve() or not item.get("read_only"):
            raise StageError("Publisher feed mount does not match the privacy target")
        if service.get("environment", {}).get("PUBLISHER_ACTIVATION_HOLD") != "/control/activation.hold":
            raise StageError("Publisher jobs do not enforce the configured privacy hold")
    if any(
        row["State"]["Running"] or row["State"]["Status"] not in {"exited", "created"}
        for row in runner.docker.containers()
    ):
        raise StageError("Publisher jobs must be drained")
    running = _command(["docker", "ps", "--quiet"]).decode().split()
    if running:
        for container in json.loads(_command(["docker", "inspect", *running])):
            for mount in container.get("Mounts", []):
                if mount.get("Type") != "bind":
                    continue
                source = Path(mount["Source"]).resolve()
                if any(
                    source == target or source in target.parents or target in source.parents
                    for target in (feed.resolve(), producer.parent.resolve())
                ):
                    raise StageError("A running container has a feed or engine state mount")
    publisher_probe = """import os, runpy, sys, tempfile
from pathlib import Path
with tempfile.TemporaryDirectory() as root:
    path = Path(root)
    (path / 'privacy-cutover.hold').touch()
    os.environ['PUBLISHER_ACTIVATION_HOLD'] = str(path / 'activation.hold')
    sys.argv = ['entrypoint.py', 'publish']
    try:
        runpy.run_path('/app/deploy/container/entrypoint.py', run_name='__main__')
    except SystemExit as error:
        assert error.code == 75
    else:
        raise SystemExit(1)
"""
    engine_probe = ENGINE_PRIVACY_PROBE_V1 if legacy else ENGINE_PRIVACY_PROBE
    for candidate, probe in ((image, engine_probe), (publisher_image, publisher_probe)):
        container = "wtf-adsb-privacy-guard-" + uuid.uuid4().hex
        try:
            _command(
                [
                    "docker",
                    "run",
                    "--pull=never",
                    "--rm",
                    "--name",
                    container,
                    "--network",
                    "none",
                    "--read-only",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--tmpfs",
                    "/tmp:rw,nosuid,noexec,size=16m",
                    "--entrypoint",
                    "python",
                    candidate,
                    "-c",
                    probe,
                ]
            )
        finally:
            try:
                _command(["docker", "rm", "--force", container], check=False)
            except (OSError, subprocess.SubprocessError):
                pass
    runtime = {
        "engine_image": image,
        "publisher_image": publisher_image,
        "publisher_config": signature,
        "engine_config": config_sha256,
        "compose_directory": str(compose_directory),
        **({"viewer": viewer_runtime} if not legacy else {}),
    }
    if capture is not None:
        if not isinstance(capture, dict) or capture:
            raise StageError("Runtime evidence destination must be an empty mapping")
        capture.update(runtime)
    return wire.digest(runtime)


def _exists(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _file_digest(path):
    stage_privacy_producer._private_file(path)
    return stage_privacy_replacement._digest(path)


def _tree_digest(path):
    stage_privacy_publisher._private_directory(path)
    stage_privacy_publisher._preflight_tree(path)
    return wire.digest(cli.state_manifest(path))


def _digest(path, kind):
    return _file_digest(path) if kind == "file" else _tree_digest(path)


def _check_space(destinations, sources, transaction_parent):
    required = {}
    for index, (target, source) in enumerate(zip(destinations, sources, strict=True)):
        device = target.parent.stat().st_dev
        if index < 3 or index >= len(NAMES):
            stage_privacy_producer._private_file(source)
            size = source.stat().st_size
        else:
            stage_privacy_publisher._private_directory(source)
            size = stage_privacy_publisher._preflight_tree(source)
        path, total = required.get(device, (target.parent, 0))
        required[device] = path, total + size
    device = transaction_parent.stat().st_dev
    path, total = required.get(device, (transaction_parent, 0))
    file_targets = destinations[:3] + destinations[len(NAMES) :]
    required[device] = path, total + max(target.stat().st_size for target in file_targets)
    if any(shutil.disk_usage(path).free < total + 1024**3 for path, total in required.values()):
        raise StageError("Insufficient space for privacy cutover and recovery")


def _snapshot_digest(path, temporary):
    stage_privacy_inbox._check_sidecars(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as source:
        source.execute("PRAGMA trusted_schema=OFF")
        source.execute("BEGIN")
        if source.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise StageError("A source database failed its integrity check")
        stage_privacy_journal._backup(source, temporary)
    value = _file_digest(temporary)
    temporary.unlink()
    return value


def _scan_remaining_engine_state(root, excluded, terms, identifiers):
    if len(identifiers) > stage_privacy_publisher.MAX_SCAN_IDENTIFIERS:
        raise StageError("Engine privacy scope exceeds the scan limit")
    stage_privacy_publisher._private_directory(root)
    stage_privacy_publisher._preflight_tree(root)
    patterns = privacy_inventory._patterns(terms)
    for offset in range(0, len(identifiers), 50):
        patterns.extend(privacy_inventory._patterns(identifiers[offset : offset + 50]))
    report = {"matches": {}, "unresolved": []}
    budget = [0]

    def walk_error(error):
        raise StageError("Engine state could not be scanned") from error

    for parent, directories, files in os.walk(root, followlinks=False, onerror=walk_error):
        for name in sorted(directories + files):
            path = Path(parent) / name
            relative = path.relative_to(root).as_posix()
            if "!" in relative:
                raise StageError("Engine state contains an ambiguous path")
            privacy_inventory._record(report, relative, privacy_inventory._named_matches(relative, patterns))
            if path in excluded or path.is_dir():
                continue
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise StageError("Engine state changed during scanning")
                privacy_inventory._scan(relative, stream, patterns, report, budget)
                after = os.fstat(stream.fileno())
                if any(
                    getattr(before, field) != getattr(after, field)
                    for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
                ):
                    raise StageError("Engine state changed during scanning")
    if report["matches"] or report["unresolved"]:
        raise StageError("Unreplaced engine state contains case references or unresolved content")


def _verify_feed(feed, producer, inbox, receipt, output_name):
    manifest = wire.validate_manifest(wire.loads(wire.read_file(feed, "manifest.json")))
    with (
        closing(sqlite3.connect(producer.as_uri() + "?mode=ro&immutable=1", uri=True)) as source,
        closing(sqlite3.connect(inbox.as_uri() + "?mode=ro&immutable=1", uri=True)) as consumer,
    ):
        stream = consumer.execute(
            "SELECT stream_id,generation,cursor FROM feed_stream WHERE singleton=1"
        ).fetchone()
        head = source.execute("SELECT COALESCE(MAX(sequence),0) FROM changes").fetchone()[0]
        deliveries = source.execute(
            "SELECT cursor,status FROM deliveries WHERE name=?", (output_name,)
        ).fetchall()
        if (
            stream != (manifest["stream_id"], manifest["generation"], manifest["head_sequence"])
            or (manifest["stream_id"], manifest["generation"])
            != (receipt.get("source_stream"), receipt.get("source_generation"))
            or head != manifest["head_sequence"]
            or deliveries != [(head, "ready")]
        ):
            raise StageError("Original producer, feed, and inbox are not at the same head")
        for entry in manifest["batches"]:
            data = wire.read_file(feed, entry["path"])
            if len(data) != entry["bytes"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise StageError("An original feed batch changed")
            if consumer.execute(
                "SELECT sha256 FROM feed_batches WHERE path=?", (entry["path"],)
            ).fetchone() != (entry["sha256"],):
                raise StageError("The original inbox does not match the feed")


def _validate(
    runner,
    producer,
    staged_producer,
    journal,
    identity,
    journal_stage,
    bundle,
    feed,
    case,
    scope,
    pipeline,
    detector,
    output_name,
    temporary,
    *,
    archive=None,
    archive_stage=None,
):
    state = Path(runner.config["publisher_state_directory"]).absolute()
    hold = Path(runner.config["activation_hold"]).absolute()
    inbox, budget = state / "inbox.sqlite3", state / "budget.sqlite3"
    if Path(runner.config["budget_database"]).absolute() != budget or hold.name != "activation.hold":
        raise StageError("This cutover requires the configured default inbox, budget, and activation hold")
    ids, terms = stage_privacy_inbox._case(case)
    addresses = stage_privacy_journal._scope(scope)
    for path in (producer, staged_producer, journal, identity, inbox, budget, hold):
        stage_privacy_producer._private_file(path)
    for path in (producer, staged_producer, journal, identity, inbox, budget):
        stage_privacy_inbox._check_sidecars(path)
    if any(producer.parent not in path.parents for path in (journal, identity)):
        raise StageError("Journal and identity are outside the producer state")
    stage_privacy_publisher._private_directory(journal_stage)
    stage_privacy_publisher._private_directory(bundle)
    if {p.name for p in journal_stage.iterdir()} != {"journal.sqlite3", "identities.sqlite3", "receipt.json"}:
        raise StageError("Invalid staged journal inventory")
    if {p.name for p in bundle.iterdir()} != {"feed", "state", "receipt.json", "ghost-ownership.json"}:
        raise StageError("Invalid staged publisher inventory")
    journal_receipt = stage_privacy_publisher._read_json(journal_stage / "receipt.json")
    receipt = stage_privacy_publisher._read_json(bundle / "receipt.json")
    stage_privacy_publisher._verify_bundle(bundle, receipt, ids, terms)
    staged_digest = _file_digest(staged_producer)
    if (
        not isinstance(journal_receipt, dict)
        or type(journal_receipt.get("version")) is not int
        or journal_receipt.get("version") != 2
        or journal_receipt.get("held") is not True
        or type(journal_receipt.get("events")) is not int
        or journal_receipt.get("events") != len(ids)
        or type(journal_receipt.get("addresses")) is not int
        or journal_receipt.get("addresses") != len(addresses)
        or journal_receipt.get("case_scope_sha256")
        != stage_privacy_journal._case_digest(ids, terms, addresses, pipeline, detector)
        or journal_receipt.get("staged_producer_sha256") != staged_digest
        or receipt.get("staged_producer_sha256") != staged_digest
        or receipt.get("source_state_sha256") != _tree_digest(state)
        or type(receipt.get("events")) is not int
        or receipt.get("events") != len(ids)
        or receipt.get("ghost_ownership_sha256") != _file_digest(bundle / "ghost-ownership.json")
    ):
        raise StageError("Staged local components do not match the case or source state")
    for live, staged, source_key, staged_key, schema, optional in (
        (
            journal,
            journal_stage / "journal.sqlite3",
            "source_journal_snapshot_sha256",
            "journal_sha256",
            stage_privacy_journal.JOURNAL,
            stage_privacy_journal.OPTIONAL,
        ),
        (
            identity,
            journal_stage / "identities.sqlite3",
            "source_identity_snapshot_sha256",
            "identity_sha256",
            stage_privacy_journal.IDENTITY,
            frozenset(),
        ),
    ):
        stage_privacy_inbox._check_sidecars(staged)
        if journal_receipt.get(staged_key) != _file_digest(staged):
            raise StageError("A staged journal component changed")
        if journal_receipt.get(source_key) != _snapshot_digest(live, temporary / (staged.name + ".source")):
            raise StageError("A source journal component changed after staging")
        with closing(sqlite3.connect(staged.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            stage_privacy_journal._schema(db, schema, optional, held=True)
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)] or db.execute(
                "SELECT held FROM privacy_staging"
            ).fetchall() != [(1,)]:
                raise StageError("A staged journal component is not held")
    if receipt.get("source_producer_snapshot_sha256") != _snapshot_digest(
        producer, temporary / "producer.source"
    ):
        raise StageError("The original producer changed after staging")
    with (
        closing(sqlite3.connect(producer.as_uri() + "?mode=ro&immutable=1", uri=True)) as original,
        closing(sqlite3.connect(staged_producer.as_uri() + "?mode=ro&immutable=1", uri=True)) as staged,
    ):
        old, new = stage_privacy_replacement._check_producers(original, staged, set(ids))
        if (journal_receipt.get("source_stream"), journal_receipt.get("source_generation")) != (
            old["stream_id"],
            old["generation"],
        ) or receipt.get("replacement_generation") != new["generation"]:
            raise StageError("The staged components have different stream generations")
        findings, groups, _, _ = stage_privacy_ledger._history(original, set(ids))
        identifiers = sorted(set(ids) | set(addresses) | findings | groups)
    excluded = {producer, journal, identity}
    if archive is not None:
        _validate_archive(
            archive, archive_stage, ids, terms, addresses, identifiers, pipeline, detector, temporary
        )
        excluded.add(archive)
    _scan_remaining_engine_state(producer.parent, excluded, terms, identifiers)
    _verify_feed(feed, producer, inbox, receipt, output_name)
    return state, hold


def _validate_archive(
    archive, archive_stage, ids, terms, addresses, identifiers, pipeline, detector, temporary
):
    if len(identifiers) > stage_privacy_publisher.MAX_SCAN_IDENTIFIERS:
        raise StageError("Archive privacy scope exceeds the scan limit")
    stage_privacy_producer._private_file(archive)
    stage_privacy_publisher._private_directory(archive_stage)
    if {path.name for path in archive_stage.iterdir()} != {"archive.sqlite3", "receipt.json"}:
        raise StageError("Invalid staged archive inventory")
    staged = archive_stage / "archive.sqlite3"
    stage_privacy_producer._private_file(staged)
    stage_privacy_inbox._check_sidecars(staged)
    receipt = stage_privacy_publisher._read_json(archive_stage / "receipt.json")
    if (
        not isinstance(receipt, dict)
        or set(receipt)
        != {
            "version",
            "held",
            "case_scope_sha256",
            "source_archive_snapshot_sha256",
            "archive_sha256",
            "addresses",
            "archive_events_removed",
        }
        or type(receipt["version"]) is not int
        or receipt["version"] != 1
        or receipt["held"] is not True
        or type(receipt["addresses"]) is not int
        or receipt["addresses"] != len(addresses)
        or type(receipt["archive_events_removed"]) is not int
        or not 0 <= receipt["archive_events_removed"] <= stage_privacy_journal.MAX_IDENTITY_ROWS
        or receipt["case_scope_sha256"]
        != stage_privacy_journal._case_digest(ids, terms, addresses, pipeline, detector)
        or receipt["archive_sha256"] != _file_digest(staged)
    ):
        raise StageError("Staged archive does not match the case or source")
    with closing(sqlite3.connect(staged.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        stage_privacy_archive._schema(db, held=True)
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)] or db.execute(
            "SELECT held FROM privacy_staging"
        ).fetchall() != [(1,)]:
            raise StageError("The staged archive is not held")
    for scan in (terms, addresses):
        report = privacy_inventory.inventory([archive_stage], scan)
        if report["matches"] or report["unresolved"]:
            raise StageError("Staged archive contains case references or unresolved content")
    for path in (staged, archive_stage / "receipt.json"):
        stage_privacy_replacement._scan_ids(path, identifiers)
    verified = temporary / "archive-verified"
    stage_privacy_archive.stage(archive, verified, ids, terms, addresses, pipeline, detector)
    if receipt != stage_privacy_publisher._read_json(verified / "receipt.json") or _file_digest(
        staged
    ) != _file_digest(verified / "archive.sqlite3"):
        raise StageError("Staged archive does not match the case or source")


def _sync(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _exchange(left, right):
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameat2
    except AttributeError as error:
        raise StageError("Atomic exchange is unavailable") from error
    result = rename(-100, os.fsencode(left), -100, os.fsencode(right), 2)
    if result:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    _sync(left.parent)
    if left.parent != right.parent:
        _sync(right.parent)


def _marker(path, token, transaction, *, create):
    value = {"version": 1, "token": token, "transaction": str(transaction)}
    if not _exists(path):
        if not create:
            raise StageError("A privacy cutover hold is missing")
        descriptor, temporary = tempfile.mkstemp(prefix=".privacy-hold-", dir=path.parent)
        try:
            with os.fdopen(descriptor, "w") as stream:
                json.dump(value, stream, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary, path, follow_symlinks=False)
            _sync(path.parent)
        finally:
            Path(temporary).unlink(missing_ok=True)
    stage_privacy_producer._private_file(path)
    if jobs.read_json(path) != value:
        raise StageError("A privacy cutover hold belongs to another operation")


def _copy(source, destination, kind):
    if kind == "file":
        with source.open("rb") as input_stream:
            descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "wb") as output:
                shutil.copyfileobj(input_stream, output, 1024 * 1024)
                output.flush()
                os.fsync(output.fileno())
    else:
        cli.copy_private_tree(source, destination)
    _sync(destination.parent)


def _remove_scratch(path, kind):
    if kind == "file":
        stage_privacy_producer._private_file(path)
        path.unlink()
    else:
        stage_privacy_publisher._private_directory(path)
        shutil.rmtree(path)
    _sync(path.parent)


def _locks(stack, runner, producer, archive=None):
    stack.enter_context(stage_privacy_producer._engine_lock(producer))
    stack.enter_context(jobs.locked(runner.directory / "launch.lock"))
    for role in jobs.ROLES:
        stack.enter_context(jobs.locked(runner.directory / (role + ".lock")))
    for path in sorted(runner.application_locks().values()):
        stage_privacy_producer._private_file(path)
        stack.enter_context(jobs.locked(path, create=False))
    stack.enter_context(
        stage_privacy_replacement._inbox_lock(
            Path(runner.config["publisher_state_directory"]) / "inbox.sqlite3"
        )
    )
    if archive is not None:
        stage_privacy_archive._check_source(archive)
        db = stack.enter_context(closing(sqlite3.connect(archive.as_uri() + "?mode=rw", uri=True, timeout=0)))
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA journal_mode").fetchone() != ("delete",):
            raise StageError("Viewer archive must use the SQLite delete journal mode")
        db.execute("BEGIN EXCLUSIVE")
        stage_privacy_inbox._check_sidecars(archive)


def _runtime_for_record(runner, record, *, capture=None):
    targets = record["targets"]
    options = {}
    if record["version"] == 1:
        options["legacy"] = True
    elif record["version"] == 3:
        options["expected_archive"] = Path(targets[5]["live"]) if len(targets) == 6 else None
    if capture is not None:
        options["capture"] = capture
    return _runtime_preflight(
        runner,
        Path(record["compose_directory"]),
        *(Path(targets[index]["live"]) for index in range(4)),
        record["pipeline"],
        record["detector"],
        record["output_name"],
        **options,
    )


def _verify_evidence(record):
    for item in record["evidence"]:
        if _file_digest(Path(item["path"])) != item["sha256"]:
            raise StageError("A privacy cutover case or receipt changed")


def _run_transaction(runner, transaction, record, *, verify_only=False):
    hold = Path(runner.config["activation_hold"]).absolute()
    if _file_digest(hold) != record["activation_hold_sha256"]:
        raise StageError("The publisher activation hold changed")
    _verify_evidence(record)
    targets = record["targets"]
    all_original = all(_digest(Path(item["live"]), item["kind"]) == item["before"] for item in targets)
    engine_marker = Path(record["engine_marker"])
    publisher_marker = hold.with_name("privacy-cutover.hold")
    for marker in (publisher_marker, engine_marker):
        _marker(marker, record["token"], transaction, create=all_original and not verify_only)
    if _runtime_for_record(runner, record) != record["runtime_sha256"]:
        raise StageError("The privacy cutover runtime changed")
    for item in targets:
        _verify_evidence(record)
        live, source, scratch = (Path(item[key]) for key in ("live", "source", "scratch"))
        kind = item["kind"]
        if kind == "file":
            stage_privacy_inbox._check_sidecars(live)
        current = _digest(live, kind)
        if current == item["after"]:
            if not _exists(scratch) or _digest(scratch, kind) != item["before"]:
                raise StageError("A privacy cutover quarantine is missing or changed")
            continue
        if verify_only:
            raise StageError("Privacy cutover has not installed every replacement")
        if current != item["before"]:
            raise StageError("A privacy cutover target changed")
        if _digest(source, kind) != item["after"]:
            raise StageError("A staged privacy replacement changed")
        if kind == "file":
            stage_privacy_inbox._check_sidecars(source)
        if _exists(scratch) and _digest(scratch, kind) != item["after"]:
            _remove_scratch(scratch, kind)
        if not _exists(scratch):
            _copy(source, scratch, kind)
        if _digest(scratch, kind) != item["after"]:
            raise StageError("A prepared privacy replacement differs from its source")
        if kind == "file":
            stage_privacy_inbox._check_sidecars(live)
            stage_privacy_inbox._check_sidecars(scratch)
        if _digest(live, kind) != item["before"]:
            raise StageError("A privacy cutover target changed during preparation")
        _marker(engine_marker, record["token"], transaction, create=False)
        _marker(publisher_marker, record["token"], transaction, create=False)
        _exchange(live, scratch)
    if not verify_only:
        record["phase"] = "held"
        jobs.private_json(transaction / "transaction.json", record)
    return {"held": True, "components": len(targets), "transaction": str(transaction)}


def install(
    runner,
    producer,
    staged_producer,
    journal,
    identity,
    journal_stage,
    bundle,
    feed,
    case,
    scope,
    pipeline,
    detector,
    output_name,
    transaction_parent,
    compose_directory,
    *,
    archive=None,
    archive_stage=None,
    on_transaction=None,
):
    if (archive is None) != (archive_stage is None):
        raise StageError("The viewer archive and staged archive must be provided together")
    if archive is not None:
        archive, archive_stage = Path(archive).absolute(), Path(archive_stage).absolute()
    (
        producer,
        staged_producer,
        journal,
        identity,
        journal_stage,
        bundle,
        feed,
        case,
        scope,
        transaction_parent,
    ) = (
        Path(value).absolute()
        for value in (
            producer,
            staged_producer,
            journal,
            identity,
            journal_stage,
            bundle,
            feed,
            case,
            scope,
            transaction_parent,
        )
    )
    compose_directory = Path(compose_directory).absolute()
    if any(
        ".." in path.parts
        for path in (
            producer,
            staged_producer,
            journal,
            identity,
            journal_stage,
            bundle,
            feed,
            case,
            scope,
            transaction_parent,
            compose_directory,
            *((archive, archive_stage) if archive is not None else ()),
        )
    ):
        raise StageError("Privacy cutover paths must not contain parent traversal")
    ids, terms = stage_privacy_inbox._case(case)
    addresses = stage_privacy_journal._scope(scope)
    patterns = privacy_inventory._patterns(terms)
    identifiers = sorted(set(ids) | set(addresses))
    for offset in range(0, len(identifiers), 50):
        patterns.extend(privacy_inventory._patterns(identifiers[offset : offset + 50]))
    if privacy_inventory._named_matches(str(transaction_parent), patterns):
        raise StageError("Transaction parent contains a case term or identifier")
    runner.drain()
    state, hold = (
        Path(runner.config["publisher_state_directory"]).absolute(),
        Path(runner.config["activation_hold"]).absolute(),
    )
    if any(
        not isinstance(value, str) or not stage_privacy_journal.INSTANCE.fullmatch(value)
        for value in (pipeline, detector, output_name)
    ):
        raise StageError("Invalid engine pipeline, detector, or output name")
    stage_privacy_publisher._private_directory(transaction_parent)
    destinations = (producer, journal, identity, feed, state) + ((archive,) if archive is not None else ())
    sources = (
        staged_producer,
        journal_stage / "journal.sqlite3",
        journal_stage / "identities.sqlite3",
        bundle / "feed",
        bundle / "state",
    ) + ((archive_stage / "archive.sqlite3",) if archive_stage is not None else ())
    if any(
        left == right or left in right.parents or right in left.parents
        for i, left in enumerate(destinations)
        for right in destinations[i + 1 :]
    ):
        raise StageError("Privacy cutover targets overlap")
    if any(
        target == transaction_parent
        or target in transaction_parent.parents
        or transaction_parent in target.parents
        for target in destinations
    ):
        raise StageError("Transaction directory overlaps live state")
    if any(
        source == target or source in target.parents or target in source.parents
        for source in sources
        for target in destinations
    ):
        raise StageError("Staged replacements overlap live targets")
    if any(path == target or target in path.parents for path in (case, scope) for target in destinations):
        raise StageError("Privacy case files overlap live targets")
    if any(
        transaction_parent == root or transaction_parent in root.parents or root in transaction_parent.parents
        for root in (journal_stage, bundle) + ((archive_stage,) if archive_stage is not None else ())
    ):
        raise StageError("Transaction directory overlaps staged data")
    with ExitStack() as stack:
        _locks(stack, runner, producer, archive)
        runtime_digest = _runtime_preflight(
            runner,
            compose_directory,
            producer,
            journal,
            identity,
            feed,
            pipeline,
            detector,
            output_name,
            expected_archive=archive,
        )
        evidence = [
            {"name": name, "path": str(path), "sha256": _file_digest(path)}
            for name, path in (
                ("case", case),
                ("scope", scope),
                ("journal_receipt", journal_stage / "receipt.json"),
                ("bundle_receipt", bundle / "receipt.json"),
                ("ghost_ownership", bundle / "ghost-ownership.json"),
            )
        ]
        if archive_stage is not None:
            receipt = archive_stage / "receipt.json"
            evidence.append(
                {"name": "archive_receipt", "path": str(receipt), "sha256": _file_digest(receipt)}
            )
        _check_space(destinations, sources, transaction_parent)
        with tempfile.TemporaryDirectory(prefix=".privacy-verify-", dir=transaction_parent) as work:
            _validate(
                runner,
                producer,
                staged_producer,
                journal,
                identity,
                journal_stage,
                bundle,
                feed,
                case,
                scope,
                pipeline,
                detector,
                output_name,
                Path(work),
                archive=archive,
                archive_stage=archive_stage,
            )
        _verify_evidence({"evidence": evidence})
        expected_archive_digest = (
            stage_privacy_publisher._read_json(archive_stage / "receipt.json")["archive_sha256"]
            if archive_stage is not None
            else None
        )
        for _ in range(10):
            token = uuid.uuid4().hex
            transaction = transaction_parent / ("privacy-cutover-" + token)
            if not privacy_inventory._named_matches(str(transaction), patterns):
                break
        else:
            raise StageError("Cannot choose a case-independent transaction path")
        transaction.mkdir(mode=0o700)
        _sync(transaction_parent)
        targets = []
        names = NAMES + (("archive",) if archive is not None else ())
        for name, live, source in zip(names, destinations, sources, strict=True):
            kind = "tree" if name in {"feed", "state"} else "file"
            scratch = live.parent / (".privacy-local-" + token + "-" + name)
            if _exists(scratch):
                raise StageError("A privacy quarantine path already exists")
            before, after = _digest(live, kind), _digest(source, kind)
            if name == "archive" and after != expected_archive_digest:
                raise StageError("Staged archive changed after verification")
            if before == after:
                raise StageError("A privacy replacement is identical to its source")
            targets.append(
                {
                    "name": name,
                    "kind": kind,
                    "live": str(live),
                    "source": str(source),
                    "scratch": str(scratch),
                    "before": before,
                    "after": after,
                }
            )
        record = {
            "version": 3,
            "token": token,
            "phase": "installing",
            "activation_hold_sha256": _file_digest(hold),
            "engine_marker": str(producer.parent / "privacy-cutover.hold"),
            "compose_directory": str(compose_directory),
            "runtime_sha256": runtime_digest,
            "pipeline": pipeline,
            "detector": detector,
            "output_name": output_name,
            "evidence": evidence,
            "targets": targets,
        }
        jobs.private_json(transaction / "transaction.json", record)
        if on_transaction is not None:
            on_transaction(transaction)
        return _run_transaction(runner, transaction, record)


def _read_record(runner, transaction):
    transaction = Path(transaction).absolute()
    stage_privacy_publisher._private_directory(transaction)
    record = stage_privacy_publisher._read_json(transaction / "transaction.json")
    if (
        not isinstance(record, dict)
        or set(record)
        != {
            "version",
            "token",
            "phase",
            "activation_hold_sha256",
            "engine_marker",
            "targets",
            "compose_directory",
            "runtime_sha256",
            "pipeline",
            "detector",
            "output_name",
            "evidence",
        }
        or type(record["version"]) is not int
        or record["version"] not in {1, 2, 3}
        or not isinstance(record["token"], str)
        or not TOKEN.fullmatch(record["token"])
        or transaction.name != "privacy-cutover-" + record["token"]
        or not isinstance(record["phase"], str)
        or record["phase"] not in {"installing", "held"}
        or not isinstance(record["targets"], list)
        or len(record["targets"]) not in {len(NAMES), len(NAMES) + 1}
        or any(not isinstance(item, dict) for item in record["targets"])
        or [item.get("name") for item in record["targets"]] not in (list(NAMES), [*NAMES, "archive"])
        or (record["version"] < 3 and len(record["targets"]) != len(NAMES))
        or any(
            not isinstance(record[key], str)
            for key in ("activation_hold_sha256", "runtime_sha256", "engine_marker", "compose_directory")
        )
        or not DIGEST.fullmatch(record["activation_hold_sha256"])
        or not DIGEST.fullmatch(record["runtime_sha256"])
        or not Path(record["compose_directory"]).is_absolute()
        or ".." in Path(record["compose_directory"]).parts
        or any(
            not isinstance(record[key], str) or not stage_privacy_journal.INSTANCE.fullmatch(record[key])
            for key in ("pipeline", "detector", "output_name")
        )
        or not isinstance(record["evidence"], list)
        or len(record["evidence"]) != len(record["targets"])
        or any(not isinstance(item, dict) for item in record["evidence"])
        or [item.get("name") for item in record["evidence"]]
        != ["case", "scope", "journal_receipt", "bundle_receipt", "ghost_ownership"]
        + (["archive_receipt"] if len(record["targets"]) > len(NAMES) else [])
    ):
        raise StageError("Invalid privacy cutover transaction")
    for item in record["targets"]:
        if (
            set(item) != {"name", "kind", "live", "source", "scratch", "before", "after"}
            or item["kind"] != ("tree" if item["name"] in {"feed", "state"} else "file")
            or any(not isinstance(item[key], str) for key in ("live", "source", "scratch", "before", "after"))
            or any(
                not Path(item[key]).is_absolute() or ".." in Path(item[key]).parts
                for key in ("live", "source", "scratch")
            )
            or not DIGEST.fullmatch(item["before"])
            or not DIGEST.fullmatch(item["after"])
            or item["before"] == item["after"]
            or Path(item["scratch"])
            != Path(item["live"]).parent / (".privacy-local-" + record["token"] + "-" + item["name"])
        ):
            raise StageError("Invalid privacy cutover target")
    for item in record["evidence"]:
        if (
            set(item) != {"name", "path", "sha256"}
            or not isinstance(item["path"], str)
            or not Path(item["path"]).is_absolute()
            or ".." in Path(item["path"]).parts
            or not isinstance(item["sha256"], str)
            or not DIGEST.fullmatch(item["sha256"])
        ):
            raise StageError("Invalid privacy cutover evidence")
    if (
        Path(record["evidence"][2]["path"]) != Path(record["targets"][1]["source"]).parent / "receipt.json"
        or Path(record["evidence"][3]["path"]) != Path(record["targets"][4]["source"]).parent / "receipt.json"
        or Path(record["evidence"][4]["path"])
        != Path(record["targets"][4]["source"]).parent / "ghost-ownership.json"
        or (
            len(record["targets"]) > len(NAMES)
            and Path(record["evidence"][5]["path"])
            != Path(record["targets"][5]["source"]).parent / "receipt.json"
        )
    ):
        raise StageError("Privacy cutover receipts do not match the staged components")
    producer = Path(record["targets"][0]["live"])
    if record["engine_marker"] != str(producer.parent / "privacy-cutover.hold") or record["targets"][4][
        "live"
    ] != str(Path(runner.config["publisher_state_directory"]).absolute()):
        raise StageError("Privacy cutover transaction does not match the configured state")
    return record


def _confirm_record(runner, transaction, expected):
    if _read_record(runner, transaction) != expected:
        raise StageError("Privacy cutover transaction changed while acquiring locks")


def resume(runner, transaction, *, verify_only=False):
    transaction = Path(transaction).absolute()
    record = _read_record(runner, transaction)
    producer = Path(record["targets"][0]["live"])
    with ExitStack() as stack:
        archive = Path(record["targets"][5]["live"]) if len(record["targets"]) > len(NAMES) else None
        _locks(stack, runner, producer, archive)
        _confirm_record(runner, transaction, record)
        from tools import install_privacy_exclusion_transition as binding

        overlay = binding.held_overlay(runner, transaction, record)
        effective = copy.deepcopy(record)
        if overlay is not None:
            effective["runtime_sha256"] = overlay["runtime_after"]
            effective["targets"][0]["after"] = overlay["producer_after"]
        if _runtime_for_record(runner, effective) != effective["runtime_sha256"]:
            raise StageError("The privacy cutover runtime changed")
        if verify_only and record["phase"] != "held":
            raise StageError("Privacy cutover has not reached its held state")
        return _run_transaction(
            runner, transaction, effective, verify_only=verify_only or overlay is not None
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs-config", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("install")
    for name in (
        "producer",
        "staged-producer",
        "journal",
        "identity",
        "journal-stage",
        "bundle",
        "feed",
        "case",
        "scope",
        "transaction-parent",
        "compose-directory",
    ):
        prepare.add_argument("--" + name, type=Path, required=True)
    prepare.add_argument("--pipeline", required=True)
    prepare.add_argument("--detector", required=True)
    prepare.add_argument("--output-name", required=True)
    prepare.add_argument("--archive", type=Path)
    prepare.add_argument("--archive-stage", type=Path)
    recover = commands.add_parser("resume")
    recover.add_argument("--transaction", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    runner = jobs.Runner(jobs.load_config(args.jobs_config))
    if args.command == "resume":
        result = resume(runner, args.transaction)
    else:

        def announce(transaction):
            print(
                json.dumps({"transaction": str(transaction), "phase": "installing"}),
                file=sys.stderr,
                flush=True,
            )

        result = install(
            runner,
            args.producer,
            args.staged_producer,
            args.journal,
            args.identity,
            args.journal_stage,
            args.bundle,
            args.feed,
            args.case,
            args.scope,
            args.pipeline,
            args.detector,
            args.output_name,
            args.transaction_parent,
            args.compose_directory,
            archive=args.archive,
            archive_stage=args.archive_stage,
            on_transaction=announce,
        )
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error, TimeoutError, subprocess.SubprocessError) as error:
        print(f"Privacy local installation failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
