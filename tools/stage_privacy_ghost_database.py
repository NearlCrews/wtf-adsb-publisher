#!/usr/bin/env python3
"""Stage a held Ghost SQL copy with selected posts and remnants removed.

The source backup and live site are never changed. This is not a complete
erasure or permission to activate the staged database.
"""

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from wtf_adsb_publisher import public_events

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import (
    assess_privacy_ghost,
    restore_ghost_backup,
    stage_privacy_ledger,
    stage_privacy_producer,
    stage_privacy_publisher,
    stage_privacy_replacement,
)
from tools import assess_privacy_ghost_database as database

StageError = database.StageError
MAX_DUMP_BYTES = 20 * 1024**3
MAX_REHEARSAL_BYTES = 20 * 1024**3
MIN_FREE_BYTES = 1024**3
SPACE_CHECK_BYTES = 64 * 1024**2
DUMP_TIMEOUT = 1800
MYSQL_DUMP = (
    'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; '
    "exec mysqldump --user=root --single-transaction --quick --no-tablespaces "
    "--set-gtid-purged=OFF --routines --events --triggers --hex-blob ghost"
)
HELD_SQL_PREFIX = (
    restore_ghost_backup.HELD_SQL_MARKER
    + b"SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'Held privacy staging cannot be imported';\n"
)
POST_FIELDS = (
    "id",
    "uuid",
    "title",
    "slug",
    "mobiledoc",
    "lexical",
    "html",
    "comment_id",
    "feature_image",
    "featured",
    "type",
    "status",
    "visibility",
    "created_at",
    "updated_at",
    "published_at",
    "custom_excerpt",
    "codeinjection_head",
    "codeinjection_foot",
    "custom_template",
    "canonical_url",
)
META_FIELDS = (
    "og_image",
    "og_title",
    "og_description",
    "twitter_image",
    "twitter_title",
    "twitter_description",
    "meta_title",
    "meta_description",
    "email_subject",
    "frontmatter",
    "feature_image_alt",
    "feature_image_caption",
)
REVISION_FIELDS = (
    "id",
    "post_id",
    "lexical",
    "created_at_ts",
    "created_at",
    "title",
    "post_status",
    "reason",
    "feature_image",
    "feature_image_alt",
    "feature_image_caption",
    "custom_excerpt",
)
DATES = frozenset({"created_at", "updated_at", "published_at"})
SAFE_POST_LINKS = frozenset(
    {"posts_tags", "posts_authors", "posts_meta", "posts_products", "posts_segments", "collections_posts"}
)


def _values(values):
    """SQL binary literals for validated identifiers, or a nonmatching empty set."""
    return ",".join("UNHEX('" + value.encode("utf-8").hex() + "')" for value in sorted(values)) or "NULL"


def _numbers(mysql, sql, expected):
    rows = list(database._query(mysql, sql))
    if len(rows) != expected or any(not row.isdigit() for row in rows):
        raise StageError("Unexpected Ghost database verification result")
    return [int(row) for row in rows]


def _tag_ids(mysql, tags):
    result = {}
    query = "SELECT HEX(id),HEX(name) FROM tags WHERE BINARY name IN (" + _values(tags) + ")"
    for row in database._query(mysql, query):
        try:
            raw_id, raw_name = row.decode("ascii").split("\t")
            identifier = public_events.ghost_post_id(bytes.fromhex(raw_id).decode("ascii"))
            name = bytes.fromhex(raw_name).decode("utf-8")
        except (ValueError, UnicodeError):
            raise StageError("Invalid Ghost ownership tag") from None
        if name not in tags or name in result or identifier in result.values():
            raise StageError("Ambiguous Ghost ownership tag")
        result[name] = identifier
    return set(result.values())


def _rows(mysql, source, columns, where):
    expressions = [
        f"IF({column} IS NULL,'!',IF(OCTET_LENGTH(CAST({column} AS BINARY))>{database.MAX_CELL_BYTES},'?',"
        f"HEX(CAST({column} AS BINARY))))"
        for column in columns
    ]
    rows = []
    for line in database._query(mysql, f"SELECT {','.join(expressions)} FROM {source} WHERE {where}"):
        parts = line.split(b"\t")
        if len(parts) != len(columns):
            raise StageError("Invalid Ghost snapshot result")
        try:
            values = [
                None if part == b"!" else bytes.fromhex(part.decode("ascii")).decode("utf-8")
                for part in parts
            ]
        except (ValueError, UnicodeError):
            raise StageError("Unsupported Ghost snapshot value") from None
        rows.append(values)
        if len(rows) > database.MAX_VALUES:
            raise StageError("Ghost snapshot exceeds the item limit")
    return rows


def _instant(value):
    if not isinstance(value, str):
        raise StageError("Invalid Ghost snapshot timestamp")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        raise StageError("Invalid Ghost snapshot timestamp") from None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    if result.utcoffset() != timezone.utc.utcoffset(result):
        raise StageError("Ghost snapshot timestamp is not UTC")
    return result


def _matches_snapshot(field, actual, expected):
    if field in DATES:
        return (actual is None and expected is None) or (
            actual is not None and expected is not None and _instant(actual) == _instant(expected)
        )
    if field == "featured":
        return actual in {"0", "1"} and type(expected) is bool and (actual == "1") == expected
    if field == "created_at_ts":
        return actual is not None and actual.isdigit() and type(expected) is int and int(actual) == expected
    return actual == expected


def _verify_present(mysql, scope, inventory_posts):
    """Compare each existing selected post with its case-bound Admin API export."""
    ids = set(scope["post_owners"])
    condition = "BINARY id IN (" + _values(ids) + ")"
    present = _rows(mysql, "posts", ("id",), condition)
    if not present:
        return set()
    if inventory_posts is None:
        raise StageError("Present Ghost posts require their case-bound inventory")
    post_rows = _rows(mysql, "posts", [f"`{field}`" for field in POST_FIELDS], condition)
    active = {}
    candidates = defaultdict(list)
    for candidate in scope["assessment"]["candidates"]:
        candidates[candidate.get("post_id")].append(candidate)
    for row in post_rows:
        actual = dict(zip(POST_FIELDS, row, strict=True))
        identifier = actual["id"]
        if identifier not in ids or identifier in active or actual["type"] != "post":
            raise StageError("Ghost snapshot post identity is invalid")
        if identifier not in inventory_posts:
            raise StageError("Present Ghost posts require their case-bound inventory")
        expected = inventory_posts[identifier]
        matched = candidates[identifier]
        if not matched or any(
            candidate.get("exact_post_match") is not True
            or candidate.get("slug") != expected.get("slug")
            or candidate.get("status") != expected.get("status")
            or candidate.get("updated_at") != expected.get("updated_at")
            for candidate in matched
        ):
            raise StageError("Present Ghost post lacks an exact ownership assessment")
        for field in POST_FIELDS:
            if field != "type" and not _matches_snapshot(field, actual[field], expected.get(field)):
                raise StageError("Ghost post differs from its assessed inventory")
        active[identifier] = expected
    if len(present) != len(active) or {row[0] for row in present} != set(active):
        raise StageError("Ghost snapshot posts changed during validation")
    if not active:
        return set()

    values = _values(active)
    tag_rows = _rows(
        mysql,
        "posts_tags p JOIN tags t ON t.id=p.tag_id",
        ("p.post_id", "t.id", "t.name"),
        f"BINARY p.post_id IN ({values})",
    )
    author_rows = _rows(
        mysql,
        "posts_authors",
        ("post_id", "author_id"),
        f"BINARY post_id IN ({values})",
    )
    metadata_rows = _rows(
        mysql,
        "posts_meta",
        ("post_id", *(f"`{field}`" for field in META_FIELDS)),
        f"BINARY post_id IN ({values})",
    )
    revision_rows = _rows(
        mysql,
        "post_revisions",
        [f"`{field}`" for field in REVISION_FIELDS],
        f"BINARY post_id IN ({values})",
    )
    grouped = []
    for rows, index in ((tag_rows, 0), (author_rows, 0), (metadata_rows, 0), (revision_rows, 1)):
        by_post = defaultdict(list)
        for row in rows:
            if row[index] not in active:
                raise StageError("Ghost snapshot association identity is invalid")
            by_post[row[index]].append(row)
        grouped.append(by_post)
    tags_by_post, authors_by_post, metadata_by_post, revisions_by_post = grouped
    for identifier, expected in active.items():
        tags = [(row[1], row[2]) for row in tags_by_post[identifier]]
        if any(not isinstance(tag_id, str) or not isinstance(name, str) for tag_id, name in tags):
            raise StageError("Ghost snapshot tags are invalid")
        expected_tags = expected.get("tags")
        if not isinstance(expected_tags, list) or any(
            not isinstance(tag, dict)
            or not isinstance(tag.get("id"), str)
            or not isinstance(tag.get("name"), str)
            for tag in expected_tags
        ):
            raise StageError("Ghost inventory tags are invalid")
        if sorted(tags) != sorted((tag["id"], tag["name"]) for tag in expected_tags):
            raise StageError("Ghost post tags differ from its assessed inventory")
        if not any(
            claim["path"].strip("/").split("/")[-1] == expected["slug"]
            and claim["owner_tag"] in {name for _, name in tags}
            for claim in scope["post_claims"][identifier]
        ):
            raise StageError("Ghost post ownership differs from the assessment")
        authors = expected.get("authors")
        if not isinstance(authors, list) or any(
            not isinstance(author, dict) or not isinstance(author.get("id"), str) for author in authors
        ):
            raise StageError("Ghost inventory authors are invalid")
        if any(not isinstance(row[1], str) for row in authors_by_post[identifier]):
            raise StageError("Ghost snapshot authors are invalid")
        if sorted(row[1] for row in authors_by_post[identifier]) != sorted(
            author["id"] for author in authors
        ):
            raise StageError("Ghost post authors differ from its assessed inventory")
        metadata = [row[1:] for row in metadata_by_post[identifier]]
        if len(metadata) > 1:
            raise StageError("Ghost post metadata is ambiguous")
        metadata = metadata[0] if metadata else [None] * len(META_FIELDS)
        if any(
            not _matches_snapshot(field, value, expected.get(field))
            for field, value in zip(META_FIELDS, metadata, strict=True)
        ):
            raise StageError("Ghost post metadata differs from its assessed inventory")
        revisions = {
            row[0]: dict(zip(REVISION_FIELDS, row, strict=True)) for row in revisions_by_post[identifier]
        }
        if len(revisions) != len(revisions_by_post[identifier]):
            raise StageError("Ghost snapshot revisions are ambiguous")
        expected_revisions = expected["post_revisions"]
        if len(revisions) != len(expected_revisions) or set(revisions) != {
            revision["id"] for revision in expected_revisions
        }:
            raise StageError("Ghost post revisions differ from its assessed inventory")
        for revision in expected_revisions:
            actual = revisions[revision["id"]]
            if any(
                not _matches_snapshot(field, actual[field], revision.get(field)) for field in REVISION_FIELDS
            ):
                raise StageError("Ghost post revisions differ from its assessed inventory")
    return set(active)


def _post_links(mysql, active):
    """Refuse unsupported post associations and identify safe join tables."""
    values = _values(active)
    rows = _rows(
        mysql,
        "information_schema.key_column_usage",
        ("TABLE_SCHEMA", "TABLE_NAME", "COLUMN_NAME", "REFERENCED_COLUMN_NAME"),
        "REFERENCED_TABLE_SCHEMA='ghost' AND REFERENCED_TABLE_NAME='posts'",
    )
    seen = set()
    for schema, table, column, referenced in rows:
        if (
            schema != "ghost"
            or not database.NAME.fullmatch(table or "")
            or not database.NAME.fullmatch(column or "")
            or referenced != "id"
        ):
            raise StageError("Unsupported Ghost post foreign key")
        if (table, column) in seen:
            continue
        seen.add((table, column))
        join = f"`{table}` c JOIN posts p ON c.`{column}`=p.id"
        alias = (
            f"SELECT COUNT(*) FROM {join} WHERE BINARY p.id IN ({values}) "
            f"AND BINARY c.`{column}`<>BINARY p.id"
        )
        if _numbers(mysql, alias, 1)[0]:
            raise StageError("Ghost post association has an ambiguous identifier")
        if table not in SAFE_POST_LINKS or column != "post_id":
            query = f"SELECT COUNT(*) FROM {join} WHERE BINARY p.id IN ({values})"
            if _numbers(mysql, query, 1)[0]:
                raise StageError("Ghost post has unsupported associated records")
    columns = database._columns(mysql)
    links = {table for table, column in columns if table in SAFE_POST_LINKS and column == "post_id"}
    if "posts_tags" not in links or "posts_authors" not in links or "posts_meta" not in links:
        raise StageError("Ghost post association schema is incomplete")
    return links


def _remove(mysql, scope, inventory_posts=None):
    """Remove exactly assessed posts, their known links, and case-owned remnants."""
    ids, tags = set(scope["post_owners"]), scope["owner_tags"]
    if (
        not ids
        or scope["missing_id"]
        or scope["short_slug"]
        or any(len(owners) != 1 for owners in scope["post_owners"].values())
    ):
        raise StageError("Ghost ownership does not identify each selected post uniquely")
    if scope["assessment"].get("post_revisions_included") is not True:
        raise StageError("A revision-inclusive Ghost assessment is required")
    for candidate in scope["assessment"]["candidates"]:
        if candidate.get("exact_post_match") is not True or candidate.get("post_id") not in ids:
            raise StageError("Ghost assessment contains an ambiguous candidate")
    post_values = _values(ids)
    active = _verify_present(mysql, scope, inventory_posts)
    links = _post_links(mysql, active) if active else set()
    active_values = _values(active)
    tag_ids = _tag_ids(mysql, tags)
    scan_identifiers = sorted(set(scope["identifiers"]) | tag_ids)
    if len(scan_identifiers) > database.MAX_IDENTIFIERS:
        raise StageError("Ghost database identifier limit exceeded")
    tag_values = _values(tag_ids)
    checks = " UNION ALL ".join(
        (
            f"SELECT COUNT(*) FROM posts WHERE BINARY id IN ({post_values}) AND BINARY id NOT IN ({active_values})"
            if active
            else f"SELECT COUNT(*) FROM posts WHERE BINARY id IN ({post_values})",
            f"SELECT COUNT(*) FROM posts_tags p JOIN tags t ON p.tag_id=t.id WHERE BINARY t.id IN ({tag_values}) "
            + (f"AND BINARY p.post_id NOT IN ({active_values})" if active else ""),
            "SELECT COUNT(*) FROM information_schema.triggers WHERE TRIGGER_SCHEMA='ghost'",
            "SELECT COUNT(*) FROM information_schema.key_column_usage WHERE REFERENCED_TABLE_SCHEMA='ghost' "
            "AND REFERENCED_TABLE_NAME IN ('actions','post_revisions','mobiledoc_revisions',"
            "'posts_tags','posts_authors','posts_meta','posts_products','posts_segments','collections_posts')",
            "SELECT COUNT(*) FROM information_schema.key_column_usage WHERE REFERENCED_TABLE_SCHEMA='ghost' "
            "AND REFERENCED_TABLE_NAME='tags' AND NOT "
            "(TABLE_SCHEMA='ghost' AND TABLE_NAME='posts_tags' AND COLUMN_NAME='tag_id' "
            "AND REFERENCED_COLUMN_NAME='id')",
        )
    )
    if any(_numbers(mysql, checks, 5)):
        raise StageError("Ghost posts, shared tags, or unsupported database hooks remain")
    link_statements = [
        f"DELETE FROM `{table}` WHERE BINARY post_id IN ({active_values})" for table in sorted(links)
    ]
    statements = [
        *link_statements,
        f"DELETE FROM posts WHERE BINARY id IN ({active_values})",
        f"DELETE FROM actions WHERE BINARY resource_type=BINARY 'post' AND BINARY resource_id IN ({post_values})",
        f"DELETE FROM post_revisions WHERE BINARY post_id IN ({post_values})",
        f"DELETE FROM mobiledoc_revisions WHERE BINARY post_id IN ({post_values})",
        f"DELETE FROM actions WHERE BINARY resource_type=BINARY 'tag' AND BINARY resource_id IN ({tag_values})",
        f"DELETE FROM tags WHERE BINARY id IN ({tag_values}) AND BINARY name IN ({_values(tags)})",
    ]
    sql = "START TRANSACTION; " + "; ".join(item + "; SELECT ROW_COUNT()" for item in statements) + "; COMMIT"
    removed = _numbers(mysql, sql, len(statements))
    if removed[len(link_statements)] != len(active) or removed[-1] != len(tag_ids):
        raise StageError("Ghost ownership tags changed during staging")
    residual = database._scan(mysql, scope["terms"], scan_identifiers)
    if residual["matches"]:
        raise StageError("Ghost database still contains case references")
    return (
        {
            "posts": removed[-6],
            "post_actions": removed[-5],
            "post_revisions": removed[-4],
            "mobiledoc_revisions": removed[-3],
            "tag_actions": removed[-2],
            "tags": removed[-1],
        },
        tag_ids,
    )


def _dump(mysql, destination):
    if not re.fullmatch(r"wtf-adsb-restore-[0-9a-f]{32}-mysql", mysql):
        raise StageError("Invalid isolated Ghost database")
    if shutil.disk_usage(destination.parent).free < MIN_FREE_BYTES:
        raise StageError("Insufficient space for the Ghost database export")
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        process = subprocess.Popen(
            ["docker", "exec", "-u", "0", mysql, "sh", "-eu", "-c", MYSQL_DUMP],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        deadline, total, last_space_check, tail = time.monotonic() + DUMP_TIMEOUT, 0, 0, b""
        try:
            with gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as compressed:
                compressed.write(HELD_SQL_PREFIX)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise StageError("Ghost database export timed out")
                    ready, _, _ = select.select([process.stdout], [], [], min(1, remaining))
                    if not ready:
                        continue
                    chunk = os.read(process.stdout.fileno(), 1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_DUMP_BYTES:
                        raise StageError("Ghost database export exceeds the size limit")
                    if total - last_space_check >= SPACE_CHECK_BYTES:
                        if shutil.disk_usage(destination.parent).free < MIN_FREE_BYTES:
                            raise StageError("Insufficient space for the Ghost database export")
                        last_space_check = total
                    tail = (tail + chunk)[-4096:]
                    compressed.write(chunk)
                if process.wait(timeout=max(1, deadline - time.monotonic())):
                    raise StageError("Ghost database export failed")
                if not tail.rstrip(b"\r\n").split(b"\n")[-1].startswith(b"-- Dump completed"):
                    raise StageError("Ghost database export is incomplete")
            output.flush()
            os.fsync(output.fileno())
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdout.close()


def _rehearsal_archive(backup, sql_dump, destination, *, content_override=None):
    """Assemble a private temporary Ghost backup solely for an isolated restore."""
    names = ("ghost.sql.gz", "content.tar.gz", "configuration.tar.gz")
    with tarfile.open(backup, "r:") as source:
        sizes = [
            content_override.stat().st_size
            if name == "content.tar.gz" and content_override
            else source.getmember(name).size
            for name in names[1:]
        ]
        estimate = sql_dump.stat().st_size
        estimate += max(SPACE_CHECK_BYTES, estimate // 100)
        if any(size < 0 for size in sizes) or estimate + sum(sizes) > MAX_REHEARSAL_BYTES:
            raise StageError("Ghost restore rehearsal exceeds the size limit")
        if shutil.disk_usage(destination.parent).free < 2 * estimate + sum(sizes) + MIN_FREE_BYTES:
            raise StageError("Insufficient space for the Ghost restore rehearsal")
    unheld = destination.with_name(destination.name + ".sql.gz")
    descriptor = os.open(unheld, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as output, gzip.open(sql_dump, "rb") as staged:
        if staged.read(len(HELD_SQL_PREFIX)) != HELD_SQL_PREFIX:
            raise StageError("Ghost SQL hold marker is missing or invalid")
        with gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as unheld_sql:
            total = 0
            while chunk := staged.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_DUMP_BYTES:
                    raise StageError("Ghost database export exceeds the size limit")
                unheld_sql.write(chunk)
        output.flush()
        os.fsync(output.fileno())
    with tarfile.open(backup, "r:") as source:
        sizes = {"ghost.sql.gz": unheld.stat().st_size}
        hashes = {"ghost.sql.gz": stage_privacy_replacement._digest(unheld)}
        for name in names[1:]:
            member = source.getmember(name)
            if not member.isfile() or member.size < 0:
                raise StageError("Invalid Ghost backup payload")
            override = content_override if name == "content.tar.gz" else None
            sizes[name] = override.stat().st_size if override else member.size
            with override.open("rb") if override else source.extractfile(member) as stream:
                hashes[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        total = sum(sizes.values())
        if total > MAX_REHEARSAL_BYTES or shutil.disk_usage(destination.parent).free < total + MIN_FREE_BYTES:
            raise StageError("Insufficient space for the Ghost restore rehearsal")
        checksums = "".join(f"{hashes[name]}  {name}\n" for name in names).encode("ascii")
        manifest = b"WTF ADS-B isolated Ghost staging rehearsal\n"
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            with tarfile.open(fileobj=output, mode="w:") as archive:
                for name in names:
                    item = tarfile.TarInfo(name)
                    item.size, item.mode = sizes[name], 0o600
                    if name == "ghost.sql.gz":
                        stream = unheld.open("rb")
                    elif name == "content.tar.gz" and content_override:
                        stream = content_override.open("rb")
                    else:
                        stream = source.extractfile(name)
                    with stream:
                        archive.addfile(item, stream)
                for name, data in (("SHA256SUMS", checksums), ("manifest.txt", manifest)):
                    item = tarfile.TarInfo(name)
                    item.size, item.mode = len(data), 0o600
                    archive.addfile(item, io.BytesIO(data))
            output.flush()
            os.fsync(output.fileno())
    unheld.unlink()


def stage(backup, case, assessment, ownership, database_assessment, destination, *, inventory=None):
    backup, case, assessment, ownership, database_assessment, destination = (
        Path(path).absolute()
        for path in (backup, case, assessment, ownership, database_assessment, destination)
    )
    inventory = Path(inventory).absolute() if inventory is not None else None
    inputs = (backup, case, assessment, ownership, database_assessment) + ((inventory,) if inventory else ())
    for path in inputs:
        stage_privacy_producer._private_file(path)
    before = {path: stage_privacy_ledger._signature(path) for path in inputs}
    scope = database._scope(case, assessment, ownership)
    inventory_posts = None
    if inventory is not None:
        if stage_privacy_replacement._digest(inventory) != scope["assessment"].get("ghost_inventory_sha256"):
            raise StageError("Ghost inventory does not match the assessment")
        exported = stage_privacy_publisher._read_json(inventory, assess_privacy_ghost.MAX_INVENTORY_BYTES)
        posts, _pages, revisions_included = assess_privacy_ghost._inventory(exported)
        if not revisions_included:
            raise StageError("A revision-inclusive Ghost inventory is required")
        inventory_posts = {item["id"]: item for item in posts}
    for path in inputs:
        stage_privacy_producer._destination(path, destination, scope["terms"])
    if any(value.lower() in str(destination).lower() for value in scope["sensitive_ids"]):
        raise StageError("Destination path contains a selected identifier")
    source_digest = stage_privacy_replacement._digest(backup)
    report = stage_privacy_publisher._read_json(database_assessment)
    expected = {
        "case_sha256": stage_privacy_replacement._digest(case),
        "assessment_sha256": stage_privacy_replacement._digest(assessment),
        "ghost_ownership_sha256": stage_privacy_replacement._digest(ownership),
        "ghost_backup_sha256": source_digest,
    }
    if (
        not isinstance(report, dict)
        or type(report.get("version")) is not int
        or report["version"] != 1
        or report.get("held") is not True
        or report.get("sensitive") is not True
        or any(report.get(key) != value for key, value in expected.items())
        or not isinstance(report.get("database"), dict)
        or type(report["database"].get("columns")) is not int
        or report["database"]["columns"] < 1
        or not isinstance(report["database"].get("matches"), list)
    ):
        raise StageError("Ghost database assessment does not match the inputs")
    if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
        raise StageError("A Ghost staging input changed")
    parent = destination.parent
    with stage_privacy_publisher._file_lock(parent / database.LOCK):
        stage_marker = parent / database.STAGE_MARKER
        workspace = restore_ghost_backup._token_marker(stage_marker, parent)
        try:
            temporary = Path(workspace["workdir"])
            temporary.mkdir(mode=0o700)
            output = temporary / "held"
            output.mkdir(mode=0o700)
            sql_dump = output / "ghost.sql.gz"
            target_tag_ids = set()

            def prepare(mysql):
                removed, tag_ids = _remove(mysql, scope, inventory_posts)
                target_tag_ids.update(tag_ids)
                _dump(mysql, sql_dump)
                return removed

            def inspect(mysql, ghost):
                restore_ghost_backup._command(["docker", "stop", "--time", "60", ghost], timeout=120)
                identifiers = sorted(set(scope["identifiers"]) | target_tag_ids)
                residual = database._scan(mysql, scope["terms"], identifiers)
                if residual["matches"]:
                    raise StageError("Restored Ghost database still contains case references")
                return {"columns": residual["columns"], "values": residual["values"]}

            result = restore_ghost_backup.restore(
                backup,
                parent / database.MARKER,
                parent,
                allowed_root=parent,
                prepare=prepare,
                inspect=inspect,
            )
            rehearsal = temporary / "rehearsal.tar"
            _rehearsal_archive(backup, sql_dump, rehearsal)
            restored = restore_ghost_backup.restore(
                rehearsal, parent / database.MARKER, parent, allowed_root=parent, inspect=inspect
            )
            if (restored["tables"], restored["published_posts"]) != (
                result["tables"],
                result["published_posts"],
            ):
                raise StageError("Staged Ghost database restore differs from its source")
            if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
                raise StageError("A Ghost staging input changed")
            receipt = {
                "version": 1,
                "held": True,
                "sensitive": True,
                **expected,
                "database_assessment_sha256": stage_privacy_replacement._digest(database_assessment),
                "staged_sql_sha256": stage_privacy_replacement._digest(sql_dump),
                "inventory_sha256": stage_privacy_replacement._digest(inventory) if inventory else None,
                "removed": result["preparation"],
                "restored_scan": restored["inspection"],
            }
            public_events.write_json_atomic(output / "receipt.json", receipt, private=True)
            if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
                raise StageError("A Ghost staging input changed")
            stage_privacy_replacement._publish_directory(output, destination)
        finally:
            database.cleanup_stage(parent)
    return {"held": True, "removed": result["preparation"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("backup", "case", "assessment", "ownership", "database-assessment", "destination"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--inventory", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    print(
        json.dumps(
            stage(
                args.backup,
                args.case,
                args.assessment,
                args.ownership,
                args.database_assessment,
                args.destination,
                inventory=args.inventory,
            ),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        main()
    except (
        OSError,
        ValueError,
        KeyError,
        tarfile.TarError,
        subprocess.SubprocessError,
        RecursionError,
    ) as error:
        print(f"Ghost database staging failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
