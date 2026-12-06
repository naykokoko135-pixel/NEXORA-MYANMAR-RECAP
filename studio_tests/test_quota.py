"""Free-tier protection: 429 pause/resume, saved sections, caches, dedupe, mock provider. No real network (see conftest guard)."""
import json
import threading
import time
import unittest
from unittest import mock

from studio import acceptance_fixture as fx, core, db, mock_ai, pipeline, providers, quota, store, worker
from studio.base import config, script
from studio_tests.test_engine import EngineBase, clean_db, wait_for

GEM_429 = ('{"error":{"code":429,"message":"You exceeded your current quota. Quota exceeded for metric: generate_content_free_tier_requests, '
           'limit: 20 requests per day. Please retry in 1h31m30s."}}')


def resp(status, text="", body=None, headers=None):
    r = mock.Mock(status_code=status, text=text, headers=headers or {})
    r.json.return_value = body or {}
    return r


OK = {"steps": [{"type": "model_output", "content": [{"type": "text", "text": "fine"}]}]}


class QuotaMath(unittest.TestCase):
    def test_parse_retry(self):
        self.assertEqual(quota.parse_retry_after("Please retry in 1h31m30s."), 3600 + 31 * 60 + 30)
        self.assertEqual(quota.parse_retry_after('"retryDelay": "36s"'), 36)
        self.assertIsNone(quota.parse_retry_after("nothing here"))

    def test_next_reset_is_pacific_midnight_in_future(self):
        n = time.time()
        r = quota.next_reset(n)
        self.assertTrue(n < r <= n + 86400 + 1)

    def test_daily_429_pauses_until_reset_and_learns_limit(self):
        clean_db()
        p = quota.on_http_429("gemini", GEM_429)
        self.assertEqual(p["kind"], "daily")
        self.assertAlmostEqual(p["until"], time.time() + 5490 + 30, delta=5)
        self.assertEqual(quota.limit("gemini"), 20)
        self.assertEqual(quota.remaining("gemini"), 0)
        quota.clear_pause("gemini")

    def test_openai_no_credits_is_a_credits_pause(self):
        clean_db()
        p = quota.on_http_429("openai", '{"error":{"code":"insufficient_quota","message":"You have no credits remaining"}}')
        self.assertEqual(p["kind"], "credits")
        quota.clear_pause("openai")


class RouterTests(unittest.TestCase):
    def setUp(self):
        clean_db()
        self.env = mock.patch.dict("os.environ", {"GEMINI_API_KEY": "k"})
        self.env.start()
        self.d = mock.patch.object(config, "LLM_DELAY", 0)
        self.d.start()

    def tearDown(self):
        self.env.stop()
        self.d.stop()

    def test_429_pauses_and_next_calls_send_nothing(self):
        with mock.patch.object(providers.requests, "post", return_value=resp(429, GEM_429)) as post:
            with self.assertRaises(providers.QuotaPause) as cm:
                providers.complete("p1", "", False)
            sent = post.call_count
            self.assertEqual(sent, 1)  # no retry loop
            with self.assertRaises(providers.QuotaPause):
                providers.complete("p2", "", False)
            self.assertEqual(post.call_count, sent)  # paused: no request at all
        self.assertGreater(cm.exception.until, time.time() + 3000)
        self.assertEqual(quota.overview()["state"], "paused")

    def test_success_is_counted_and_remaining_estimated(self):
        with mock.patch.object(providers.requests, "post", return_value=resp(200, body=OK)):
            providers.complete("a", "", False)
            providers.complete("b", "", False)
        self.assertEqual(quota.used_today("gemini"), 2)
        self.assertEqual(quota.remaining("gemini"), 18)
        g = next(p for p in quota.overview()["providers"] if p["id"] == "gemini")
        self.assertEqual((g["used_today"], g["remaining_est"], g["daily_limit"]), (2, 18, 20))

    def test_per_minute_limit_is_waited_out_once(self):
        seq = [resp(429, "rate limit. Please retry in 2s"), resp(200, body=OK)]
        with mock.patch.object(providers.requests, "post", side_effect=seq) as post, mock.patch.object(providers.time, "sleep") as sl:
            self.assertEqual(providers.complete("x", "", False), "fine")
        self.assertEqual(post.call_count, 2)
        sl.assert_called()

    def test_identical_concurrent_requests_are_sent_once(self):
        gate = threading.Event()

        def slow(*a, **k):
            gate.wait(2)
            return resp(200, body=OK)
        out = []
        with mock.patch.object(providers.requests, "post", side_effect=slow) as post:
            ts = [threading.Thread(target=lambda: out.append(providers.complete("same", "", False))) for _ in range(3)]
            [t.start() for t in ts]
            time.sleep(0.3)
            gate.set()
            [t.join() for t in ts]
        self.assertEqual(post.call_count, 1)
        self.assertEqual(out, ["fine"] * 3)

    def test_test_button_does_not_probe_a_paused_provider(self):
        quota.on_http_429("gemini", GEM_429)
        with mock.patch.object(providers.requests, "post") as post:
            r = providers.test("gemini")
        self.assertFalse(post.called)
        self.assertIn("paused", r["error"])


class SectionCacheTests(unittest.TestCase):
    def setUp(self):
        clean_db()
        self.p = store.create_project("youtube", "Fixture", research=fx.SRC)

    def test_resume_after_quota_pause_never_regenerates_saved_sections(self):
        pid, calls = self.p["id"], []
        st = pipeline._SectionStore(pid)
        raised = False

        def flaky(*a, **k):
            nonlocal raised
            calls.append(a[1])
            if len(calls) == 4 and not raised:
                raised = True
                raise providers.QuotaPause(time.time() + 3600, "test")
            return [dict(my=f"စမ်းသပ်ရန် ဇာတ်လမ်း {len(calls)} ကို ပြောပြပါမည်။", en="Fixture line.")] * 3
        # Ten distinct chronological sections ensure the simulated fourth-call quota pause is reached.
        src = dict(fx.SRC)
        src["video_frames"] = [
            dict(fx.SRC["video_frames"][i % len(fx.SRC["video_frames"])],
                 time=float(i * 60), end=float(i * 60 + 30))
            for i in range(10)
        ]
        with mock.patch.object(script, "write_section", flaky), mock.patch.object(script, "factcheck", lambda items, facts: items), \
                mock.patch.object(script, "llm", lambda *a, **k: ""):
            with self.assertRaises(providers.QuotaPause):
                script.generate(src, "youtube", 49, lambda *_: None, store=st)
            saved = store.script_sections_count(pid)
            self.assertEqual(saved, 3)
            first = list(calls)
            calls.clear()
            script.generate(src, "youtube", 49, lambda *_: None, store=st)
        self.assertNotIn(first[0], calls)  # the first saved section was not asked for again

    def test_sections_are_scoped_to_content(self):
        store.put_script_section(self.p["id"], 0, "k1", {"title": "t", "items": []})
        self.assertIsNone(store.get_script_section(self.p["id"], 0, "other-key"))
        self.assertIsNotNone(store.get_script_section(self.p["id"], 0, "k1"))
        store.clear_script_sections(self.p["id"])
        self.assertIsNone(store.get_script_section(self.p["id"], 0, "k1"))


class ResearchCacheTests(unittest.TestCase):
    def test_roundtrip_and_ttl(self):
        clean_db()
        store.cache_put_research("Foo|", {"plot": "x"})
        self.assertEqual(store.cache_get_research("foo|"), {"plot": "x"})
        with db.tx() as c:
            c.execute("UPDATE research_cache SET created=?", (time.time() - 30 * 86400,))
        self.assertIsNone(store.cache_get_research("foo|"))


class MockProviderTests(unittest.TestCase):
    def test_mock_output_passes_local_factcheck_and_is_json(self):
        prompt = "SOURCE:\nAang is a young Airbender who awakens after a hundred years. He travels with Katara and Sokka to the Northern Water Tribe.\n\nPrevious section ended with: \"\"\nWrite about 400 Burmese characters"
        items = json.loads(mock_ai.respond(prompt, "", True))
        self.assertGreaterEqual(len(items), 3)
        self.assertEqual(len(script.local_check(items, prompt)), len(items))

    def test_mock_disabled_on_render(self):
        with mock.patch.dict("os.environ", {"NEXORA_AI_MOCK": "1", "RENDER": "true"}):
            self.assertFalse(providers.mock_enabled())


class WorkerPauseTests(EngineBase):
    def test_pause_requeues_for_reset_without_using_attempts(self):
        until = time.time() + 3600

        def paused(ctx):
            raise pipeline.StagePause(until, "AI quota reached; 3 script section(s) saved")
        with mock.patch.dict(pipeline.STAGE_FUNCS, {"script": paused}):
            p = self.project()
            store.enqueue(p["id"], "tiktok", "script", trigger="manual")
            self.engine.start()
            wait_for(lambda: store.get_row(p["id"])["status"] == "paused")
            time.sleep(0.5)
        j = store.list_jobs(project_id=p["id"])[0]
        self.assertEqual(j["status"], "queued")
        self.assertEqual(j["attempts"], 0)
        self.assertGreater(j["not_before"], until)


if __name__ == "__main__":
    unittest.main()


class MultiKeyRotationTests(unittest.TestCase):
    def test_gemini_tries_second_key_after_first_key_auth_failure(self):
        with mock.patch.dict("os.environ", {
            "GEMINI_API_KEY_1": "gemini-first-secret",
            "GEMINI_API_KEY_2": "gemini-second-secret",
            "GEMINI_API_KEY": "",
        }, clear=False):
            calls = []
            def fake_call(provider, prompt, system, json_mode, model, api_key=None):
                calls.append(api_key)
                if api_key == "gemini-first-secret":
                    raise providers.ProviderError(provider, "auth", "HTTP 401", status=401)
                return "fine"
            with mock.patch.object(providers, "_call", side_effect=fake_call):
                self.assertEqual(providers._call_with_key_rotation("gemini", "p", "", False, "model"), "fine")
            self.assertEqual(calls, ["gemini-first-secret", "gemini-second-secret"])

    def test_openai_tries_second_key_after_first_key_quota_failure(self):
        with mock.patch.dict("os.environ", {
            "OPENAI_API_KEY_1": "openai-first-secret",
            "OPENAI_API_KEY_2": "openai-second-secret",
            "OPENAI_API_KEY": "",
        }, clear=False):
            calls = []
            def fake_call(provider, prompt, system, json_mode, model, api_key=None):
                calls.append(api_key)
                if api_key == "openai-first-secret":
                    raise providers.ProviderError(provider, "quota", "HTTP 429 quota", status=429)
                return "fine"
            with mock.patch.object(providers, "_call", side_effect=fake_call):
                self.assertEqual(providers._call_with_key_rotation("openai", "p", "", False, "model"), "fine")
            self.assertEqual(calls, ["openai-first-secret", "openai-second-secret"])

    def test_key_status_never_exposes_secret_values(self):
        secret = "gemini-never-display-this"
        with mock.patch.dict("os.environ", {"GEMINI_API_KEY_1": secret, "GEMINI_API_KEY_2": ""}, clear=False):
            status = providers.key_status("gemini")
        self.assertEqual(status["configured_slots"], 1)
        self.assertNotIn(secret, repr(status))
