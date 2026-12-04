import json
import os
import unittest
from unittest.mock import patch

import google_search_discovery


class GoogleSearchDiscoveryTests(unittest.TestCase):
    @patch.dict(os.environ, {"GOOGLE_CSE_API_KEY": "", "GOOGLE_CSE_ID": ""}, clear=False)
    @patch("google_search_discovery.urllib.request.urlopen")
    def test_uses_google_news_rss_without_api_key(self, urlopen):
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return (b'<rss><channel><item><title>Official trailer</title>'
                        b'<link>https://example.com/watch</link>'
                        b'<description>News result</description></item></channel></rss>')
        urlopen.return_value = Response()
        result = google_search_discovery.search_google("sample anime", 5)
        self.assertEqual(result["provider"], "Google News RSS")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["results"][0]["title"], "Official trailer")
        self.assertFalse(result["results"][0]["download_authorized"])

    @patch.dict(os.environ, {"GOOGLE_CSE_API_KEY": "key", "GOOGLE_CSE_ID": "cx"})
    @patch("google_search_discovery.urllib.request.urlopen")
    def test_programmable_search_is_metadata_only(self, urlopen):
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return json.dumps({"items": [{"title": "Official page", "link": "https://example.com",
                                              "snippet": "Watch here"}]}).encode()
        urlopen.return_value = Response()
        result = google_search_discovery.search_google("sample", 3)
        self.assertEqual(result["provider"], "Google Programmable Search")
        self.assertFalse(result["results"][0]["download_authorized"])

    @patch("google_search_discovery.urllib.request.urlopen", side_effect=TimeoutError())
    def test_reports_unavailable_instead_of_failing_pipeline(self, _urlopen):
        result = google_search_discovery.search_google("sample")
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["results"], [])

    @patch.dict(os.environ, {"GOOGLE_CSE_API_KEY": "", "GOOGLE_CSE_ID": ""}, clear=False)
    @patch("google_search_discovery.urllib.request.urlopen")
    def test_rss_html_description_is_returned_as_plain_text(self, urlopen):
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self):
                return (b'<rss><channel><item><title>Anime</title>'
                        b'<link>https://example.com/watch</link>'
                        b'<description>&lt;a href="https://example.com"&gt;Watch&lt;/a&gt;&amp;nbsp;official trailer</description>'
                        b'</item></channel></rss>')
        urlopen.return_value = Response()
        result = google_search_discovery.search_google("sample anime", 5)
        snippet = result["results"][0]["snippet"]
        self.assertEqual(snippet, "Watch official trailer")
        self.assertNotIn("<a", snippet)

    @patch.dict(os.environ, {"TAVILY_API_KEY": "tv-key", "EXA_API_KEY": "",
                              "GOOGLE_CSE_API_KEY": "", "GOOGLE_CSE_ID": ""}, clear=False)
    @patch("google_search_discovery._json_request")
    def test_tavily_is_primary_when_configured(self, request):
        request.return_value = {"results": [{
            "title": "Official trailer", "url": "https://example.com/trailer",
            "content": "Official source page",
        }]}
        result = google_search_discovery.search_google("sample anime", 5)
        self.assertEqual(result["provider"], "Tavily Search")
        self.assertEqual(result["results"][0]["url"], "https://example.com/trailer")
        self.assertFalse(result["results"][0]["download_authorized"])
        self.assertEqual(request.call_args.args[0], "https://api.tavily.com/search")

    @patch.dict(os.environ, {"TAVILY_API_KEY": "tv-key", "EXA_API_KEY": "exa-key",
                              "GOOGLE_CSE_API_KEY": "", "GOOGLE_CSE_ID": ""}, clear=False)
    @patch("google_search_discovery._json_request")
    def test_exa_fallback_when_tavily_fails(self, request):
        request.side_effect = [
            TimeoutError(),
            {"results": [{"title": "Licensed archive record",
                          "url": "https://archive.example/item", "text": "Metadata only"}]},
        ]
        result = google_search_discovery.search_google("sample animation", 5)
        self.assertEqual(result["provider"], "Exa Search")
        self.assertEqual(result["results"][0]["url"], "https://archive.example/item")
        self.assertIn("Tavily Search: TimeoutError", result["fallback_errors"])
        self.assertFalse(result["results"][0]["download_authorized"])

    @patch.dict(os.environ, {"TAVILY_API_KEY": "", "EXA_API_KEY": "",
                              "GOOGLE_CSE_API_KEY": "", "GOOGLE_CSE_ID": ""}, clear=False)
    def test_empty_query_skips_all_providers(self):
        result = google_search_discovery.search_google("   ")
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["results"], [])


if __name__ == "__main__":
    unittest.main()
