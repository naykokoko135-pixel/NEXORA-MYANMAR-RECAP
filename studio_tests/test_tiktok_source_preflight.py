import unittest
from unittest.mock import patch

from studio.base import config, research
from studio.pipeline import validate_source


class TikTokSourcePreflightTests(unittest.TestCase):
    def _candidate(self):
        return {
            "title": "Example Film",
            "alt": "Example Film",
            "year": 2020,
            "country": "KR",
            "kind": "movie",
            "genres": [],
            "popularity": 1,
            "catalog": "TMDB",
            "url": "https://example.invalid/title",
            "hint": "film",
            "category": "International Movies",
        }

    @patch("studio.base.research.pageviews", return_value=10)
    @patch("studio.base.research.wiki_lookup")
    def test_tiktok_rejects_extras_when_plot_is_too_thin(self, wiki, _views):
        wiki.return_value = (
            "Example Film",
            "I" * 1400 + "\n== Plot ==\n" + "P" * 900 +
            "\n== Cast ==\n" + "C" * 2500,
        )
        self.assertIsNone(research.verify(self._candidate(), "tiktok"))

    @patch("studio.base.research.pageviews", return_value=10)
    @patch("studio.base.research.wiki_lookup")
    def test_tiktok_accepts_sufficient_plot_and_intro(self, wiki, _views):
        wiki.return_value = (
            "Example Film",
            "I" * 1250 + "\n== Plot ==\n" + "P" * 1300,
        )
        result = research.verify(self._candidate(), "tiktok")
        self.assertIsNotNone(result)
        self.assertEqual(len(result["plot"]), 1300)

    def test_donghua_accepts_verified_3d_animation_medium(self):
        src = {
            "category": "Donghua",
            "country": "CN",
            "genres": ["Animation"],
            "catalog": "AniList",
            "wiki_url": "https://en.wikipedia.org/wiki/Example",
            "plot": "P" * 1300,
            "intro": "I" * 1000,
            "video_analysis_ready": True,
            "visual_medium": "3d_animation",
        }
        checks = validate_source(src, "tiktok")
        medium_check = next(x for x in checks if x["name"] == "Donghua source medium")
        self.assertTrue(medium_check["ok"])

    def test_donghua_still_rejects_live_action_medium(self):
        src = {
            "category": "Donghua",
            "country": "CN",
            "genres": ["Animation"],
            "catalog": "AniList",
            "wiki_url": "https://en.wikipedia.org/wiki/Example",
            "plot": "P" * 1300,
            "intro": "I" * 1000,
            "video_analysis_ready": True,
            "visual_medium": "live_action",
        }
        checks = validate_source(src, "tiktok")
        medium_check = next(x for x in checks if x["name"] == "Donghua source medium")
        self.assertFalse(medium_check["ok"])

    def test_pipeline_source_gate_uses_plot_and_intro_for_tiktok_only(self):
        src = {
            "category": "International Movies",
            "country": "KR",
            "genres": [],
            "catalog": "TMDB",
            "wiki_url": "https://en.wikipedia.org/wiki/Example",
            "plot": "P" * 1000,
            "intro": "I" * 1500,
            "extras": {"cast": "C" * 3000},
        }
        checks = validate_source(src, "tiktok")
        source_check = next(x for x in checks if x["name"] == "enough factual source text")
        self.assertFalse(source_check["ok"])
        src["plot"] = "P" * 1300
        checks = validate_source(src, "tiktok")
        source_check = next(x for x in checks if x["name"] == "enough factual source text")
        self.assertTrue(source_check["ok"])


if __name__ == "__main__":
    unittest.main()
