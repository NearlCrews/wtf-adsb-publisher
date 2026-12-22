"""Keep private and generated trees out of source-build traversal."""

import unittest
from pathlib import Path

from hatchling.builders.sdist import SdistBuilder

ROOT = Path(__file__).resolve().parents[1]


class SourceDistributionTests(unittest.TestCase):
    def test_excluded_directories_are_pruned_before_traversal(self):
        config = SdistBuilder(str(ROOT)).config
        for parent, name in (
            ("", ".private"),
            ("", "node_modules"),
            ("", "artifacts"),
            ("", "dist"),
            ("tools/ghost-theme", "node_modules"),
        ):
            with self.subTest(parent=parent, name=name):
                self.assertTrue(config.directory_is_excluded(name, parent))


if __name__ == "__main__":
    unittest.main()
