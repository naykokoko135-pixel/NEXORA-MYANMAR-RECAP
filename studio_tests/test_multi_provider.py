"""Unified AI provider manager: request shapes, fallback order, quota pauses, history, secret redaction. All HTTP is mocked."""
import json
import time
import unittest
from unittest import mock

from studio import providers, quota, settings
from studio.base import config
from studio_tests.test_engine import clean_db

KEYS = {"GEMINI_API_KEY": "gem-SECRET-1", "GROQ_API_KEY": "groq-SECRET-2", "CLOUDFLARE_API_TOKEN": "cf-SECRET-3", "CLOUDFLARE_ACCOUNT_ID": "acct123",
        "OPENROUTER_API_KEY": "or-SECRET-4", "DEEPSEEK_API_KEY": "ds-SECRET-5", "COHERE_API_KEY": "co-SECRET-6"}


def r(status, body=None, text=None, headers=None):
    m = mock.Mock(status_code=status, headers=headers or {})
    m.text = text if text is not None else json.dumps(body or {})
    m.json.return_value = body or {}
    return m


CHAT_OK = {"choices": [{"message": {"content": "hello"}}]}
GEM_OK = {"steps": [{"type": "model_output", "content": [{"type": "text", "text": "hello"}]}]}


class Base(unittest.TestCase):
    def setUp(self):
        clean_db()
        self.env = mock.patch.dict("os.environ", KEYS)
        self.env.start()
        self.d = mock.patch.object(config, "LLM_DELAY", 0)
        self.d.start()
        self.sl = mock.patch.object(providers.time, "sleep")
        self.sl.start()

    def tearDown(self):
        mock.patch.stopall()


class CatalogTests(Base):
    def test_gemini_four_key_slots_are_loaded_and_deduplicated(self):
        env = {
            "GEMINI_API_KEY_1": "account-a-key",
            "GEMINI_API_KEY_2": "account-b-key",
            "GEMINI_API_KEY_3": "account-c-key",
            "GEMINI_API_KEY": "account-d-key",
        }
        with mock.patch.dict("os.environ", env, clear=True), mock.patch.object(config, "GEMINI_KEY", ""):
            self.assertEqual(
                providers._provider_keys("gemini"),
                ["account-a-key", "account-b-key", "account-c-key", "account-d-key"],
            )
            self.assertEqual(providers.key_status("gemini")["configured_slots"], 4)

    def test_duplicate_gemini_slots_are_used_only_once(self):
        env = {
            "GEMINI_API_KEY_1": "same-key",
            "GEMINI_API_KEY_2": "same-key",
            "GEMINI_API_KEY_3": "third-key",
            "GEMINI_API_KEY": "same-key",
        }
        with mock.patch.dict("os.environ", env, clear=True), mock.patch.object(config, "GEMINI_KEY", ""):
            self.assertEqual(providers._provider_keys("gemini"), ["same-key", "third-key"])

    def test_all_six_requested_providers_exist_and_need_keys(self):
        for p in ("gemini", "groq", "cloudflare", "openrouter", "deepseek", "cohere"):
            self.assertIn(p, providers.CATALOG)
        with mock.patch.dict("os.environ", {"CLOUDFLARE_ACCOUNT_ID": ""}):
            self.assertFalse(providers.configured("cloudflare"))  # token alone is not enough
        self.assertTrue(providers.configured("groq"))

    def test_request_shapes(self):
        cases = {"groq": ("api.groq.com/openai/v1/chat/completions", CHAT_OK), "openrouter": ("openrouter.ai/api/v1/chat/completions", CHAT_OK),
                 "deepseek": ("api.deepseek.com/chat/completions", CHAT_OK),
                 "cloudflare": ("api.cloudflare.com/client/v4/accounts/acct123/ai/run/", {"result": {"response": "hello"}}),
                 "cohere": ("api.cohere.com/v2/chat", {"message": {"content": [{"type": "text", "text": "hello"}]}})}
        for prov, (frag, body) in cases.items():
            with mock.patch.object(providers.requests, "post", return_value=r(200, body)) as post:
                out = providers._call(prov, "hi", "sys", False, settings.ai_settings()["models"][prov])
            self.assertEqual(out, "hello", prov)
            url = post.call_args[0][0]
            self.assertIn(frag, url)
            self.assertIn("Bearer", post.call_args.kwargs["headers"]["Authorization"])


class FallbackTests(Base):
    def order(self, *ids):  # make `ids` the only configured providers, in that priority
        for p in providers.CATALOG:
            if p not in ids:
                for e in providers.CATALOG[p]["env"]:
                    mock.patch.dict("os.environ", {e: ""}).start()
        settings.update_ai({"primary": ids[0]})

    def test_gemini_quota_on_one_account_rotates_to_next_account_key(self):
        env = {
            "GEMINI_API_KEY_1": "account-a-key",
            "GEMINI_API_KEY_2": "account-b-key",
            "GEMINI_API_KEY_3": "account-c-key",
            "GEMINI_API_KEY": "account-d-key",
        }
        calls = []
        def call(provider, prompt, system, json_mode, model, api_key=None):
            calls.append(api_key)
            if api_key == "account-a-key":
                raise providers.ProviderError("gemini", "quota", "quota", status=429)
            return "success"
        with mock.patch.dict("os.environ", env, clear=True), mock.patch.object(config, "GEMINI_KEY", ""), mock.patch.object(providers, "_call", side_effect=call):
            out = providers._call_with_key_rotation("gemini", "p", "", False, "model")
        self.assertEqual(out, "success")
        self.assertEqual(calls, ["account-a-key", "account-b-key"])

    def test_falls_through_http_errors_to_the_first_working_provider(self):
        self.order("gemini", "groq", "deepseek")
        seq = {"generativelanguage": r(500, text="boom"), "groq": r(401, text="bad key"), "deepseek": r(200, CHAT_OK)}

        def post(url, **kw):
            return next(v for k, v in seq.items() if k in url)
        with mock.patch.object(providers.requests, "post", side_effect=post):
            self.assertEqual(providers.complete("p", "", False, retries=0), "hello")
        ev = providers.history(20)
        self.assertTrue(any(e["event"] == "fallback" and e["to_provider"] == "deepseek" for e in ev))
        self.assertEqual({e["provider"] for e in ev if e["event"] == "error"}, {"gemini", "groq"})

    def test_quota_429_pauses_that_provider_and_next_request_skips_it(self):
        self.order("gemini", "groq")
        calls = []

        def post(url, **kw):
            calls.append("gem" if "generativelanguage" in url else "groq")
            return r(429, text="limit: 20 requests per day. Please retry in 5h") if "generativelanguage" in url else r(200, CHAT_OK)
        with mock.patch.object(providers.requests, "post", side_effect=post):
            providers.complete("a", "", False)
            providers.complete("b", "", False)
        self.assertEqual(calls, ["gem", "groq", "groq"])  # second request never touched the paused provider
        self.assertTrue(quota.get_pause("gemini"))
        o = providers.overview()
        g = next(p for p in o["providers"] if p["id"] == "gemini")
        self.assertIsNotNone(g["paused_until"])
        self.assertGreaterEqual(g["errors_24h"], 1)

    def test_all_providers_limited_raises_quota_pause_without_sending(self):
        self.order("gemini", "groq")
        with mock.patch.object(providers.requests, "post", return_value=r(429, text="limit: 20 requests per day. Please retry in 2h")):
            with self.assertRaises(providers.QuotaPause):
                providers.complete("a", "", False)
        with mock.patch.object(providers.requests, "post") as post:
            with self.assertRaises(providers.QuotaPause):
                providers.complete("b", "", False)
        self.assertFalse(post.called)

    def test_no_keys_is_a_clear_error(self):
        for p in providers.CATALOG:
            for e in providers.CATALOG[p]["env"]:
                mock.patch.dict("os.environ", {e: ""}).start()
        with mock.patch.object(config, "GEMINI_KEY", ""), self.assertRaises(providers.ProviderError) as cm:
            providers.complete("a", "", False)
        self.assertEqual(cm.exception.kind, "not_configured")

    def test_priority_follows_settings_and_fallback_can_be_disabled(self):
        settings.update_ai({"primary": "cohere", "fallback": False})
        self.assertEqual(settings.ai_settings()["order"][0], "cohere")
        with mock.patch.object(providers.requests, "post", return_value=r(500, text="x")) as post:
            with self.assertRaises(providers.ProviderError):
                providers.complete("a", "", False, retries=0)
        self.assertEqual(post.call_count, 1)  # only the primary was tried

    def test_secrets_never_reach_history_overview_or_errors(self):
        self.order("groq", "gemini")
        leaky = "upstream said key groq-SECRET-2 and gem-SECRET-1 invalid"
        with mock.patch.object(providers.requests, "post", return_value=r(500, text=leaky)):
            with self.assertRaises(providers.ProviderError) as cm:
                providers.complete("a", "", False, retries=0)
        blob = json.dumps(providers.overview(), default=str) + str(cm.exception) + json.dumps(providers.stats())
        for v in KEYS.values():
            if len(v) > 6:
                self.assertNotIn(v, blob)

    def test_retired_groq_and_openrouter_models_are_migrated(self):
        settings.update_ai({"models": {
            "groq": "llama-3.3-70b-versatile",
            "openrouter": "meta-llama/llama-3.3-70b-instruct:free",
        }})
        cfg = settings.ai_settings()
        self.assertEqual(cfg["models"]["groq"], "openai/gpt-oss-120b")
        self.assertEqual(cfg["models"]["openrouter"], "openrouter/free")
        saved = settings.ai_settings()
        self.assertEqual(saved["models"]["groq"], "openai/gpt-oss-120b")
        self.assertEqual(saved["models"]["openrouter"], "openrouter/free")

    def test_settings_validation(self):
        with self.assertRaises(ValueError):
            settings.update_ai({"primary": "nope"})
        settings.update_ai({"models": {"cloudflare": "@cf/meta/llama-3.1-8b-instruct"}})
        with self.assertRaises(ValueError):
            settings.update_ai({"models": {"groq": "bad model; rm"}})


if __name__ == "__main__":
    unittest.main()
