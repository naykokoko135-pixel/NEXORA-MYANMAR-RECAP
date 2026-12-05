"""Regression tests for source-audio verification before recap generation."""
import unittest

from studio.video_recap import VideoSourceError, _verified_audio_utterances


class SourceAudioVerificationTests(unittest.TestCase):
    def setUp(self):
        self.meta = {"duration": 90.0, "has_audio": True}

    def test_accepts_timestamped_original_dialogue(self):
        transcript = [{
            "start": 2.0, "end": 4.5, "speaker": "unknown",
            "language": "Japanese", "text": "いただきます",
            "kind": "character_dialogue", "confidence": "high",
        }]
        rows = _verified_audio_utterances(
            self.meta, transcript, "Japanese dialogue is audible.",
            "speech_present",
        )
        self.assertEqual(rows, transcript)

    def test_rejects_missing_transcript_when_speech_status_is_uncertain(self):
        with self.assertRaisesRegex(VideoSourceError, "Original audio verification incomplete"):
            _verified_audio_utterances(
                self.meta, [], "Audio could not be understood.", "uncertain",
            )

    def test_accepts_explicit_no_intelligible_speech_finding(self):
        rows = _verified_audio_utterances(
            self.meta, [], "Only instrumental music and sound effects.",
            "no_intelligible_speech",
        )
        self.assertEqual(rows, [])

    def test_rejects_out_of_range_dialogue_timestamps(self):
        transcript = [{
            "start": 88.0, "end": 94.0, "speaker": "unknown",
            "language": "unknown", "text": "unverified words",
        }]
        with self.assertRaisesRegex(VideoSourceError, "Original audio verification incomplete"):
            _verified_audio_utterances(
                self.meta, transcript, "Speech uncertain.", "uncertain",
            )

    def test_mock_analysis_is_not_blocked_by_real_audio_gate(self):
        rows = _verified_audio_utterances(
            self.meta, [], "mock analysis", "uncertain", mock=True,
        )
        self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main()
