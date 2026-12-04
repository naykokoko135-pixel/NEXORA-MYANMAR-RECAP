import asyncio
import json
import os
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from studio import api, core, db, pipeline, security, settings, store, worker, acceptance_fixture as fx

STATIC_JS = Path(api.STATIC) / "js"


class ApiBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        db.migrate()
        security.limiter._hits.clear()
        with db.tx() as c:
            for t in ("job_logs", "jobs", "project_files", "source_assets", "projects", "sessions", "kv", "daily_picks", "audit", "syslog"):
                c.execute(f"DELETE FROM {t}")
        app = api.mount(web.Application(), start_engine=False)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def login(self, pw="test-admin-password-123"):
        r = await self.client.post("/api/auth/login", json={"password": pw})
        self.assertEqual(r.status, 200, await r.text())
        self.csrf = (await r.json())["csrf"]
        self.h = {"X-CSRF-Token": self.csrf}
        return r

    async def post(self, path, **kw):
        return await self.client.post(path, headers=self.h, **kw)


class AuthTests(ApiBase):
    async def test_protected_routes_require_login(self):
        for p in ("/api/dashboard", "/api/projects", "/api/system", "/api/automation", "/api/files/1/download"):
            r = await self.client.get(p)
            self.assertEqual(r.status, 401, p)
            self.assertEqual((await r.json())["code"], "unauthenticated")

    async def test_login_flow_cookie_flags_and_logout(self):
        r = await self.login()
        cookie = r.headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        s = await (await self.client.get("/api/auth/session")).json()
        self.assertTrue(s["authenticated"] and s["role"] == "admin" and s["csrf"] == self.csrf)
        self.assertEqual((await self.client.get("/api/dashboard")).status, 200)
        await self.post("/api/auth/logout")
        self.assertEqual((await self.client.get("/api/dashboard")).status, 401)

    async def test_wrong_password_then_lockout(self):
        for _ in range(5):
            r = await self.client.post("/api/auth/login", json={"password": "wrong-password-123"})
            self.assertEqual(r.status, 401)
        r = await self.client.post("/api/auth/login", json={"password": "test-admin-password-123"})
        self.assertEqual(r.status, 429)
        self.assertIn("Retry-After", r.headers)

    async def test_csrf_required_and_viewer_is_read_only(self):
        await self.login()
        r = await self.client.post("/api/projects", json={"title": "X", "platform": "youtube"})
        self.assertEqual((r.status, (await r.json())["code"]), (403, "csrf"))
        await self.post("/api/auth/logout")
        await self.login("test-viewer-password-123")
        self.assertEqual((await self.client.get("/api/projects")).status, 200)
        r = await self.post("/api/projects", json={"title": "X", "platform": "youtube"})
        self.assertEqual((r.status, (await r.json())["code"]), (403, "read_only"))

    async def test_security_headers_and_static_traversal(self):
        r = await self.client.get("/studio/")
        self.assertEqual(r.status, 200)
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("frame-ancestors 'none'", r.headers["Content-Security-Policy"])
        for p in ("/studio/..%2f..%2f__init__.py", "/studio/../api.py", "/studio/nope.js"):
            self.assertEqual((await self.client.get(p)).status, 404, p)
        self.assertEqual((await self.client.get("/studio/js/app.js")).status, 200)

    async def test_spa_deep_links_redirect_instead_of_404(self):
        async def loc(path):
            r = await self.client.get(path, allow_redirects=False)
            return r.status, r.headers.get("Location")
        self.assertEqual(await loc("/studio/dashboard"), (302, "/studio/#/dashboard"))
        self.assertEqual(await loc("/studio/projects/12"), (302, "/studio/#/projects?project=12"))
        self.assertEqual(await loc("/studio/dashboard/extra/x"), (302, "/studio/#/dashboard"))
        self.assertEqual(await loc("/studio/projects/abc"), (302, "/studio/#/projects"))
        self.assertEqual(await loc("/studio/automation/"), (302, "/studio/#/automation"))
        self.assertEqual(await loc("/studio/not-a-page"), (302, "/studio/"))
        status, where = await loc("/studio/projects/%0d%0aSet-Cookie:x")  # header-injection attempt: rejected or neutralised, never echoed
        self.assertIn(status, (302, 404))
        self.assertIn(where, (None, "/studio/"))
        self.assertEqual((await self.client.get("/studio/missing.css", allow_redirects=False)).status, 404)
        self.assertEqual((await self.client.get("/studio/css/missing.png", allow_redirects=False)).status, 404)
        for p in ("/studio/..%2f..%2f__init__.py", "/studio/%2e%2e/%2e%2e/etc/passwd"):
            self.assertEqual((await self.client.get(p, allow_redirects=False)).status, 404, p)


class MediaStorageFailureTests(ApiBase):
    async def test_remote_upload_failure_keeps_local_project_artifact(self):
        project = store.create_project("youtube", "Storage outage test")
        path = store.project_path(project["id"]) / "source.json"
        path.write_text('{"ok": true}', "utf-8")
        env = {
            "NEXORA_MEDIA_S3_ENDPOINT": "https://invalid.example",
            "NEXORA_MEDIA_S3_BUCKET": "private",
            "NEXORA_MEDIA_S3_ACCESS_KEY_ID": "test",
            "NEXORA_MEDIA_S3_SECRET_ACCESS_KEY": "test",
        }
        with patch.dict(os.environ, env), patch("studio.object_storage.upload_file", side_effect=RuntimeError("endpoint unavailable")):
            row = store.save_file(project["id"], "source", path)
        self.assertIsNotNone(row)
        self.assertTrue(path.is_file())
        self.assertEqual(store.file_path(project["id"], "source"), path)
        self.assertTrue(any(a["code"] == "media_storage_upload_failed" for a in store.alerts()))


class FrontendContractTests(ApiBase):
    async def test_every_endpoint_the_frontend_calls_exists(self):
        sub = [s for s in self.client.server.app._subapps if any("/api" in str(x.canonical) for x in s.router.resources())][0]
        pats = [re.compile("^" + re.sub(r"\{[^}]+\}", "[^/]+", ("" if res.canonical.startswith("/api") else "/api") + res.canonical) + "$") for res in sub.router.resources()]
        called = set()
        for f in STATIC_JS.rglob("*.js"):
            for m in re.finditer(r"""[`'"](/api/[^`'"?]*)""", f.read_text("utf-8")):
                p = re.sub(r"\$\{[^}]*\}", "1", m.group(1)).rstrip("/")
                called.add(p)
        self.assertGreater(len(called), 30)
        missing = [p for p in called if not any(rx.match(p) for rx in pats) and not p.endswith("/")]
        self.assertEqual(missing, [])


class ProjectFlowTests(ApiBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.login()

    async def new_project(self, **kw):
        r = await self.post("/api/projects", json={"title": "Big Buck Bunny", "platform": "tiktok", **kw})
        self.assertEqual(r.status, 201, await r.text())
        return await r.json()

    async def test_auto_discovery_endpoint_validates_platform_and_queues_licensed_project(self):
        invalid = await self.post("/api/research/auto-discover", json={"platform": "vimeo"})
        self.assertEqual(invalid.status, 400)
        payload = {
            "project": {"id": 73, "title": "Public Domain Feature", "platform": "youtube"},
            "job": {"id": 91, "status": "queued"},
            "source": {"provider": "Wikimedia Commons", "license": "CC BY 4.0", "duration": 1200},
        }
        with patch("studio.api._auto_discover_project", return_value=payload):
            response = await self.post("/api/research/auto-discover", json={"platform": "youtube"})
        self.assertEqual(response.status, 201, await response.text())
        result = await response.json()
        self.assertTrue(result["ok"])
        self.assertEqual(result["project"]["id"], 73)
        self.assertEqual(result["source"]["license"], "CC BY 4.0")

    async def test_auto_discovery_uses_independent_rate_limit_bucket(self):
        payload = {
            "project": {"id": 73, "title": "Public Domain Feature", "platform": "youtube"},
            "job": {"id": 91, "status": "queued"},
            "source": {"provider": "Wikimedia Commons", "license": "CC BY 4.0", "duration": 1200},
        }
        seen = []
        def record_limit(req, key, count, window=60):
            seen.append((key, count, window))
        with patch("studio.api.limit", side_effect=record_limit), patch("studio.api._auto_discover_project", return_value=payload):
            response = await self.post("/api/research/auto-discover", json={"platform": "youtube"})
        self.assertEqual(response.status, 201, await response.text())
        self.assertIn(("auto_discover", 5, 600), seen)
        self.assertIn(("api", 600, 60), seen)

    async def test_auto_discovery_persists_real_video_and_queues_pipeline(self):
        candidate = {"title": "NEXORA Auto Discovery Fixture 2036", "country": "JP", "year": "2036", "popularity": 100}
        verified = {"title": candidate["title"], "country": "JP", "year": "2036", "plot": "verified plot"}
        probe = {"duration": 240.0, "width": 640, "height": 360, "size": 1024, "has_audio": True}
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "licensed-feature.mp4"
            source.write_bytes(b"synthetic video bytes")
            with patch("studio.api.research_mod.candidates", return_value=[candidate]), \
                 patch("studio.api.research_mod.verify", return_value=verified), \
                 patch("licensed_source_router.discover_and_download_licensed_source", return_value=(source, {
                     "license": "CC0", "artist": "Public Domain Archive", "attribution": "", "source_page": "https://archive.org/details/example"
                 }, "Internet Archive (CC0/Public Domain Mark)")), \
                 patch("studio.api.video_recap.probe", return_value=probe), \
                 patch("studio.api.worker.enqueue_from_stage", return_value={"id": 99, "project_id": 1}), \
                 patch("studio.api.store.job_to_api", return_value={"id": 99, "status": "queued"}):
                result = api._auto_discover_project("youtube")
        pid = result["project"]["id"]
        saved = store.read_json_file(pid, "source_video")
        media = store.file_path(pid, "source_video_media")
        self.assertEqual(result["source"]["license"], "CC0")
        self.assertEqual(saved["source_provider"], "Internet Archive (CC0/Public Domain Mark)")
        self.assertTrue(media and media.is_file())
        self.assertEqual(saved["duration"], 240.0)

    async def test_dashboard_shape(self):
        d = await (await self.client.get("/api/dashboard")).json()
        for k in ("backend", "telegram", "providers", "automation", "jobs", "recent_projects", "recent_videos", "recent_errors", "running_jobs", "alerts", "resources"):
            self.assertIn(k, d)
        self.assertFalse(d["telegram"]["configured"])
        self.assertEqual({p["id"] for p in d["providers"]}, {"gemini", "groq", "cloudflare", "openrouter", "deepseek", "cohere", "openai"})
        self.assertNotIn("test-admin-password", json.dumps(d))

    async def test_create_validate_delete(self):
        p = await self.new_project(country="CN")
        self.assertEqual((p["platform"], p["status"], p["config"]["format"]), ("tiktok", "draft", "vertical_9_16"))
        self.assertEqual(p["country"], "CN")
        self.assertIn("youtube.com/@ze.recab.channel", p["config"]["cta"])
        self.assertEqual((await self.post("/api/projects", json={"title": "", "platform": "tiktok"})).status, 400)
        self.assertEqual((await self.post("/api/projects", json={"title": "A", "platform": "vimeo"})).status, 400)
        self.assertEqual((await self.client.delete(f"/api/projects/{p['id']}", headers=self.h)).status, 400)  # confirm required
        r = await self.client.delete(f"/api/projects/{p['id']}?confirm=1", headers=self.h)
        self.assertEqual(r.status, 200)
        self.assertEqual((await self.client.get(f"/api/projects/{p['id']}")).status, 404)

    async def test_timeline_editing_saves_plan_and_invalidates_rendered_outputs(self):
        p = await self.new_project()
        pid = p["id"]
        store.write_json_file(pid, "scenes", "scenes.json", {
            "scenes": [
                {"i": 0, "start": 0.0, "end": 2.0, "section": 0, "label": "Opening", "asset_id": None},
                {"i": 1, "start": 2.0, "end": 4.0, "section": 1, "label": "Conflict", "asset_id": None},
            ],
            "total": 4.0,
            "has_scenes": True,
        })
        store.write_json_file(pid, "qc", "qc.json", {"ok": True})
        store.write_json_file(pid, "metadata", "metadata.json", {"status": "draft"})
        video = store.project_path(pid) / "old.mp4"
        video.write_bytes(b"x" * 20000)
        store.save_file(pid, "video", video, 4.0)

        current = await (await self.client.get(f"/api/projects/{pid}/timeline")).json()
        self.assertEqual(current["scenes"][0]["motion"], "zoom_in")
        payload = {"scenes": [
            {"i": 0, "motion": "pan_left", "transition_in": "dip_black", "transition_out": "fade", "title_anim": "slide_up", "fade": 0.4},
            {"i": 1, "motion": "zoom_out", "transition_in": "flash", "transition_out": "dip_black", "title_anim": "none", "fade": 0.4},
        ]}
        saved = await self.client.put(f"/api/projects/{pid}/timeline", json=payload, headers=self.h)
        self.assertEqual(saved.status, 200, await saved.text())
        timeline = await (await self.client.get(f"/api/projects/{pid}/timeline")).json()
        self.assertEqual(timeline["scenes"][0]["motion"], "pan_left")
        self.assertEqual(timeline["scenes"][1]["transition_in"], "flash")
        self.assertEqual(timeline["editing_plan"]["scenes"][0]["motion"], "pan_left")
        self.assertIsNone(store.get_file_by_kind(pid, "video"))
        self.assertIsNone(store.get_file_by_kind(pid, "qc"))
        self.assertIsNone(store.get_file_by_kind(pid, "metadata"))

        bad = await self.client.put(f"/api/projects/{pid}/timeline", json={"scenes": [
            {"i": 0, "motion": "explode"}, {"i": 1, "motion": "zoom_out"},
        ]}, headers=self.h)
        self.assertEqual(bad.status, 400)
        incomplete = await self.client.put(f"/api/projects/{pid}/timeline", json={"scenes": [{"i": 0, "motion": "pan_up"}]}, headers=self.h)
        self.assertEqual(incomplete.status, 409)

    async def test_platform_rules(self):
        r = await self.client.put("/api/platforms/tiktok", json={"target_min": 30}, headers=self.h)
        self.assertEqual(r.status, 400)
        r = await self.client.put("/api/platforms/youtube", json={"target_min": 10}, headers=self.h)
        self.assertEqual(r.status, 400)
        r = await self.client.put("/api/platforms/tiktok", json={"cta": "no links here"}, headers=self.h)
        self.assertEqual(r.status, 400)
        r = await self.client.put("/api/platforms/youtube", json={"target_min": 25, "resolution": "1080p"}, headers=self.h)
        self.assertEqual(r.status, 200)
        self.assertEqual((await r.json())["target_min"], 25)

    async def test_script_edit_invalidates_downstream_and_subtitle_validation(self):
        p = await self.new_project()
        pid = p["id"]
        self.assertEqual((await self.client.get(f"/api/projects/{pid}/script")).status, 404)
        pipeline.save_script(pid, fx.sections()[:2], provider="fixture")
        store.write_json_file(pid, "cues", "cues.json", {"cues": [{"start": 0, "end": 2, "my": "က", "en": "a", "sec": 0}, {"start": 2.2, "end": 4, "my": "ခ", "en": "b", "sec": 0}], "duration": 4.5})
        (store.project_path(pid) / "v.mp4").write_bytes(b"x" * 20000)
        store.save_file(pid, "video", store.project_path(pid) / "v.mp4", 4.5)
        s = await (await self.client.get(f"/api/projects/{pid}/script")).json()
        self.assertEqual((s["edited"], s["stats"]["sentences"]), (False, 16))
        bad = await self.client.put(f"/api/projects/{pid}/script", json={"sections": [{"title": "t", "items": []}]}, headers=self.h)
        self.assertEqual(bad.status, 400)
        r = await self.client.put(f"/api/projects/{pid}/script", json={"sections": [{"title": "t", "kind": "story", "items": [{"my": "မင်္ဂလာပါ", "en": "Hello"}]}]}, headers=self.h)
        self.assertEqual(r.status, 200)
        self.assertTrue((await r.json())["edited"])
        self.assertIsNone(store.get_file_by_kind(pid, "video"))  # downstream output dropped
        self.assertIsNone(store.get_file_by_kind(pid, "cues"))
        # subtitles
        store.write_json_file(pid, "cues", "cues.json", {"cues": [{"start": 0, "end": 2, "my": "က", "en": "a", "sec": 0}, {"start": 2.2, "end": 4, "my": "ခ", "en": "b", "sec": 0}], "duration": 4.5})
        sv = await (await self.client.get(f"/api/projects/{pid}/subtitles")).json()
        self.assertEqual(len(sv["cues"]), 2)
        overlap = [{"start": 0, "end": 3, "my": "က", "en": "a"}, {"start": 2, "end": 4, "my": "ခ", "en": "b"}]
        self.assertEqual((await self.client.put(f"/api/projects/{pid}/subtitles", json={"cues": overlap}, headers=self.h)).status, 400)
        past = [{"start": 0, "end": 99, "my": "က", "en": "a"}]
        self.assertEqual((await self.client.put(f"/api/projects/{pid}/subtitles", json={"cues": past}, headers=self.h)).status, 400)
        ok = [{"start": 0, "end": 2, "my": "က", "en": "a"}, {"start": 2.5, "end": 4, "my": "ခ", "en": "b2"}]
        r = await self.client.put(f"/api/projects/{pid}/subtitles", json={"cues": ok}, headers=self.h)
        self.assertEqual(r.status, 200, await r.text())
        self.assertIn("b2", store.file_path(pid, "srt_en").read_text("utf-8"))
        r = await self.post(f"/api/projects/{pid}/subtitles/shift", json={"seconds": 0.5})
        self.assertAlmostEqual((await r.json())["cues"][0]["start"], 0.5)
        self.assertEqual((await self.post(f"/api/projects/{pid}/subtitles/shift", json={"seconds": 99})).status, 400)

    async def test_file_download_is_confined_and_delete_needs_confirm(self):
        p = await self.new_project()
        pipeline.save_script(p["id"], fx.sections()[:1])
        f = store.get_file_by_kind(p["id"], "script_txt")
        r = await self.client.get(f"/api/files/{f['id']}/download")
        self.assertEqual(r.status, 200)
        self.assertIn("attachment", r.headers["Content-Disposition"])
        with db.tx() as c:  # a tampered DB row pointing outside the data dir must not be served
            c.execute("UPDATE project_files SET path='/etc/hostname' WHERE id=?", (f["id"],))
        self.assertEqual((await self.client.get(f"/api/files/{f['id']}/download")).status, 404)
        self.assertEqual((await self.client.delete(f"/api/files/{f['id']}", headers=self.h)).status, 400)

    async def test_video_source_upload_requires_rights_and_disables_image_assets(self):
        p = await self.new_project()
        lock = api._video_upload_lock(p["id"])
        lock.acquire()
        try:
            blocked = await self.post(f"/api/projects/{p['id']}/run")
            self.assertEqual((blocked.status, (await blocked.json())["code"]), (409, "video_upload_busy"))
        finally:
            lock.release()
        import aiohttp
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.mp4"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24",
                            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", "8", "-shortest",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source)],
                           check=True, timeout=60)
            payload = source.read_bytes()
            def video_form(declaration=True):
                fd = aiohttp.FormData()
                if declaration:
                    fd.add_field("declaration", "yes")
                fd.add_field("title", "Synthetic moving test")
                fd.add_field("file", payload, filename="source.mp4", content_type="video/mp4")
                return fd
            # Upload succeeds without a rights checkbox; metadata remains unverified.
            uploaded = await self.post(f"/api/projects/{p['id']}/video-source", data=video_form(False))
            self.assertEqual(uploaded.status, 201, await uploaded.text())
            result = await uploaded.json()
            self.assertTrue(result["video"]["duration"] >= 7.5)
            source_meta = store.read_json_file(p["id"], "source_video")
            self.assertFalse(source_meta["rights_declaration"])
            self.assertEqual(source_meta["rights_basis"], "user_provided")
            self.assertFalse(source_meta["rights_verified"])
            status = await (await self.client.get(f"/api/projects/{p['id']}/video-source")).json()
            self.assertTrue(status["ready"])
            self.assertFalse(status["analysis_ready"])
        fd = aiohttp.FormData()
        fd.add_field("declaration", "yes")
        fd.add_field("file", b"\x89PNG\r\n\x1a\n" + b"0" * 64, filename="poster.png", content_type="image/png")
        image = await self.post(f"/api/projects/{p['id']}/assets/upload", data=fd)
        self.assertEqual((image.status, (await image.json())["code"]), (410, "video_only"))

    async def test_upload_validation(self):
        p = await self.new_project()
        import aiohttp
        def form(data, **fields):
            fd = aiohttp.FormData()
            for k, v in fields.items():
                fd.add_field(k, v)
            fd.add_field("file", data, filename="x.bin")
            return fd
        r = await self.client.post("/api/voice/profiles", data=form(b"not audio at all", name="me", consent="yes"), headers=self.h)
        self.assertEqual((r.status, (await r.json())["code"]), (400, "invalid_file"))
        r = await self.client.post("/api/voice/profiles", data=form(b"OggS" + b"\0" * 100, name="me"), headers=self.h)
        self.assertEqual((await r.json())["code"], "consent_required")
        r = await self.client.post(f"/api/projects/{p['id']}/assets/upload", data=form(b"<script>alert(1)</script>", license="own-work", declaration="yes"), headers=self.h)
        self.assertEqual((await r.json())["code"], "invalid_file")
        r = await self.client.post(f"/api/projects/{p['id']}/assets/upload", data=form(b"\x89PNG\r\n\x1a\n" + b"0" * 50, license="own-work"), headers=self.h)
        self.assertEqual((await r.json())["code"], "declaration_required")


class AutomationApiTests(ApiBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.login()

    async def test_state_machine_and_run_now_idempotency(self):
        a = await (await self.client.get("/api/automation")).json()
        self.assertEqual(a["state"], "stopped")
        self.assertEqual((await self.post("/api/automation/pause")).status, 409)
        self.assertEqual((await self.post("/api/automation/stop")).status, 409)
        a = await (await self.post("/api/automation/start")).json()
        self.assertEqual(a["state"], "running")
        self.assertIsNotNone(a["next_run"])
        self.assertEqual((await (await self.post("/api/automation/pause")).json())["state"], "paused")
        self.assertEqual((await (await self.post("/api/automation/resume")).json())["state"], "running")
        r1 = await (await self.post("/api/automation/run-now")).json()
        r2 = await (await self.post("/api/automation/run-now")).json()
        self.assertIn("job", r1)
        self.assertEqual(r1["job"]["id"], r2["job"]["id"])
        self.assertTrue(r2["already_ran_today"])
        self.assertEqual(db.one("SELECT COUNT(*) n FROM jobs WHERE idem_key LIKE 'daily:%'")["n"], 1)
        await self.post("/api/automation/stop")  # cancels queued automatic jobs
        self.assertEqual(db.one("SELECT status FROM jobs WHERE idem_key LIKE 'daily:%'")["status"], "cancelled")

    async def test_internal_tick_only_autostarts_when_explicitly_enabled(self):
        with patch.dict(os.environ, {"NEXORA_CRON_TOKEN": "x" * 32}, clear=False):
            with patch.dict(os.environ, {"NEXORA_CRON_AUTO_START": ""}, clear=False):
                with patch.object(worker, "set_automation_state") as start:
                    r = await self.client.post("/api/internal/tick", headers={"X-NEXORA-Cron-Token": "x" * 32})
                    self.assertEqual(r.status, 200)
                    self.assertFalse((await r.json())["auto_start_enabled"])
                    start.assert_not_called()
            with patch.dict(os.environ, {"NEXORA_CRON_AUTO_START": "1"}, clear=False):
                with patch.object(worker, "set_automation_state") as start:
                    r = await self.client.post("/api/internal/tick", headers={"X-NEXORA-Cron-Token": "x" * 32})
                    self.assertEqual(r.status, 200)
                    payload = await r.json()
                    self.assertTrue(payload["auto_start_enabled"])
                    start.assert_called_once_with("running")

    async def test_settings_validation(self):
        for bad in ({"schedule": "25:99"}, {"platforms": {"youtube": False, "facebook": False, "tiktok": False}}, {"retry": {"max_attempts": 99}}, {"publish_mode": "yolo"}):
            r = await self.client.put("/api/automation/settings", json=bad, headers=self.h)
            self.assertEqual(r.status, 400, bad)
        r = await self.client.put("/api/automation/settings", json={"schedule": "7:05", "publish_mode": "draft"}, headers=self.h)
        self.assertEqual((await r.json())["schedule"], "07:05")

    async def test_integrations_report_not_configured_honestly(self):
        self.assertEqual((await self.post("/api/telegram/test", json={})).status, 409)
        self.assertEqual((await self.post("/api/telegram/action", json={"action": "status"})).status, 409)
        self.assertEqual((await self.post("/api/ai/test", json={"provider": "openai"})).status, 409)
        t = await (await self.client.get("/api/telegram")).json()
        self.assertFalse(t["configured"] or t["connected"])
        st = await (await self.client.get("/api/platforms/status")).json()
        self.assertEqual(st["platforms"]["tiktok"]["method"], "draft")
        self.assertFalse(st["platforms"]["youtube"]["publish_ready"])


if __name__ == "__main__":
    unittest.main()
