import unittest
from http.client import IncompleteRead
from unittest.mock import MagicMock, patch

from scripts import news_public_sources as sources


class SourceFailureTests(unittest.TestCase):
    source = ("Paper", "https://paper.example/feed", ("paper.example",))

    def test_interrupted_page_does_not_discard_other_articles(self):
        items = "".join(
            f"<item><title>{name}</title><link>https://paper.example/{name}</link>"
            f"<pubDate>{sources.NOW.isoformat()}</pubDate></item>"
            for name in ("first", "broken", "last")
        )
        feed = f"<rss><channel>{items}</channel></rss>".encode()
        page = b"<article><p>This is a sufficiently long verified news paragraph.</p></article>"
        with patch.object(sources.Reader, "get", side_effect=[
            (feed, None), (page, None), IncompleteRead(page), (page, None)
        ]):
            rows = sources.collect(self.source)
        self.assertEqual([r["title"] for r in rows], ["first", "broken", "last"])
        self.assertTrue(rows[0]["body_excerpt"])
        self.assertIn("IncompleteRead", rows[1]["unavailable"])
        self.assertNotIn("body_excerpt", rows[1])
        self.assertTrue(rows[2]["body_excerpt"])

    def test_interrupted_feed_is_reported_only_for_that_publisher(self):
        with patch.object(sources.Reader, "get", side_effect=IncompleteRead(b"partial")):
            rows = sources.collect(self.source)
        self.assertEqual(len(rows), 1)
        self.assertIn("IncompleteRead", rows[0]["feed_error"])

    def test_short_fixed_length_response_is_discarded(self):
        reader = sources.Reader()
        reader.opener = MagicMock()
        response = reader.opener.open.return_value.__enter__.return_value
        response.length = 80
        response.read.return_value = b"truncated"
        with self.assertRaises(IncompleteRead):
            reader.raw(self.source[1], 100)
