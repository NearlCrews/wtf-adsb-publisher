"""Exchange prepared Ghost volumes while retaining the case-bound hold.

A caller must verify the matching local hold before and after this operation.
This leaves both services stopped and originals quarantined. It does not
publish a replacement site or complete privacy erasure.
"""

from contextlib import contextmanager

from tools import privacy_ghost_baseline as baseline
from tools import privacy_ghost_payloads as payloads
from tools import privacy_ghost_prepare as prepare
from tools import privacy_ghost_quiesce as quiesce
from tools import privacy_ghost_swap as swap
from tools import stage_privacy_publisher as publisher


def _evidence(transaction, token, package_sha256, case_sha256, local_sha256):
    manifest = quiesce._manifest(transaction, token, package_sha256, case_sha256, local_sha256)
    payloads.verify(transaction / "payloads", manifest, package_sha256)
    source = quiesce._record(transaction, token, package_sha256, case_sha256, local_sha256, manifest)
    candidates = prepare._read(transaction, token, package_sha256, case_sha256, local_sha256)
    if candidates["phase"] != "ready":
        raise ValueError("Ghost candidates are not ready for exchange")
    swap._control(transaction, token, package_sha256, case_sha256, manifest["guard_sha256"])
    return manifest, source, candidates


def _validate_plan(transaction, token, package_sha256, case_sha256, manifest, source, candidates):
    plan = swap._validate_record(publisher._read_json(transaction / "volume-swap.json"), token)
    if (
        plan["package_sha256"] != package_sha256
        or plan["case_sha256"] != case_sha256
        or plan["guard_sha256"] != manifest["guard_sha256"]
        or plan["configuration"] != source["configuration"]
        or plan["configuration"]["mysql_root_password"] != candidates["root_password_signature"]
    ):
        raise ValueError("Ghost exchange plan does not match its held evidence")
    for kind, component in plan["components"].items():
        if (
            component["original_identity"] != source["volumes"][kind]
            or component["candidate_identity"] != candidates["identities"][kind]
            or component["candidate_sha256"] != candidates["digests"][kind]
        ):
            raise ValueError("Ghost exchange plan does not match its held candidates")
    return plan


def exchange(transaction, token, package_sha256, case_sha256, local_sha256):
    """Create or resume the verified exchange without activating either service."""
    swap._require_root()
    transaction = swap._transaction(transaction, token)
    with publisher._file_lock(transaction / "coordinator.lock"):
        quiesce._docker_guard()
        manifest, source, candidates = _evidence(
            transaction, token, package_sha256, case_sha256, local_sha256
        )
        plan_path = transaction / "volume-swap.json"
        if not plan_path.exists() and not plan_path.is_symlink():
            with publisher._file_lock(swap.BACKUP_LOCK):
                checked = quiesce._verify(transaction, token, package_sha256, case_sha256, local_sha256)
                if checked != source or quiesce._states(source) != {"mysql": "stopped", "ghost": "stopped"}:
                    raise ValueError("Ghost source changed before exchange")
                prepare._validate_ready(token, candidates)
                baseline.compare_package(
                    transaction / "package.tar",
                    package_sha256,
                    transaction / "source.sql.gz",
                    swap._mount(swap.LIVE["content"], kind="content"),
                )
                quiesce._verify(transaction, token, package_sha256, case_sha256, local_sha256)
            swap.prepare(
                transaction,
                token,
                package_sha256,
                case_sha256,
                manifest["guard_sha256"],
                candidates["identities"],
                candidates["root_password_signature"],
            )
        _validate_plan(transaction, token, package_sha256, case_sha256, manifest, source, candidates)
        return swap.install(transaction, token)


@contextmanager
def held_exchange(transaction, token, package_sha256, case_sha256, local_sha256):
    """Keep the Ghost coordination and backup locks while verifying held volumes."""
    swap._require_root()
    transaction = swap._transaction(transaction, token)
    with publisher._file_lock(transaction / "coordinator.lock"):
        with publisher._file_lock(swap.BACKUP_LOCK):

            def check():
                quiesce._docker_guard()
                manifest, source, candidates = _evidence(
                    transaction, token, package_sha256, case_sha256, local_sha256
                )
                record = _validate_plan(
                    transaction, token, package_sha256, case_sha256, manifest, source, candidates
                )
                if record["phase"] != "held":
                    raise ValueError("Ghost exchange is not held")
                swap._control(transaction, token, package_sha256, case_sha256, manifest["guard_sha256"])
                swap._service_guard()
                if swap._configuration() != record["configuration"]:
                    raise ValueError("Ghost cutover configuration changed")
                paths = swap._paths(token)
                anchor_id = swap._anchor(token, create=False)
                swap._unused(paths, anchor_id=anchor_id)
                for kind in ("mysql", "content"):
                    _, _, left, right = paths[kind]
                    if swap._state(kind, record["components"][kind], left, right) != "exchanged":
                        raise ValueError("Ghost volume exchange is incomplete")
                swap._control(transaction, token, package_sha256, case_sha256, manifest["guard_sha256"])
                swap._service_guard()
                if swap._configuration() != record["configuration"]:
                    raise ValueError("Ghost cutover configuration changed")
                swap._unused(paths, anchor_id=anchor_id)
                return record

            before = check()
            try:
                yield
            finally:
                if check() != before:
                    raise ValueError("Ghost exchange changed during coordination")


def verify(transaction, token, package_sha256, case_sha256, local_sha256):
    """Verify an already completed exchange without moving or starting anything."""
    with held_exchange(transaction, token, package_sha256, case_sha256, local_sha256):
        pass
    return {"held": True, "exchanged": 2}
