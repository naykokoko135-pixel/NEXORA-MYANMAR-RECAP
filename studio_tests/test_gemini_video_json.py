"""Gemini full-video response parsing regression tests."""
import json
import unittest

from studio.video_recap import _parse_gemini_video_analysis


class GeminiVideoJsonTests(unittest.TestCase):
    def _payload(self, text, finish="STOP"):
        return {"candidates": [{
            "finishReason": finish,
            "content": {"parts": [{"text": text}]},
        }]}

    def test_parses_structured_scene_response(self):
        doc = {"title_match": "yes", "scenes": [{"start": i, "end": i + 1} for i in range(5)]}
        parsed = _parse_gemini_video_analysis(self._payload(json.dumps(doc)))
        self.assertEqual(len(parsed["scenes"]), 5)

    def test_parses_json_markdown_fence(self):
        doc = {"scenes": [{"start": i, "end": i + 1} for i in range(5)]}
        parsed = _parse_gemini_video_analysis(self._payload("```json\n" + json.dumps(doc) + "\n```"))
        self.assertEqual(len(parsed["scenes"]), 5)

    def test_rejects_truncated_json(self):
        with self.assertRaises(json.JSONDecodeError):
            _parse_gemini_video_analysis(self._payload('{"scenes":[{"start":0}'))

    def test_rejects_too_few_scenes(self):
        with self.assertRaisesRegex(ValueError, "fewer than five"):
            _parse_gemini_video_analysis(self._payload(json.dumps({"scenes": [{"start": 0}]})))

    def test_rejects_empty_candidate(self):
        with self.assertRaisesRegex(ValueError, "no candidate"):
            _parse_gemini_video_analysis({"candidates": []})


if __name__ == "__main__":
    unittest.main()
