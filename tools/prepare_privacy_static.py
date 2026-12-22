#!/usr/bin/env python3
"""Prepare a case-bound private request for static rollback retirement."""

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import assess_privacy_ghost_database as database
from tools import privacy_inventory, stage_privacy_ledger, stage_privacy_producer, stage_privacy_publisher
from wtf_adsb_publisher import wire

MAX_REQUEST = 512 * 1024


def prepare(case, ownership, assessment, hold, destination, *, site_assessment=None):
    case, ownership, assessment, hold, destination = (
        Path(value).absolute() for value in (case, ownership, assessment, hold, destination)
    )
    if hold.name != "activation.hold":
        raise ValueError("The publisher activation hold is required")
    site_assessment = Path(site_assessment).absolute() if site_assessment is not None else None
    inputs = (case, ownership, assessment, hold) + ((site_assessment,) if site_assessment else ())
    for path in inputs:
        stage_privacy_producer._private_file(path)
    before = {path: stage_privacy_ledger._signature(path) for path in inputs}
    if len({signature[:2] for signature in before.values()}) != len(inputs):
        raise ValueError("Privacy request inputs must be distinct")
    scope = database._scope(case, assessment, ownership)
    for path in inputs:
        stage_privacy_producer._destination(path, destination, scope["terms"])
    for offset in range(0, len(scope["identifiers"]), 50):
        patterns = privacy_inventory._patterns(scope["identifiers"][offset : offset + 50])
        if privacy_inventory._named_matches(str(destination), patterns):
            raise ValueError("Destination path contains a selected identifier")
    if (
        scope["missing_id"]
        or scope["short_slug"]
        or any(len(owners) != 1 for owners in scope["post_owners"].values())
    ):
        raise ValueError("Privacy ownership contains an unresolved or shared post or short path")
    if any(
        candidate.get("exact_post_match") is not True or candidate.get("post_id") not in scope["post_owners"]
        for candidate in scope["assessment"]["candidates"]
    ):
        raise ValueError("Ghost assessment contains an ambiguous candidate")
    hints = stage_privacy_publisher._read_json(ownership, stage_privacy_ledger.MAX_LEDGER_BYTES)
    records = [record["record_id"] for record in hints["records"]]
    if not records or len(records) != len(set(records)) or len(records) > 1000:
        raise ValueError("Privacy ownership must identify distinct publisher records")
    request = {"terms": scope["terms"], "record_ids": sorted(records), "identifiers": scope["identifiers"]}
    if site_assessment:
        result = stage_privacy_publisher._read_json(site_assessment, MAX_REQUEST)
        case_digest = wire.digest(
            {
                "terms": sorted(request["terms"]),
                "record_ids": sorted(request["record_ids"]),
                "identifiers": sorted(request["identifiers"]),
            }
        )
        if (
            not isinstance(result, dict)
            or set(result)
            != {"case_sha256", "site_sha256", "backup_sha256", "backup_present", "backup_matches"}
            or result["case_sha256"] != case_digest
            or result["backup_present"] is not True
            or result["backup_matches"] is not True
            or any(
                not isinstance(result[key], str) or not re.fullmatch(r"[0-9a-f]{64}", result[key])
                for key in ("site_sha256", "backup_sha256")
            )
        ):
            raise ValueError("Static assessment does not match the case and rollback")
        request.update(site_sha256=result["site_sha256"], backup_sha256=result["backup_sha256"])
    data = (json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if len(data) > MAX_REQUEST:
        raise ValueError("Static privacy request exceeds its size limit")
    descriptor, name = tempfile.mkstemp(prefix=".privacy-static-", dir=destination.parent)
    try:
        with os.fdopen(descriptor, "wb") as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        if any(stage_privacy_ledger._signature(path) != signature for path, signature in before.items()):
            raise ValueError("A static privacy request input changed")
        os.link(name, destination, follow_symlinks=False)
        directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)
    return {
        "records": len(records),
        "identifiers": len(scope["identifiers"]),
        "held": True,
        "retirement": site_assessment is not None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("case", "ownership", "assessment", "hold", "destination"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--site-assessment", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    print(
        json.dumps(
            prepare(
                args.case,
                args.ownership,
                args.assessment,
                args.hold,
                args.destination,
                site_assessment=args.site_assessment,
            )
        )
    )


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, RecursionError) as error:
        print(f"Static privacy request failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
