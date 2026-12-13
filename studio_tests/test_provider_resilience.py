"""Provider resilience matrix. EVERY test here is MOCK-tested: requests.post is patched, no real API is contacted and no quota is used.

Covers: missing/blank/malformed keys, 401/403/404/429/503, timeout, network failure, malformed JSON, empty response, all-provider failure,
fallback + cooldown, circuit-breaker recovery on key/model change, bounded jittered backoff and secret-leak checks.
"""
import json
import time
import unittest
from unittest import mock

import requests

from studio import db, providers, quota, resilience, settings
from studio.base import config
from studio_tests.test_engine import clean_db

SECRET_G = "AIzaSyGEMINI-super-secret-0001"
SECRET_Q = "gsk_GROQ_super_secret_0002"
CHAT_OK = {"choices": [{"message": {"content": "hello"}}]}
GEM_OK = {"steps": [{"type": "model_output", "content": [{"type": "text", "text": "hi from gemini"}]}]}


def resp(status, body=None, text=None, headers=None, json_error=False):
    m = mock.Mock(status_code=status, headers=headers or {})
    m.text = text if text is not None else json.dumps(body if body is not None else {})
    if json_error:
        m.json.side_effect = ValueError("Expecting value")
    else:
        m.json.return_value = body if body is not None else {}
    return m


class Net:
    """Scripted fake network: per-host queue of responses/exceptions; records every call."""

    def __init__(self, **by_host):
        self.script = {k: list(v) for k, v in by_host.items()}
        self.calls = []

    def __call__(self, url, headers=None, json=None, timeout=None, **kw):
        host = next((h for h in self.script if h in url), None)
        self.calls.append((host, url, dict(headers or {})))
        assert host, f"unexpected URL {url}"
        q = self.script[host]
        item = q.pop(0) if len(q) > 1 else q[0]
        if isinstance(item, BaseException):
            raise item
        return item

    def count(self, host):
        return sum(1 for c in self.calls if c[0] == host)


class Base(unittest.TestCase):
    def setUp(self):
        clean_db()
        resilience.reset()
        self.env = mock.patch.dict("os.environ", {"GEMINI_API_KEY": SECRET_G, "GROQ_API_KEY": SECRET_Q})
        self.env.start()
        mock.patch.object(config, "LLM_DELAY", 0).start()
        self.sleeps = []
        mock.patch.object(resilience, "sleep", side_effect=self.sleeps.append).start()
        mock.patch.object(providers.time, "sleep").start()

    def tearDown(self):
        mock.patch.stopall()

    def run_complete(self, net, **kw):
        with mock.patch.object(providers.requests, "post", side_effect=net):
            return providers.complete("write", "sys", json_mode=False, **kw)


class KeyHygieneTests(Base):
    def test_missing_key_means_no_request_and_clear_error(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            net = Net(**{"generativelanguage": [resp(200, GEM_OK)]})
            with self.assertRaises(providers.ProviderError) as cm:
                self.run_complete(net)
        self.assertEqual(cm.exception.kind, "not_configured")
        self.assertEqual(net.calls, [])

    def test_blank_and_placeholder_keys_are_reported_without_values(self):
        with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "   ", "GROQ_API_KEY": "your_api_key"}):
            self.assertFalse(providers.configured("gemini"))
            self.assertEqual(providers.key_status("gemini")["state"], "empty")
            gs = providers.key_status("groq")
            self.assertEqual(gs["state"], "malformed")
            self.assertIn("looks like a placeholder", gs["variables"]["GROQ_API_KEY"]["issues"])
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(providers.key_status("groq")["state"], "missing")

    def test_key_with_newline_and_quotes_is_cleaned_before_use(self):
        with mock.patch.dict("os.environ", {"GROQ_API_KEY": f'  "{SECRET_Q}"\n', "GEMINI_API_KEY": ""}):
            settings.update_ai({"primary": "groq", "fallback": False})
            net = Net(**{"groq.com": [resp(200, CHAT_OK)]})
            self.assertEqual(self.run_complete(net), "hello")
            self.assertEqual(net.calls[0][2]["Authorization"], f"Bearer {SECRET_Q}")

    def test_control_characters_in_key_do_not_crash_and_open_auth_breaker(self):
        bad = mock.Mock(side_effect=requests.exceptions.InvalidHeader("Invalid return character or leading space in header"))
        with mock.patch.dict("os.environ", {"GROQ_API_KEY": "abc\x01defghijk", "GEMINI_API_KEY": ""}):
            settings.update_ai({"primary": "groq", "fallback": False})
            with mock.patch.object(providers.requests, "post", bad):
                with self.assertRaises(providers.ProviderError) as cm:
                    providers.complete("x", json_mode=False)
        self.assertEqual(cm.exception.kind, "auth")
        self.assertEqual(bad.call_count, 1)

    def test_key_status_never_contains_secret_or_length(self):
        blob = json.dumps(providers.overview())
        for secret in (SECRET_G, SECRET_Q):
            self.assertNotIn(secret, blob)
        self.assertEqual(providers.key_status("gemini")["variables"]["GEMINI_API_KEY"]["state"], "present")


class HttpErrorTests(Base):
    def setUp(self):
        super().setUp()
        settings.update_ai({"primary": "gemini", "fallback": True})

    def test_401_invalid_key_falls_back_and_is_not_retried_on_next_call(self):
        net = Net(**{"generativelanguage": [resp(401, text="API key not valid")], "groq.com": [resp(200, CHAT_OK)]})
        self.assertEqual(self.run_complete(net), "hello")
        self.assertEqual(net.count("generativelanguage"), 1)          # no retry of a rejected key
        self.assertEqual(providers.complete.__name__, "complete")
        self.assertIsNotNone(resilience.state("gemini", providers.key_fingerprint("gemini")))
        net2 = Net(**{"generativelanguage": [resp(200, GEM_OK)], "groq.com": [resp(200, CHAT_OK)]})
        self.assertEqual(self.run_complete(net2, purpose="again"), "hello")
        self.assertEqual(net2.count("generativelanguage"), 0)         # breaker: skipped without a request

    def test_403_permission_denied_is_auth_class(self):
        net = Net(**{"generativelanguage": [resp(403, text="PERMISSION_DENIED")], "groq.com": [resp(200, CHAT_OK)]})
        self.assertEqual(self.run_complete(net), "hello")
        self.assertEqual(resilience.state("gemini")["kind"], "auth")

    def test_404_model_missing_breaker_is_per_model(self):
        net = Net(**{"generativelanguage": [resp(404, text="models/foo is not found")], "groq.com": [resp(200, CHAT_OK)]})
        self.assertEqual(self.run_complete(net), "hello")
        model = settings.ai_settings()["models"]["gemini"]
        self.assertEqual(resilience.state("gemini", providers.key_fingerprint("gemini"), model)["kind"], "model_missing")
        settings.update_ai({"models": {"gemini": "another-model-id"}})   # operator fixes the model id -> allowed again
        self.assertTrue(resilience.allow("gemini", providers.key_fingerprint("gemini"), "another-model-id"))

    def test_replacing_a_rejected_key_closes_the_breaker(self):
        self.run_complete(Net(**{"generativelanguage": [resp(401, text="bad")], "groq.com": [resp(200, CHAT_OK)]}))
        self.assertFalse(resilience.allow("gemini", providers.key_fingerprint("gemini")))
        with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "AIzaSyNEW-replacement-key-0003"}):
            net = Net(**{"generativelanguage": [resp(200, GEM_OK)]})
            self.assertEqual(self.run_complete(net), "hi from gemini")
            self.assertEqual(net.count("generativelanguage"), 1)

    def test_auth_breaker_expires_after_cooldown(self):
        self.run_complete(Net(**{"generativelanguage": [resp(401, text="bad")], "groq.com": [resp(200, CHAT_OK)]}))
        with mock.patch.object(resilience.time, "time", return_value=time.time() + resilience.AUTH_COOLDOWN_S + 5):
            self.assertTrue(resilience.allow("gemini", providers.key_fingerprint("gemini")))

    def test_429_pauses_provider_and_serves_from_fallback_without_repeating(self):
        net = Net(**{"generativelanguage": [resp(429, text="Quota exceeded: limit: 20 requests per day. Please retry in 5h")], "groq.com": [resp(200, CHAT_OK)]})
        self.assertEqual(self.run_complete(net), "hello")
        self.assertEqual(net.count("generativelanguage"), 1)
        net2 = Net(**{"generativelanguage": [resp(200, GEM_OK)], "groq.com": [resp(200, CHAT_OK)]})
        self.run_complete(net2, purpose="x")
        self.assertEqual(net2.count("generativelanguage"), 0)

    def test_429_on_every_provider_raises_quota_pause_without_new_requests(self):
        net = Net(**{"generativelanguage": [resp(429, text="requests per day limit")], "groq.com": [resp(429, text="requests per day limit")]})
        with self.assertRaises(providers.QuotaPause):
            self.run_complete(net)
        n = len(net.calls)
        with self.assertRaises(providers.QuotaPause):
            self.run_complete(net, purpose="y")
        self.assertEqual(len(net.calls), n)

    def test_503_is_retried_with_bounded_jittered_backoff_then_falls_back(self):
        net = Net(**{"generativelanguage": [resp(503, text="overloaded", headers={"Retry-After": "2"})], "groq.com": [resp(200, CHAT_OK)]})
        self.assertEqual(self.run_complete(net, retries=2), "hello")
        self.assertEqual(net.count("generativelanguage"), 3)           # 1 try + 2 bounded retries
        self.assertEqual(len(self.sleeps), 2)
        self.assertTrue(all(0 < s <= resilience.BACKOFF_CAP_S for s in self.sleeps))
        self.assertTrue(all(s >= 2.0 for s in self.sleeps), "Retry-After must act as a floor")

    def test_repeated_503_opens_transient_breaker_then_fails_fast(self):
        net = Net(**{"generativelanguage": [resp(503, text="down")], "groq.com": [resp(503, text="down")]})
        with self.assertRaises(providers.ProviderError):
            self.run_complete(net, retries=1)
        with self.assertRaises(providers.ProviderError):
            self.run_complete(net, retries=1, purpose="b")
        n = len(net.calls)
        with self.assertRaises(providers.ProviderError) as cm:
            self.run_complete(net, retries=1, purpose="c")
        self.assertEqual(len(net.calls), n, "open breakers must not send requests")
        self.assertIn("circuit breakers", str(cm.exception))

    def test_transient_breaker_for_one_model_does_not_block_gemini_model_fallback(self):
        fp = providers.key_fingerprint("gemini")
        for _ in range(resilience.TRANSIENT_THRESHOLD):
            opened = resilience.record_failure(
                "gemini", "server", status=503, key_fp=fp,
                model="gemini-3.8-flash", detail="model overloaded",
            )
        self.assertIsNotNone(opened)
        self.assertEqual(
            resilience.state("gemini", fp, "gemini-3.8-flash")["kind"], "server"
        )
        self.assertIsNone(
            resilience.state("gemini", fp, "gemini-3.7-flash"),
            "a 503 circuit for one model must not block the next model fallback",
        )

    def test_transient_breaker_recovers_after_cooldown_and_success_resets(self):
        net = Net(**{"generativelanguage": [resp(503, text="down")], "groq.com": [resp(503, text="down")]})
        for i in range(2):
            with self.assertRaises(providers.ProviderError):
                self.run_complete(net, retries=1, purpose=str(i))
        later = time.time() + resilience.TRANSIENT_CAP_S + 10
        with mock.patch.object(resilience.time, "time", return_value=later), mock.patch.object(quota.time, "time", return_value=later):
            ok = Net(**{"generativelanguage": [resp(200, GEM_OK)]})
            self.assertEqual(self.run_complete(ok, purpose="z"), "hi from gemini")
        self.assertIsNone(resilience.state("gemini"))

    def test_timeout_and_network_failure_are_classified_and_retried(self):
        net = Net(**{"generativelanguage": [requests.Timeout("read timed out")], "groq.com": [requests.ConnectionError("dns failure")]})
        with self.assertRaises(providers.ProviderError) as cm:
            self.run_complete(net, retries=1)
        self.assertEqual(net.count("generativelanguage"), 2)
        self.assertEqual(net.count("groq.com"), 2)
        self.assertIn("timed out", str(cm.exception))
        kinds = {r["kind"] for r in providers.history(20)}
        self.assertTrue({"timeout", "network"} <= kinds)

    def test_malformed_json_and_empty_responses_are_errors_not_success(self):
        for gem, groq in [(resp(200, json_error=True), resp(200, json_error=True)),
                          (resp(200, {"steps": []}), resp(200, {"choices": [{"message": {"content": "  "}}]})),
                          (resp(200, {"steps": None}), resp(200, {"unexpected": 1}))]:
            resilience.reset()
            with self.assertRaises(providers.ProviderError):
                self.run_complete(Net(**{"generativelanguage": [gem], "groq.com": [groq]}), purpose=str(id(gem)))

    def test_all_providers_rejecting_keys_gives_actionable_message(self):
        net = Net(**{"generativelanguage": [resp(401, text="bad")], "groq.com": [resp(401, text="bad")]})
        with self.assertRaises(providers.ProviderError) as cm:
            self.run_complete(net)
        self.assertEqual(cm.exception.kind, "auth")
        self.assertIn("replace the keys", str(cm.exception))

    def test_fallback_event_is_recorded(self):
        self.run_complete(Net(**{"generativelanguage": [resp(500, text="boom")], "groq.com": [resp(200, CHAT_OK)]}), retries=0)
        self.assertTrue(any(h["event"] == "fallback" for h in providers.history(20)))


class SecretLeakTests(Base):
    def test_secrets_echoed_by_upstream_never_reach_errors_events_stats_or_overview(self):
        echo = f"Invalid key {SECRET_G} / also {SECRET_Q}"
        net = Net(**{"generativelanguage": [resp(401, text=echo)], "groq.com": [resp(401, text=echo)]})
        with self.assertRaises(providers.ProviderError) as cm:
            self.run_complete(net)
        blob = json.dumps([str(cm.exception), providers.history(50), providers.stats(), providers.overview(), resilience.snapshot(),
                           db.query("SELECT * FROM ai_events"), db.kv_get("ai_circuit", {})], default=str)
        for secret in (SECRET_G, SECRET_Q):
            self.assertNotIn(secret, blob)

    def test_connection_error_text_containing_a_key_is_redacted(self):
        net = Net(**{"generativelanguage": [requests.ConnectionError(f"https://x/?key={SECRET_G}")], "groq.com": [resp(200, CHAT_OK)]})
        self.run_complete(net, retries=0)
        self.assertNotIn(SECRET_G, json.dumps(providers.history(50)) + json.dumps(providers.stats()))


class BackoffTests(unittest.TestCase):
    def test_backoff_is_bounded_and_grows(self):
        for attempt in range(12):
            for _ in range(50):
                d = resilience.backoff_delay(attempt)
                self.assertGreaterEqual(d, 0)
                self.assertLessEqual(d, resilience.BACKOFF_CAP_S)
        top = max(resilience.backoff_delay(4) for _ in range(300))
        low = max(resilience.backoff_delay(0) for _ in range(300))
        self.assertGreater(top, low)

    def test_jitter_actually_varies(self):
        self.assertGreater(len({round(resilience.backoff_delay(3), 4) for _ in range(30)}), 10)


class GeminiVideoAnalysisUsesRouterRulesTests(unittest.TestCase):
    def test_clean_secret_variants(self):
        for raw, want in [(" k\n", "k"), ("'abc'", "abc"), ('"a b"', "a b"), ("", "")]:
            self.assertEqual(resilience.clean_secret(raw), want)


if __name__ == "__main__":
    unittest.main()
