"""Prepare case-bound Ghost candidate volumes while the source stays fenced.

The caller must verify the matching local hold before and after this operation.
This module does not exchange volumes, start services, or complete erasure.
"""

from tools import privacy_ghost_baseline as baseline
from tools import privacy_ghost_candidate as candidate
from tools import privacy_ghost_quiesce as quiesce
from tools import privacy_ghost_swap as swap
from tools import privacy_ghost_volume as volume
from tools import run_container_job as jobs
from tools import stage_privacy_publisher as publisher

CONTAINERS = ("ghost", "server", "copy", "content-copy", "identity", "inspect", "anchor")


def _read(transaction, token, package_sha256, case_sha256, local_sha256):
    record = publisher._read_json(transaction / "candidates.json")
    if (
        not isinstance(record, dict)
        or set(record)
        != {
            "version",
            "token",
            "package_sha256",
            "case_sha256",
            "local_transaction_sha256",
            "phase",
            "identities",
            "digests",
            "root_password_signature",
        }
        or type(record["version"]) is not int
        or record["version"] != 1
        or record["token"] != token
        or record["package_sha256"] != package_sha256
        or record["case_sha256"] != case_sha256
        or record["local_transaction_sha256"] != local_sha256
        or record["phase"] not in {"building", "ready"}
        or not isinstance(record["identities"], dict)
        or set(record["identities"]) - set(swap.LIVE)
        or any(
            not isinstance(value, str) or not swap.IDENTITY.fullmatch(value)
            for value in record["identities"].values()
        )
        or not isinstance(record["digests"], dict)
        or set(record["digests"]) - set(swap.LIVE)
        or any(not swap._check_hash(value) for value in record["digests"].values())
        or (
            record["root_password_signature"] is not None
            and (
                not isinstance(record["root_password_signature"], list)
                or len(record["root_password_signature"]) != len(candidate.SIGNATURE_FIELDS)
                or any(type(value) is not int for value in record["root_password_signature"])
            )
        )
        or (
            record["phase"] == "ready"
            and (
                set(record["identities"]) != set(swap.LIVE)
                or set(record["digests"]) != set(swap.LIVE)
                or record["root_password_signature"] is None
            )
        )
    ):
        raise ValueError("Invalid Ghost candidate preparation record")
    return record


def _assert_absent(token):
    if any(candidate._volume_exists(candidate._name(token, kind)) for kind in swap.LIVE):
        raise ValueError("Unrecorded Ghost candidate volume already exists")
    if any(candidate._container_exists(candidate._name(token, kind)) for kind in CONTAINERS):
        raise ValueError("Unrecorded Ghost candidate container already exists")


def _recover_building(transaction, token, record):
    # No exchange is permitted before the durable volume-swap journal exists.
    plan = transaction / "volume-swap.json"
    if plan.exists() or plan.is_symlink():
        raise ValueError("Ghost volume exchange already has a journal")
    identities = dict(record["identities"])
    for kind in swap.LIVE:
        name = candidate._name(token, kind)
        if candidate._volume_exists(name) and kind not in identities:
            path = swap._mount(name, token=token)
            identities[kind] = volume.identity(path)
    candidate.cleanup(token, identities=identities)
    record.update(identities={}, digests={}, root_password_signature=None)
    jobs.private_json(transaction / "candidates.json", record)


def _validate_ready(token, record):
    if record["phase"] != "ready":
        raise ValueError("Ghost candidates are not ready")
    for kind in swap.LIVE:
        path = swap._mount(candidate._name(token, kind), token=token)
        if (
            volume.identity(path) != record["identities"][kind]
            or volume.digest_tree(path, kind) != record["digests"][kind]
        ):
            raise ValueError("Prepared Ghost candidate changed")
    if swap._configuration()["mysql_root_password"] != record["root_password_signature"]:
        raise ValueError("Ghost MySQL root credential changed after preparation")


def prepare(transaction, token, package_sha256, case_sha256, local_sha256):
    """Build or verify candidate volumes, retaining both originals and the hold."""
    swap._require_root()
    transaction = swap._transaction(transaction, token)
    with publisher._file_lock(transaction / "coordinator.lock"), publisher._file_lock(swap.BACKUP_LOCK):
        quiesce._docker_guard()
        source = quiesce._verify(transaction, token, package_sha256, case_sha256, local_sha256)
        record_path = transaction / "candidates.json"
        plan = transaction / "volume-swap.json"
        if plan.exists() or plan.is_symlink():
            raise ValueError("Ghost volume exchange already has a journal")
        if record_path.exists():
            record = _read(transaction, token, package_sha256, case_sha256, local_sha256)
            if record["phase"] == "building":
                _recover_building(transaction, token, record)
        else:
            _assert_absent(token)
            record = {
                "version": 1,
                "token": token,
                "package_sha256": package_sha256,
                "case_sha256": case_sha256,
                "local_transaction_sha256": local_sha256,
                "phase": "building",
                "identities": {},
                "digests": {},
                "root_password_signature": None,
            }
            swap._write_new(record_path, record)
        if quiesce._states(source) != {"mysql": "stopped", "ghost": "stopped"}:
            raise ValueError("Ghost source must be stopped before candidate preparation")
        baseline.compare_package(
            transaction / "package.tar",
            package_sha256,
            transaction / "source.sql.gz",
            swap._mount(swap.LIVE["content"], kind="content"),
        )
        if record["phase"] == "ready":
            _validate_ready(token, record)
        else:

            def save_identity(kind, identity):
                if (
                    kind not in swap.LIVE
                    or kind in record["identities"]
                    or not isinstance(identity, str)
                    or not swap.IDENTITY.fullmatch(identity)
                ):
                    raise ValueError("Invalid Ghost candidate allocation")
                record["identities"][kind] = identity
                jobs.private_json(record_path, record)

            bindings = {
                "source_package": transaction / "package.tar",
                "package_sha256": package_sha256,
                "case_sha256": case_sha256,
                "local_transaction_sha256": local_sha256,
                "record_identity": save_identity,
            }
            mysql = candidate.prepare_mysql(
                swap.LIVE["mysql"],
                transaction / "payloads/ghost.sql.gz",
                swap.COMPOSE_DIRECTORY / "secrets/mysql_root_password",
                token,
                **bindings,
            )
            record["root_password_signature"] = mysql["root_password_signature"]
            jobs.private_json(record_path, record)
            candidate.prepare_content(transaction / "payloads/content.tar.gz", token, **bindings)
            for kind in swap.LIVE:
                path = swap._mount(candidate._name(token, kind), token=token)
                if volume.identity(path) != record["identities"][kind]:
                    raise ValueError("Ghost candidate identity changed after preparation")
                record["digests"][kind] = volume.digest_tree(path, kind)
            record["phase"] = "ready"
            jobs.private_json(record_path, record)
            _validate_ready(token, record)
        baseline.compare_package(
            transaction / "package.tar",
            package_sha256,
            transaction / "source.sql.gz",
            swap._mount(swap.LIVE["content"], kind="content"),
        )
        quiesce._verify(transaction, token, package_sha256, case_sha256, local_sha256)
        if quiesce._states(source) != {"mysql": "stopped", "ghost": "stopped"}:
            raise ValueError("Ghost source changed during candidate preparation")
    return {"held": True, "candidates": 2}
