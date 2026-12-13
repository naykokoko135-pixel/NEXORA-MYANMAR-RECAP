"""503/429 recovery across keys and models, upload restart, checkpoint/resume and output integrity.

The real studio code runs; only the HTTP transport (and ffmpeg where noted) is scripted. Nothing here is evidence of real AI quality.
"""
import json
import time
import unicodedata
from pathlib import Path
from unittest import mock

import requests

from studio import core, providers, quota, resilience, subtitles_ass, video_recap, voice
from studio.base import subs
from studio_tests.test_gemini_breaker_scope import (Base, DAILY, GOOD, KEY1, KEY2, M35, M36, M37, M38, OVERLOADED, reply)

BAD_KEY = '{"error":{"code":400,"message":"API key not valid. Please pass a valid API key.","status":"INVALID_ARGUMENT"}}'


class KeyAndModelFailoverTests(Base):
    def setUp(self):
        super().setUp()
        self.keys = [KEY1, KEY2]

    def test_503_on_every_model_of_one_key_still_tries_the_next_key(self):
        self.generate = lambda m, k: reply(503, text=OVERLOADED) if k == KEY1 else reply(200, GOOD)
        self.assertEqual(self.analyse(), M38)
        self.assertEqual(self.sent.count("upload"), 2)

    def test_upload_503_on_one_key_does_not_block_the_next_keys_upload(self):
        real = self.transport

        def transport(method, url, headers=None, data=None, **kw):
            if url.endswith("/upload/v1beta/files") and headers["x-goog-api-key"] == KEY1:
                return reply(503, text=OVERLOADED)
            return real(method, url, headers=headers, data=data, **kw)

        video_recap.requests.request.side_effect = transport
        self.assertEqual(self.analyse(), M38)

    def test_per_model_quota_falls_back_to_the_next_model_on_the_same_key(self):
        self.generate = lambda m, k: reply(429, text=DAILY) if m == M38 else reply(200, GOOD)
        self.assertEqual(self.analyse(), M37)
        self.assertEqual(self.sent, ["init", "upload", M38, M37])
        self.assertIsNone(quota.get_pause("gemini"))
        self.sent.clear()
        self.assertEqual(self.analyse(), M37)
        self.assertEqual(self.sent, ["init", "upload", M37])  # the exhausted key+model pair is not asked again

    def test_project_wide_quota_skips_the_other_models_of_that_key(self):
        wide = '{"error":{"code":429,"message":"quota","details":[{"violations":[{"quotaId":"GenerateRequestsPerDayPerProject-FreeTier"}]}]}}'
        self.generate = lambda m, k: reply(429, text=wide) if k == KEY1 else reply(200, GOOD)
        self.assertEqual(self.analyse(), M38)
        self.assertEqual(self.sent, ["init", "upload", M38, "init", "upload", M38])

    def test_every_key_and_model_is_tried_before_pausing(self):
        asked = []
        self.generate = lambda m, k: (asked.append((k, m)), reply(429, text=DAILY))[1]
        with self.assertRaises(providers.QuotaPause):
            self.analyse()
        self.assertEqual(asked, [(k, m) for k in (KEY1, KEY2) for m in (M38, M37, M36, M35)])
        self.assertIsNotNone(quota.get_pause("gemini"))
        self.sent.clear()
        with self.assertRaises(providers.QuotaPause):
            self.analyse()
        self.assertEqual(self.sent, [])

    def test_quota_on_one_key_and_outage_on_the_other_retries_soon_instead_of_pausing(self):
        self.generate = lambda m, k: reply(429, text=DAILY) if k == KEY2 else reply(503, text=OVERLOADED)
        with self.assertRaisesRegex(video_recap.VideoSourceError, "HTTP 503"):
            self.analyse()

    def test_invalid_key_reported_as_http_400_moves_to_the_next_key(self):
        real = self.transport

        def transport(method, url, headers=None, data=None, **kw):
            if headers and headers.get("x-goog-api-key") == KEY1:
                return reply(400, text=BAD_KEY)
            return real(method, url, headers=headers, data=data, **kw)

        video_recap.requests.request.side_effect = transport
        self.assertEqual(self.analyse(), M38)
        self.assertEqual(resilience.state("gemini", resilience.fingerprint(KEY1), M38)["kind"], "auth")

    def test_timeouts_on_every_model_move_to_the_next_key(self):
        def generate(m, k):
            if k == KEY1:
                raise requests.Timeout()
            return reply(200, GOOD)

        self.generate = generate
        self.assertEqual(self.analyse(), M38)


class UploadTests(Base):
    def test_failed_finalize_starts_a_new_upload_session(self):
        real, state = self.transport, {"failed": False}

        def transport(method, url, headers=None, data=None, **kw):
            if url == "https://upload.invalid/s" and not state["failed"]:
                state["failed"] = True
                data.read()
                self.sent.append("upload-503")
                return reply(503, text=OVERLOADED)
            return real(method, url, headers=headers, data=data, **kw)

        video_recap.requests.request.side_effect = transport
        self.assertEqual(self.analyse(), M38)
        self.assertEqual(self.sent, ["init", "upload-503", "init", "upload", M38])
        self.assertEqual(self.uploaded, [4096])

    def test_remote_file_deletion_is_reported_truthfully(self):
        video_recap.requests.delete.return_value = reply(500)
        data, _ = video_recap._analyse_entire_video(self.video, "T", {"duration": 60})
        self.assertIs(data["remote_file_deleted"], False)


class CheckpointTests(Base):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.fail_at = None
        meta = {"duration": 1200.0, "width": 640, "height": 360, "has_audio": False}

        def fake_ffmpeg(cmd, **kw):
            Path(cmd[-1]).write_bytes(b"c" * 64)
            return mock.Mock(returncode=0)

        def fake_segment(path, title, chunk_meta):
            index = int(title.split("segment ")[1].split("/")[0])
            if index == self.fail_at:
                raise providers.QuotaPause(time.time() + 600, "limit")
            self.calls.append(index)
            scenes = [{"start": i * 48.0, "end": (i + 1) * 48.0, "description": "d"} for i in range(10)]
            return {"scenes": scenes, "analysis_model": M38, "remote_file_deleted": True}, "files/1"

        mock.patch.object(video_recap, "probe", return_value=meta).start()
        mock.patch.object(video_recap, "_previous_keyframe_time", side_effect=lambda p, o: float(o)).start()
        mock.patch.object(video_recap.subprocess, "run", side_effect=fake_ffmpeg).start()
        mock.patch.object(video_recap, "_analyse_entire_video", side_effect=fake_segment).start()
        self.workdir = core.work_dir(1) / "checkpoint-test"

    def run_analysis(self, title="T"):
        return video_recap.analyse(self.video, title, self.workdir)

    def test_resume_analyses_only_the_unfinished_segments(self):
        self.fail_at = 3
        with self.assertRaises(providers.QuotaPause):
            self.run_analysis()
        self.assertEqual(self.calls, [1, 2])
        self.fail_at = None
        self.calls.clear()
        result = self.run_analysis()
        self.assertEqual(self.calls, [3])
        self.assertEqual(result["analysis_segments"], 3)
        self.assertEqual(list(self.workdir.glob("checkpoint_*.json")), [])

    def test_checkpoint_of_a_different_source_or_title_is_not_reused(self):
        for change in ("source", "title"):
            self.video.write_bytes(b"x" * 4096)
            self.calls.clear()
            self.fail_at = 3
            with self.assertRaises(providers.QuotaPause):
                self.run_analysis()
            self.fail_at = None
            self.calls.clear()
            if change == "source":
                self.video.write_bytes(b"y" * 4096)
            self.run_analysis("Other title" if change == "title" else "T")
            self.assertEqual(self.calls, [1, 2, 3], change)


class OutputIntegrityTests(Base):
    BURMESE = "သူသည်တောင်ပေါ်သို့တက်ပြီးရှေးဟောင်းမြို့ပျက်ကိုရှာဖွေတွေ့ရှိခဲ့ပါသည်။"

    def test_srt_wrap_never_splits_a_burmese_syllable_or_changes_the_text(self):
        wrapped = subs.wrap(self.BURMESE, 30)
        self.assertEqual(wrapped.replace("\n", ""), self.BURMESE)
        for line in wrapped.split("\n"):
            self.assertFalse(unicodedata.category(line[0]).startswith("M"), line)

    def test_line_break_is_not_placed_before_a_killed_final_with_dot_below(self):
        word = "ထားသင့်သည်"  # သင့် = သ + င + dot-below + asat
        self.assertNotIn(word.index("င"), subtitles_ass._breaks(word))

    def test_interrupted_tts_conversion_leaves_no_file_to_be_reused(self):
        out = core.work_dir(1) / "s0.wav"
        out.unlink(missing_ok=True)

        def dies(cmd, **kw):
            Path(cmd[-1]).write_bytes(b"partial" * 500)
            return mock.Mock(returncode=1, stderr="killed")

        with mock.patch.object(voice.subprocess, "run", side_effect=dies), self.assertRaises(voice.VoiceError):
            voice._to_wav("in.mp3", out)
        self.assertFalse(out.exists())


class ScriptWriterFallbackTests(Base):
    """The text router: used for the Burmese script after video analysis."""

    def setUp(self):
        super().setUp()
        self.keys = [KEY1, KEY2]
        self.asked = []
        self.answer = lambda m, k: reply(200, {"steps": [{"type": "model_output", "content": [{"type": "text", "text": "ok"}]}]})
        mock.patch.object(providers.config, "LLM_DELAY", 0).start()
        mock.patch.object(providers.requests, "post", side_effect=self.post).start()

    def post(self, url, headers=None, json=None, timeout=None):
        key = headers["x-goog-api-key"]
        self.asked.append((key, json["model"]))
        return self.answer(json["model"], key)

    def write(self, prompt="write"):
        return providers.complete(prompt, json_mode=False)

    def exhausted(self, *models, text=DAILY):
        good = self.answer
        self.answer = lambda m, k: reply(429, text=text) if m in models else good(m, k)

    def test_per_model_quota_uses_another_gemini_model(self):
        self.exhausted(M38, M37)
        self.assertEqual(self.write(), "ok")
        self.assertEqual(self.asked[-1], (KEY1, M36))
        self.asked.clear()
        self.assertEqual(self.write("next section"), "ok")
        self.assertEqual(self.asked, [(KEY1, M36)])  # exhausted pairs are remembered

    def test_unexplained_quota_pause_still_sends_nothing_more(self):
        self.exhausted(M38, text="Resource exhausted. Please retry in 36s.")
        with mock.patch.object(resilience, "sleep"), self.assertRaises(providers.ProviderError):
            providers.complete("write", json_mode=False, retries=0)
        self.assertEqual({m for _, m in self.asked}, {M38})

    def test_quota_on_one_key_and_503_on_the_other_still_reaches_another_model(self):
        good = self.answer
        self.answer = lambda m, k: (reply(429, text=DAILY) if k == KEY1 else reply(503, text=OVERLOADED)) if m == M38 else good(m, k)
        with mock.patch.object(resilience, "sleep"):
            self.assertEqual(self.write(), "ok")
        self.assertEqual(self.asked[-1][1], M37)


class ReviewFindingTests(Base):
    def setUp(self):
        super().setUp()
        self.keys = [KEY1, KEY2]

    def test_missing_model_or_rejected_key_does_not_turn_a_quota_wait_into_failure(self):
        self.generate = lambda m, k: reply(404) if m == M37 else reply(429, text=DAILY)
        with self.assertRaises(providers.QuotaPause):
            self.analyse()
        resilience.reset()
        from studio import db
        db.kv_set("ai_pause", {})
        self.generate = lambda m, k: reply(429, text=DAILY) if k == KEY1 else reply(403)
        with self.assertRaises(providers.QuotaPause):
            self.analyse()

    def test_quota_then_bad_json_still_tries_the_next_key(self):
        def generate(m, k):
            if k == KEY2:
                return reply(200, GOOD)
            return reply(429, text=DAILY) if m == M38 else reply(200, {"candidates": []})

        self.generate = generate
        self.assertEqual(self.analyse(), M38)

    def test_a_timeout_is_not_repeated_on_the_same_key_and_model(self):
        asked = []

        def generate(m, k):
            asked.append((k, m))
            raise requests.Timeout()

        self.generate = generate
        with self.assertRaisesRegex(video_recap.VideoSourceError, "timed out"):
            self.analyse()
        self.assertEqual(len(asked), len(set(asked)))

    def test_segment_time_budget_stops_the_walk(self):
        clock = [0.0]

        def generate(m, k):
            clock[0] += 600
            raise requests.Timeout()

        self.generate = generate
        with mock.patch.object(video_recap.time, "monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(video_recap.VideoSourceError, "timed out"):
                self.analyse()
        self.assertEqual(len([x for x in self.sent if x.startswith("gemini")]), 3)  # 600s each against a 1500s budget

    def test_stored_pause_reason_never_contains_a_key(self):
        from studio import db
        self.generate = lambda m, k: reply(429, text=f"quota exceeded for {k}. " + DAILY)
        with mock.patch.object(providers, "_secrets", side_effect=lambda p: list(self.keys) if p == "gemini" else []):
            with self.assertRaises(providers.QuotaPause):
                self.analyse()
        stored = json.dumps(db.kv_get("ai_pause", {}))
        self.assertNotIn(KEY1, stored)
        self.assertNotIn(KEY2, stored)

    def test_reuploaded_voice_sample_is_not_served_from_the_tts_cache(self):
        sample = core.work_dir(1) / "sample.wav"
        made = []

        def synth(engine, text, voice_key, profile, rate, pitch, out_wav, tmpdir):
            made.append(sample.read_bytes())
            Path(out_wav).write_bytes(b"w" * 2000)

        with mock.patch.object(voice, "synth_sentence", side_effect=synth):
            for content in (b"first voice", b"second voice"):
                sample.write_bytes(content)
                voice._synth_all("clone", [{"my": "မင်္ဂလာပါ"}], "v", {"sample_path": str(sample)}, "+0%", "+0Hz",
                                 core.work_dir(1), print, lambda f: None, lambda: None, 1)
        self.assertEqual(made, [b"first voice", b"second voice"])


class SlowModelTests(Base):
    def test_a_timed_out_model_is_not_waited_for_again_on_the_next_segment(self):
        def generate(m, k):
            if m == M38:
                raise requests.Timeout()
            return reply(200, GOOD)

        self.generate = generate
        self.assertEqual(self.analyse(), M37)
        self.sent.clear()
        self.assertEqual(self.analyse(), M37)
        self.assertEqual(self.sent, ["init", "upload", M37])

    def test_medium_rejection_names_each_segments_classification(self):
        from studio import pipeline
        src = {"video_analysis_ready": True, "visual_medium": "mixed", "segment_media": ["2d_cartoon", "3d_animation"],
               "category": "Cartoon", "country": "US"}
        view = pipeline.source_view(src, "youtube")
        detail = " ".join(c["detail"] or "" for c in view["checks"] if not c["ok"])
        self.assertIn("2d_cartoon, 3d_animation", detail)
        self.assertIn("single consistent visual medium", [c["name"] for c in view["checks"] if not c["ok"]])
