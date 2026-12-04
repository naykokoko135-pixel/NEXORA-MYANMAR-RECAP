import unittest

from studio.video_recap import _valid_audio_time_range


class VerifiedSourceAudioTests(unittest.TestCase):
    def test_accepts_timestamped_utterance_within_source(self):
        self.assertTrue(_valid_audio_time_range(
            {"start": 1.2, "end": 3.8, "text": "Hello"}, 10.0
        ))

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


if __name__ == "__main__":
    unittest.main()
