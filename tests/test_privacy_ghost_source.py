"""Source dumps are private, bounded, complete, and never overwrite files."""

import gzip
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import privacy_ghost_source as source


class GhostSourceDumpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.destination = self.root / "source.sql.gz"
        self.container = "a" * 64
        self.sql = b"SELECT 1;\n-- Dump completed on 2026-12-22 12:34:56\n"
        self.popen = subprocess.Popen

    def fake_process(self, data, exit_code=0):
        def start(_arguments, **kwargs):
            program = f"import sys; sys.stdout.buffer.write({data!r}); sys.exit({exit_code})"
            return self.popen([sys.executable, "-c", program], **kwargs)

        return start

    def test_complete_dump_is_private_and_valid(self):
        with patch.object(source.subprocess, "Popen", side_effect=self.fake_process(self.sql)):
            result = source.dump(self.container, self.destination)
        self.assertEqual(result, {"bytes": len(self.sql), "private": True})
        self.assertEqual(gzip.decompress(self.destination.read_bytes()), self.sql)
        self.assertEqual(self.destination.stat().st_mode & 0o777, 0o600)
        self.assertEqual({path.name for path in self.root.iterdir()}, {self.destination.name})

    def test_invalid_container_and_existing_destination_do_not_start_docker(self):
        with patch.object(source.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(ValueError, "container identity"):
                source.dump("bad", self.destination)
            self.destination.write_text("preserve")
            with self.assertRaises(FileExistsError):
                source.dump(self.container, self.destination)
        popen.assert_not_called()
        self.assertEqual(self.destination.read_text(), "preserve")

    def test_incomplete_or_failed_dump_leaves_no_output(self):
        for data, code in ((b"SELECT 1;\n", 0), (self.sql, 1)):
            with (
                self.subTest(code=code),
                patch.object(source.subprocess, "Popen", side_effect=self.fake_process(data, code)),
            ):
                with self.assertRaises(ValueError):
                    source.dump(self.container, self.destination)
            self.assertFalse(self.destination.exists())
            self.assertEqual(list(self.root.iterdir()), [])

    def test_publication_race_does_not_overwrite(self):
        link = source.os.link

        def race(src, dst, **kwargs):
            Path(dst).write_text("preserve")
            return link(src, dst, **kwargs)

        with (
            patch.object(source.subprocess, "Popen", side_effect=self.fake_process(self.sql)),
            patch.object(source.os, "link", side_effect=race),
            self.assertRaises(FileExistsError),
        ):
            source.dump(self.container, self.destination)
        self.assertEqual(self.destination.read_text(), "preserve")
        self.assertEqual({path.name for path in self.root.iterdir()}, {self.destination.name})


if __name__ == "__main__":
    unittest.main()
