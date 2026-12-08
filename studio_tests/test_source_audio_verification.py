"""Regression tests for source-audio verification before recap generation."""
import os
import unittest
from unittest.mock import patch

from studio.providers import QuotaPause
from studio.video_recap import VideoSourceError, _analyse_entire_video, _verified_audio_utterances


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


    def test_full_video_analysis_rotates_to_second_gemini_key_after_quota(self):
        with (
            patch.dict(os.environ, {"NEXORA_AI_MOCK": "0"}, clear=False),
            patch("studio.providers._provider_keys", return_value=["key-one", "key-two"]),
            patch(
                "studio.video_recap._analyse_entire_video_with_key",
                side_effect=[QuotaPause(9999999999, "first key quota"), ({"scenes": [1]}, "file-two")],
            ) as run,
        ):
            result = _analyse_entire_video("source.mp4", "Test", {"duration": 60})
        self.assertEqual(result, ({"scenes": [1]}, "file-two"))
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[3], "key-one")
        self.assertFalse(run.call_args_list[0].kwargs["ignore_quota_pause"])
        self.assertEqual(run.call_args_list[1].args[3], "key-two")
        self.assertTrue(run.call_args_list[1].kwargs["ignore_quota_pause"])

    def test_full_video_analysis_tries_next_key_after_auth_failure(self):
        with (
            patch.dict(os.environ, {"NEXORA_AI_MOCK": "0"}, clear=False),
            patch("studio.providers._provider_keys", return_value=["expired-key", "working-key"]),
            patch(
                "studio.video_recap._analyse_entire_video_with_key",
                side_effect=[VideoSourceError("HTTP 403 forbidden"), ({"scenes": [1]}, "file-ok")],
            ) as run,
        ):
            result = _analyse_entire_video("source.mp4", "Test", {"duration": 60})
        self.assertEqual(result, ({"scenes": [1]}, "file-ok"))
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[1].args[3], "working-key")

if __name__ == "__main__":
    unittest.main()
