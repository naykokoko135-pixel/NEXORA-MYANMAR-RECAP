import unittest
from unittest.mock import patch
from multi_provider_script_fallback import generate_multi_provider_fallback

class MultiProviderFallbackTests(unittest.TestCase):
    def test_skips_openai_and_gemini_after_they_already_failed(self):
        script = "မြန်မာဇာတ်လမ်းအကျဉ်း " * 300
        with patch("studio.providers.complete", return_value=script) as complete:
            result = generate_multi_provider_fallback("Title", "Verified plot notes " * 10, "tiktok", "1-3")
        self.assertEqual(result, script.strip())
        self.assertEqual(complete.call_args.kwargs["exclude_providers"], {"openai", "gemini"})
        self.assertTrue(complete.call_args.kwargs["force_fallback"])

    def test_rejects_short_or_non_myanmar_output(self):
        with patch("studio.providers.complete", return_value="too short"):
            with self.assertRaises(Exception):
                generate_multi_provider_fallback("Title", "Verified plot notes " * 10, "tiktok", "1-3")

if __name__ == "__main__":
    unittest.main()
