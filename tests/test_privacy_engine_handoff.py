"""A replacement feed must be replayable and extendable by the real engine."""

import copy
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
import uuid
from contextlib import closing
from pathlib import Path

import test_privacy_replacement as fixtures

from tools import install_privacy_local, stage_privacy_inbox, stage_privacy_producer
from wtf_adsb_publisher import ingest, wire

ROOT = Path(__file__).resolve().parents[1]

ENGINE_PROBE = r"""
import copy, json, sqlite3, sys, uuid
from pathlib import Path
from wtf_adsb_engine import wire
from wtf_adsb_engine.builtins.io import FileOutput
from wtf_adsb_engine.storage import Store

database, feed = Path(sys.argv[1]), Path(sys.argv[2])
store = Store(database, synthetic=True)
sink = FileOutput({'directory': str(feed)})
manifest = json.loads((feed / 'manifest.json').read_bytes())
cursor = 0
for entry in manifest['batches']:
    batch, envelope = store.next_envelope(cursor)
    assert batch['sequence_start'] == entry['sequence_start']
    assert batch['sequence_end'] == entry['sequence_end']
    assert envelope + b'\n' == (feed / entry['path']).read_bytes()
    sink.deliver(envelope + b'\n', manifest, None)
    cursor = batch['sequence_end']
    store.acknowledged('files', cursor)
assert store.next_envelope(cursor) is None
change = copy.deepcopy(batch['changes'][-1])
change.update(sequence=cursor + 1, event_id=str(uuid.uuid4()), revision=1)
with store.connect() as db:
    producer = db.execute('SELECT producer FROM changes ORDER BY sequence DESC LIMIT 1').fetchone()[0]
    db.execute('INSERT INTO changes(sequence,change,producer) VALUES (?,?,?)',
               (cursor + 1, wire.canonical(change).decode(), producer))
batch, envelope = store.next_envelope(cursor)
manifest['head_sequence'] = batch['sequence_end']
sink.deliver(envelope + b'\n', manifest, None)
result = json.loads((feed / 'manifest.json').read_bytes())
assert result['head_sequence'] == cursor + 1
assert (feed / result['batches'][-1]['path']).read_bytes() == envelope + b'\n'
"""


class PrivacyEngineHandoffTests(unittest.TestCase):
    def test_privacy_preflight_probe_checks_the_engine_guards(self):
        configured = os.environ.get("WTF_ADSB_ENGINE_SOURCE")
        engine = Path(configured) if configured else ROOT.parent / "wtf-adsb-engine/src"
        if not (engine / "wtf_adsb_engine/viewer.py").is_file():
            if configured:
                self.fail("Configured engine source is unavailable")
            self.skipTest("A sibling engine checkout is required for this cross-project test")
        result = subprocess.run(
            [sys.executable, "-c", install_privacy_local.ENGINE_PRIVACY_PROBE],
            env={**os.environ, "PYTHONPATH": str(engine)},
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_replacement_batches_match_real_engine_and_accept_new_changes(self):
        configured = os.environ.get("WTF_ADSB_ENGINE_SOURCE")
        engine = Path(configured) if configured else ROOT.parent / "wtf-adsb-engine/src"
        if not (engine / "wtf_adsb_engine/storage.py").is_file():
            if configured:
                self.fail("Configured engine source is unavailable")
            self.skipTest("A sibling engine checkout is required for this cross-project test")
        fixture = fixtures.ReplacementTests(
            "test_stages_feed_and_held_inbox_without_losing_unrelated_evidence"
        )
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        f = fixture.fixture
        other = str(uuid.uuid4())
        extra = copy.deepcopy(f.other_change)
        extra.update(sequence=4, event_id=other)
        producer = f.batch["producer"]
        with closing(sqlite3.connect(f.source)) as db, db:
            db.execute(
                "UPDATE changes SET producer=? WHERE sequence=2",
                (json.dumps(producer, separators=(",", ":")),),
            )
            db.execute(
                "INSERT INTO changes VALUES (?,?,?)", (4, json.dumps(extra), json.dumps(producer, indent=2))
            )
            db.execute("INSERT INTO identities VALUES (?,?)", ("other-synthetic-source", other))
            db.execute(
                "INSERT INTO records VALUES (?,?,?,?,?)",
                (other, 1, extra["evidence_digest"], json.dumps(extra["observation"]), 1),
            )
        batch = copy.deepcopy(f.batch)
        batch.update(sequence_start=4, sequence_end=4, changes=[extra])
        f.append(batch)
        ingest.ingest_directory(f.feed, f.database, allow_synthetic=True)
        f.destination.unlink()
        fixture.staged_inbox.unlink()
        stage_privacy_producer.stage(f.source, f.destination, [f.target], fixture.terms)
        stage_privacy_inbox.stage(f.database, fixture.staged_inbox, [f.target], fixture.terms)
        fixture.stage()
        feed = fixture.output / "feed"
        manifest = wire.loads((feed / "manifest.json").read_bytes())
        self.assertEqual(
            [(item["sequence_start"], item["sequence_end"]) for item in manifest["batches"]],
            [(1, 1), (2, 2)],
        )
        disposable = f.root / "disposable-engine.sqlite3"
        shutil.copy2(f.destination, disposable)
        # Only the synthetic test copy is unheld; the staged source remains fenced.
        with closing(sqlite3.connect(disposable)) as db, db:
            db.execute("DELETE FROM meta WHERE key='privacy_staging'")
        env = {**os.environ, "PYTHONPATH": str(engine)}
        result = subprocess.run(
            [sys.executable, "-c", ENGINE_PROBE, str(disposable), str(feed)],
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((f.destination).is_file())
        with closing(sqlite3.connect(f.destination)) as db:
            self.assertEqual(
                db.execute("SELECT value FROM meta WHERE key='privacy_staging'").fetchone(), ("true",)
            )


if __name__ == "__main__":
    unittest.main()
