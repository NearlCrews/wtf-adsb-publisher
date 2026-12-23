#!/usr/bin/env python3
"""Prepare a held aircraft-exclusion policy and its engine input transition.

This command does not install the policy, change a producer binding, activate a
staged producer, or complete privacy erasure. Keep the output private.
"""

import argparse
import copy
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import tomllib
from contextlib import closing
from pathlib import Path, PurePosixPath

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import (  # noqa: E402
    privacy_inventory,
    stage_privacy_inbox,
    stage_privacy_journal,
    stage_privacy_ledger,
    stage_privacy_producer,
    stage_privacy_publisher,
    stage_privacy_replacement,
)
from wtf_adsb_publisher import wire  # noqa: E402

StageError = stage_privacy_inbox.StageError
MAX_CONFIG = 1024 * 1024
MAX_POLICY = 65536
ADDRESS = re.compile(r"~?[0-9a-fA-F]{6}\Z")
DEFAULT_POLICY = "/config/aircraft-exclusions.json"
PATH_OPTIONS = (
    "path",
    "directory",
    "flightaware_key_file",
    "flightaware_pause_file",
    "fleet_reference_file",
    "aircraft_exclusions_file",
)


def _read(path, maximum):
    stage_privacy_producer._private_file(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        value = stream.read(maximum + 1)
    if len(value) > maximum:
        raise StageError("Privacy exclusion input exceeds its size limit")
    return value


def _toml_value(value):
    """Serialize the supported JSON-shaped TOML subset without changing values."""
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if type(value) is float and math.isfinite(value):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return (
            "{ "
            + ", ".join(
                json.dumps(key, ensure_ascii=False) + " = " + _toml_value(item) for key, item in value.items()
            )
            + " }"
        )
    raise StageError("Engine configuration contains an unsupported TOML value")


def _config_bytes(config):
    data = "".join(
        json.dumps(key, ensure_ascii=False) + " = " + _toml_value(value) + "\n"
        for key, value in config.items()
    ).encode()
    if len(data) > MAX_CONFIG or wire.canonical(tomllib.loads(data.decode())) != wire.canonical(config):
        raise StageError("Engine configuration cannot be staged without changing its values")
    return data


def _normal_binding(binding):
    """Match the engine's resolution of built-in plugin option paths in /config."""
    binding = copy.deepcopy(binding)

    def visit(node):
        if isinstance(node, dict):
            if str(node.get("plugin", "")).startswith("wtf_adsb."):
                options = node.get("options", {})
                if not isinstance(options, dict):
                    raise StageError("Engine plugin options are invalid")
                for key in PATH_OPTIONS:
                    if key in options:
                        if not isinstance(options[key], str) or not options[key]:
                            raise StageError("Engine plugin path is invalid")
                        path = PurePosixPath(options[key])
                        options[key] = str(path if path.is_absolute() else PurePosixPath("/config") / path)
            for child in node.values():
                visit(child)
        elif isinstance(node, list):
            for child in node:
                visit(child)

    visit(binding)
    return binding


def _policy_path(value, config_parent):
    if not isinstance(value, str) or not value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise StageError("Invalid aircraft exclusion policy path")
    path = PurePosixPath(value)
    if ".." in path.parts:
        raise StageError("Aircraft exclusion policy must be inside /config")
    if not path.is_absolute():
        path = PurePosixPath("/config") / path
    try:
        relative = path.relative_to("/config")
    except ValueError as error:
        raise StageError("Aircraft exclusion policy must be inside /config") from error
    if not relative.parts:
        raise StageError("Aircraft exclusion policy must name a file")
    return config_parent.joinpath(*relative.parts)


def _addresses(raw):
    value = wire.loads(raw)
    if not isinstance(value, dict) or set(value) != {"addresses"}:
        raise StageError("Invalid aircraft exclusion policy")
    addresses = value["addresses"]
    if (
        not isinstance(addresses, list)
        or not 1 <= len(addresses) <= 1000
        or any(not isinstance(item, str) or not ADDRESS.fullmatch(item) for item in addresses)
    ):
        raise StageError("Invalid aircraft exclusion policy")
    normalized = [item.lower() for item in addresses]
    if len(set(normalized)) != len(normalized):
        raise StageError("Aircraft exclusion policy has duplicate addresses")
    return set(normalized)


def stage(producer, config_path, case, scope, destination):
    """Stage the union of existing exclusions and the case's whole-address scope."""
    producer, config_path, case, scope, destination = (
        Path(path).absolute() for path in (producer, config_path, case, scope, destination)
    )
    inputs = (producer, config_path, case, scope)
    if len(set(inputs)) != len(inputs):
        raise StageError("Privacy exclusion inputs must be distinct")
    for path in inputs:
        stage_privacy_producer._private_file(path)
    if producer.stat().st_size > stage_privacy_producer.MAX_DATABASE_BYTES:
        raise StageError("Producer exceeds the staging size limit")
    before = {path: stage_privacy_ledger._signature(path) for path in inputs}
    if len({signature[:2] for signature in before.values()}) != len(inputs):
        raise StageError("Privacy exclusion inputs must be distinct")
    ids, terms = stage_privacy_inbox._case(case)
    selected = set(stage_privacy_journal._scope(scope))
    for path in (producer, config_path, case, scope):
        stage_privacy_producer._destination(path, destination, terms)
    if privacy_inventory._named_matches(str(destination), privacy_inventory._patterns(sorted(selected))):
        raise StageError("Destination path contains a scoped address")
    if any(item in str(destination).lower() for item in ids):
        raise StageError("Destination path contains a selected event ID")
    raw_config = _read(config_path, MAX_CONFIG)
    config = tomllib.loads(raw_config.decode("utf-8"))
    pipelines = config.get("pipelines")
    if (
        config.get("state_directory") != "/state"
        or not isinstance(pipelines, list)
        or len(pipelines) != 1
        or not isinstance(pipelines[0], dict)
        or not isinstance(pipelines[0].get("name"), str)
        or not stage_privacy_journal.INSTANCE.fullmatch(pipelines[0]["name"])
    ):
        raise StageError("Engine configuration exceeds the supported privacy scope")
    source = pipelines[0].get("input")
    if (
        not isinstance(source, dict)
        or set(source) - {"plugin", "name", "options"}
        or source.get("plugin") != "wtf_adsb.receiver_service"
        or not isinstance(source.get("options", {}), dict)
    ):
        raise StageError("Privacy exclusions require the built-in receiver service")
    options = source.get("options", {})
    configured = "aircraft_exclusions_file" in options
    policy_path = options.get("aircraft_exclusions_file", DEFAULT_POLICY)
    old_policy = _policy_path(policy_path, config_path.parent)
    old_raw = None
    if configured:
        stage_privacy_producer._private_file(old_policy)
        policy_signature = stage_privacy_ledger._signature(old_policy)
        if old_policy in before or policy_signature[:2] in {signature[:2] for signature in before.values()}:
            raise StageError("Privacy exclusion inputs must be distinct")
        before[old_policy] = policy_signature
        old_raw = _read(old_policy, MAX_POLICY)
        existing = _addresses(old_raw)
    else:
        if old_policy.exists() or old_policy.is_symlink():
            raise StageError("An unconfigured exclusion policy file already exists")
        existing = set()
    combined = existing | selected
    if len(combined) > 1000:
        raise StageError("Aircraft exclusion policy would exceed its address limit")
    new_raw = (
        old_raw
        if old_raw is not None and combined == existing
        else wire.canonical({"addresses": sorted(combined)}) + b"\n"
    )
    new_config = copy.deepcopy(config)
    new_config["pipelines"][0]["input"].setdefault("options", {})["aircraft_exclusions_file"] = policy_path
    new_config_bytes = _config_bytes(new_config)
    old_binding = _normal_binding(source)
    if old_raw is not None:
        old_binding = {"binding": old_binding, "exclusions_sha256": hashlib.sha256(old_raw).hexdigest()}
    new_binding = {
        "binding": _normal_binding(new_config["pipelines"][0]["input"]),
        "exclusions_sha256": hashlib.sha256(new_raw).hexdigest(),
    }
    old_fingerprint, new_fingerprint = wire.digest(old_binding), wire.digest(new_binding)
    input_name = "inputs/" + pipelines[0]["name"]
    with stage_privacy_producer._engine_lock(producer):
        stage_privacy_producer._check_sidecars(producer)
        with closing(sqlite3.connect(producer.as_uri() + "?mode=ro&immutable=1", uri=True)) as database:
            database.execute("PRAGMA trusted_schema=OFF")
            if database.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise StageError("Producer failed integrity verification")
            stage_privacy_producer._schema(database)
            if database.execute("SELECT 1 FROM meta WHERE key='privacy_staging'").fetchone():
                raise StageError("An already staged producer cannot authorize an input transition")
            if database.execute(
                "SELECT fingerprint FROM bindings WHERE name=?", (input_name,)
            ).fetchone() != (old_fingerprint,):
                raise StageError("Engine input binding differs from the configured policy")
            if any(
                database.execute("SELECT 1 FROM records WHERE event_id=?", (event_id,)).fetchone() is None
                for event_id in ids
            ):
                raise StageError("Every selected event must exist in the producer")
        producer_sha256 = stage_privacy_replacement._digest(producer)
        receipt = {
            "version": 1,
            "held": True,
            "case_sha256": stage_privacy_replacement._digest(case),
            "scope_sha256": stage_privacy_replacement._digest(scope),
            "source_producer_sha256": producer_sha256,
            "source_config_sha256": hashlib.sha256(raw_config).hexdigest(),
            "source_policy_sha256": hashlib.sha256(old_raw).hexdigest() if old_raw is not None else None,
            "input_name": input_name,
            "old_binding_sha256": old_fingerprint,
            "new_binding_sha256": new_fingerprint,
            "policy_path": str(
                PurePosixPath(policy_path)
                if PurePosixPath(policy_path).is_absolute()
                else PurePosixPath("/config") / policy_path
            ),
            "config_sha256": hashlib.sha256(new_config_bytes).hexdigest(),
            "policy_sha256": hashlib.sha256(new_raw).hexdigest(),
            "addresses": len(combined),
            "added": len(combined - existing),
        }
        with tempfile.TemporaryDirectory(prefix=".privacy-exclusions-", dir=destination.parent) as temporary:
            output = Path(temporary) / "held"
            output.mkdir(mode=0o700)
            wire.atomic_bytes(output / "receiver.toml", new_config_bytes)
            wire.atomic_bytes(output / "aircraft-exclusions.json", new_raw)
            wire.atomic_bytes(output / "receipt.json", wire.canonical(receipt) + b"\n")
            if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
                raise StageError("A privacy exclusion source changed during staging")
            if not configured and (old_policy.exists() or old_policy.is_symlink()):
                raise StageError("An unconfigured exclusion policy file appeared")
            stage_privacy_producer._check_sidecars(producer)
            stage_privacy_replacement._publish_directory(output, destination)
    return {"held": True, "addresses": len(combined), "added": len(combined - existing)}


def verify(producer, config_path, case, scope, bundle):
    """Regenerate a private candidate and verify every byte against its held inputs."""
    producer, config_path, case, scope, bundle = (
        Path(path).absolute() for path in (producer, config_path, case, scope, bundle)
    )
    stage_privacy_publisher._private_directory(bundle)
    names = {"receiver.toml", "aircraft-exclusions.json", "receipt.json"}
    if {item.name for item in bundle.iterdir()} != names:
        raise StageError("Invalid held exclusion bundle inventory")
    paths = [bundle / name for name in sorted(names)]
    sources = (producer, config_path, case, scope)
    for path in (*paths, *sources):
        stage_privacy_producer._private_file(path)
    before = {path: stage_privacy_ledger._signature(path) for path in (*paths, *sources)}
    if len(before) != len(paths) + len(sources) or len({value[:2] for value in before.values()}) != len(
        before
    ):
        raise StageError("Privacy exclusion inputs must be distinct")
    with tempfile.TemporaryDirectory(prefix=".privacy-exclusion-check-", dir=bundle.parent) as temporary:
        expected = Path(temporary) / "expected"
        stage(producer, config_path, case, scope, expected)
        for name in names:
            if stage_privacy_replacement._digest(bundle / name) != stage_privacy_replacement._digest(
                expected / name
            ):
                raise StageError("Held exclusion bundle differs from its inputs")
        receipt = stage_privacy_publisher._read_json(expected / "receipt.json", MAX_CONFIG)
        for path, key in (
            (producer, "source_producer_sha256"),
            (config_path, "source_config_sha256"),
            (case, "case_sha256"),
            (scope, "scope_sha256"),
        ):
            if stage_privacy_replacement._digest(path) != receipt[key]:
                raise StageError("A privacy exclusion source changed during verification")
        old_policy = _policy_path(receipt["policy_path"], config_path.parent)
        if receipt["source_policy_sha256"] is None:
            if old_policy.exists() or old_policy.is_symlink():
                raise StageError("An unconfigured exclusion policy file appeared")
        else:
            stage_privacy_producer._private_file(old_policy)
            policy_signature = stage_privacy_ledger._signature(old_policy)
            if old_policy in before or policy_signature[:2] in {value[:2] for value in before.values()}:
                raise StageError("Privacy exclusion inputs must be distinct")
            before[old_policy] = policy_signature
            if hashlib.sha256(_read(old_policy, MAX_POLICY)).hexdigest() != receipt["source_policy_sha256"]:
                raise StageError("The source exclusion policy changed during verification")
        stage_privacy_publisher._private_directory(bundle)
        if {item.name for item in bundle.iterdir()} != names:
            raise StageError("Held exclusion bundle inventory changed during verification")
        for path in before:
            stage_privacy_producer._private_file(path)
        if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
            raise StageError("A privacy exclusion input changed during verification")
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("producer", "config", "case", "scope"):
        parser.add_argument("--" + name, required=True, type=Path)
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument("--destination", type=Path)
    operation.add_argument("--verify-bundle", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.verify_bundle:
            receipt = verify(args.producer, args.config, args.case, args.scope, args.verify_bundle)
            result = {
                "held": True,
                "addresses": receipt["addresses"],
                "added": receipt["added"],
                "binding_changes": receipt["old_binding_sha256"] != receipt["new_binding_sha256"],
            }
        else:
            result = stage(args.producer, args.config, args.case, args.scope, args.destination)
        print(json.dumps(result, sort_keys=True))
    except StageError as error:
        print(f"Privacy exclusion staging stopped: {error}.", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, RecursionError) as error:
        print(f"Privacy exclusion staging stopped ({type(error).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
