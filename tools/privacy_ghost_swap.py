"""Journal and exchange stopped Ghost volumes while preserving original data.

Only a coordinator that has validated the case, baseline, local hold, and
candidate receipts may call these functions. The website hold remains present
throughout; successful exchange does not activate Ghost or erase quarantine.
"""

import hashlib
import hmac
import json
import os
import re
import stat
import tempfile
from pathlib import Path, PurePosixPath

from tools import (
    install_privacy_local,
    privacy_ghost_candidate,
    privacy_ghost_volume,
    restore_ghost_backup,
    stage_privacy_publisher,
)
from tools import run_container_job as jobs
from wtf_adsb_publisher import public_events

CONTROL = Path("/var/lib/wtf-adsb-privacy")
TRANSACTIONS = CONTROL / "transactions"
BACKUP_LOCK = Path("/run/lock/wtf-adsb-backup.lock")
GUARD = Path("/usr/local/lib/wtf-adsb/privacy-entrypoint.sh")
VOLUME_ROOT = Path("/var/lib/docker/volumes")
COMPOSE_DIRECTORY = Path("/opt/wtf-adsb")
PROJECT = "wtf-adsb"
LIVE = {"mysql": "wtf-adsb_mysql_data", "content": "wtf-adsb_ghost_content"}
COMPOSE = {"mysql": "mysql_data", "content": "ghost_content"}
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
IDENTITY = re.compile(r"[0-9]+:[0-9]+\Z")
MYSQL_COMMAND = ["--innodb-buffer-pool-size=256M", "--max-connections=50", "--performance-schema=OFF"]
SERVICE_ENV = {
    "mysql": {
        "MYSQL_ROOT_PASSWORD_FILE": "/run/secrets/mysql_root_password",
        "MYSQL_DATABASE": "ghost",
        "MYSQL_USER": "ghost",
        "MYSQL_PASSWORD_FILE": "/run/secrets/mysql_password",
    },
    "ghost": {"NODE_ENV": "production", "NODE_OPTIONS": "--max-old-space-size=512"},
}
CONFIGURATION_FILES = {
    "ghost.production.json": "secrets/ghost.production.json",
    "mysql_password": "secrets/mysql_password",
    "mysql_root_password": "secrets/mysql_root_password",
    "compose.yaml": "compose.yaml",
    ".env": ".env",
}


def _require_root():
    if os.geteuid() != 0:
        raise ValueError("Ghost volume installation requires root")


def _transaction(path, token):
    path = Path(path).absolute()
    if not isinstance(token, str) or not privacy_ghost_candidate.TOKEN.fullmatch(token):
        raise ValueError("Invalid Ghost cutover token")
    if path.parent != TRANSACTIONS or path.name != "privacy-cutover-" + token:
        raise ValueError("Invalid Ghost cutover transaction path")
    _secure_read(TRANSACTIONS, private=True, directory=True)
    stage_privacy_publisher._private_directory(path)
    return path


def _secure_read(path, *, private, directory=False):
    path = Path(path).absolute()
    if ".." in path.parts or any(item.is_symlink() for item in (path, *path.parents)):
        raise ValueError("Invalid Ghost cutover control path")
    info = path.stat()
    if info.st_uid != os.geteuid() or info.st_mode & (0o077 if private else 0o022):
        raise ValueError("Ghost cutover control permissions are unsafe")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("Ghost cutover control directory is invalid")
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Ghost cutover control file is invalid")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not privacy_ghost_volume._same(info, before):
            raise ValueError("Ghost cutover control changed")
        data = stream.read(65537)
        after = os.fstat(stream.fileno())
    if len(data) > 65536 or not privacy_ghost_volume._same(before, after):
        raise ValueError("Ghost cutover control changed or is too large")
    return data


def _control(transaction, token, package_sha256, case_sha256, guard_sha256):
    _secure_read(CONTROL, private=False, directory=True)
    raw = _secure_read(CONTROL / "cutover.hold", private=True)
    hold = public_events.loads_strict(raw)
    expected = {
        "version": 1,
        "token": token,
        "transaction": str(transaction),
        "package_sha256": package_sha256,
        "case_sha256": case_sha256,
    }
    if hold != expected or type(hold.get("version")) is not int:
        raise ValueError("Ghost cutover hold does not match the transaction")
    guard = _secure_read(GUARD, private=False)
    if hashlib.sha256(guard).hexdigest() != guard_sha256:
        raise ValueError("Ghost startup guard changed")


def _check_hash(value):
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def _mount(name, *, token=None, kind=None):
    value = privacy_ghost_candidate._volume(name)
    labels = value.get("Labels") or {}
    if token is not None:
        if labels.get(privacy_ghost_candidate.LABEL) != token:
            raise ValueError("Ghost candidate volume label changed")
    elif (
        labels.get("com.docker.compose.project") != PROJECT
        or labels.get("com.docker.compose.volume") != COMPOSE[kind]
    ):
        raise ValueError("Ghost live volume label changed")
    expected = VOLUME_ROOT / name / "_data"
    if Path(value.get("Mountpoint", "")) != expected:
        raise ValueError("Ghost volume mountpoint changed")
    privacy_ghost_volume.identity(expected)
    return expected


def _paths(token):
    result = {}
    for kind in ("mysql", "content"):
        live = LIVE[kind]
        candidate = privacy_ghost_candidate._name(token, kind)
        result[kind] = (live, candidate, _mount(live, kind=kind), _mount(candidate, token=token))
    if len({name for pair in result.values() for name in pair[:2]}) != 4:
        raise ValueError("Ghost cutover volumes are not distinct")
    return result


def _unused(paths, *, anchor_id=None):
    for live, candidate, _, _ in paths.values():
        privacy_ghost_candidate._unused(live)
        running = set(
            privacy_ghost_candidate._run(
                ["docker", "ps", "--quiet", "--no-trunc", "--filter", "volume=" + candidate]
            )
            .decode("ascii")
            .split()
        )
        if running != ({anchor_id} if anchor_id is not None else set()):
            raise ValueError("Ghost candidate volume has an unexpected running user")


def _anchor(token, *, create):
    """Keep candidate names referenced so Docker cannot prune quarantined data."""
    name = privacy_ghost_candidate._name(token, "anchor")
    mysql = privacy_ghost_candidate._name(token, "mysql")
    content = privacy_ghost_candidate._name(token, "content")
    if not privacy_ghost_candidate._container_exists(name):
        if not create:
            raise ValueError("Ghost quarantine protection is missing")
        privacy_ghost_candidate._run(
            [
                "docker",
                "run",
                "--detach",
                "--pull=never",
                "--name",
                name,
                "--label",
                privacy_ghost_candidate._label(token),
                "--network=none",
                "--read-only",
                "--restart=unless-stopped",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--pids-limit=16",
                "--memory=32m",
                "--user=65534:65534",
                "--mount",
                f"type=volume,source={mysql},target=/var/lib/mysql,readonly,volume-nocopy",
                "--mount",
                f"type=volume,source={content},target=/protected/content,readonly,volume-nocopy",
                "--entrypoint",
                "/bin/sleep",
                restore_ghost_backup.MYSQL,
                "infinity",
            ]
        )
    inspected = json.loads(privacy_ghost_candidate._run(["docker", "inspect", name]))
    image_id = (
        privacy_ghost_candidate._run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", restore_ghost_backup.MYSQL]
        )
        .decode("ascii")
        .strip()
    )
    if len(inspected) != 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ValueError("Ghost quarantine protection is invalid")
    container = inspected[0]
    config, state, host = (
        container.get("Config") or {},
        container.get("State") or {},
        container.get("HostConfig") or {},
    )
    labels = config.get("Labels") or {}
    if (
        container.get("Image") != image_id
        or config.get("Image") != restore_ghost_backup.MYSQL
        or config.get("Entrypoint") != ["/bin/sleep"]
        or config.get("Cmd") != ["infinity"]
        or config.get("User") != "65534:65534"
        or labels.get(privacy_ghost_candidate.LABEL) != token
        or host.get("NetworkMode") != "none"
        or host.get("ReadonlyRootfs") is not True
        or host.get("Privileged") is not False
        or (host.get("RestartPolicy") or {}).get("Name") != "unless-stopped"
        or host.get("CapDrop") != ["ALL"]
        or host.get("Memory") != 32 * 1024**2
        or host.get("PidsLimit") != 16
        or not any(
            value in {"no-new-privileges", "no-new-privileges=true"}
            for value in (host.get("SecurityOpt") or [])
        )
        or state.get("Paused") is not False
        or state.get("Restarting") is not False
        or state.get("Dead") is not False
    ):
        raise ValueError("Ghost quarantine protection changed")
    mounts = container.get("Mounts")
    if not isinstance(mounts, list) or len(mounts) != 2 or any(not isinstance(item, dict) for item in mounts):
        raise ValueError("Ghost quarantine protection mounts changed")
    by_target = {item.get("Destination"): item for item in mounts}
    if set(by_target) != {"/var/lib/mysql", "/protected/content"}:
        raise ValueError("Ghost quarantine protection mounts changed")
    for target, expected in (("/var/lib/mysql", mysql), ("/protected/content", content)):
        item = by_target[target]
        if item.get("Type") != "volume" or item.get("Name") != expected or item.get("RW") is not False:
            raise ValueError("Ghost quarantine protection mounts changed")
    anchor_id = container.get("Id")
    if not isinstance(anchor_id, str) or not re.fullmatch(r"[0-9a-f]{64}", anchor_id):
        raise ValueError("Ghost quarantine protection identity is invalid")
    if state.get("Running") is False and state.get("Status") in {"created", "exited"} and create:
        privacy_ghost_candidate._run(["docker", "start", name])
        if _anchor(token, create=False) != anchor_id:
            raise ValueError("Ghost quarantine protection identity changed")
    elif state.get("Running") is not True or state.get("Status") != "running":
        raise ValueError("Ghost quarantine protection changed")
    return anchor_id


def _environment(values):
    if not isinstance(values, list):
        raise ValueError("Ghost cutover service environment is invalid")
    result = {}
    for item in values:
        if not isinstance(item, str):
            raise ValueError("Ghost cutover service environment is invalid")
        key, separator, value = item.partition("=")
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or key in result:
            raise ValueError("Ghost cutover service environment is invalid")
        result[key] = value
    return result


def _private_secret(path, maximum):
    path = privacy_ghost_candidate._private_file(path, secret=True)
    before = path.stat()
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not privacy_ghost_volume._same(before, opened):
            raise ValueError("Ghost cutover secret changed")
        data = stream.read(maximum + 1)
        after = os.fstat(stream.fileno())
    if len(data) > maximum or not privacy_ghost_volume._same(opened, after):
        raise ValueError("Ghost cutover secret changed or is too large")
    return data


def _ghost_connection():
    """Validate the private application connection without exposing credentials."""
    config = _private_secret(COMPOSE_DIRECTORY / "secrets/ghost.production.json", 1024 * 1024)
    password = _private_secret(COMPOSE_DIRECTORY / "secrets/mysql_password", 4096).rstrip(b"\n")
    try:
        value = public_events.loads_strict(config)
        database = value.get("database") if isinstance(value, dict) else None
        connection = database.get("connection") if isinstance(database, dict) else None
        if (
            not isinstance(database, dict)
            or database.get("client") != "mysql"
            or not isinstance(connection, dict)
            or set(connection) != {"host", "user", "password", "database"}
            or connection["host"] != "mysql"
            or connection["user"] != "ghost"
            or connection["database"] != "ghost"
            or not isinstance(connection["password"], str)
            or not password
            or b"\0" in password
            or not hmac.compare_digest(connection["password"].encode("utf-8"), password)
        ):
            raise ValueError("Ghost connection does not match the local MySQL service")
    except (ValueError, UnicodeError):
        raise ValueError("Ghost connection does not match the local MySQL service") from None


def _configuration():
    result = {}
    for name, relative in CONFIGURATION_FILES.items():
        path = privacy_ghost_candidate._private_file(COMPOSE_DIRECTORY / relative, secret=True)
        result[name] = privacy_ghost_candidate._signature(path)
    return result


def _service_guard(states=None):
    """Check pinned services, their requested states, and persistent hold guards."""
    if states is None:
        states = {"mysql": "stopped", "ghost": "stopped"}
    if (
        not isinstance(states, dict)
        or set(states) != {"mysql", "ghost"}
        or any(value not in ("running", "stopped") for value in states.values())
    ):
        raise ValueError("Invalid Ghost cutover service states")
    result = {}
    network_name = PROJECT + "_database"
    for service, image, volume_name, target in (
        ("mysql", restore_ghost_backup.MYSQL, LIVE["mysql"], "/var/lib/mysql"),
        ("ghost", restore_ghost_backup.GHOST, LIVE["content"], "/var/lib/ghost/content"),
    ):
        ids = (
            privacy_ghost_candidate._run(
                [
                    "docker",
                    "compose",
                    "--project-name",
                    PROJECT,
                    "--project-directory",
                    str(COMPOSE_DIRECTORY),
                    "--file",
                    str(COMPOSE_DIRECTORY / "compose.yaml"),
                    "ps",
                    "--all",
                    "--quiet",
                    service,
                ]
            )
            .decode("ascii")
            .split()
        )
        if len(ids) != 1 or not re.fullmatch(r"[0-9a-f]{12,64}", ids[0]):
            raise ValueError("Ghost cutover requires exactly one container for each service")
        inspected = json.loads(privacy_ghost_candidate._run(["docker", "inspect", ids[0]]))
        images = json.loads(privacy_ghost_candidate._run(["docker", "image", "inspect", image]))
        if len(inspected) != 1 or len(images) != 1:
            raise ValueError("Ghost cutover service identity is invalid")
        image_id = images[0].get("Id")
        if not isinstance(image_id, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
            raise ValueError("Ghost cutover service identity is invalid")
        image_config = images[0].get("Config") or {}
        expected_env = _environment(image_config.get("Env"))
        expected_env.update(SERVICE_ENV[service])
        container = inspected[0]
        config, state = container.get("Config") or {}, container.get("State") or {}
        host = container.get("HostConfig") or {}
        networks = (container.get("NetworkSettings") or {}).get("Networks")
        labels = config.get("Labels") or {}
        if (
            container.get("Image") != image_id
            or config.get("Image") != image
            or labels.get("com.docker.compose.project") != PROJECT
            or labels.get("com.docker.compose.service") != service
            or config.get("Entrypoint") != ["/bin/sh", "/run/wtf-adsb-privacy-entrypoint.sh"]
            or _environment(config.get("Env")) != expected_env
            or any(
                (config.get(key) or "") != (image_config.get(key) or "")
                for key in ("User", "WorkingDir", "StopSignal")
            )
            or host.get("Privileged") is not False
            or host.get("NetworkMode") != network_name
            or not isinstance(networks, dict)
            or network_name not in networks
            or (service == "mysql" and (set(networks) != {network_name} or bool(host.get("PortBindings"))))
            or state.get("Paused") is not False
            or state.get("Restarting") is not False
            or state.get("Dead") is not False
            or (
                states[service] == "stopped"
                and (state.get("Running") is not False or state.get("Status") not in {"created", "exited"})
            )
            or (
                states[service] == "running"
                and (
                    state.get("Running") is not True
                    or state.get("Status") != "running"
                    or (state.get("Health") or {}).get("Status") != "healthy"
                )
            )
            or (service == "ghost" and config.get("Cmd") != ["node", "current/index.js"])
            or (service == "mysql" and config.get("Cmd") != MYSQL_COMMAND)
        ):
            raise ValueError("Ghost cutover service is running, unguarded, or has changed")
        mounts = container.get("Mounts")
        if not isinstance(mounts, list) or any(
            not isinstance(mount, dict)
            or not isinstance(mount.get("Destination"), str)
            or not mount["Destination"].startswith("/")
            or ".." in PurePosixPath(mount["Destination"]).parts
            for mount in mounts
        ):
            raise ValueError("Ghost cutover service mounts are invalid")
        by_target = {mount["Destination"]: mount for mount in mounts}
        if len(by_target) != len(mounts):
            raise ValueError("Ghost cutover service mounts are ambiguous")
        guard = by_target.get("/run/wtf-adsb-privacy-entrypoint.sh") or {}
        control = by_target.get("/run/wtf-adsb-privacy") or {}
        data = by_target.get(target) or {}
        files = (
            {
                "/run/secrets/mysql_password": COMPOSE_DIRECTORY / "secrets/mysql_password",
                "/run/secrets/mysql_root_password": COMPOSE_DIRECTORY / "secrets/mysql_root_password",
            }
            if service == "mysql"
            else {
                "/var/lib/ghost/config.production.json": COMPOSE_DIRECTORY / "secrets/ghost.production.json"
            }
        )
        if (
            guard.get("Type") != "bind"
            or guard.get("Source") != str(GUARD)
            or guard.get("RW") is not False
            or control.get("Type") != "bind"
            or control.get("Source") != str(CONTROL)
            or control.get("RW") is not False
            or data.get("Type") != "volume"
            or data.get("Name") != volume_name
            or data.get("RW") is not True
            or set(by_target)
            != {"/run/wtf-adsb-privacy-entrypoint.sh", "/run/wtf-adsb-privacy", target, *files}
            or any(
                by_target[destination].get("Type") != "bind"
                or by_target[destination].get("Source") != str(source)
                or by_target[destination].get("RW") is not False
                for destination, source in files.items()
            )
        ):
            raise ValueError("Ghost cutover service mounts differ from its guarded configuration")
        container_id = container.get("Id")
        if (
            not isinstance(container_id, str)
            or not re.fullmatch(r"[0-9a-f]{64}", container_id)
            or not container_id.startswith(ids[0])
        ):
            raise ValueError("Ghost cutover service identity changed")
        running = set(
            privacy_ghost_candidate._run(
                ["docker", "ps", "--quiet", "--no-trunc", "--filter", "volume=" + volume_name]
            )
            .decode("ascii")
            .split()
        )
        if running != ({container_id} if states[service] == "running" else set()):
            raise ValueError("Ghost live volume has an unexpected running user")
        result[service] = container_id
    inspected_networks = json.loads(
        privacy_ghost_candidate._run(["docker", "network", "inspect", network_name])
    )
    if len(inspected_networks) != 1:
        raise ValueError("Ghost database network identity is invalid")
    network = inspected_networks[0]
    network_labels = network.get("Labels") or {}
    members = network.get("Containers") or {}
    expected_members = {result[service] for service in ("mysql", "ghost") if states[service] == "running"}
    if (
        network.get("Name") != network_name
        or network.get("Driver") != "bridge"
        or network.get("Internal") is not True
        or network_labels.get("com.docker.compose.project") != PROJECT
        or network_labels.get("com.docker.compose.network") != "database"
        or not isinstance(members, dict)
        or set(members) != expected_members
    ):
        raise ValueError("Ghost database network has unexpected access")
    _ghost_connection()
    return result


def _new_record(token, package_sha256, case_sha256, guard_sha256, paths, identities, configuration):
    if any(not _check_hash(value) for value in (package_sha256, case_sha256, guard_sha256)):
        raise ValueError("Invalid Ghost cutover evidence digest")
    if not isinstance(identities, dict) or set(identities) != {"mysql", "content"}:
        raise ValueError("Invalid Ghost candidate identities")
    components = {}
    seen = set()
    for kind, (live, candidate, left, right) in paths.items():
        original_identity = privacy_ghost_volume.identity(left)
        candidate_identity = privacy_ghost_volume.identity(right)
        if identities[kind] != candidate_identity:
            raise ValueError("Ghost candidate identity changed")
        left_device = original_identity.split(":", 1)[0]
        if left_device != candidate_identity.split(":", 1)[0]:
            raise ValueError("Ghost volume exchange requires one filesystem")
        if original_identity in seen or candidate_identity in seen or original_identity == candidate_identity:
            raise ValueError("Ghost volume identities are not distinct")
        seen.update((original_identity, candidate_identity))
        components[kind] = {
            "live": live,
            "candidate": candidate,
            "original_identity": original_identity,
            "candidate_identity": candidate_identity,
            "original_sha256": privacy_ghost_volume.digest_tree(left, kind),
            "candidate_sha256": privacy_ghost_volume.digest_tree(right, kind),
        }
    return {
        "version": 1,
        "phase": "prepared",
        "token": token,
        "package_sha256": package_sha256,
        "case_sha256": case_sha256,
        "guard_sha256": guard_sha256,
        "configuration": configuration,
        "components": components,
    }


def _validate_record(value, token):
    if (
        not isinstance(value, dict)
        or set(value)
        != {
            "version",
            "phase",
            "token",
            "package_sha256",
            "case_sha256",
            "guard_sha256",
            "configuration",
            "components",
        }
        or type(value["version"]) is not int
        or value["version"] != 1
        or value["phase"] not in {"prepared", "held"}
        or value["token"] != token
        or any(not _check_hash(value[key]) for key in ("package_sha256", "case_sha256", "guard_sha256"))
        or not isinstance(value["configuration"], dict)
        or set(value["configuration"]) != set(CONFIGURATION_FILES)
        or any(
            not isinstance(signature, list)
            or len(signature) != len(privacy_ghost_candidate.SIGNATURE_FIELDS)
            or any(type(part) is not int for part in signature)
            for signature in value["configuration"].values()
        )
        or not isinstance(value["components"], dict)
        or set(value["components"]) != {"mysql", "content"}
    ):
        raise ValueError("Invalid Ghost volume transaction")
    seen = set()
    for kind, item in value["components"].items():
        if (
            not isinstance(item, dict)
            or set(item)
            != {
                "live",
                "candidate",
                "original_identity",
                "candidate_identity",
                "original_sha256",
                "candidate_sha256",
            }
            or item["live"] != LIVE[kind]
            or item["candidate"] != privacy_ghost_candidate._name(token, kind)
            or any(
                not isinstance(item[key], str) or not IDENTITY.fullmatch(item[key])
                for key in ("original_identity", "candidate_identity")
            )
            or any(not _check_hash(item[key]) for key in ("original_sha256", "candidate_sha256"))
            or item["original_identity"].split(":", 1)[0] != item["candidate_identity"].split(":", 1)[0]
            or item["original_identity"] == item["candidate_identity"]
            or item["original_identity"] in seen
            or item["candidate_identity"] in seen
        ):
            raise ValueError("Invalid Ghost volume transaction component")
        seen.update((item["original_identity"], item["candidate_identity"]))
    return value


def _write_new(path, value):
    descriptor, temporary = tempfile.mkstemp(prefix=".volume-swap-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(value, stream, sort_keys=True, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path, follow_symlinks=False)
        jobs.sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def prepare(
    transaction, token, package_sha256, case_sha256, guard_sha256, identities, root_password_signature
):
    """Journal matching stopped original and candidate volumes before exchange."""
    _require_root()
    transaction = _transaction(transaction, token)
    with stage_privacy_publisher._file_lock(BACKUP_LOCK):
        _control(transaction, token, package_sha256, case_sha256, guard_sha256)
        _service_guard()
        configuration = _configuration()
        if configuration["mysql_root_password"] != root_password_signature:
            raise ValueError("Ghost MySQL root credential changed after candidate preparation")
        paths = _paths(token)
        existing_anchor = (
            _anchor(token, create=True)
            if privacy_ghost_candidate._container_exists(privacy_ghost_candidate._name(token, "anchor"))
            else None
        )
        _unused(paths, anchor_id=existing_anchor)
        record = _new_record(
            token, package_sha256, case_sha256, guard_sha256, paths, identities, configuration
        )
        _control(transaction, token, package_sha256, case_sha256, guard_sha256)
        _service_guard()
        if _configuration() != configuration:
            raise ValueError("Ghost cutover configuration changed")
        _unused(paths, anchor_id=existing_anchor)
        anchor_id = _anchor(token, create=True)
        _unused(paths, anchor_id=anchor_id)
        _write_new(transaction / "volume-swap.json", record)
    return {"held": True, "prepared": True}


def _state(kind, item, left, right):
    left_id, right_id = privacy_ghost_volume.identity(left), privacy_ghost_volume.identity(right)
    if (left_id, right_id) == (item["original_identity"], item["candidate_identity"]):
        state, expected = "original", (item["original_sha256"], item["candidate_sha256"])
    elif (left_id, right_id) == (item["candidate_identity"], item["original_identity"]):
        state, expected = "exchanged", (item["candidate_sha256"], item["original_sha256"])
    else:
        raise ValueError("Ghost volume identities do not match the transaction")
    actual = (privacy_ghost_volume.digest_tree(left, kind), privacy_ghost_volume.digest_tree(right, kind))
    if actual != expected:
        raise ValueError("Ghost volume content changed after preparation")
    return state


def install(transaction, token):
    """Exchange both volumes, resuming safely from either completed exchange."""
    _require_root()
    transaction = _transaction(transaction, token)
    with stage_privacy_publisher._file_lock(BACKUP_LOCK):
        record_path = transaction / "volume-swap.json"
        record = _validate_record(stage_privacy_publisher._read_json(record_path), token)
        _control(transaction, token, record["package_sha256"], record["case_sha256"], record["guard_sha256"])
        _service_guard()
        if _configuration() != record["configuration"]:
            raise ValueError("Ghost cutover configuration changed")
        paths = _paths(token)
        anchor_id = _anchor(token, create=True)
        _unused(paths, anchor_id=anchor_id)
        for kind in ("mysql", "content"):
            _, _, left, right = paths[kind]
            state = _state(kind, record["components"][kind], left, right)
            if record["phase"] == "held" and state != "exchanged":
                raise ValueError("Held Ghost volume exchange is incomplete")
        for kind in ("mysql", "content"):
            _, _, left, right = paths[kind]
            state = _state(kind, record["components"][kind], left, right)
            if state == "original":
                if record["phase"] == "held":
                    raise ValueError("Held Ghost volume exchange is incomplete")
                _control(
                    transaction,
                    token,
                    record["package_sha256"],
                    record["case_sha256"],
                    record["guard_sha256"],
                )
                _service_guard()
                if _configuration() != record["configuration"]:
                    raise ValueError("Ghost cutover configuration changed")
                anchor_id = _anchor(token, create=True)
                _unused(paths, anchor_id=anchor_id)
                install_privacy_local._exchange(left, right)
                if _state(kind, record["components"][kind], left, right) != "exchanged":
                    raise ValueError("Ghost volume exchange did not complete")
        _control(transaction, token, record["package_sha256"], record["case_sha256"], record["guard_sha256"])
        _service_guard()
        if _configuration() != record["configuration"]:
            raise ValueError("Ghost cutover configuration changed")
        anchor_id = _anchor(token, create=True)
        _unused(paths, anchor_id=anchor_id)
        for kind in ("mysql", "content"):
            _, _, left, right = paths[kind]
            if _state(kind, record["components"][kind], left, right) != "exchanged":
                raise ValueError("Ghost volume exchange is incomplete")
        if record["phase"] != "held":
            record["phase"] = "held"
            jobs.private_json(record_path, record)
    return {"held": True, "exchanged": 2}
