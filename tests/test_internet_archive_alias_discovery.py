import unittest
import urllib.parse
from unittest.mock import patch

import internet_archive_video_finder as finder


class InternetArchiveAliasDiscoveryTests(unittest.TestCase):
    def test_verified_alternate_title_finds_matching_public_domain_video(self):
        metadata = {
            "metadata": {
                "title": "Alias Title",
                "mediatype": "movies",
                "licenseurl": "https://creativecommons.org/publicdomain/zero/1.0/",
                "creator": "Public Domain Archive",
                "runtime": "00:30:00",
                "collection": ["prelinger"],
            },
            "files": [{
                "name": "feature.mp4",
                "format": "MPEG4",
                "source": "original",
                "size": "1200000",
                "length": "1800",
            }],
        }

        def fake_request(url, limit=4_000_000):
            if url.startswith(finder.SEARCH_URL):
                query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("q", [""])[0]
                if 'title:"Alias Title"' in query:
                    return {"response": {"docs": [{"identifier": "alias-feature", "title": "Alias Title"}]}}
                return {"response": {"docs": []}}
            if url == finder.METADATA_URL + "alias-feature":
                return metadata
            raise AssertionError(url)

        with patch.object(finder, "_request_json", side_effect=fake_request):
            results = finder.search_internet_archive_licensed_video(
                "Catalog Title", 6, alternate_titles=["Alias Title"]
            )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "Alias Title")
        self.assertTrue(results[0]["download_enabled"])
        self.assertEqual(results[0]["license"], "CC0")


if __name__ == "__main__":
    unittest.main()
