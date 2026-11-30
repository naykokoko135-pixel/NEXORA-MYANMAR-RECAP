import unittest

from studio.base import config
from studio import settings


class ProductionPlatformDefaultsTests(unittest.TestCase):
    def test_long_form_platforms_are_fixed_at_25_minutes(self):
        for platform in ("youtube", "facebook"):
            self.assertEqual(config.PLATFORMS[platform]["min"], 25)
            self.assertEqual(config.PLATFORMS[platform]["max"], 25)
            self.assertEqual(config.PLATFORMS[platform]["target"], 25)
            self.assertEqual(config.PLATFORMS[platform]["w"], 1280)
            self.assertEqual(config.PLATFORMS[platform]["h"], 720)

    def test_tiktok_remains_a_4_to_7_minute_vertical_cut(self):
        self.assertEqual(config.PLATFORMS["tiktok"]["min"], 4)
        self.assertEqual(config.PLATFORMS["tiktok"]["max"], 7)
        self.assertEqual(config.PLATFORMS["tiktok"]["target"], 5)
        self.assertEqual(config.PLATFORMS["tiktok"]["w"], 720)
        self.assertEqual(config.PLATFORMS["tiktok"]["h"], 1280)

    def test_studio_validation_uses_the_same_platform_limits(self):
        youtube = settings.platform_defaults("youtube")
        facebook = settings.platform_defaults("facebook")
        tiktok = settings.platform_defaults("tiktok")
        self.assertEqual(youtube["target_min"], 25)
        self.assertEqual(facebook["target_min"], 25)
        self.assertEqual(tiktok["target_min"], 5)
        with self.assertRaises(ValueError):
            settings.validate_platform_config("youtube", {"target_min": 49})
        with self.assertRaises(ValueError):
            settings.validate_platform_config("facebook", {"target_min": 46})
        with self.assertRaises(ValueError):
            settings.validate_platform_config("tiktok", {"target_min": 8})


if __name__ == "__main__":
    unittest.main()
