#!/usr/bin/env python3
"""Export every Ghost post and page, in every status, to a private file. Read-only.

The export feeds the redo's bootstrap slug check, the publisher's dry run and
the ownership checks. It reads the Admin API only; the key is never printed.
"""

import argparse
import json
import os
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from wtf_adsb_publisher import public_events as public
from wtf_adsb_publisher.ghost_client import GhostClient, GhostError

SCHEMA_VERSION = 1


def export(client, *, at=None, include_revisions=False):
    """Posts and pages with the counts needed to check them; as_of follows the last read."""

    def state(items):
        if not isinstance(items, list):
            raise GhostError("Invalid Ghost inventory")
        indexed = {}
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
                raise GhostError("Invalid Ghost inventory item")
            if item["id"] in indexed:
                raise GhostError("Duplicate Ghost inventory item")
            if include_revisions:
                revisions = item.get("post_revisions")
                if (
                    not isinstance(revisions, list)
                    or any(
                        not isinstance(revision, dict)
                        or not isinstance(revision.get("id"), str)
                        or not revision["id"]
                        or revision.get("post_id") != item["id"]
                        for revision in revisions
                    )
                    or len({revision["id"] for revision in revisions}) != len(revisions)
                ):
                    raise GhostError("Invalid Ghost revision inventory")
                indexed[item["id"]] = {**item, "post_revisions": sorted(revisions, key=lambda r: r["id"])}
            else:
                indexed[item["id"]] = item
        return indexed

    read_posts = client.inventory_with_revisions if include_revisions else client.inventory
    read_pages = client.pages_with_revisions if include_revisions else client.pages
    posts = read_posts()
    page_items = read_pages()
    # Compare both collections in full, not just update tokens: pages and
    # related tag or author data can also change during an export.
    if state(read_posts()) != state(posts):
        raise GhostError("Ghost posts changed during the export")
    if state(read_pages()) != state(page_items):
        raise GhostError("Ghost pages changed during the export")
    slugs = Counter(item.get("slug") for item in [*posts, *page_items])
    result = {
        "schema_version": SCHEMA_VERSION,
        "as_of_utc": public.stamp(at),
        "complete": True,
        "total": len(posts),
        "posts": posts,
        "pages": page_items,
        "counts": {
            "posts": len(posts),
            "posts_by_status": dict(sorted(Counter(item.get("status") for item in posts).items())),
            "pages": len(page_items),
            "pages_by_status": dict(sorted(Counter(item.get("status") for item in page_items).items())),
            "duplicate_slugs": sorted(slug for slug, count in slugs.items() if slug and count > 1),
        },
    }
    if include_revisions:
        result["post_revisions_included"] = True
    return result


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="New private file for the export")
    parser.add_argument(
        "--include-revisions", action="store_true", help="Include API-visible saved revisions"
    )
    args = parser.parse_args()
    os.umask(0o077)
    if args.output.exists():
        parser.error("Choose a new output file; earlier exports are kept")
    try:
        config = public.load_config(args.config)
        client = GhostClient(config["ghost_origin"], Path(config["ghost_key_file"]).read_text())
        result = export(client, include_revisions=args.include_revisions)
        public.write_json_atomic(args.output, result, private=True)
        print(json.dumps({**result["counts"], "as_of_utc": result["as_of_utc"], "output": str(args.output)}))
    except (OSError, ValueError, KeyError, TypeError, GhostError) as error:
        # Ghost's and this tool's messages are status lines, such as a refusal or a change
        # during the export; neither carries the key.
        detail = f": {error}" if isinstance(error, (ValueError, GhostError)) else ""
        parser.exit(1, f"Ghost export failed ({type(error).__name__}{detail}); nothing was changed.\n")


if __name__ == "__main__":
    main()
