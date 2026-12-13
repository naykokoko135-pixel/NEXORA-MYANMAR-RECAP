"""Regressions for "Gemini is suspended (server: ... HTTP 503); no request was sent".

The real analysis code runs; only the HTTP transport is scripted. These tests say nothing about real AI output quality.
"""
import json
import time
import unittest
from pathlib import Path
from unittest import mock

import requests

from studio import core, db, pipeline, providers, quota, resilience, video_recap
from studio_tests.test_engine import clean_db

KEY1, KEY2 = "test-key-one-aaaaaaaa", "test-key-two-bbbbbbbb"
M38, M37, M36, M35 = "gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"
GOOD = {"candidates": [{"content": {"parts": [{"text": json.dumps({"scenes": [{"start": i, "end": i + 1} for i in range(6)]})}]}}]}
OVERLOADED = '{"error":{"code":503,"message":"This model is currently experiencing high demand"}}'
BOILERPLATE = "You exceeded your current quota, please check your plan and billing details. "
DAILY = BOILERPLATE + '"quotaId":"GenerateRequestsPerDayPerProjectPerModel-FreeTier" "retryDelay":"36s"'


def reply(status, body=None, text=None, headers=None):
    r = mock.Mock(status_code=status, headers=headers or {}, text=text or json.dumps(body or {}))
    r.json.return_value = body or {}
    return r


class Base(unittest.TestCase):
    def setUp(self):
        clean_db()
        resilience.reset()
        db.kv_set("ai_pause", {})
        self.video = core.work_dir(1) / "breaker.mp4"
        self.video.parent.mkdir(parents=True, exist_ok=True)
        self.video.write_bytes(b"x" * 4096)
        self.keys = [KEY1]
        self.generate = lambda model, key: reply(200, GOOD)
        self.sent, self.uploaded = [], []
        mock.patch.dict("os.environ", {"NEXORA_AI_MOCK": "0", "NEXORA_VISION_MODEL": "", "NEXORA_VISION_MODELS": ""}).start()
        mock.patch.object(providers, "_provider_keys", side_effect=lambda p: list(self.keys) if p == "gemini" else []).start()
        mock.patch.object(resilience, "sleep").start()
        mock.patch.object(video_recap.requests, "request", side_effect=self.transport).start()
        mock.patch.object(video_recap.requests, "delete", return_value=reply(200)).start()

    def tearDown(self):
        mock.patch.stopall()
        resilience.reset()
        db.kv_set("ai_pause", {})

    def transport(self, method, url, headers=None, data=None, **kw):
        if url.endswith("/upload/v1beta/files"):
            self.sent.append("init")
            return reply(200, headers={"X-Goog-Upload-URL": "https://upload.invalid/s"})
        if url == "https://upload.invalid/s":
            self.sent.append("upload")
            self.uploaded.append(len(data.read()))
            return reply(200, {"file": {"name": "files/1", "uri": "files://1"}})
        if method == "GET":
            return reply(200, {"state": "ACTIVE"})
        model = url.split("/models/")[1].split(":")[0]
        self.sent.append(model)
        return self.generate(model, headers["x-goog-api-key"])

    def analyse(self):
        data, _ = video_recap._analyse_entire_video(self.video, "T", {"duration": 60})
        return data["analysis_model"]

    def models_sent(self):
        return list(dict.fromkeys(x for x in self.sent if x.startswith("gemini")))


class OverloadTests(Base):
    def test_503_on_3_8_falls_back_through_3_7_3_6_3_5(self):
        for healthy, expected in ((M37, [M38, M37]), (M36, [M38, M37, M36]), (M35, [M38, M37, M36, M35])):
            resilience.reset()
            self.sent.clear()
            self.generate = lambda m, k: reply(200, GOOD) if m == healthy else reply(503, text=OVERLOADED)
            self.assertEqual(self.analyse(), healthy)
            self.assertEqual(self.models_sent(), expected)

    def test_open_3_8_breaker_does_not_block_upload_or_fallback(self):
        """The reported failure: upload/status were gated on the first model's breaker."""
        for _ in range(resilience.TRANSIENT_THRESHOLD):
            resilience.record_failure("gemini", "server", status=503, model=M38, detail="Full-video understanding failed (HTTP 503)")
        self.assertEqual(self.analyse(), M37)
        self.assertEqual(self.sent, ["init", "upload", M37])
        self.assertIsNotNone(resilience.state("gemini", model=M38))  # still cooling down after 3.7 succeeded

    def test_404_breaker_on_3_8_does_not_block_upload(self):
        resilience.record_failure("gemini", "model_missing", status=404, model=M38)
        self.assertEqual(self.analyse(), M37)

    def test_each_model_keeps_its_own_breaker(self):
        self.generate = lambda m, k: reply(503, text=OVERLOADED)
        with self.assertRaisesRegex(video_recap.VideoSourceError, "HTTP 503"):
            self.analyse()
        for model in (M38, M37, M36, M35):
            self.assertIsNotNone(resilience.state("gemini", model=model), model)
        self.sent.clear()
        with self.assertRaises(video_recap.VideoSourceError) as cm:
            self.analyse()
        self.assertEqual(self.sent, [])  # nothing could use an upload, so none is made
        self.assertTrue(pipeline._is_network(cm.exception))

    def test_http_500_and_network_errors_move_to_the_next_model(self):
        for failure in (reply(500), requests.ConnectionError()):
            resilience.reset()
            self.sent.clear()

            def generate(m, k, failure=failure):
                if m != M38:
                    return reply(200, GOOD)
                if isinstance(failure, Exception):
                    raise failure
                return failure

            self.generate = generate
            self.assertEqual(self.analyse(), M37)
            self.assertEqual(self.sent.count(M38), video_recap.MAX_HTTP_ATTEMPTS)

    def test_upload_retry_resends_the_whole_file(self):
        answers = [reply(503), reply(200)]
        seen = []
        with mock.patch.object(video_recap.requests, "request", side_effect=lambda *a, **kw: (seen.append(len(kw["data"].read())), answers.pop(0))[1]):
            with self.video.open("rb") as stream:
                video_recap._gemini_request("POST", "https://upload.invalid/s", KEY1, video_recap.FILES_SCOPE, what="Gemini video upload", data=stream, headers={})
        self.assertEqual(seen, [4096, 4096])

    def test_configured_extra_model_does_not_push_3_5_off_the_list(self):
        with mock.patch.dict("os.environ", {"NEXORA_VISION_MODEL": "custom-model"}):
            self.assertEqual(video_recap.vision_models(), ["custom-model", M38, M37, M36, M35])


class KeyAndQuotaTests(Base):
    def test_every_rejected_key_stays_remembered(self):
        for key in (KEY1, KEY2):
            resilience.record_failure("gemini", "auth", status=401, key_fp=resilience.fingerprint(key))
        for key in (KEY1, KEY2):
            self.assertIsNotNone(resilience.state("gemini", resilience.fingerprint(key), M38))
        self.assertIsNone(resilience.state("gemini", resilience.fingerprint("a-replacement-key"), M38))

    def test_one_limited_key_does_not_pause_gemini_for_everyone(self):
        self.keys = [KEY1, KEY2]
        self.generate = lambda m, k: reply(429, text=DAILY) if k == KEY1 else reply(200, GOOD)
        self.assertEqual(self.analyse(), M38)
        self.assertIsNone(quota.get_pause("gemini"))
        self.sent.clear()
        self.assertEqual(self.analyse(), M38)
        self.assertEqual(self.sent, ["init", "upload", M38])  # the limited key is not asked again

    def test_all_keys_limited_pauses_and_sends_nothing_more(self):
        self.keys = [KEY1, KEY2]
        self.generate = lambda m, k: reply(429, text=DAILY)
        with self.assertRaises(providers.QuotaPause) as cm:
            self.analyse()
        self.assertIn("GenerateRequestsPerDay", str(cm.exception))
        self.assertIsNotNone(quota.get_pause("gemini"))
        self.sent.clear()
        with self.assertRaises(providers.QuotaPause):
            self.analyse()
        self.assertEqual(self.sent, [])

    def test_gemini_429_boilerplate_is_not_treated_as_empty_balance(self):
        p = quota.on_http_429("gemini", BOILERPLATE + "Please retry in 36s.")
        self.assertEqual(p["kind"], "rate")
        self.assertLess(p["until"] - time.time(), 60)
        p = quota.on_http_429("gemini", DAILY)
        self.assertEqual(p["kind"], "daily")
        self.assertAlmostEqual(p["until"], quota.next_reset() + 60, delta=5)
        self.assertEqual(quota.on_http_429("openai", "insufficient_quota: check your plan and billing details")["kind"], "credits")

    def test_quota_during_video_analysis_pauses_the_job(self):
        ctx = mock.Mock(pid=1, platform="youtube", row={"title": "T"})
        pause = providers.QuotaPause(time.time() + 600, "limit [gemini-3.8-flash; SomeQuotaId]")
        with mock.patch.object(video_recap, "upload_in_progress", return_value=False), \
             mock.patch.object(video_recap, "require_source", return_value=({}, Path(self.video))), \
             mock.patch.object(pipeline.store, "read_json_file", return_value=None), \
             mock.patch.object(video_recap, "analyse", side_effect=pause):
            with self.assertRaises(pipeline.StagePause) as cm:
                pipeline.stage_research(ctx)
        self.assertEqual(cm.exception.until, pause.until)
        self.assertIn("[gemini-3.8-flash; SomeQuotaId]", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
