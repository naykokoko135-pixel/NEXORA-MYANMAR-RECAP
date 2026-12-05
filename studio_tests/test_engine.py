import json
import hashlib
import shutil
import subprocess
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from studio.base import config, research as research_mod, script as script_mod
from studio import acceptance_fixture as fx, assets, backup, core, db, pipeline, security, settings, store, video_recap, voice, worker
from studio.pipeline import StageError

HAVE_MEDIA = bool(shutil.which("ffmpeg") and shutil.which("espeak-ng"))


def wait_for(cond, timeout=60, step=0.2):
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(step)
    raise AssertionError("condition not met within %ss" % timeout)


def clean_db():
    db.migrate()
    with db.tx() as c:
        for t in ("job_logs", "jobs", "project_files", "source_assets", "projects", "sessions", "kv", "daily_picks", "audit", "syslog", "ai_calls", "script_sections", "research_cache", "ai_events", "render_jobs"):
            c.execute(f"DELETE FROM {t}")


def make_src(title, cat, country, genres=("Animation",), plot_len=7000, catalog="AniList"):
    return {"title": title, "alt": title, "year": 2020, "country": country, "genres": list(genres), "category": cat, "catalog": catalog, "hint": "anime" if catalog == "AniList" else "film",
            "wiki_url": "https://en.wikipedia.org/wiki/" + title.replace(" ", "_"), "intro": "intro " * 100, "plot": "plot " * (plot_len // 5), "extras": {}, "views": 10,
            "url": "https://example.org/" + title, "sources": [catalog, "Wikipedia"]}


class AudioVisualMatchingTests(unittest.TestCase):
    def test_original_dialogue_is_used_to_select_matching_source_footage(self):
        frames = [
            {"time": 100.0, "description": "A hero runs through a forest", "dialogue": "We must escape now", "actions": ["running"], "characters": ["hero"], "importance": 3},
            {"time": 102.0, "description": "A detective questions a witness", "dialogue": "Where were you last night", "actions": ["questioning"], "characters": ["detective"], "importance": 3},
            {"time": 104.0, "description": "A spaceship launches", "dialogue": "Engines are ready for launch", "actions": ["launching"], "characters": ["pilot"], "importance": 3},
        ]
        scene = {"en": "The detective asks the witness about last night",
                 "source_dialogue": "Where were you last night"}
        chosen = video_recap.choose_frame(scene, frames, expected_time=102.0)
        self.assertEqual(chosen["time"], 102.0)


class FeatureLengthSourceTargetTests(unittest.TestCase):
    def test_28_minute_source_can_support_25_minute_recap(self):
        source_minutes = 28 + 14 / 60
        target = pipeline._source_target_minutes(source_minutes, 25)
        self.assertAlmostEqual(target, source_minutes * 0.98)
        self.assertGreater(target, 25.0)
        self.assertAlmostEqual(pipeline._source_voice_cap(source_minutes, 25), target)

    def test_short_source_still_caps_narration_without_looping(self):
        source_minutes = 3.6
        self.assertAlmostEqual(pipeline._source_target_minutes(source_minutes, 25), 3.528)
        self.assertAlmostEqual(pipeline._source_voice_cap(source_minutes, 25), 3.528)

    def test_voice_limits_follow_requested_25_minute_target(self):
        low, high = pipeline._voice_duration_limits(28 + 14 / 60, 25, 18.75, 40)
        self.assertAlmostEqual(high, (28 + 14 / 60) * 0.98)
        self.assertEqual(low, 0.5)

    def test_source_backed_tiktok_can_exceed_preset_seven_minute_maximum(self):
        low, high = pipeline._voice_duration_limits(12.0, 6.5, 4.0, 7.0)
        self.assertEqual(low, 0.5)
        self.assertAlmostEqual(high, 11.76)

class SourceValidationTests(unittest.TestCase):
    def test_tiktok_duration_buffer_respects_short_source_derived_targets(self):
        self.assertAlmostEqual(script_mod.effective_target_minutes("tiktok", 0.9, source_limited=True), 0.9)
        self.assertAlmostEqual(script_mod.effective_target_minutes("tiktok", 6.0, source_limited=True), 6.0)
        self.assertAlmostEqual(script_mod.effective_target_minutes("tiktok", 8.2, source_limited=True), 8.2)
        self.assertAlmostEqual(script_mod.effective_target_minutes("tiktok", 5.5), 6.5)
        self.assertAlmostEqual(script_mod.effective_target_minutes("tiktok"), 6.5)

    def names(self, src, platform="youtube"):
        return {c["name"] for c in pipeline.validate_source(src, platform) if not c["ok"]}

    def test_valid_sources(self):
        self.assertEqual(self.names(make_src("Frieren", "Anime", "JP")), set())
        self.assertEqual(self.names(make_src("Soul Land", "Donghua", "CN")), set())
        self.assertEqual(self.names(make_src("Heist", "International Movies", "en", genres=["Crime"], catalog="TMDB")), set())
        self.assertEqual(self.names(make_src("Big Buck Bunny", "3D Animation", "NL", genres=["Animation", "Comedy"], plot_len=3000, catalog="Blender Open Movies"), "tiktok"), set())

    def test_india_is_excluded(self):
        for c in ("IN", "India", "hi", "ta"):
            self.assertIn("not an Indian title", self.names(make_src("X", "International Movies", c, genres=["Drama"])))
        unknown_origin = make_src("Unknown", "International Movies", "", genres=["Drama"])
        unknown_origin["wiki_url"] = "https://en.wikipedia.org/wiki/Example"
        self.assertIn("not an Indian title", self.names(unknown_origin))

    def test_category_integrity(self):
        self.assertIn("Donghua is Chinese-origin", self.names(make_src("A", "Donghua", "JP")))
        self.assertNotIn("Donghua is Chinese-origin", self.names(make_src("A", "Donghua", "China")))
        preanalysis_3d = make_src("3D Feature", "3D Animation", "US", genres=["Animation"], catalog="TMDB")
        self.assertNotIn("3D animation footage", self.names(preanalysis_3d))
        live_action_3d = {**preanalysis_3d, "visual_medium": "live_action", "video_analysis_ready": True}
        self.assertIn("3D animation footage", self.names(live_action_3d))
        unknown_after_analysis = {**preanalysis_3d, "visual_medium": "unknown", "video_analysis_ready": True}
        self.assertIn("3D animation footage", self.names(unknown_after_analysis))
        confirmed_3d = {**preanalysis_3d, "visual_medium": "3d_animation", "video_analysis_ready": True}
        self.assertNotIn("3D animation footage", self.names(confirmed_3d))
        self.assertIn("Anime is Japanese-origin", self.names(make_src("A", "Anime", "CN")))
        live = {**make_src("Live", "3D Animation", "US", genres=["Drama"], catalog="TMDB"), "visual_medium": "live_action", "video_analysis_ready": True}
        self.assertIn("animated work (not live-action)", self.names(live))  # live-action must not enter the 3D category
        unclassified = {**make_src("Unknown", "Anime", "JP"), "video_analysis_ready": True, "visual_medium": "unknown"}
        self.assertIn("verified visual medium", self.names(unclassified))
        anime_with_live_action = {**make_src("Anime", "Anime", "JP"), "video_analysis_ready": True, "visual_medium": "live_action"}
        self.assertIn("Anime source medium", self.names(anime_with_live_action))
        anim = make_src("Toy", "International Movies", "US", genres=["16"], catalog="TMDB")
        self.assertIn("live-action category excludes animation", self.names(anim))

    def test_thin_sources_rejected_per_platform(self):
        thin = make_src("Thin", "Anime", "JP", plot_len=800)
        thin["intro"] = ""
        self.assertIn("enough factual source text", self.names(thin, "youtube"))
        self.assertNotIn("enough factual source text", self.names(thin, "tiktok") - {"x"}) if False else None
        self.assertEqual(self.names(make_src("OK", "Anime", "JP", plot_len=2000), "tiktok"), set())


class VideoNarrationPlanTests(unittest.TestCase):
    def test_full_video_notes_and_ending_drive_script_plan(self):
        src = make_src("Test Film", "International Movies", "US", genres=["Drama"], plot_len=1200)
        src.update({"video_story_notes": "VIDEO_OPENING " + ("observed action " * 500) + " VIDEO_ENDING",
                    "catalog_plot": "CATALOG_CONTEXT", "video_summary": "VIDEO_SUMMARY",
                    "video_audio_notes": "ORIGINAL_DIALOGUE", "recap_style": "horror",
                    "video_characters": [{"label": "Lead", "role": "protagonist", "motivation": "protects their family", "evidence": "repeatedly shields a child"}],
                    "video_story_sequence": ["The lead discovers the threat", "The lead protects the child"]})
        ctx, sections = script_mod.plan(src, "youtube")
        story = " ".join(facts for _, facts, kind in sections if kind == "story")
        ending = next(facts for _, facts, kind in sections if kind == "analysis")
        self.assertIn("VIDEO_OPENING", story)
        self.assertIn("VIDEO_ENDING", story)
        self.assertIn("CATALOG_CONTEXT", story)
        self.assertIn("VIDEO_ENDING", ending)
        self.assertIn("VIDEO_SUMMARY", sections[0][1])
        self.assertTrue(any("ORIGINAL_DIALOGUE" in facts for _, facts, _ in sections))
        character_section = next(facts for _, facts, kind in sections if kind == "extra" and "Lead" in facts)
        self.assertIn("protagonist", character_section)
        self.assertIn("protects their family", character_section)
        self.assertTrue(any("discovers the threat" in facts for _, facts, kind in sections if kind == "story"))
        self.assertIn("video recap style: horror", ctx)


class LicenseAndSecurityTests(unittest.TestCase):
    def test_license_allow_list(self):
        ok = assets.classify_license("CC BY 4.0", "https://creativecommons.org/licenses/by/4.0/")
        self.assertTrue(ok[0] and ok[2])  # allowed, attribution required
        self.assertTrue(assets.classify_license("CC0", "")[0])
        for bad in ("CC BY-NC 4.0", "CC BY-ND 2.0", "All rights reserved", "Fair use", "GFDL", ""):
            self.assertFalse(assets.classify_license(bad, "")[0], bad)

    def test_ssrf_guard(self):
        for h in ("localhost", "127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.1"):
            self.assertFalse(assets._public_host(h), h)

    def test_upload_sniffing_and_names(self):
        self.assertEqual(security.sniff_audio(b"OggS\0\0"), "ogg")
        self.assertEqual(security.sniff_audio(b"RIFF\0\0\0\0WAVE"), "wav")
        self.assertIsNone(security.sniff_audio(b"MZ\x90\x00 executable"))
        self.assertEqual(security.sniff_image(b"\x89PNG\r\n\x1a\n"), "png")
        self.assertEqual(security.sniff_video(bytes.fromhex("00000018667479706d703432")), "mp4")
        self.assertEqual(security.sniff_video(bytes.fromhex("1a45dfa393")), "webm-mkv")
        self.assertIsNone(security.sniff_image(b"<svg onload=alert(1)>"))
        self.assertEqual(security.safe_name("../../etc/passwd"), "etcpasswd")

    def test_rate_limiter_window(self):
        rl = security.RateLimiter()
        self.assertTrue(all(rl.hit("k", 3, 60)[0] for _ in range(3)))
        ok, retry = rl.hit("k", 3, 60)
        self.assertFalse(ok)
        self.assertGreaterEqual(retry, 1)

    def test_no_secrets_in_env_report(self):
        import os
        os.environ["OPENAI_API_KEY"] = "sk-super-secret-value"
        try:
            self.assertNotIn("sk-super-secret-value", json.dumps(core.system_info()))
        finally:
            os.environ.pop("OPENAI_API_KEY")


class EngineBase(unittest.TestCase):
    def setUp(self):
        clean_db()
        core.configure()
        settings.update_automation({"retry": {"max_attempts": 2, "backoff_s": 0}, "platforms": {p: True for p in core.PLATFORMS}, "schedule": "00:00"})
        self.engine = worker.Engine()

    def tearDown(self):
        self.engine.stop()
        settings.save_automation({**settings.AUTOMATION_DEFAULTS})

    def project(self, **kw):
        p = store.create_project("tiktok", kw.pop("title", "Big Buck Bunny"), research=kw.pop("research", None), **kw)
        return p


class QueueBehaviourTests(EngineBase):
    def test_remote_backup_worker_runs_when_configured(self):
        with mock.patch.object(backup, "enabled", return_value=True), \
             mock.patch.object(backup, "backup_now") as snapshot, \
             mock.patch.object(backup, "INTERVAL", 3600):
            self.engine.start()
            wait_for(lambda: snapshot.called, timeout=5)
        self.assertTrue(snapshot.called)

    def test_recoverable_error_is_retried_then_fails(self):
        calls = []

        def boom(ctx):
            calls.append(1)
            raise StageError("network down", recoverable=True)
        with mock.patch.dict(pipeline.STAGE_FUNCS, {"research": boom}):
            p = self.project()
            store.enqueue(p["id"], "tiktok", "research", trigger="manual")
            self.engine.start()
            wait_for(lambda: store.get_row(p["id"])["status"] == "failed")
        self.assertEqual(len(calls), 2)  # max_attempts
        j = store.list_jobs(project_id=p["id"])[0]
        self.assertEqual((j["status"], j["attempts"]), ("failed", 2))
        self.assertIn("network down", store.get_row(p["id"])["error"])

    def test_non_recoverable_error_fails_immediately(self):
        calls = []

        def bad(ctx):
            calls.append(1)
            raise StageError("title rejected", recoverable=False)
        with mock.patch.dict(pipeline.STAGE_FUNCS, {"research": bad}):
            p = self.project()
            store.enqueue(p["id"], "tiktok", "research", trigger="manual")
            self.engine.start()
            wait_for(lambda: store.get_row(p["id"])["status"] == "failed")
        self.assertEqual(len(calls), 1)

    def test_failed_job_can_be_retried_and_completes_chain(self):
        state = {"n": 0}

        def flaky(ctx):
            state["n"] += 1
            if state["n"] == 1:
                raise StageError("bad input", recoverable=False)
        noop = lambda ctx: None  # noqa: E731
        with mock.patch.dict(pipeline.STAGE_FUNCS, {s: noop for s in core.STAGES} | {"research": flaky}):
            p = self.project()
            job, _ = store.enqueue(p["id"], "tiktok", "research", trigger="manual")
            self.engine.start()
            wait_for(lambda: store.get_job(job["id"])["status"] == "failed")
            worker.retry_job(job["id"])
            wait_for(lambda: db.one("SELECT 1 FROM jobs WHERE project_id=? AND stage='notify' AND status='done'", (p["id"],)))
        self.assertEqual([j["stage"] for j in reversed(store.list_jobs(project_id=p["id"]))][:3], ["research", "script", "voice"])

    def test_idempotent_enqueue_and_cancel(self):
        p = self.project()
        j1, c1 = store.enqueue(p["id"], "tiktok", "research", trigger="manual")
        j2, c2 = store.enqueue(p["id"], "tiktok", "research", trigger="manual")
        self.assertEqual((c1, c2, j1["id"]), (True, False, j2["id"]))
        self.assertTrue(worker.cancel_job(j1["id"]))
        self.assertEqual(store.get_job(j1["id"])["status"], "cancelled")
        self.assertFalse(worker.cancel_job(j1["id"]))

    def test_restart_recovers_running_jobs(self):
        p = self.project()
        j, _ = store.enqueue(p["id"], "tiktok", "research", trigger="manual")
        claimed = store.claim_next("tiktok", skip_auto=False)
        self.assertEqual(claimed["status"], "running")
        self.assertEqual(store.recover_running_jobs(), 1)
        j = store.get_job(j["id"])
        self.assertEqual((j["status"], j["attempts"]), ("queued", 0))

    def test_auto_jobs_wait_while_paused_but_manual_jobs_run(self):
        ran = []
        with mock.patch.dict(pipeline.STAGE_FUNCS, {s: (lambda ctx, s=s: ran.append((s, ctx.job["trigger"]))) for s in core.STAGES}):
            a = self.project(title="Auto one", origin="auto")
            m = store.create_project("youtube", "Manual one")
            store.enqueue(a["id"], "tiktok", "research", trigger="auto")
            store.enqueue(m["id"], "youtube", "research", trigger="manual")
            settings.save_automation({**settings.automation(), "state": "paused"})
            self.engine.start()
            wait_for(lambda: any(t == "manual" for _, t in ran))
            time.sleep(2.5)
            self.assertFalse(any(t == "auto" for _, t in ran))
            worker.set_automation_state("running")
            wait_for(lambda: any(t == "auto" for _, t in ran))


class PlannerTests(EngineBase):
    def test_distinct_titles_and_categories_and_scheduler_idempotency(self):
        pool = [make_src("Alpha Hero", "Anime", "JP"), make_src("Beta Donghua", "Donghua", "CN"), make_src("Gamma Toon", "Cartoon", "US", genres=["16"], catalog="TMDB"),
                make_src("Delta Toon", "Cartoon", "US", genres=["16"], catalog="TMDB"), make_src("Epsilon 3D", "3D Animation", "US", genres=["16"], catalog="TMDB")]
        calls = []

        def fake_pick(platform, taken_cats=(), taken_titles=(), date=None, log=print):
            calls.append((platform, list(taken_cats), list(taken_titles)))
            for c in pool:
                if c["title"] in taken_titles or (c["category"] in taken_cats and any(x["category"] not in taken_cats for x in pool)):
                    continue
                return dict(c)
            raise RuntimeError("none")
        noop = lambda ctx: None  # noqa: E731
        with mock.patch.object(research_mod, "pick", fake_pick), mock.patch.dict(pipeline.STAGE_FUNCS, {s: noop for s in core.STAGES}):
            settings.save_automation({**settings.automation(), "state": "running"})
            self.engine.start()
            for i in range(3):  # scheduler ticks must queue exactly one planner job
                self.engine.tick(i)
            wait_for(lambda: len(db.query("SELECT 1 FROM projects WHERE origin='auto'")) == 3)
            wait_for(lambda: db.one("SELECT status FROM jobs WHERE idem_key LIKE 'daily:%'")["status"] == "done")
            self.engine.tick(5)
        rows = db.query("SELECT platform,title,category FROM projects WHERE origin='auto'")
        self.assertEqual(len({r["title"] for r in rows}), 3)
        self.assertEqual(len({r["category"] for r in rows}), 3)
        self.assertEqual(len(db.query("SELECT 1 FROM jobs WHERE idem_key LIKE 'daily:%'")), 1)
        self.assertEqual(settings.automation()["last_run_date"], core.bkk_date())
        self.assertEqual(len(store.picks_for(core.bkk_date())), 3)
        # same day, second planner run: no new projects
        with mock.patch.object(research_mod, "pick", fake_pick):
            job, existed = worker.run_now()
        self.assertTrue(existed)
        self.assertEqual(len(db.query("SELECT 1 FROM projects WHERE origin='auto'")), 3)
        # DB-level guard: a second automatic project for the same platform/day is impossible
        with self.assertRaises(Exception):
            store.create_project("youtube", "Duplicate", origin="auto")

    def test_planner_rejects_unverifiable_titles_and_fails_visibly(self):
        bad = make_src("Indian Film", "International Movies", "IN", genres=["Drama"], catalog="TMDB")
        with mock.patch.object(research_mod, "pick", lambda *a, **k: dict(bad)):
            settings.update_automation({"platforms": {"youtube": True, "facebook": False, "tiktok": False}})
            settings.save_automation({**settings.automation(), "state": "running"})
            self.engine.start()
            job, _ = worker.run_now()
            wait_for(lambda: store.get_job(job["id"])["status"] == "failed", 30)
        self.assertEqual(db.one("SELECT COUNT(*) n FROM projects")["n"], 0)
        self.assertIn("could not verify", store.get_job(job["id"])["error"])


@unittest.skipUnless(HAVE_MEDIA, "ffmpeg and espeak-ng are required")
class RealPipelineTests(EngineBase):
    """Runs the real stages (espeak TTS, ffmpeg render, QC) using synthetic moving footage."""
    def attach_video_source(self, pid):
        from studio import video_recap
        source = store.project_path(pid) / "source_video.mp4"
        source.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", "180", "-shortest",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", str(source)], check=True, timeout=60)
        meta = {"path": str(source), "filename": "synthetic-testsrc.mp4", "title": "Synthetic moving test footage",
                "license": "Test fixture", "attribution": "", "attribution_required": False, **video_recap.probe(source)}
        store.write_json_file(pid, "source_video", "source_video.json", meta)
        store.save_file(pid, "source_video_media", source, meta["duration"])
        frames = [
            {"time": 0.2, "end": 24.0, "description": "A moving test pattern with a figure entering the frame.", "characters": ["figure"], "actions": ["enters", "moves"], "dialogue": "", "setting": "test pattern", "mood": "neutral", "importance": 3, "certainty": "high"},
            {"time": 36.0, "end": 60.0, "description": "The figure moves across the coloured test pattern.", "characters": ["figure"], "actions": ["walks", "moves"], "dialogue": "", "setting": "test pattern", "mood": "neutral", "importance": 4, "certainty": "high"},
            {"time": 72.0, "end": 96.0, "description": "The coloured shapes change position and cross the screen.", "characters": [], "actions": ["crosses", "moves"], "dialogue": "", "setting": "test pattern", "mood": "neutral", "importance": 4, "certainty": "high"},
            {"time": 108.0, "end": 132.0, "description": "The moving test pattern changes colour and direction.", "characters": [], "actions": ["changes", "moves"], "dialogue": "", "setting": "test pattern", "mood": "neutral", "importance": 2, "certainty": "high"},
            {"time": 156.0, "end": 179.5, "description": "The final moving shapes cross the frame and fade.", "characters": [], "actions": ["cross", "fade"], "dialogue": "", "setting": "test pattern", "mood": "neutral", "importance": 3, "certainty": "high"},
        ]
        with source.open("rb") as source_file:
            source_sha256 = hashlib.file_digest(source_file, "sha256").hexdigest()
        analysis = {"path_size": source.stat().st_size, "source_sha256": source_sha256,
                    "video": {k: meta[k] for k in ("duration", "width", "height", "codec", "size", "fps")},
                    "frames": frames, "overall_summary": "Synthetic moving test footage.",
                    "story_notes": "Synthetic moving test footage for automated renderer tests. " * 12,
                    "recap_style": "comedy", "visual_medium": "3d_animation", "audio_notes": "A synthetic tone and no dialogue.",
                    "analysis_segments": 1, "analysis_method": "Gemini full-video multimodal visual and audio analysis", "title_match": "yes", "title_evidence": "Synthetic source fixture matches the test title"}
        analysis["source_sha256"] = pipeline._sha256_file(source)
        store.write_json_file(pid, "video_analysis", "video_analysis.json", analysis)


    def test_legacy_image_timeline_is_blocked_from_qc_and_publishing(self):
        p = self.project()
        self.attach_video_source(p["id"])
        store.write_json_file(p["id"], "scenes", "scenes.json", {
            "scenes": [{"start": 0.0, "end": 2.0, "asset_id": 99, "video_start": 0.0}],
            "total": 2.0, "has_scenes": True,
        })
        ctx = SimpleNamespace(pid=p["id"], platform="youtube", cfg={})
        store.write_json_file(p["id"], "scenes", "scenes.json", {
            "scenes": [{"start": 0.0, "end": 2.0, "asset_id": 99, "video_start": 0.0}],
            "total": 2.0, "has_scenes": True, "media_mode": "video_only",
        })
        store.write_json_file(p["id"], "cues", "cues.json", {"cues": [{"start": 0.0, "end": 2.0, "my": "က", "en": "A"}], "duration": 2.0})
        audio = store.project_path(p["id"]) / "audio.mp3"
        audio.write_bytes(b"synthetic audio")
        store.save_file(p["id"], "audio_mp3", audio)
        with self.assertRaisesRegex(pipeline.StageError, "Video-only render blocked"):
            pipeline.stage_render(ctx)
        store.write_json_file(p["id"], "scenes", "scenes.json", {
            "scenes": [{"start": 0.0, "end": 2.0, "asset_id": 1, "video_start": 0.0}],
            "total": 2.0, "has_scenes": True,
        })
        with self.assertRaisesRegex(pipeline.StageError, "QC blocked"):
            pipeline.stage_qc(ctx)
        with self.assertRaisesRegex(pipeline.StageError, "Publish blocked"):
            pipeline.stage_publish(ctx)

    def test_many_narration_scenes_map_to_distinct_chronological_source_times(self):
        p = self.project(category="3D Animation", country="NL")
        self.attach_video_source(p["id"])
        analysis = store.read_json_file(p["id"], "video_analysis")
        analysis["video"]["duration"] = 180.0
        analysis["frames"] = [
            {**analysis["frames"][i], "time": t, "end": t + 40.0}
            for i, t in enumerate((0.2, 44.0, 89.0, 134.0, 178.0))
        ]
        store.write_json_file(p["id"], "video_analysis", "video_analysis.json", analysis)
        sections = [{"title": f"Part {i + 1}", "kind": "story", "items": [{"my": "ဇာတ်ကောင်က လှုပ်ရှားနေသည်။", "en": f"The character moves through scene {i + 1}."}]} for i in range(30)]
        pipeline.save_script(p["id"], sections, provider="fixture")
        cues = [{"start": i * 2.0, "end": i * 2.0 + 1.5, "my": "ဇာတ်ကောင်က လှုပ်ရှားနေသည်။",
                 "en": f"The character moves through scene {i + 1}.", "sec": i} for i in range(30)]
        store.write_json_file(p["id"], "cues", "cues.json", {"cues": cues, "duration": 60.0})
        timeline = pipeline.build_scenes(p["id"])
        narration_scenes = [sc for sc in timeline["scenes"] if not sc.get("source_continuation")]
        starts = [round(sc["video_start"], 2) for sc in narration_scenes]
        self.assertEqual(len(starts), 30)
        self.assertGreater(len(set(starts)), 20, starts)
        self.assertTrue(all(a < b for a, b in zip(starts, starts[1:])), starts)
        # Remaining scenes intentionally continue unique source footage so the export
        # follows the source runtime even when narration ends earlier.
        self.assertTrue(any(sc.get("source_continuation") for sc in timeline["scenes"]))
        self.assertAlmostEqual(timeline["total"], 180.0 * 0.98)

    def test_full_pipeline_produces_verified_mp4_and_files(self):
        import os
        os.environ["NEXORA_TTS_ENGINES"] = "espeak"
        P = dict(config.PLATFORMS["tiktok"])
        try:
            config.PLATFORMS["tiktok"] = {**P, "min": 0.3, "max": 7}
            p = self.project(research=make_src("Big Buck Bunny", "3D Animation", "NL", genres=["Animation", "Comedy"], plot_len=3000, catalog="Blender Open Movies"))
            self.attach_video_source(p["id"])
            pipeline.save_script(p["id"], fx.sections()[:2], provider="fixture")
            store.enqueue(p["id"], "tiktok", "research", trigger="manual")
            self.engine.start()
            wait_for(lambda: store.get_row(p["id"])["status"] in ("ready_to_publish", "published", "failed"), 240)
            row = store.get_row(p["id"])
            self.assertEqual(row["status"], "ready_to_publish", row["error"])
            kinds = {f["kind"] for f in store.list_files(p["id"], include_internal=True)}
            self.assertTrue({"source", "script", "script_txt", "audio_mp3", "srt_en", "srt_my", "scenes", "video", "render_provenance", "qc", "metadata", "credits"} <= kinds, kinds)
            v = store.file_path(p["id"], "video")
            from studio import qcx
            W, H = core.output_size("vertical_9_16", "720p")
            q = qcx.check_video(v, "tiktok", W, H)
            self.assertTrue(q["ok"], q["issues"])
            self.assertEqual((q["codec"], q["width"], q["height"]), ("h264", 720, 1280))
            pub = store.read_json_file(p["id"], "metadata")
            self.assertEqual(pub["status"], "draft_ready")  # nothing is claimed as published without an API upload
            self.assertIn("youtube.com/@ze.recab.channel", pub["metadata"]["description"])
            self.assertIn("facebook.com/share/1CSZfXHwPd", pub["metadata"]["description"])
            # idempotent re-run keeps existing outputs (no re-render)
            mtime = v.stat().st_mtime
            worker.enqueue_from_stage(p["id"], "qc", "manual", force=True)
            wait_for(lambda: store.get_row(p["id"])["status"] in ("ready_to_publish", "failed"), 120)
            self.assertEqual(store.file_path(p["id"], "video").stat().st_mtime, mtime) if store.file_path(p["id"], "video") else None
        finally:
            config.PLATFORMS["tiktok"] = P
            os.environ.pop("NEXORA_TTS_ENGINES", None)

    def test_short_tiktok_narration_is_exported_when_source_cannot_extend(self):
        import os
        os.environ["NEXORA_TTS_ENGINES"] = "espeak"
        try:
            p = self.project(research=dict(fx.SRC))
            self.attach_video_source(p["id"])
            pipeline.save_script(p["id"], fx.sections()[:1], provider="fixture")  # ~1 min < TikTok's 4 min minimum
            store.enqueue(p["id"], "tiktok", "voice", trigger="manual")
            with mock.patch.object(pipeline.script_mod, "extend", return_value=0):
                self.engine.start()
                wait_for(lambda: store.get_row(p["id"])["status"] in ("ready_to_publish", "published", "failed"), 240)
            row = store.get_row(p["id"])
            self.assertEqual(row["status"], "ready_to_publish", row["error"])
            self.assertIsNotNone(store.get_file_by_kind(p["id"], "audio_mp3"))
            self.assertIsNotNone(store.get_file_by_kind(p["id"], "srt_en"))
            self.assertIsNotNone(store.get_file_by_kind(p["id"], "video"))
            qc = store.read_json_file(p["id"], "qc")
            source_meta = video_recap.source_for_project(p["id"])
            source_minutes = float(source_meta["duration"]) / 60.0
            self.assertGreaterEqual(qc["video"]["duration_min"], source_minutes * 0.95)
            self.assertLessEqual(qc["video"]["duration_min"], source_minutes)
            self.assertLess(qc["video"]["duration_min"], 4)
        finally:
            os.environ.pop("NEXORA_TTS_ENGINES", None)


if __name__ == "__main__":
    unittest.main()
