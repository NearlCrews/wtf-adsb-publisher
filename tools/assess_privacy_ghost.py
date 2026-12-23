#!/usr/bin/env python3
"""Compare a held privacy bundle with a private Ghost inventory, without writes to Ghost.

The resulting assessment contains sensitive identifiers and is not permission
or a plan to mutate Ghost. API-visible revisions can be assessed when included.
"""

import argparse
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter
from contextlib import ExitStack, closing
from pathlib import Path

from wtf_adsb_publisher import cli, public_events, wire

if __package__:
    from . import (
        privacy_inventory,
        stage_privacy_inbox,
        stage_privacy_journal,
        stage_privacy_ledger,
        stage_privacy_producer,
        stage_privacy_publisher,
        stage_privacy_replacement,
    )
else:
    import privacy_inventory
    import stage_privacy_inbox
    import stage_privacy_journal
    import stage_privacy_ledger
    import stage_privacy_producer
    import stage_privacy_publisher
    import stage_privacy_replacement

StageError = stage_privacy_inbox.StageError
MAX_INVENTORY_BYTES = 256 * 1024**2
MAX_INVENTORY_ITEMS = 50_000
MAX_COMPARISONS = 5_000_000
MAX_CANDIDATES = 100_000
MAX_REVISIONS = 100_000


def _inventory(value):
    if (
        not isinstance(value, dict)
        or type(value.get("schema_version")) is not int
        or value["schema_version"] != 1
        or value.get("complete") is not True
    ):
        raise StageError("Ghost inventory is not complete")
    public_events._instant(value.get("as_of_utc"))
    posts, pages = value.get("posts"), value.get("pages")
    if not isinstance(posts, list) or not isinstance(pages, list):
        raise StageError("Ghost inventory collections are invalid")
    if len(posts) + len(pages) > MAX_INVENTORY_ITEMS:
        raise StageError("Ghost inventory exceeds the item limit")
    revisions_included = value.get("post_revisions_included", False)
    if type(revisions_included) is not bool:
        raise StageError("Ghost revision coverage is invalid")
    identifiers, revision_ids, slugs = set(), set(), Counter()
    counts = {}
    for name, items in (("posts", posts), ("pages", pages)):
        statuses = Counter()
        for item in items:
            if not isinstance(item, dict):
                raise StageError("Ghost inventory item is invalid")
            identifier = public_events.ghost_post_id(item.get("id"))
            slug, status = item.get("slug"), item.get("status")
            if (
                identifier in identifiers
                or not isinstance(slug, str)
                or not slug
                or not isinstance(status, str)
            ):
                raise StageError("Ghost inventory identity is invalid")
            identifiers.add(identifier)
            if not isinstance(item.get("tags"), list) or any(
                not isinstance(tag, dict) or not isinstance(tag.get("name"), str) for tag in item["tags"]
            ):
                raise StageError("Ghost inventory tags are invalid")
            public_events._instant(item.get("updated_at"))
            revisions = item.get("post_revisions")
            if revisions is None and not revisions_included:
                revisions = []
            if not isinstance(revisions, list):
                raise StageError("Ghost revision inventory is invalid")
            for revision in revisions:
                if not isinstance(revision, dict) or revision.get("post_id") != identifier:
                    raise StageError("Ghost revision identity is invalid")
                revision_id = public_events.ghost_post_id(revision.get("id"))
                if revision_id in revision_ids:
                    raise StageError("Ghost revision identity is invalid")
                revision_ids.add(revision_id)
                if len(revision_ids) > MAX_REVISIONS:
                    raise StageError("Ghost revision inventory exceeds the item limit")
            slugs[slug] += 1
            statuses[status] += 1
        counts[name] = len(items)
        counts[name + "_by_status"] = dict(sorted(statuses.items()))
    counts["duplicate_slugs"] = sorted(slug for slug, count in slugs.items() if count > 1)
    saved_counts = value.get("counts")
    if (
        type(value.get("total")) is not int
        or value["total"] != len(posts)
        or not isinstance(saved_counts, dict)
        or any(type(saved_counts.get(name)) is not int for name in ("posts", "pages"))
        or any(
            not isinstance(saved_counts.get(name), dict)
            or any(type(count) is not int for count in saved_counts[name].values())
            for name in ("posts_by_status", "pages_by_status")
        )
        or saved_counts != counts
    ):
        raise StageError("Ghost inventory counts do not match its content")
    return posts, pages, revisions_included


def _case_ownership(state, ledger, old, selected, identity):
    findings, _, triples, ambiguous = identity
    removed, _ = stage_privacy_ledger._partition(
        ledger, old["stream_id"], selected, findings, triples, ambiguous
    )
    ownership, identifiers = stage_privacy_ledger._ownership(removed)
    identifiers.update(record["episode_key"] for record in removed)
    historical = []
    for path in sorted(state.iterdir()):
        if not stage_privacy_publisher.HISTORY.fullmatch(path.name):
            continue
        previous, _ = stage_privacy_ledger._read_ledger(path)
        older, _ = stage_privacy_ledger._partition(
            previous, old["stream_id"], selected, findings, triples, ambiguous
        )
        extra, extra_ids = stage_privacy_ledger._ownership(older)
        historical.extend(extra)
        identifiers.update(extra_ids)
        identifiers.update(record["episode_key"] for record in older)
    return stage_privacy_publisher._merge_ownership(ownership, historical), identifiers


def _assessment(ownership, posts, pages, terms, identifiers):
    """Report possible references; exact ownership still requires live revalidation."""
    claims = sum(len(record["claims"]) for record in ownership)
    if (len(posts) + len(pages)) * claims > MAX_COMPARISONS:
        raise StageError("Ghost ownership comparison exceeds the safety limit")
    case_patterns = privacy_inventory._patterns(terms)
    values = sorted(set(identifiers))
    if len(values) > stage_privacy_publisher.MAX_SCAN_IDENTIFIERS:
        raise StageError("Privacy identifier scan exceeds the safety limit")
    identifier_patterns = [
        privacy_inventory._patterns(values[offset : offset + 50]) for offset in range(0, len(values), 50)
    ]
    candidates, references, revision_references = [], [], []

    def hits(value):
        def representations():
            yield wire.canonical(value)
            # Ghost stores each editor document as a JSON string in the API
            # response. Scan its raw and decoded forms so an escaped quote or
            # backslash is not hidden by the outer JSON serialization.
            for field in ("lexical", "mobiledoc"):
                document = value.get(field)
                if not isinstance(document, str):
                    continue
                yield document.encode("utf-8")
                try:
                    decoded = json.loads(document)
                except json.JSONDecodeError:
                    continue
                yield wire.canonical(decoded)

        term_hits, identifier_hit = set(), False
        for raw in representations():
            term_hits.update(privacy_inventory._matches(io.BytesIO(raw), case_patterns))
            if not identifier_hit:
                identifier_hit = any(
                    privacy_inventory._matches(io.BytesIO(raw), patterns) for patterns in identifier_patterns
                )
        return sorted(index + 1 for index in term_hits), identifier_hit

    matched_claims = set()
    for collection, items in (("posts", posts), ("pages", pages)):
        for item in items:
            term_hits, identifier_hit = hits(
                {key: value for key, value in item.items() if key != "post_revisions"}
            )
            if term_hits or identifier_hit:
                references.append(
                    {
                        "collection": collection,
                        "post_id": item["id"],
                        "slug": item["slug"],
                        "case_term_numbers": term_hits,
                        "case_identifier": identifier_hit,
                    }
                )
            for revision in item.get("post_revisions") or []:
                term_hits, identifier_hit = hits(revision)
                if term_hits or identifier_hit:
                    revision_references.append(
                        {
                            "collection": collection,
                            "post_id": item["id"],
                            "slug": item["slug"],
                            "revision_id": revision["id"],
                            "case_term_numbers": term_hits,
                            "case_identifier": identifier_hit,
                        }
                    )
                    if len(revision_references) > MAX_CANDIDATES:
                        raise StageError("Ghost assessment exceeds the revision reference limit")
            tags = {tag["name"] for tag in item["tags"]}
            for record in ownership:
                for index, claim in enumerate(record["claims"]):
                    slug = claim["path"].strip("/").split("/")[-1]
                    id_match = claim["ghost_id"] is not None and item["id"] == claim["ghost_id"]
                    slug_match = item["slug"] == slug
                    tag_match = record["owner_tag"] in tags
                    if not (id_match or slug_match or tag_match):
                        continue
                    matched_claims.add((record["record_id"], index))
                    candidates.append(
                        {
                            "record_id": record["record_id"],
                            "claim": index + 1,
                            "collection": collection,
                            "post_id": item["id"],
                            "slug": item["slug"],
                            "status": item["status"],
                            "updated_at": item["updated_at"],
                            "id_match": id_match,
                            "slug_match": slug_match,
                            "tag_match": tag_match,
                            "exact_post_match": collection == "posts"
                            and id_match
                            and slug_match
                            and tag_match,
                        }
                    )
                    if len(candidates) > MAX_CANDIDATES:
                        raise StageError("Ghost assessment exceeds the candidate limit")
    # A post associated by ID or owner tag with multiple case records is never
    # presented as an exact match, even if another claim only partly matches.
    owners = {}
    for item in candidates:
        if item["id_match"] or item["tag_match"]:
            owners.setdefault(item["post_id"], set()).add(item["record_id"])
    for item in candidates:
        if item["exact_post_match"] and len(owners[item["post_id"]]) != 1:
            item["exact_post_match"] = False
            item["conflicting_record_claims"] = True
    unmatched = [
        {"record_id": record["record_id"], "claim": index + 1}
        for record in ownership
        for index, _ in enumerate(record["claims"])
        if (record["record_id"], index) not in matched_claims
    ]
    return candidates, references, unmatched, revision_references


def assess(producer, staged_producer, state, hold, bundle, case, inventory, destination):
    producer, staged_producer, state, hold, bundle, case, inventory, destination = (
        Path(path).absolute()
        for path in (producer, staged_producer, state, hold, bundle, case, inventory, destination)
    )
    stage_privacy_publisher._private_directory(state)
    stage_privacy_publisher._private_directory(bundle)
    if hold.name != "activation.hold":
        raise StageError("The publisher activation hold is required")
    ownership_file, receipt_file, ledger_file = (
        bundle / "ghost-ownership.json",
        bundle / "receipt.json",
        state / "ledger.json",
    )
    inputs = (producer, staged_producer, hold, case, inventory, ownership_file, receipt_file, ledger_file)
    for path in inputs:
        stage_privacy_producer._private_file(path)
    before = {path: stage_privacy_ledger._signature(path) for path in inputs}
    # The destination validator also checks privacy terms and the private parent.
    ids, terms = stage_privacy_inbox._case(case)
    for path in inputs:
        stage_privacy_producer._destination(path, destination, terms)
    if len({stage_privacy_ledger._signature(path)[:2] for path in inputs}) != len(inputs):
        raise StageError("Assessment inputs must be distinct files")
    if any(
        root == destination or root in destination.parents or destination in root.parents
        for root in (state, bundle)
    ):
        raise StageError("Assessment destination must be outside source directories")
    if any(value.lower() in str(destination).lower() for value in ids):
        raise StageError("Assessment destination contains a selected event ID")
    stage_privacy_inbox._check_sidecars(staged_producer)
    source_budget = stage_privacy_publisher._budget_path(state, "budget.sqlite3")
    source_inbox = state / "inbox.sqlite3"
    stage_privacy_producer._private_file(source_inbox)
    sidecars = {}
    for suffix in ("-wal", "-journal"):
        path = Path(str(producer) + suffix)
        if path.exists() or path.is_symlink():
            stage_privacy_producer._private_file(path)
            sidecars[path] = stage_privacy_ledger._signature(path)
        else:
            sidecars[path] = None
    with ExitStack() as stack:
        stack.enter_context(stage_privacy_producer._engine_lock(producer))
        for path in (state / "writer/status.json", state / "weekly/status.json", ledger_file):
            stack.enter_context(stage_privacy_ledger._ledger_lock(path))
        stack.enter_context(stage_privacy_publisher._file_lock(source_budget.with_suffix(".ai.lock")))
        stack.enter_context(stage_privacy_replacement._inbox_lock(source_inbox))
        stage_privacy_publisher._preflight_tree(state)
        source_manifest = cli.state_manifest(state)
        receipt = stage_privacy_publisher._read_json(receipt_file)
        hints = stage_privacy_publisher._read_json(ownership_file, stage_privacy_ledger.MAX_LEDGER_BYTES)
        exported = stage_privacy_publisher._read_json(inventory, MAX_INVENTORY_BYTES)
        posts, pages, revisions_included = _inventory(exported)
        original, original_digest = stage_privacy_ledger._read_ledger(ledger_file)
        stage_privacy_publisher._verify_bundle(bundle, receipt, ids, terms)
        if receipt.get("source_state_sha256") != wire.digest(source_manifest):
            raise StageError("Publisher state differs from the staged bundle")
        if receipt.get("source_ledger_sha256") != original_digest:
            raise StageError("Publisher ledger differs from the staged bundle")
        if receipt.get("ghost_ownership_sha256") != stage_privacy_replacement._digest(ownership_file):
            raise StageError("Ghost ownership differs from the staged bundle")
        if receipt.get("staged_producer_sha256") != stage_privacy_replacement._digest(staged_producer):
            raise StageError("Producer differs from the staged bundle")
        with (
            closing(sqlite3.connect(producer.as_uri() + "?mode=ro", uri=True)) as source,
            closing(sqlite3.connect(staged_producer.as_uri() + "?mode=ro&immutable=1", uri=True)) as staged,
        ):
            for db in (source, staged):
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN")
            versions = [db.execute("PRAGMA data_version").fetchone()[0] for db in (source, staged)]
            size = (
                source.execute("PRAGMA page_count").fetchone()[0]
                * source.execute("PRAGMA page_size").fetchone()[0]
            )
            if (
                size > stage_privacy_producer.MAX_DATABASE_BYTES
                or shutil.disk_usage(destination.parent).free < size + 1024**3
            ):
                raise StageError("Insufficient space for producer verification")
            with tempfile.TemporaryDirectory(
                prefix=".privacy-ghost-source-", dir=destination.parent
            ) as temporary:
                snapshot = Path(temporary) / "producer.sqlite3"
                stage_privacy_journal._backup(source, snapshot)
                if receipt.get("source_producer_snapshot_sha256") != stage_privacy_replacement._digest(
                    snapshot
                ):
                    raise StageError("Producer changed after bundle staging")
            selected = set(ids)
            old, _ = stage_privacy_replacement._check_producers(source, staged, selected)
            identity = stage_privacy_ledger._history(source, selected)
            ownership, identifiers = _case_ownership(state, original, old, selected, identity)
            if hints != {"version": 1, "sensitive": True, "records": ownership}:
                raise StageError("Ghost ownership differs from the selected case")
            if (receipt.get("source_stream"), receipt.get("source_generation"), receipt.get("events")) != (
                old["stream_id"],
                old["generation"],
                len(ids),
            ):
                raise StageError("Publisher bundle differs from the selected case")
            identifiers.update(ids)
            identifiers.update(identity[0])
            identifiers.update(identity[1])
            candidates, references, unmatched, revision_references = _assessment(
                ownership, posts, pages, terms, identifiers
            )
            if any(
                db.execute("PRAGMA data_version").fetchone()[0] != version
                for db, version in zip((source, staged), versions, strict=True)
            ):
                raise StageError("A producer changed during assessment")
        result = {
            "version": 1,
            "sensitive": True,
            "held": True,
            "ghost_inventory_as_of": exported["as_of_utc"],
            "case_sha256": stage_privacy_replacement._digest(case),
            "bundle_receipt_sha256": stage_privacy_replacement._digest(receipt_file),
            "ghost_ownership_sha256": stage_privacy_replacement._digest(ownership_file),
            "ghost_inventory_sha256": stage_privacy_replacement._digest(inventory),
            "candidates": candidates,
            "references": references,
            "post_revisions_included": revisions_included,
            "revision_references": revision_references,
            "unmatched_claims": unmatched,
        }
        if cli.state_manifest(state) != source_manifest:
            raise StageError("Publisher state changed during assessment")
        stage_privacy_publisher._verify_bundle(bundle, receipt, ids, terms)
        if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
            raise StageError("An assessment input or activation hold changed")
        for path, signature in sidecars.items():
            if (stage_privacy_ledger._signature(path) if path.exists() else None) != signature:
                raise StageError("A producer sidecar changed during assessment")
        stage_privacy_inbox._check_sidecars(staged_producer)
        with tempfile.TemporaryDirectory(prefix=".privacy-ghost-", dir=destination.parent) as temporary:
            output = Path(temporary) / "held"
            output.mkdir(mode=0o700)
            public_events.write_json_atomic(output / "assessment.json", result, private=True)
            stage_privacy_replacement._publish_directory(output, destination)
    return {
        "held": True,
        "candidates": len(candidates),
        "references": len(references),
        "revision_references": len(revision_references),
        "unmatched_claims": len(unmatched),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (
        "producer",
        "staged-producer",
        "source-state",
        "publisher-hold",
        "bundle",
        "case",
        "inventory",
        "destination",
    ):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    print(
        json.dumps(
            assess(
                args.producer,
                args.staged_producer,
                args.source_state,
                args.publisher_hold,
                args.bundle,
                args.case,
                args.inventory,
                args.destination,
            ),
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    try:
        main()
    except (*public_events.DATA_ERRORS, OSError, sqlite3.Error, RecursionError) as error:
        print(f"Ghost assessment failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
