import unittest
from unittest.mock import MagicMock, patch

# Try importing parsers.missav_search, but handle if it's not yet created
try:
    from parsers.missav_search import (
        extract_video_urls_from_search_html,
        filter_missav_urls,
        chunk_urls,
        build_search_page_url,
        scrape_missav_search_urls,
    )
except ImportError:
    # Fallback or stub out if needed for syntax check, but python-compile will check syntax.
    pass


class TestMissavSearchParser(unittest.TestCase):
    
    def test_extract_video_urls_from_search_html(self):
        # If module is not imported yet, skip or let it fail at runtime, 
        # but here we write full comprehensive tests.
        try:
            from parsers.missav_search import extract_video_urls_from_search_html
        except ImportError:
            self.skipTest("parsers.missav_search not available yet")

        html = """
        <html>
            <body>
                <a href="/search/query">Search link</a>
                <a href="/genres/action">Genre link</a>
                <a href="/actresses/some-name">Actress link</a>
                <a href="?page=2">Page link</a>
                <a href="https://missav.ai/abf-403">Video 1</a>
                <a href="/abf-404-uncensored-leak">Video 2 (relative)</a>
                <a href="https://missav.ai/abf-403">Duplicate Video 1</a>
                <a href="https://missav.ai/xyz-123">Video 3</a>
            </body>
        </html>
        """
        urls = extract_video_urls_from_search_html(html, base_url="https://missav.ai")
        
        # Should exclude search, genres, actresses, ?page=2
        # Should retain https://missav.ai/abf-403, https://missav.ai/abf-404-uncensored-leak, https://missav.ai/xyz-123
        # Should remove duplicates while preserving order
        expected = [
            "https://missav.ai/abf-403",
            "https://missav.ai/abf-404-uncensored-leak",
            "https://missav.ai/xyz-123"
        ]
        self.assertEqual(urls, expected)

    def test_filter_missav_urls(self):
        try:
            from parsers.missav_search import filter_missav_urls
        except ImportError:
            self.skipTest("parsers.missav_search not available yet")

        urls = [
            "https://missav.ai/abf-403",
            "https://missav.ai/abf-403-uncensored-leak",
            "https://missav.ai/xyz-123-uncensored-leak",
            "https://missav.ai/normal-123"
        ]

        # 1. only_uncensored_leak=False
        res_all = filter_missav_urls(urls, only_uncensored_leak=False)
        self.assertEqual(res_all, urls)

        # 2. only_uncensored_leak=True
        res_filtered = filter_missav_urls(urls, only_uncensored_leak=True)
        self.assertEqual(res_filtered, [
            "https://missav.ai/abf-403-uncensored-leak",
            "https://missav.ai/xyz-123-uncensored-leak"
        ])

    def test_chunk_urls(self):
        try:
            from parsers.missav_search import chunk_urls
        except ImportError:
            self.skipTest("parsers.missav_search not available yet")

        # 0 items
        self.assertEqual(chunk_urls([], 15), [])

        # 15 items (1 group)
        items_15 = [f"url_{i}" for i in range(15)]
        self.assertEqual(chunk_urls(items_15, 15), [items_15])

        # 16 items (2 groups: 15 + 1)
        items_16 = [f"url_{i}" for i in range(16)]
        chunks_16 = chunk_urls(items_16, 15)
        self.assertEqual(len(chunks_16), 2)
        self.assertEqual(len(chunks_16[0]), 15)
        self.assertEqual(len(chunks_16[1]), 1)

        # 31 items (3 groups: 15 + 15 + 1)
        items_31 = [f"url_{i}" for i in range(31)]
        chunks_31 = chunk_urls(items_31, 15)
        self.assertEqual(len(chunks_31), 3)
        self.assertEqual(len(chunks_31[0]), 15)
        self.assertEqual(len(chunks_31[1]), 15)
        self.assertEqual(len(chunks_31[2]), 1)

        # size <= 0 raises ValueError
        with self.assertRaises(ValueError):
            chunk_urls(items_15, 0)
        with self.assertRaises(ValueError):
            chunk_urls(items_15, -5)

    def test_build_search_page_url(self):
        try:
            from parsers.missav_search import build_search_page_url
        except ImportError:
            self.skipTest("parsers.missav_search not available yet")

        # Verify preserving sort=views and page setting
        base_search_url = "https://missav.ai/search/test-query?sort=views"
        url_p2 = build_search_page_url(base_search_url, page=2)
        self.assertIn("page=2", url_p2)
        self.assertIn("sort=views", url_p2)
        self.assertIn("test-query", url_p2)

        url_p3 = build_search_page_url(base_search_url, page=3)
        self.assertIn("page=3", url_p3)
        self.assertIn("sort=views", url_p3)

    def test_scrape_missav_search_urls(self):
        try:
            from parsers.missav_search import scrape_missav_search_urls
        except ImportError:
            self.skipTest("parsers.missav_search not available yet")

        # Mock fetcher that returns pages
        # Page 1 has video 1 & 2, has next page
        # Page 2 has video 2 (duplicate) & 3, no next page
        def mock_fetcher(url):
            if "page=1" in url or "=" in url and "page" not in url: # assuming base query has page=1 or handled
                return '''
                <html>
                    <body>
                        <a href="https://missav.ai/vid-1">Vid 1</a>
                        <a href="https://missav.ai/vid-2-uncensored-leak">Vid 2</a>
                        <a href="/search?page=2">Next</a>
                    </body>
                </html>
                '''
            elif "page=2" in url:
                return '''
                <html>
                    <body>
                        <a href="https://missav.ai/vid-2-uncensored-leak">Vid 2 duplicate</a>
                        <a href="https://missav.ai/vid-3">Vid 3</a>
                    </body>
                </html>
                '''
            return "<html><body></body></html>"

        result = scrape_missav_search_urls(
            search_url="https://missav.ai/search/test?sort=views",
            fetcher=mock_fetcher,
            max_pages=5,
            only_uncensored_leak=True,
        )

        # Expected all_urls (deduplicated, in order):
        # ["https://missav.ai/vid-1", "https://missav.ai/vid-2-uncensored-leak", "https://missav.ai/vid-3"]
        # Expected filtered_urls (only uncensored-leak):
        # ["https://missav.ai/vid-2-uncensored-leak"]
        # Expected pages_fetched: 2

        self.assertEqual(result["pages_fetched"], 2)
        self.assertEqual(result["all_urls"], [
            "https://missav.ai/vid-1",
            "https://missav.ai/vid-2-uncensored-leak",
            "https://missav.ai/vid-3"
        ])
        self.assertEqual(result["filtered_urls"], [
            "https://missav.ai/vid-2-uncensored-leak"
        ])


if __name__ == "__main__":
    unittest.main()
