"""The Ghost inventory must detect changes in both collections."""

import unittest
from copy import deepcopy
from unittest.mock import Mock

from tools.export_ghost_inventory import export
from wtf_adsb_publisher.ghost_client import GhostError


class GhostInventoryTests(unittest.TestCase):
    def setUp(self):
        self.post = {"id": "post-one", "slug": "first", "status": "published", "html": "one"}
        self.page = {"id": "page-one", "slug": "about", "status": "published", "html": "page"}

    def client(self, *, post_after=None, page_after=None):
        return Mock(
            inventory=Mock(
                side_effect=[
                    deepcopy([self.post]),
                    deepcopy([self.post] if post_after is None else post_after),
                ]
            ),
            pages=Mock(
                side_effect=[
                    deepcopy([self.page]),
                    deepcopy([self.page] if page_after is None else page_after),
                ]
            ),
        )

    def test_exports_both_verified_collections(self):
        client = self.client()
        result = export(client, at="2026-12-22T12:00:00Z")
        self.assertTrue(result["complete"])
        self.assertEqual(result["posts"], [self.post])
        self.assertEqual(result["pages"], [self.page])
        self.assertEqual((client.inventory.call_count, client.pages.call_count), (2, 2))

    def test_changed_page_is_rejected(self):
        changed = {**self.page, "html": "changed"}
        with self.assertRaisesRegex(GhostError, "pages changed"):
            export(self.client(page_after=[changed]))

    def test_removed_page_is_rejected(self):
        with self.assertRaisesRegex(GhostError, "pages changed"):
            export(self.client(page_after=[]))

    def test_changed_post_content_with_same_update_token_is_rejected(self):
        changed = {**self.post, "html": "changed"}
        with self.assertRaisesRegex(GhostError, "posts changed"):
            export(self.client(post_after=[changed]))

    def test_duplicate_items_are_rejected(self):
        with self.assertRaisesRegex(GhostError, "Duplicate"):
            export(self.client(page_after=[self.page, self.page]))


if __name__ == "__main__":
    unittest.main()
