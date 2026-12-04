import unittest

from studio.video_recap import (
    VideoSourceError,
    _valid_audio_time_range,
    _verified_audio_utterances,
)


class VerifiedSourceAudioTests(unittest.TestCase):
    def test_accepts_timestamped_utterance_within_source(self):
        row = {"start": 1.2, "end": 3.8, "text": "Hello"}
        self.assertTrue(_valid_audio_time_range(row, 10.0))
        self.assertEqual(_verified_audio_utterances(
            {"duration": 10.0, "has_audio": True}, [row], "", "speech_present"
        ), [row])

    def test_rejects_malformed_or_out_of_bounds_timestamps(self):
        for row in (
            None,
            {"start": "bad", "end": 2},
            {"start": 3, "end": 2},
            {"start": -1, "end": 1},
            {"start": 10, "end": 11},
            {"start": float("nan"), "end": 2},
            {"start": 1, "end": float("inf")},
        ):
            with self.subTest(row=row):
                self.assertFalse(_valid_audio_time_range(row, 10.0))

    def test_blocks_missing_transcript_unless_no_speech_is_confirmed(self):
        meta = {"duration": 10.0, "has_audio": True}
        with self.assertRaises(VideoSourceError):
            _verified_audio_utterances(meta, [], "music and effects", "uncertain")
        self.assertEqual(
            _verified_audio_utterances(meta, [], "No intelligible speech; music only.", "uncertain"),
            [],
        )
        self.assertEqual(
            _verified_audio_utterances(meta, [], "mock analysis", "uncertain", mock=True),
            [],
        )

    def test_silent_video_does_not_require_audio_transcript(self):
        self.assertEqual(
            _verified_audio_utterances({"duration": 10.0, "has_audio": False}, [], "", "uncertain"),
            [],
        )


if __name__ == "__main__":
    unittest.main()
