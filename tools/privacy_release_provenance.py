"""Check a privacy release snapshot against held ledger and isolated Ghost data.

These checks are building blocks for a coordinated recovery. They do not start
Ghost, deploy a site, remove a hold, or establish how site HTML was rendered.
"""

import shutil
import tempfile
from collections import Counter, defaultdict
from copy import deepcopy
from pathlib import Path

from tools import (
    assess_privacy_ghost,
    assess_privacy_ghost_database,
    privacy_ghost_baseline,
    privacy_ghost_payloads,
    restore_ghost_backup,
    stage_privacy_ghost_database,
    stage_privacy_ledger,
    stage_privacy_producer,
    stage_privacy_publisher,
    stage_privacy_replacement,
    verify_privacy_static_release,
)
from wtf_adsb_publisher import autopilot, public_events

FIELDS = ("id", "slug", "status", "visibility", "published_at", "updated_at", "html")


def compare_ghost(mysql, inventory, removed_post_ids):
    """Match every remaining Ghost post and tag to the assessed API inventory.

    The database query helper accepts only a uniquely named isolated restore.
    The caller must independently bind both the inventory and the restored SQL
    to the held case and verify the restore remains unchanged.
    """
    posts, pages, _ = assess_privacy_ghost._inventory(inventory)
    if not isinstance(removed_post_ids, (set, frozenset)) or len(removed_post_ids) > 1000:
        raise ValueError("Invalid selected Ghost post identifiers")
    removed = {public_events.ghost_post_id(value) for value in removed_post_ids}
    if any(page["id"] in removed for page in pages):
        raise ValueError("A selected Ghost post identity belongs to a page")
    expected = {post["id"]: post for post in posts if post["id"] not in removed}
    rows = stage_privacy_ghost_database._rows(
        mysql, "posts", tuple(f"`{field}`" for field in FIELDS), "`type`='post'"
    )
    actual = {}
    for row in rows:
        post = dict(zip(FIELDS, row, strict=True))
        identifier = public_events.ghost_post_id(post["id"])
        if identifier in actual or identifier not in expected:
            raise ValueError("Isolated Ghost posts differ from the assessed inventory")
        for field in FIELDS:
            if not stage_privacy_ghost_database._matches_snapshot(
                field, post[field], expected[identifier].get(field)
            ):
                raise ValueError("Isolated Ghost posts differ from the assessed inventory")
        actual[identifier] = post
    if set(actual) != set(expected):
        raise ValueError("Isolated Ghost posts differ from the assessed inventory")
    if removed and stage_privacy_ghost_database._rows(
        mysql, "posts", ("id",), "BINARY id IN (" + stage_privacy_ghost_database._values(removed) + ")"
    ):
        raise ValueError("A selected Ghost post remains in the isolated database")
    tags = defaultdict(list)
    for identifier, tag_id, name in stage_privacy_ghost_database._rows(
        mysql,
        "posts_tags p JOIN posts q ON q.id=p.post_id JOIN tags t ON t.id=p.tag_id",
        ("p.post_id", "t.id", "t.name"),
        "q.type='post'",
    ):
        if identifier not in expected or not isinstance(tag_id, str) or not isinstance(name, str):
            raise ValueError("Isolated Ghost tags differ from the assessed inventory")
        tags[identifier].append((tag_id, name))
    for identifier, post in expected.items():
        saved = post.get("tags")
        if not isinstance(saved, list) or any(
            not isinstance(tag, dict)
            or not isinstance(tag.get("id"), str)
            or not isinstance(tag.get("name"), str)
            for tag in saved
        ):
            raise ValueError("Assessed Ghost tags are invalid")
        if Counter(tags[identifier]) != Counter((tag["id"], tag["name"]) for tag in saved):
            raise ValueError("Isolated Ghost tags differ from the assessed inventory")
    return {
        "complete": True,
        "total": len(expected),
        "as_of_utc": inventory["as_of_utc"],
        "posts": list(expected.values()),
    }


def compare_snapshot(held_ledger, inventory, snapshot):
    """Check the candidate snapshot against a private in-memory held-ledger copy."""
    if not isinstance(held_ledger, dict) or held_ledger.get("privacy_ledger_staging") is not True:
        raise ValueError("A held publisher ledger is required")
    candidate = public_events.validate_snapshot(snapshot)
    if candidate["mode"] != "published":
        raise ValueError("A published snapshot is required")
    ledger = deepcopy(held_ledger)
    del ledger["privacy_ledger_staging"]
    public_events._validate_ledger(ledger)
    posts = inventory.get("posts") if isinstance(inventory, dict) else None
    if not isinstance(posts, list) or any(not isinstance(post, dict) for post in posts):
        raise ValueError("A verified Ghost inventory is required")
    by_slug = {post.get("slug"): post for post in posts}
    sound = [record for record in ledger["records"] if autopilot._sound(record)]
    if any(autopilot._stranded(record, by_slug) for record in ledger["records"] if record not in sound):
        raise ValueError("A live Ghost post no longer has a valid publisher record")
    expected = public_events.export_snapshot(
        {**ledger, "records": sound}, mode="published", as_of=candidate["as_of_utc"], inventory=inventory
    )
    if candidate != expected:
        raise ValueError("The static snapshot differs from held publisher and Ghost data")
    return {"snapshot_id": candidate["snapshot_id"], "events": len(candidate["events"])}


def verify_held_release(
    ledger_path,
    case,
    ownership,
    assessment,
    inventory_path,
    backup,
    package,
    package_sha256,
    archive,
    release_sha256,
    manifest,
):
    """Rehearse the staged Ghost SQL and compare a release snapshot with held state."""
    paths = tuple(
        Path(value).absolute()
        for value in (
            ledger_path,
            case,
            ownership,
            assessment,
            inventory_path,
            backup,
            package,
            archive,
        )
    )
    ledger_path, case, ownership, assessment, inventory_path, backup, package, archive = paths
    for path in paths:
        stage_privacy_producer._private_file(path)
    signatures = {path: stage_privacy_ledger._signature(path) for path in paths}
    if len({value[:2] for value in signatures.values()}) != len(paths):
        raise ValueError("Privacy provenance inputs must be distinct")
    if privacy_ghost_baseline.inspect_package(package, package_sha256) != manifest:
        raise ValueError("Ghost package changed before release verification")
    scope = assess_privacy_ghost_database._scope(case, assessment, ownership)
    if (
        stage_privacy_replacement._digest(case) != manifest["case_sha256"]
        or stage_privacy_replacement._digest(ownership) != manifest["ghost_ownership_sha256"]
        or stage_privacy_replacement._digest(assessment) != manifest["assessment_sha256"]
        or stage_privacy_replacement._digest(backup) != manifest["ghost_backup_sha256"]
        or stage_privacy_replacement._digest(inventory_path)
        != scope["assessment"].get("ghost_inventory_sha256")
    ):
        raise ValueError("Privacy provenance inputs do not match the held case")
    held = stage_privacy_publisher._read_json(ledger_path, stage_privacy_ledger.MAX_LEDGER_BYTES)
    inventory = stage_privacy_publisher._read_json(inventory_path, assess_privacy_ghost.MAX_INVENTORY_BYTES)
    root = Path(tempfile.mkdtemp(prefix=".privacy-provenance-", dir=archive.parent))
    marker = root / "restore.json"
    try:
        privacy_ghost_payloads.extract(
            package,
            package_sha256,
            manifest["case_sha256"],
            manifest["local_transaction_token"],
            manifest["local_transaction_sha256"],
            root / "payloads",
        )
        payloads = root / "payloads"
        rehearsal = root / "ghost-rehearsal.tar"
        stage_privacy_ghost_database._rehearsal_archive(
            backup, payloads / "ghost.sql.gz", rehearsal, content_override=payloads / "content.tar.gz"
        )
        extracted = root / "release"
        extracted.mkdir(mode=0o700)
        with archive.open("rb") as source:
            site = verify_privacy_static_release.receiver.read_release(source, release_sha256, extracted)
        snapshot_path = site / "event-snapshot.json"
        if (
            not snapshot_path.is_file()
            or snapshot_path.is_symlink()
            or snapshot_path.stat().st_size > 64 * 1024**2
        ):
            raise ValueError("Privacy release snapshot is invalid")
        snapshot = public_events.loads_strict(snapshot_path.read_bytes())

        def compare(mysql):
            verified = compare_ghost(mysql, inventory, set(scope["post_owners"]))
            return compare_snapshot(held, verified, snapshot)

        result = restore_ghost_backup.restore(rehearsal, marker, root, allowed_root=root, prepare=compare)
        if marker.exists() or marker.is_symlink():
            raise ValueError("Privacy restore needs cleanup before recovery")
        proof = result["preparation"]
    finally:
        if not marker.exists() and not marker.is_symlink():
            shutil.rmtree(root)
    if any(stage_privacy_ledger._signature(path) != signature for path, signature in signatures.items()):
        raise ValueError("Privacy provenance inputs changed during verification")
    return proof
