"""Retire a case-matched static rollback after its replacement is checked."""

import hashlib
import json
import os
import re
import shutil
import stat
import uuid

import privacy_inventory

MAX_REQUEST = 512 * 1024
MAX_SNAPSHOT = 64 * 1024 * 1024
MAX_RECORDS = 1000
MAX_IDENTIFIERS = 1000
HEX = re.compile(r"[0-9a-f]{64}\Z")


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate privacy request key")
        value[key] = item
    return value


def _read(stream, mode):
    raw = stream.read(MAX_REQUEST + 1)
    if len(raw) > MAX_REQUEST:
        raise ValueError("Privacy request exceeds its size limit")
    request = json.loads(raw, object_pairs_hook=_unique)
    required = {"terms", "record_ids", "identifiers"} | (
        {"site_sha256", "backup_sha256"} if mode == "--privacy-retire" else set()
    )
    if not isinstance(request, dict) or set(request) != required:
        raise ValueError("Invalid privacy request")
    terms, records, identifiers = request["terms"], request["record_ids"], request["identifiers"]
    privacy_inventory._patterns(terms)
    if len(terms) != len(set(terms)):
        raise ValueError("Duplicate privacy terms")
    if not isinstance(records, list) or not 1 <= len(records) <= MAX_RECORDS:
        raise ValueError("Privacy request requires record identifiers")
    for value in records:
        if not isinstance(value, str):
            raise ValueError("Invalid privacy record identifier")
        try:
            valid = str(uuid.UUID(value)) == value
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("Invalid privacy record identifier")
    if len(records) != len(set(records)):
        raise ValueError("Duplicate privacy record identifier")
    if not isinstance(identifiers, list) or len(identifiers) > MAX_IDENTIFIERS:
        raise ValueError("Invalid privacy identifier list")
    for offset in range(0, len(identifiers), 50):
        privacy_inventory._patterns(identifiers[offset : offset + 50])
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("Duplicate privacy identifier")
    if mode == "--privacy-retire":
        expected = request["site_sha256"]
        if not isinstance(expected, str) or not HEX.fullmatch(expected):
            raise ValueError("Invalid expected site digest")
        backup = request["backup_sha256"]
        if backup is not None and (not isinstance(backup, str) or not HEX.fullmatch(backup)):
            raise ValueError("Invalid expected rollback digest")
    return request


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _scan(path, terms, records, identifiers):
    """Validate bounded groups of terms, then scan the site only once."""
    values = list(dict.fromkeys([*terms, *records, *identifiers]))
    patterns = []
    for offset in range(0, len(values), 50):
        patterns.extend(privacy_inventory._patterns(values[offset : offset + 50]))
    report = privacy_inventory._inventory([path], patterns)
    if report["unresolved"]:
        raise ValueError("A static privacy scan could not be completed")
    return bool(report["matches"])


def _site(root, terms, records, identifiers, inventory, production_site, published_events):
    site = root / "site"
    before = inventory(site)
    publication = site / "publication.json"
    snapshot = site / "event-snapshot.json"
    if publication.is_symlink() or not publication.is_file() or publication.stat().st_size > 4096:
        raise ValueError("Invalid static publication marker")
    if snapshot.is_symlink() or not snapshot.is_file() or snapshot.stat().st_size > MAX_SNAPSHOT:
        raise ValueError("Invalid published static snapshot")
    if not production_site(site) or set(records) & set(published_events(site)):
        raise ValueError("The current site still publishes a selected record")
    if _scan(site, terms, records, identifiers):
        raise ValueError("The current site still contains case references")
    if inventory(site) != before:
        raise ValueError("The current site changed during privacy verification")
    return _digest(before)


def _private_json(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Invalid privacy retirement record")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("Invalid privacy retirement record")
        data = source.read(MAX_REQUEST + 1)
    if len(data) > MAX_REQUEST:
        raise ValueError("Invalid privacy retirement record")
    return json.loads(data, object_pairs_hook=_unique)


def _marker(path):
    value = _private_json(path)
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "case_sha256", "site_sha256", "backup_sha256"}
        or type(value["version"]) is not int
        or value["version"] != 1
        or any(
            not isinstance(value[key], str) or not HEX.fullmatch(value[key])
            for key in ("case_sha256", "site_sha256", "backup_sha256")
        )
    ):
        raise ValueError("Invalid privacy retirement journal")
    return value


def _exists(path):
    return path.exists() or path.is_symlink()


def _receipt_directory(root, sync_directory):
    path = root / "privacy-retirements"
    if not _exists(path):
        path.mkdir(mode=0o700)
        sync_directory(root)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Invalid privacy receipt directory")
    info = path.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("Invalid privacy receipt directory")
    return path


def run(
    root,
    mode,
    stream,
    writer_lock,
    inventory,
    production_site,
    published_events,
    write_json,
    sync_directory,
    *,
    require_match=True,
):
    if mode not in {"--privacy-assess", "--privacy-retire"} or type(require_match) is not bool:
        raise ValueError("Invalid privacy operation")
    request = _read(stream, mode)
    terms, records, identifiers = request["terms"], request["record_ids"], request["identifiers"]
    case_digest = _digest(
        {"terms": sorted(terms), "record_ids": sorted(records), "identifiers": sorted(identifiers)}
    )
    journal, backup, quarantine = (
        root / name for name in ("privacy-retire.json", "site-before-autopilot", "site-privacy-retired")
    )
    with writer_lock():
        if any(_exists(root / name) for name in ("autopilot-install.json", "site-next-autopilot")):
            raise ValueError("A static installation requires recovery first")
        pending = _exists(journal)
        if mode == "--privacy-assess" and (pending or _exists(quarantine)):
            raise ValueError("An interrupted privacy retirement must be completed first")
        if not pending and _exists(quarantine):
            raise ValueError("Unjournaled privacy retirement requires investigation")
        site_digest = _site(root, terms, records, identifiers, inventory, production_site, published_events)
        if mode == "--privacy-retire" and request["site_sha256"] != site_digest:
            raise ValueError("The assessed static site changed")
        if pending:
            marker = _marker(journal)
            if marker != {
                "version": 1,
                "case_sha256": case_digest,
                "site_sha256": site_digest,
                "backup_sha256": request["backup_sha256"],
            }:
                raise ValueError("Privacy retirement belongs to a different case or site")
            if _exists(backup) and _exists(quarantine):
                raise ValueError("Ambiguous privacy retirement state")
            if _exists(backup) and _digest(inventory(backup)) != marker["backup_sha256"]:
                raise ValueError("The assessed static rollback changed")
        else:
            matched = False
            backup_digest = None
            if _exists(backup):
                before = inventory(backup)
                matched = _scan(backup, terms, records, identifiers)
                if inventory(backup) != before:
                    raise ValueError("The static rollback changed during privacy verification")
                backup_digest = _digest(before)
            if mode == "--privacy-assess":
                return {
                    "case_sha256": case_digest,
                    "site_sha256": site_digest,
                    "backup_present": _exists(backup),
                    "backup_matches": matched,
                    "backup_sha256": backup_digest,
                }
            if not _exists(backup):
                if request["backup_sha256"] is None:
                    return {"site_sha256": site_digest, "retired": False}
                receipts = root / "privacy-retirements"
                if _exists(receipts):
                    receipts = _receipt_directory(root, sync_directory)
                    path = receipts / (case_digest + ".json")
                    if _exists(path):
                        receipt = _private_json(path)
                        expected = {
                            "version": 1,
                            "case_sha256": case_digest,
                            "site_sha256": site_digest,
                            "backup_sha256": request["backup_sha256"],
                            "retired": True,
                        }
                        if (
                            receipt == expected
                            and type(receipt.get("version")) is int
                            and type(receipt.get("retired")) is bool
                        ):
                            return {"site_sha256": site_digest, "retired": True, "already_retired": True}
                raise ValueError("The assessed static rollback changed")
            if request["backup_sha256"] != backup_digest:
                raise ValueError("The assessed static rollback changed")
            if not matched and require_match:
                raise ValueError("The static rollback has no detected case reference")
            write_json(
                journal,
                {
                    "version": 1,
                    "case_sha256": case_digest,
                    "site_sha256": site_digest,
                    "backup_sha256": backup_digest,
                },
            )
        if _exists(backup):
            if backup.is_symlink() or not backup.is_dir():
                raise ValueError("Invalid static rollback directory")
            backup.rename(quarantine)
            sync_directory(root)
        if _exists(quarantine):
            if quarantine.is_symlink() or not quarantine.is_dir() or not shutil.rmtree.avoids_symlink_attacks:
                raise ValueError("Invalid privacy retirement directory")
            shutil.rmtree(quarantine)
            sync_directory(root)
        receipts = _receipt_directory(root, sync_directory)
        write_json(
            receipts / (case_digest + ".json"),
            {
                "version": 1,
                "case_sha256": case_digest,
                "site_sha256": site_digest,
                "backup_sha256": request["backup_sha256"],
                "retired": True,
            },
        )
        journal.unlink()
        sync_directory(root)
        return {"site_sha256": site_digest, "retired": True}
