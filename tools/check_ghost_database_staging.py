#!/usr/bin/env python3
"""Exercise held Ghost database staging against synthetic, networkless MySQL."""

import gzip
import secrets
import signal
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import assess_privacy_ghost_database as database  # noqa: E402
from tools import privacy_release_provenance as provenance
from tools import restore_ghost_backup as restore
from tools import stage_privacy_ghost_database as staging
from tools import stage_privacy_publisher
from wtf_adsb_publisher import (
    autopilot,  # noqa: E402
    public_events,
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def command(arguments, *, input=None, check=True, timeout=180):
    return subprocess.run(
        arguments,
        input=input,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=check,
        timeout=timeout,
    )


def sql(mysql, text):
    return list(database._query(mysql, text))


def main():
    base = ROOT / "artifacts" / ".ghost-database-staging-check"
    if any(path.is_symlink() for path in (base, *base.parents)):
        raise ValueError("Invalid synthetic test workspace")
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    stage_privacy_publisher._private_directory(base)
    marker = base / "restore.json"
    with stage_privacy_publisher._file_lock(base / "check.lock"):
        restore.cleanup(marker, base)
        record = restore._token_marker(marker, base)
        token, work = record["token"], Path(record["workdir"])
        mysql = "wtf-adsb-restore-" + token + "-mysql"
        label = f"{restore.LABEL}={token}"
        try:
            work.mkdir(mode=0o700)
            password = secrets.token_urlsafe(24)
            (work / "password").write_text(password)
            (work / "mysql.env").write_text(f"MYSQL_ROOT_PASSWORD={password}\nMYSQL_DATABASE=ghost\n")
            for path in (work / "password", work / "mysql.env"):
                path.chmod(0o600)
            command(
                [
                    "docker",
                    "run",
                    "--detach",
                    "--rm",
                    "--name",
                    mysql,
                    "--network",
                    "none",
                    "--label",
                    label,
                    "--env-file",
                    str(work / "mysql.env"),
                    "--volume",
                    f"{work / 'password'}:/run/restore-password:ro",
                    restore.MYSQL,
                    "--event-scheduler=OFF",
                ]
            )
            ping = (
                'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; '
                "exec mysqladmin --host=127.0.0.1 --user=root ping --silent"
            )
            restore._wait(
                ["docker", "exec", "-u", "0", mysql, "sh", "-eu", "-c", ping],
                "Synthetic MySQL did not start",
            )
            target, control, tag_id = "a" * 24, "b" * 24, "c" * 24
            record_id, event_id = str(uuid.uuid4()), str(uuid.uuid4())
            owner = autopilot.owner_tag(record_id)
            term = "Synthetic target fixture"
            schema = """
                CREATE TABLE posts (id VARCHAR(24) PRIMARY KEY, title TEXT, slug VARCHAR(191),
                    type VARCHAR(32), status VARCHAR(32), visibility VARCHAR(32),
                    published_at DATETIME, updated_at DATETIME, html TEXT);
                CREATE TABLE tags (id VARCHAR(24) PRIMARY KEY, name VARCHAR(191));
                CREATE TABLE posts_tags (id VARCHAR(24) PRIMARY KEY, post_id VARCHAR(24),
                    tag_id VARCHAR(24), FOREIGN KEY (tag_id) REFERENCES tags(id) ON DELETE CASCADE);
                CREATE TABLE actions (id VARCHAR(24) PRIMARY KEY, resource_id VARCHAR(24),
                    resource_type VARCHAR(50), context TEXT);
                CREATE TABLE post_revisions (id VARCHAR(24) PRIMARY KEY, post_id VARCHAR(24), lexical TEXT);
                CREATE TABLE mobiledoc_revisions (id VARCHAR(24) PRIMARY KEY, post_id VARCHAR(24), mobiledoc TEXT)
            """
            sql(mysql, schema)
            fixture = f"""
                INSERT INTO posts (id,title,slug,type,status,visibility,published_at,updated_at,html)
                    VALUES ('{control}','Unrelated control','control','post','published','public',
                            '2026-12-01 12:00:00','2026-12-01 12:00:00','<p>Control</p>');
                INSERT INTO tags VALUES ('{tag_id}','{owner}');
                INSERT INTO actions VALUES ('{"1" * 24}','{target}','post','{term}');
                INSERT INTO actions VALUES ('{"2" * 24}','{tag_id}','tag','{owner}');
                INSERT INTO actions VALUES ('{"3" * 24}','{control}','post','Unrelated action');
                INSERT INTO post_revisions VALUES ('{"4" * 24}','{target}','{term}');
                INSERT INTO post_revisions VALUES ('{"5" * 24}','{control}','Unrelated revision');
                INSERT INTO mobiledoc_revisions VALUES ('{"6" * 24}','{target}','{term}');
                INSERT INTO mobiledoc_revisions VALUES ('{"7" * 24}','{control}','Unrelated legacy revision')
            """
            sql(mysql, fixture)
            inventory = {
                "schema_version": 1,
                "complete": True,
                "total": 1,
                "as_of_utc": "2026-12-01T12:00:00Z",
                "posts": [
                    {
                        "id": control,
                        "slug": "control",
                        "status": "published",
                        "visibility": "public",
                        "published_at": "2026-12-01T12:00:00Z",
                        "updated_at": "2026-12-01T12:00:00Z",
                        "html": "<p>Control</p>",
                        "tags": [],
                    }
                ],
                "pages": [],
                "counts": {
                    "posts": 1,
                    "pages": 0,
                    "posts_by_status": {"published": 1},
                    "pages_by_status": {},
                    "duplicate_slugs": [],
                },
            }
            verified_inventory = provenance.compare_ghost(mysql, inventory, {target})
            require(verified_inventory["total"] == 1, "Ghost inventory comparison failed")
            ledger = public_events.new_ledger("2026-11-01")
            snapshot = public_events.export_snapshot(
                ledger, mode="published", as_of=inventory["as_of_utc"], inventory=verified_inventory
            )
            held = {**ledger, "privacy_ledger_staging": True}
            require(
                provenance.compare_snapshot(held, verified_inventory, snapshot)["events"] == 0,
                "Held snapshot comparison failed",
            )
            changed = {**inventory, "posts": [{**inventory["posts"][0], "html": "changed"}]}
            try:
                provenance.compare_ghost(mysql, changed, {target})
            except ValueError:
                pass
            else:
                raise ValueError("Changed Ghost inventory was not refused")
            scope = {
                "post_owners": {target: {record_id}},
                "owner_tags": {owner},
                "missing_id": False,
                "short_slug": False,
                "terms": [term],
                "identifiers": [target, owner, record_id, event_id],
                "assessment": {"post_revisions_included": True, "candidates": []},
            }
            sql(mysql, f"INSERT INTO posts (id,title) VALUES ('{target}','{term}')")
            try:
                staging._remove(mysql, scope)
            except ValueError:
                pass
            else:
                raise ValueError("A present post was not refused")
            sql(mysql, f"DELETE FROM posts WHERE id='{target}'")
            sql(mysql, f"INSERT INTO posts_tags VALUES ('{'8' * 24}','{control}','{tag_id}')")
            try:
                staging._remove(mysql, scope)
            except ValueError:
                pass
            else:
                raise ValueError("A shared owner tag was not refused")
            sql(mysql, f"DELETE FROM posts_tags WHERE id='{'8' * 24}'")
            sql(mysql, "CREATE TRIGGER fixture_trigger BEFORE DELETE ON actions FOR EACH ROW SET @fixture=1")
            try:
                staging._remove(mysql, scope)
            except ValueError:
                pass
            else:
                raise ValueError("An unexpected database trigger was not refused")
            sql(mysql, "DROP TRIGGER fixture_trigger")
            removed, tags = staging._remove(mysql, scope)
            require(
                removed
                == {
                    "posts": 0,
                    "post_actions": 1,
                    "post_revisions": 1,
                    "mobiledoc_revisions": 1,
                    "tag_actions": 1,
                    "tags": 1,
                }
                and tags == {tag_id},
                "Synthetic removal counts differed",
            )
            control_query = " UNION ALL ".join(
                (
                    f"SELECT COUNT(*) FROM posts WHERE BINARY id=UNHEX('{control.encode().hex()}')",
                    f"SELECT COUNT(*) FROM actions WHERE BINARY resource_id=UNHEX('{control.encode().hex()}')",
                    f"SELECT COUNT(*) FROM post_revisions WHERE BINARY post_id=UNHEX('{control.encode().hex()}')",
                    f"SELECT COUNT(*) FROM mobiledoc_revisions WHERE BINARY post_id=UNHEX('{control.encode().hex()}')",
                )
            )
            require(sql(mysql, control_query) == [b"1"] * 4, "Unrelated synthetic records changed")
            dump = work / "held.sql.gz"
            staging._dump(mysql, dump)
            held = gzip.decompress(dump.read_bytes())
            require(held.startswith(staging.HELD_SQL_PREFIX), "Held SQL guard is missing")
            importer = (
                'MYSQL_PWD="$(cat /run/restore-password)"; export MYSQL_PWD; exec mysql --user=root ghost'
            )
            rejected = command(
                ["docker", "exec", "-i", "-u", "0", mysql, "sh", "-eu", "-c", importer],
                input=held,
                check=False,
            )
            require(rejected.returncode != 0, "Held SQL was accepted by MySQL")
            require(sql(mysql, control_query) == [b"1"] * 4, "Held SQL changed the control records")
        finally:
            restore.cleanup(marker, base)
    print("Synthetic MySQL staging, refusals, unrelated records, and held SQL guard passed.")


if __name__ == "__main__":
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Ghost database staging check failed ({type(error).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
