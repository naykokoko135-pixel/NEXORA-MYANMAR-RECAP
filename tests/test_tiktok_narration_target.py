import unittest

from studio.base.script import effective_target_minutes


class TikTokNarrationTargetTests(unittest.TestCase):
    def test_tiktok_uses_generation_buffer_without_changing_publish_limit(self):
        self.assertEqual(effective_target_minutes("tiktok", 5), 6.5)
        self.assertEqual(effective_target_minutes("tiktok", 6.8), 6.75)

    def test_other_platform_targets_are_unchanged(self):
        self.assertEqual(effective_target_minutes("youtube", 25), 25)
        self.assertEqual(effective_target_minutes("facebook", 25), 25)

    def test_tiktok_buffer_does_not_exceed_maximum(self):
        self.assertLess(effective_target_minutes("tiktok", 20), 7)


if __name__ == "__main__":
    unittest.main()
