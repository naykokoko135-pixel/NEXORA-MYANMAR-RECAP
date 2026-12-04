import unittest

from studio.base.script import _format_audio_transcript


class AudioTranscriptContextTests(unittest.TestCase):
    def test_formats_valid_timestamped_dialogue(self):
        result = _format_audio_transcript([
            {"start": 1.25, "end": 3.8, "speaker": "Young man", "language": "English",
             "text": "You dare disturb my peace?", "confidence": "high"}
        ])
        self.assertIn("[1.2-3.8s] Young man (English)", result)
        self.assertIn("You dare disturb my peace?", result)
        self.assertIn("confidence: high", result)

    def test_skips_malformed_rows_without_crashing(self):
        result = _format_audio_transcript([
            None,
            {"start": "not-a-time", "end": 2, "text": "bad timestamp"},
            {"start": 4, "end": 2, "text": "reversed"},
            {"start": float("nan"), "end": 5, "text": "nan"},
            {"start": 1, "end": 2, "text": ""},
            {"start": 0.5, "end": 1.5, "text": "valid line"},
        ])
        self.assertEqual(len(result.splitlines()), 1)
        self.assertIn("valid line", result)

    def test_rejects_non_list_and_caps_context(self):
        self.assertEqual(_format_audio_transcript({"text": "not a list"}), "")
        result = _format_audio_transcript(
            [{"start": 0, "end": 1, "text": "x" * 1000}], max_chars=100
        )
        self.assertLessEqual(len(result), 100)


if __name__ == "__main__":
    unittest.main()
