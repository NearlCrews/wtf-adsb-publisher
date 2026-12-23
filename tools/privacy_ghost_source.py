"""Create a private Ghost source dump for a held, quiesced cutover.

The caller must verify the container identity, fence Ghost and other writers,
and hold the website backup lock throughout this operation and its comparison.
"""

import gzip
import os
import re
import select
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from tools import privacy_ghost_baseline, stage_privacy_ghost_database, stage_privacy_publisher
from tools import run_container_job as jobs

DUMP = (
    'MYSQL_PWD="$(cat /run/secrets/mysql_root_password)"; export MYSQL_PWD; '
    "exec mysqldump --user=root --single-transaction --quick --no-tablespaces "
    "--set-gtid-purged=OFF --routines --events --triggers --hex-blob ghost"
)


def dump(container_id, destination):
    """Atomically publish a bounded private dump without exposing credentials."""
    if not isinstance(container_id, str) or not re.fullmatch(r"[0-9a-f]{64}", container_id):
        raise ValueError("Invalid Ghost MySQL container identity")
    destination = Path(destination).absolute()
    if ".." in destination.parts:
        raise ValueError("Ghost source destination contains parent traversal")
    stage_privacy_publisher._private_directory(destination.parent)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Ghost source destination already exists")
    if shutil.disk_usage(destination.parent).free < stage_privacy_ghost_database.MIN_FREE_BYTES:
        raise ValueError("Insufficient space for the Ghost source dump")
    descriptor, temporary = tempfile.mkstemp(prefix=".privacy-ghost-source-", dir=destination.parent)
    process = None
    try:
        with os.fdopen(descriptor, "wb") as output:
            process = subprocess.Popen(
                ["docker", "exec", "-u", "0", container_id, "sh", "-eu", "-c", DUMP],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + stage_privacy_ghost_database.DUMP_TIMEOUT
            total, last_check = 0, 0
            with gzip.GzipFile(fileobj=output, mode="wb", mtime=0) as compressed:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Ghost source dump timed out")
                    ready, _, _ = select.select([process.stdout], [], [], min(remaining, 1))
                    if not ready:
                        continue
                    chunk = os.read(process.stdout.fileno(), 1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > stage_privacy_ghost_database.MAX_DUMP_BYTES:
                        raise ValueError("Ghost source dump exceeds its size limit")
                    if total - last_check >= stage_privacy_ghost_database.SPACE_CHECK_BYTES:
                        if (
                            shutil.disk_usage(destination.parent).free
                            < stage_privacy_ghost_database.MIN_FREE_BYTES
                        ):
                            raise ValueError("Insufficient space for the Ghost source dump")
                        last_check = total
                    compressed.write(chunk)
                remaining = deadline - time.monotonic()
                if remaining <= 0 or process.wait(timeout=remaining) != 0:
                    raise ValueError("Ghost source dump failed")
            output.flush()
            os.fsync(output.fileno())
        with gzip.open(temporary, "rb") as source:
            privacy_ghost_baseline.sql_digest(source)
        os.link(temporary, destination, follow_symlinks=False)
        jobs.sync_directory(destination.parent)
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdout.close()
        Path(temporary).unlink(missing_ok=True)
    return {"bytes": total, "private": True}
