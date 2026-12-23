#!/usr/bin/env python3
"""Install a verified exclusion binding while the entire privacy case remains held.

The original local transaction stays byte-for-byte unchanged. A separate
journal records each exchange so an interruption can be resumed safely.
"""

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import install_privacy_local as local
from tools import run_container_job as jobs
from tools import stage_privacy_exclusion_transition as transition
from tools import stage_privacy_exclusions as exclusions
from tools import stage_privacy_producer as producer
from tools import stage_privacy_publisher as publisher
from tools import stage_privacy_replacement as replacement
from wtf_adsb_publisher import wire

StageError = local.StageError
PLAN = "exclusion-transition.json"


def _path(value):
    if not isinstance(value, str):
        raise StageError("Invalid exclusion transition path")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise StageError("Invalid exclusion transition path")
    return path


def _hash(value, *, optional=False):
    if optional and value is None:
        return value
    if not isinstance(value, str) or not local.DIGEST.fullmatch(value):
        raise StageError("Invalid exclusion transition digest")
    return value


def _file_hash(path):
    if not local._exists(path):
        return None
    producer._private_file(path)
    return replacement._digest(path)


def _write_once(path, value):
    descriptor, temporary = tempfile.mkstemp(prefix=".privacy-binding-plan-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(wire.canonical(value) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path, follow_symlinks=False)
        local._sync(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _record(runner, transaction):
    value = local._read_record(runner, transaction)
    if value["version"] != 3 or value["phase"] != "held":
        raise StageError("A version-three held privacy transaction is required")
    return value


def _original_state(runner, transaction, record):
    """Check the original held state while the transaction locks are held."""
    hold = Path(runner.config["activation_hold"]).absolute()
    if local._file_digest(hold) != record["activation_hold_sha256"]:
        raise StageError("The publisher activation hold changed")
    local._verify_evidence(record)
    for marker in (Path(record["engine_marker"]), hold.with_name("privacy-cutover.hold")):
        local._marker(marker, record["token"], transaction, create=False)
    for item in record["targets"]:
        if item["kind"] == "file":
            for key in ("live", "scratch"):
                local.stage_privacy_inbox._check_sidecars(Path(item[key]))
        if (
            local._digest(Path(item["live"]), item["kind"]) != item["after"]
            or local._digest(Path(item["scratch"]), item["kind"]) != item["before"]
        ):
            raise StageError("A held local privacy component changed")


def _read_plan(transaction, record):
    """Validate a durable plan and derive all paths from its bound evidence."""
    path = transaction / PLAN
    producer._private_file(path)
    value = publisher._read_json(path)
    required = {
        "version",
        "phase",
        "token",
        "transaction_sha256",
        "exclusion_bundle",
        "candidate_bundle",
        "exclusion_receipt_sha256",
        "candidate_receipt_sha256",
        "binding_changes",
        "runtime_before",
        "runtime_after",
        "steps",
    }
    if (
        not isinstance(value, dict)
        or set(value) != required
        or type(value["version"]) is not int
        or value["version"] != 1
        or not isinstance(value["phase"], str)
        or value["phase"] not in {"installing", "held"}
        or record.get("version") != 3
        or record.get("phase") != "held"
        or value["token"] != record["token"]
        or value["transaction_sha256"] != local._file_digest(transaction / "transaction.json")
        or value["runtime_before"] != record["runtime_sha256"]
        or not isinstance(value["steps"], list)
        or len(value["steps"]) != 3
    ):
        raise StageError("Invalid exclusion transition journal")
    _hash(value["runtime_after"])
    for key in ("exclusion_receipt_sha256", "candidate_receipt_sha256"):
        _hash(value[key])
    exclusion = _path(value["exclusion_bundle"])
    candidate = _path(value["candidate_bundle"])
    for directory, names in (
        (exclusion, {"receiver.toml", "aircraft-exclusions.json", "receipt.json"}),
        (candidate, {"engine.sqlite3", "receipt.json"}),
    ):
        publisher._private_directory(directory)
        if {p.name for p in directory.iterdir()} != names:
            raise StageError("Exclusion transition input inventory changed")
        for name in names:
            producer._private_file(directory / name)
    er, cr = (publisher._read_json(directory / "receipt.json") for directory in (exclusion, candidate))
    if (
        local._file_digest(exclusion / "receipt.json") != value["exclusion_receipt_sha256"]
        or local._file_digest(candidate / "receipt.json") != value["candidate_receipt_sha256"]
        or not isinstance(er, dict)
        or not isinstance(cr, dict)
        or set(er)
        != {
            "version",
            "held",
            "case_sha256",
            "scope_sha256",
            "source_producer_sha256",
            "source_config_sha256",
            "source_policy_sha256",
            "input_name",
            "old_binding_sha256",
            "new_binding_sha256",
            "policy_path",
            "config_sha256",
            "policy_sha256",
            "addresses",
            "added",
        }
        or set(cr)
        != {
            "version",
            "held",
            "token",
            "transaction_sha256",
            "case_sha256",
            "scope_sha256",
            "source_producer_sha256",
            "held_producer_sha256",
            "exclusion_receipt_sha256",
            "input_name",
            "old_binding_sha256",
            "new_binding_sha256",
            "producer_sha256",
        }
        or type(er.get("version")) is not int
        or er["version"] != 1
        or type(cr.get("version")) is not int
        or cr["version"] != 1
        or er.get("held") is not True
        or cr.get("held") is not True
        or cr.get("token") != record["token"]
        or cr.get("transaction_sha256") != value["transaction_sha256"]
        or cr.get("exclusion_receipt_sha256") != value["exclusion_receipt_sha256"]
        or cr.get("source_producer_sha256") != record["targets"][0]["before"]
        or er.get("source_producer_sha256") != record["targets"][0]["before"]
        or cr.get("held_producer_sha256") != record["targets"][0]["after"]
        or cr.get("old_binding_sha256") != er.get("old_binding_sha256")
        or cr.get("new_binding_sha256") != er.get("new_binding_sha256")
        or cr.get("input_name") != er.get("input_name")
        or cr.get("input_name") != "inputs/" + record["pipeline"]
        or any(cr.get(name) != er.get(name) for name in ("case_sha256", "scope_sha256"))
        or type(value["binding_changes"]) is not bool
        or value["binding_changes"] != (er.get("old_binding_sha256") != er.get("new_binding_sha256"))
        or type(er.get("addresses")) is not int
        or not 1 <= er["addresses"] <= 1000
        or type(er.get("added")) is not int
        or not 0 <= er["added"] <= er["addresses"]
    ):
        raise StageError("Exclusion transition receipts changed")
    evidence = {item["name"]: item["sha256"] for item in record["evidence"]}
    if cr.get("case_sha256") != evidence.get("case") or cr.get("scope_sha256") != evidence.get("scope"):
        raise StageError("Exclusion transition case changed")
    _hash(er["old_binding_sha256"])
    _hash(er["new_binding_sha256"])
    config = transition._engine_config(record)
    policy = exclusions._policy_path(er.get("policy_path"), config.parent)
    publisher._private_directory(policy.parent)
    expected = (
        (
            "policy",
            policy,
            exclusion / "aircraft-exclusions.json",
            er.get("source_policy_sha256"),
            er.get("policy_sha256"),
        ),
        (
            "config",
            config,
            exclusion / "receiver.toml",
            er.get("source_config_sha256"),
            er.get("config_sha256"),
        ),
        (
            "producer",
            Path(record["targets"][0]["live"]),
            candidate / "engine.sqlite3",
            record["targets"][0]["after"],
            cr.get("producer_sha256"),
        ),
    )
    for item, (name, live, source, before, after) in zip(value["steps"], expected, strict=True):
        if not isinstance(item, dict) or set(item) != {
            "name",
            "live",
            "source",
            "scratch",
            "before",
            "after",
        }:
            raise StageError("Invalid exclusion transition step")
        _hash(before, optional=(name == "policy"))
        _hash(after)
        scratch = live.parent / (".privacy-binding-" + record["token"] + "-" + name)
        if (
            item
            != {
                "name": name,
                "live": str(live),
                "source": str(source),
                "scratch": str(scratch),
                "before": before,
                "after": after,
            }
            or local._file_digest(source) != after
        ):
            raise StageError("Exclusion transition step changed")
    return value


def _state(step):
    live, scratch = _path(step["live"]), _path(step["scratch"])
    current, other = _file_hash(live), _file_hash(scratch)
    before, after = step["before"], step["after"]
    if before == after:
        if current == after and other is None:
            return "same"
    elif current == before:
        return "pending"
    elif current == after:
        if before is None and other in (None, after):
            return "done"
        if before is not None and other == before:
            return "done"
    raise StageError("Exclusion transition target or quarantine changed")


def _runtime(runner, record, plan, states):
    capture = {}
    actual = local._runtime_for_record(runner, record, capture=capture)
    if "engine_config" not in capture:
        raise StageError("Engine runtime evidence is unavailable")
    config = plan["steps"][1]
    old = wire.digest({**capture, "engine_config": config["before"]})
    new = wire.digest({**capture, "engine_config": config["after"]})
    expected = new if states[1] in {"done", "same"} else old
    if old != plan["runtime_before"] or new != plan["runtime_after"] or actual != expected:
        raise StageError("Exclusion transition runtime changed")


def _verify_local(runner, transaction, record, plan):
    if _read_plan(transaction, record) != plan:
        raise StageError("Exclusion transition journal changed")
    hold = Path(runner.config["activation_hold"]).absolute()
    if local._file_digest(hold) != record["activation_hold_sha256"]:
        raise StageError("The publisher activation hold changed")
    local._verify_evidence(record)
    for marker in (Path(record["engine_marker"]), hold.with_name("privacy-cutover.hold")):
        local._marker(marker, record["token"], transaction, create=False)
    local.stage_privacy_inbox._check_sidecars(Path(plan["steps"][2]["scratch"]))
    for index, item in enumerate(record["targets"]):
        if item["kind"] == "file":
            for key in ("live", "scratch"):
                local.stage_privacy_inbox._check_sidecars(Path(item[key]))
        if local._digest(Path(item["scratch"]), item["kind"]) != item["before"]:
            raise StageError("A local privacy quarantine changed")
        if index and local._digest(Path(item["live"]), item["kind"]) != item["after"]:
            raise StageError("A held local privacy component changed")
    states = [_state(step) for step in plan["steps"]]
    if plan["phase"] == "held" and (
        any(state == "pending" for state in states)
        or any(step["before"] is None and local._exists(Path(step["scratch"])) for step in plan["steps"])
    ):
        raise StageError("Held exclusion transition changed")
    changes = [state for state in states if state != "same"]
    if changes != sorted(changes, key=lambda state: state != "done"):
        raise StageError("Exclusion transition steps are out of order")
    _runtime(runner, record, plan, states)
    return states


def held_overlay(runner, transaction, record):
    """Return replacement checks only for a fully installed, held transition."""
    path = transaction / PLAN
    if not local._exists(path):
        return None
    plan = _read_plan(transaction, record)
    if plan["phase"] != "held":
        raise StageError("Exclusion transition requires recovery before continuing")
    states = _verify_local(runner, transaction, record, plan)
    if any(state == "pending" for state in states):
        raise StageError("Exclusion transition is not fully installed")
    return {"runtime_after": plan["runtime_after"], "producer_after": plan["steps"][2]["after"]}


def _apply(runner, transaction, record, plan):
    states = _verify_local(runner, transaction, record, plan)
    for step, state in zip(plan["steps"], states, strict=True):
        live, source, scratch = (_path(step[key]) for key in ("live", "source", "scratch"))
        before, after = step["before"], step["after"]
        if state == "same":
            continue
        if state == "done":
            if before is None and local._exists(scratch):
                if _file_hash(scratch) != after:
                    raise StageError("Exclusion transition scratch changed")
                scratch.unlink()
                local._sync(scratch.parent)
            continue
        if _file_hash(source) != after or _file_hash(live) != before:
            raise StageError("Exclusion transition input changed")
        if local._exists(scratch) and _file_hash(scratch) != after:
            local._remove_scratch(scratch, "file")
        if not local._exists(scratch):
            if shutil.disk_usage(scratch.parent).free < source.stat().st_size + 1024**3:
                raise StageError("Insufficient space for exclusion transition")
            local._copy(source, scratch, "file")
        if _file_hash(scratch) != after or _file_hash(live) != before:
            raise StageError("Exclusion transition preparation changed")
        hold = Path(runner.config["activation_hold"]).absolute()
        if local._file_digest(hold) != record["activation_hold_sha256"]:
            raise StageError("The publisher activation hold changed")
        local._verify_evidence(record)
        if _read_plan(transaction, record) != plan:
            raise StageError("Exclusion transition journal changed")
        for marker in (Path(record["engine_marker"]), hold.with_name("privacy-cutover.hold")):
            local._marker(marker, record["token"], transaction, create=False)
        if before is None:
            os.link(scratch, live, follow_symlinks=False)
            local._sync(live.parent)
            scratch.unlink()
            local._sync(scratch.parent)
        else:
            local._exchange(live, scratch)
        states = _verify_local(runner, transaction, record, plan)
    if any(state == "pending" for state in _verify_local(runner, transaction, record, plan)):
        raise StageError("Exclusion transition remains incomplete")
    if plan["phase"] != "held":
        plan = {**plan, "phase": "held"}
        jobs.private_json(transaction / PLAN, plan)
    _verify_local(runner, transaction, record, plan)
    return {"held": True, "binding_changes": plan["binding_changes"]}


def install(runner, transaction, bundle, candidate):
    transaction, bundle, candidate = (Path(value).absolute() for value in (transaction, bundle, candidate))
    publisher._private_directory(transaction)
    if local._exists(transaction / PLAN):
        raise StageError("An exclusion transition already exists; resume it instead")
    initial = local.resume(runner, transaction, verify_only=True)
    record = _record(runner, transaction)
    config = transition._engine_config(record)
    checked = transition.verify(runner, transaction, bundle, candidate)
    if initial.get("held") is not True or checked.get("transaction_sha256") != local._file_digest(
        transaction / "transaction.json"
    ):
        raise StageError("Local privacy transaction changed during transition verification")
    if transition._engine_config(record) != config:
        raise StageError("Engine configuration mount changed during transition verification")
    er = publisher._read_json(bundle / "receipt.json")
    policy = exclusions._policy_path(er["policy_path"], config.parent)
    publisher._private_directory(policy.parent)
    live_producer = Path(record["targets"][0]["live"])
    archive = Path(record["targets"][5]["live"]) if len(record["targets"]) == 6 else None
    with ExitStack() as stack:
        local._locks(stack, runner, live_producer, archive)
        local._confirm_record(runner, transaction, record)
        _original_state(runner, transaction, record)
        runtime = {}
        current = local._runtime_for_record(runner, record, capture=runtime)
        if (
            current != record["runtime_sha256"]
            or runtime.get("engine_config") != er["source_config_sha256"]
            or transition._engine_config(record) != config
            or local._file_digest(transaction / "transaction.json") != checked["transaction_sha256"]
            or local._file_digest(bundle / "receipt.json") != checked["exclusion_receipt_sha256"]
            or publisher._read_json(bundle / "receipt.json") != er
            or publisher._read_json(candidate / "receipt.json") != checked
        ):
            raise StageError("Exclusion transition inputs changed after verification")
        targets = (policy, config, live_producer)
        sources = (
            bundle / "aircraft-exclusions.json",
            bundle / "receiver.toml",
            candidate / "engine.sqlite3",
        )
        old = (er["source_policy_sha256"], er["source_config_sha256"], record["targets"][0]["after"])
        new = (er["policy_sha256"], er["config_sha256"], checked["producer_sha256"])
        if len(set(targets + sources)) != len(targets + sources):
            raise StageError("Exclusion transition files must be distinct")
        steps = []
        for name, live, source, before, after in zip(
            ("policy", "config", "producer"), targets, sources, old, new, strict=True
        ):
            _hash(before, optional=(name == "policy"))
            _hash(after)
            scratch = live.parent / (".privacy-binding-" + record["token"] + "-" + name)
            if local._exists(scratch) or _file_hash(live) != before or _file_hash(source) != after:
                raise StageError("Exclusion transition input changed or scratch already exists")
            steps.append(
                {
                    "name": name,
                    "live": str(live),
                    "source": str(source),
                    "scratch": str(scratch),
                    "before": before,
                    "after": after,
                }
            )
        plan = {
            "version": 1,
            "phase": "installing",
            "token": record["token"],
            "transaction_sha256": checked["transaction_sha256"],
            "exclusion_bundle": str(bundle),
            "candidate_bundle": str(candidate),
            "exclusion_receipt_sha256": checked["exclusion_receipt_sha256"],
            "candidate_receipt_sha256": local._file_digest(candidate / "receipt.json"),
            "binding_changes": er["old_binding_sha256"] != er["new_binding_sha256"],
            "runtime_before": current,
            "runtime_after": wire.digest({**runtime, "engine_config": new[1]}),
            "steps": steps,
        }
        _write_once(transaction / PLAN, plan)
        plan = _read_plan(transaction, record)
        return _apply(runner, transaction, record, plan)


def resume(runner, transaction):
    transaction = Path(transaction).absolute()
    record = _record(runner, transaction)
    archive = Path(record["targets"][5]["live"]) if len(record["targets"]) == 6 else None
    with ExitStack() as stack:
        local._locks(stack, runner, Path(record["targets"][0]["live"]), archive)
        local._confirm_record(runner, transaction, record)
        plan = _read_plan(transaction, record)
        return _apply(runner, transaction, record, plan)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs-config", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("install")
    for name in ("transaction", "bundle", "candidate"):
        start.add_argument("--" + name, type=Path, required=True)
    recovery = commands.add_parser("resume")
    recovery.add_argument("--transaction", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    runner = jobs.Runner(jobs.load_config(args.jobs_config))
    result = (
        install(runner, args.transaction, args.bundle, args.candidate)
        if args.command == "install"
        else resume(runner, args.transaction)
    )
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        RecursionError,
        sqlite3.Error,
        subprocess.SubprocessError,
        jobs.JobError,
    ) as error:
        print(f"Privacy exclusion installation failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
