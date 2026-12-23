"""Retire a static rollback only for an installed, held privacy transaction."""

import os
import tempfile
from pathlib import Path

from tools import install_privacy_local as local
from tools import prepare_privacy_static as static_request
from tools import privacy_ghost_coordinator as ghost
from tools import run_container_job as jobs
from tools import stage_privacy_ledger as ledger
from tools import stage_privacy_producer as producer
from tools import stage_privacy_publisher as publisher
from tools import stage_privacy_replacement as replacement
from tools import verify_privacy_static_release as static_release
from wtf_adsb_publisher import wire


def _check_existing(path, value):
    if path.exists() or path.is_symlink():
        producer._private_file(path)
        if wire.canonical(publisher._read_json(path)) != wire.canonical(value):
            raise ValueError("Different static retirement evidence already exists")
        return True
    return False


def _save_once(path, value):
    """Persist immutable private evidence before a destructive remote request."""
    if _check_existing(path, value):
        return
    descriptor, name = tempfile.mkstemp(prefix=".privacy-retirement-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(wire.canonical(value) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(name, path, follow_symlinks=False)
        jobs.sync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def _send(transport, phase, binding, request, release_sha256, site_sha256):
    value = {"request": request, "release_sha256": release_sha256, "site_sha256": site_sha256}
    data = wire.canonical(value) + b"\n"
    if len(data) > static_request.MAX_REQUEST:
        raise ValueError("Static retirement request exceeds its limit")
    with tempfile.TemporaryFile(mode="w+b") as stream:
        stream.write(data)
        stream.seek(0)
        return transport(phase, binding, stream)


def retire(runner, transaction, package, expected_sha256, assessment, transport):
    """Retire the previously assessed rollback without releasing any holds."""
    if not callable(transport):
        raise ValueError("Invalid Ghost coordination transport")
    transaction, package, assessment = (Path(path).absolute() for path in (transaction, package, assessment))
    publisher._private_directory(transaction)
    with publisher._file_lock(transaction / "privacy-site-retire.lock"):
        manifest, before = ghost._local_evidence(runner, transaction, package, expected_sha256)
        record = publisher._read_json(transaction / "transaction.json")
        evidence = {item["name"]: item for item in record["evidence"]}
        case, ownership = Path(evidence["case"]["path"]), Path(evidence["ghost_ownership"]["path"])
        hold = Path(runner.config["activation_hold"]).absolute()
        install_path = transaction / "site-install.json"
        render_path = transaction / "rendered-site/receipt.json"
        archive = transaction / "rendered-site/release.tar.gz"
        paths = (case, ownership, assessment, hold, install_path, render_path, archive)
        for path in paths:
            producer._private_file(path)
        signatures = {path: ledger._signature(path) for path in paths}
        if (
            replacement._digest(case) != manifest["case_sha256"]
            or replacement._digest(ownership) != manifest["ghost_ownership_sha256"]
            or replacement._digest(assessment) != manifest["assessment_sha256"]
        ):
            raise ValueError("Static retirement evidence differs from the held case")
        binding = {
            "token": manifest["local_transaction_token"],
            "package_sha256": expected_sha256,
            "case_sha256": manifest["case_sha256"],
            "local_sha256": manifest["local_transaction_sha256"],
        }
        installation = publisher._read_json(install_path)
        fields = {
            "version",
            "held",
            *binding,
            "source_release_sha256",
            "release_sha256",
            "snapshot_id",
            "events",
            "inventory_sha256",
            "backup_sha256",
            "render_receipt_sha256",
            "site_sha256",
        }
        if (
            not isinstance(installation, dict)
            or set(installation) != fields
            or type(installation["version"]) is not int
            or installation["version"] != 1
            or installation["held"] is not True
            or any(installation[key] != value for key, value in binding.items())
            or type(installation["events"]) is not int
            or installation["events"] < 0
            or any(
                not isinstance(installation[key], str) or not local.DIGEST.fullmatch(installation[key])
                for key in (
                    "source_release_sha256",
                    "release_sha256",
                    "snapshot_id",
                    "inventory_sha256",
                    "backup_sha256",
                    "render_receipt_sha256",
                    "site_sha256",
                )
            )
            or installation["backup_sha256"] != manifest["ghost_backup_sha256"]
            or installation["render_receipt_sha256"] != replacement._digest(render_path)
        ):
            raise ValueError("Static installation receipt does not match the held case")
        render = publisher._read_json(render_path)
        if (
            not isinstance(render, dict)
            or render.get("held") is not True
            or render.get("case_sha256") != manifest["case_sha256"]
            or render.get("snapshot_id") != installation["snapshot_id"]
            or render.get("source_release_sha256") != installation["source_release_sha256"]
            or render.get("release_sha256") != installation["release_sha256"]
        ):
            raise ValueError("Static render receipt does not match the installation")

        def check():
            after_manifest, after = ghost._local_evidence(runner, transaction, package, expected_sha256)
            if (
                after_manifest != manifest
                or after != before
                or any(ledger._signature(path) != signature for path, signature in signatures.items())
            ):
                raise ValueError("Local privacy evidence changed during static retirement")

        with tempfile.TemporaryDirectory(prefix="privacy-site-retirement-") as temporary:
            request_path = Path(temporary) / "request.json"
            static_request.prepare(case, ownership, assessment, hold, request_path)
            request = publisher._read_json(request_path, static_request.MAX_REQUEST)
            verified = static_release.verify(request_path, hold, archive, installation["release_sha256"])
            case_digest = verified["case_sha256"]
            release_sha256, site_sha256 = installation["release_sha256"], installation["site_sha256"]
            plan_path = transaction / "site-retirement-plan.json"
            base = {
                "version": 1,
                "held": True,
                **binding,
                "installation_sha256": replacement._digest(install_path),
                "release_sha256": release_sha256,
                "site_sha256": site_sha256,
                "static_case_sha256": case_digest,
            }
            check()
            if plan_path.exists() or plan_path.is_symlink():
                producer._private_file(plan_path)
                plan = publisher._read_json(plan_path)
                if (
                    not isinstance(plan, dict)
                    or set(plan) != set(base) | {"request", "backup_matches"}
                    or type(plan.get("backup_matches")) is not bool
                    or any(
                        type(plan.get(key)) is not type(value) or plan.get(key) != value
                        for key, value in base.items()
                    )
                ):
                    raise ValueError("Static retirement plan differs from the held case")
                retirement = plan["request"]
                if (
                    not isinstance(retirement, dict)
                    or set(retirement) != set(request) | {"site_sha256", "backup_sha256"}
                    or any(retirement[key] != value for key, value in request.items())
                    or retirement["site_sha256"] != site_sha256
                    or not isinstance(retirement["backup_sha256"], str)
                    or not local.DIGEST.fullmatch(retirement["backup_sha256"])
                ):
                    raise ValueError("Static retirement request changed")
                matched = plan["backup_matches"]
            else:
                try:
                    result = _send(transport, "site-assess", binding, request, release_sha256, site_sha256)
                finally:
                    check()
                if (
                    not isinstance(result, dict)
                    or set(result)
                    != {"case_sha256", "site_sha256", "backup_sha256", "backup_present", "backup_matches"}
                    or result["case_sha256"] != case_digest
                    or result["site_sha256"] != site_sha256
                    or result["backup_present"] is not True
                    or type(result["backup_matches"]) is not bool
                    or not isinstance(result["backup_sha256"], str)
                    or not local.DIGEST.fullmatch(result["backup_sha256"])
                ):
                    raise ValueError("Static rollback assessment is not ready for retirement")
                retirement = {**request, "site_sha256": site_sha256, "backup_sha256": result["backup_sha256"]}
                matched = result["backup_matches"]
                _save_once(plan_path, {**base, "request": retirement, "backup_matches": matched})
            signatures[plan_path] = ledger._signature(plan_path)
            completed_path = transaction / "site-retirement.json"
            completed = {
                **base,
                "backup_sha256": retirement["backup_sha256"],
                "backup_matches": matched,
                "retired": True,
            }
            _check_existing(completed_path, completed)
            check()
            try:
                result = _send(transport, "site-retire", binding, retirement, release_sha256, site_sha256)
            finally:
                check()
            if (
                not isinstance(result, dict)
                or set(result)
                not in ({"site_sha256", "retired"}, {"site_sha256", "retired", "already_retired"})
                or result["site_sha256"] != site_sha256
                or result["retired"] is not True
                or ("already_retired" in result and result["already_retired"] is not True)
            ):
                raise ValueError("Static receiver returned an invalid retirement receipt")
            _save_once(completed_path, completed)
            return result
