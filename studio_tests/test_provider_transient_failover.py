import unittest
from unittest.mock import patch

from studio import providers


class ProviderTransientFailoverTests(unittest.TestCase):
    def test_gemini_503_immediately_falls_back_to_openai(self):
        cfg = {
            "primary": "gemini",
            "fallback": True,
            "models": {"gemini": "gemini-3.8-flash", "openai": "gpt-4.1-mini"},
        }
        calls = []

        def fake_call(provider, prompt, system, json_mode, model):
            calls.append(provider)
            if provider == "gemini":
                raise providers.ProviderError(
                    "gemini", "server", "HTTP 503 service unavailable",
                    status=503, text="service unavailable"
                )
            return "Burmese recap section"

        with patch.object(providers, "_call", side_effect=fake_call), \
             patch.object(providers.quota, "get_pause", return_value=None), \
             patch.object(providers, "_record"), \
             patch.object(providers.quota, "record"), \
             patch.object(providers.store, "clear_alert"), \
             patch.object(providers.time, "sleep") as sleep:
            result = providers._complete_live(
                "prompt", "system", True, cfg, ["gemini", "openai"], 2, "script"
            )

        self.assertEqual(result, "Burmese recap section")
        self.assertEqual(calls, ["gemini", "openai"])
        sleep.assert_not_called()
        self.assertEqual(providers.last_provider(), "openai")

    def test_single_provider_503_is_reported_without_three_repeated_calls(self):
        cfg = {
            "primary": "gemini",
            "fallback": False,
            "models": {"gemini": "gemini-3.8-flash", "openai": "gpt-4.1-mini"},
        }
        calls = []

        def fake_call(provider, prompt, system, json_mode, model):
            calls.append(provider)
            raise providers.ProviderError(
                provider, "server", "HTTP 503 service unavailable",
                status=503, text="service unavailable"
            )

        with patch.object(providers, "_call", side_effect=fake_call), \
             patch.object(providers.quota, "get_pause", return_value=None), \
             patch.object(providers, "_record"), \
             patch.object(providers.quota, "record"), \
             patch.object(providers.time, "sleep") as sleep:
            with self.assertRaises(providers.ProviderError):
                providers._complete_live(
                    "prompt", "system", True, cfg, ["gemini"], 2, "script"
                )

        self.assertEqual(calls, ["gemini"])
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
