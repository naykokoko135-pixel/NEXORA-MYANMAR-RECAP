"""Source-video attach/validation regressions. Real ffmpeg-made fixtures; no network, no AI."""
import json
import subprocess
import tempfile
from pathlib import Path

import aiohttp

from studio import core, db, pipeline, store, video_recap
from studio_tests.test_api import ApiBase


def make_video(path, seconds=8, size="320x240", audio=True):
    webm = str(path).endswith(".webm")
    vc = ["-c:v", "libvpx", "-b:v", "300k"] if webm else ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    ac = ["-c:a", "libopus" if webm else "aac"]
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=24"]
    if audio:
        cmd += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", *ac, "-shortest"]
    cmd += ["-t", str(seconds), *vc, str(path)]
    subprocess.run(cmd, check=True, timeout=120)
    return Path(path).read_bytes()


def form(data, filename="source.mp4", ctype="video/mp4", **fields):
    fd = aiohttp.FormData()
    for k, v in fields.items():
        fd.add_field(k, v)
    fd.add_field("file", data, filename=filename, content_type=ctype)
    return fd


class SourceUploadTests(ApiBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.login()
        r = await self.post("/api/projects", json={"title": "Upload Test", "platform": "tiktok", "category": "International Movies", "country": "JP", "autostart": False})
        self.assertEqual(r.status, 201, await r.text())
        self.pid = (await r.json())["id"]
        self.tmp = tempfile.TemporaryDirectory()
        self.good = make_video(Path(self.tmp.name) / "good.mp4")

    async def asyncTearDown(self):
        self.tmp.cleanup()
        await super().asyncTearDown()

    async def up(self, data, **kw):
        return await self.post(f"/api/projects/{self.pid}/video-source", data=form(data, **kw))

    def test_source_limit_is_configurable_and_exceeds_old_500mb_ceiling(self):
        self.assertGreater(video_recap.MAX_SOURCE_BYTES, 500 * 1024 * 1024)
        self.assertEqual(video_recap.source_limit_mb(), video_recap.MAX_SOURCE_BYTES // (1024 * 1024))

    async def test_upload_without_checkbox_is_accepted_and_unverified(self):
        r = await self.up(self.good)
        self.assertEqual(r.status, 201, await r.text())
        meta = video_recap.source_for_project(self.pid)
        self.assertTrue(Path(meta["path"]).is_file())
        self.assertFalse(meta["rights_declaration"])
        self.assertEqual(meta["rights_basis"], "user_provided")
        self.assertFalse(meta["rights_verified"])
        self.assertFalse(meta["license_metadata_verified"])
        self.assertIn("not independently verified", meta["license"])
        meta, path = video_recap.require_source(self.pid, core.DATA_DIR)
        self.assertIn(f"{self.pid}", str(path))
        st = await (await self.client.get(f"/api/projects/{self.pid}/video-source")).json()
        self.assertTrue(st["ready"])
        self.assertTrue(st["download_url"])
        downloaded = await self.client.get("/api" + st["download_url"])
        self.assertEqual(downloaded.status, 200)
        self.assertEqual(await downloaded.read(), self.good)

    async def test_valid_upload_records_unverified_status(self):
        r = await self.up(self.good)
        self.assertEqual(r.status, 201, await r.text())
        meta = video_recap.source_for_project(self.pid)
        self.assertTrue(Path(meta["path"]).is_file())
        self.assertFalse(meta["rights_declaration"])
        self.assertEqual(meta["rights_basis"], "user_provided")
        self.assertFalse(meta["rights_verified"])
        self.assertFalse(meta["license_metadata_verified"])
        self.assertIn("not independently verified", meta["license"])
        meta, path = video_recap.require_source(self.pid, core.DATA_DIR)
        self.assertIn(f"{self.pid}", str(path))
        st = await (await self.client.get(f"/api/projects/{self.pid}/video-source")).json()
        self.assertTrue(st["ready"])

    async def test_webm_mov_accepted_without_declaration(self):
        r = await self.up(self.good)
        self.assertEqual(r.status, 201)
        self.assertFalse(video_recap.source_for_project(self.pid)["rights_declaration"])
        webm = make_video(Path(self.tmp.name) / "t.webm")
        r = await self.up(webm, filename="t.webm", ctype="video/webm")
        self.assertEqual(r.status, 201, await r.text())
        mov = make_video(Path(self.tmp.name) / "t.mov")
        r = await self.up(mov, filename="t.mov", ctype="video/quicktime")
        self.assertEqual(r.status, 201, await r.text())

    async def test_corrupted_file_is_rejected_technically(self):
        r = await self.up(self.good[:200] + b"\x00garbage" * 50)
        self.assertEqual((r.status, (await r.json())["code"]), (422, "invalid_video"))
        self.assertIsNone(video_recap.source_for_project(self.pid))

    async def test_unsupported_file_type_rejected(self):
        r = await self.up(b"<html>not a video</html>", filename="x.mp4")
        self.assertEqual((r.status, (await r.json())["code"]), (400, "invalid_video"))
        r = await self.up(b"\x89PNG\r\n\x1a\n" + b"0" * 200, filename="poster.png", ctype="image/png")
        self.assertEqual(r.status, 400)

    async def test_audio_only_mp4_has_no_video_stream(self):
        p = Path(self.tmp.name) / "a.m4a"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=330:duration=8", "-c:a", "aac", "-f", "mp4", str(p)], check=True)
        r = await self.up(p.read_bytes())
        body = await r.json()
        self.assertEqual(r.status, 422)
        self.assertIn("no video stream", body["error"].lower() if "error" in body else json.dumps(body).lower())

    async def test_too_short_video_rejected(self):
        r = await self.up(make_video(Path(self.tmp.name) / "s.mp4", seconds=2))
        self.assertEqual(r.status, 422)

    async def test_still_image_encoded_as_video_is_not_special_cased_but_images_are_refused(self):
        r = await self.post(f"/api/projects/{self.pid}/assets/upload", data=form(b"\x89PNG\r\n\x1a\n" + b"0" * 64, filename="p.png", ctype="image/png", declaration="yes"))
        self.assertEqual((r.status, (await r.json())["code"]), (410, "video_only"))


class SourceResolutionTests(ApiBase):
    """Research-stage error regression: precise causes instead of 'Upload an owned/licensed source video...'."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.login()
        r = await self.post("/api/projects", json={"title": "Resolve Test", "platform": "tiktok", "category": "International Movies", "country": "JP", "autostart": False})
        self.pid = (await r.json())["id"]
        self.tmp = tempfile.TemporaryDirectory()
        self.data = make_video(Path(self.tmp.name) / "g.mp4")

    async def asyncTearDown(self):
        self.tmp.cleanup()
        await super().asyncTearDown()

    def ctx(self):
        job = {"id": 0, "stage": "research"}
        return pipeline.Ctx(job, self.pid, lambda: None)

    async def test_not_attached_triggers_automatic_discovery_without_upload_prompt(self):
        from unittest.mock import patch
        with patch("studio.auto_source.attach_project_source", side_effect=RuntimeError("No permitted moving video found")) as discover:
            with self.assertRaises(pipeline.StageError) as cm:
                pipeline.stage_research(self.ctx())
        discover.assert_called_once_with(self.pid)
        self.assertIn("Automatic video discovery could not find", str(cm.exception))
        self.assertNotIn("Upload one in Recap Studio", str(cm.exception))
        self.assertFalse(cm.exception.recoverable)

    async def test_missing_previous_source_retries_automatic_discovery(self):
        from unittest.mock import patch
        self.assertEqual((await self.post(f"/api/projects/{self.pid}/video-source", data=form(self.data, declaration="yes"))).status, 201)
        meta = video_recap.source_for_project(self.pid)
        Path(meta["path"]).unlink()
        with patch("studio.auto_source.attach_project_source", side_effect=RuntimeError("No permitted moving video found")) as discover:
            with self.assertRaises(pipeline.StageError) as cm:
                pipeline.stage_research(self.ctx())
        discover.assert_called_once_with(self.pid)
        self.assertIn("Automatic video discovery could not find", str(cm.exception))
        with self.assertRaises(video_recap.SourceMissing) as sm:
            video_recap.require_source(self.pid, core.DATA_DIR)
        self.assertEqual(sm.exception.code, "file_missing")
    async def test_stale_recorded_path_is_recovered_from_project_folder(self):
        self.assertEqual((await self.post(f"/api/projects/{self.pid}/video-source", data=form(self.data, declaration="yes"))).status, 201)
        rec = store.read_json_file(self.pid, "source_video")
        real = rec["path"]
        rec["path"] = "/old/data/dir/projects/x/source_video.mp4"
        store.write_json_file(self.pid, "source_video", "source_video.json", rec)
        db.one("SELECT 1")
        with db.tx() as c:  # drop the media row too (as after a restore from backup)
            c.execute("DELETE FROM project_files WHERE project_id=? AND kind='source_video_media'", (self.pid,))
        meta, path = video_recap.require_source(self.pid, core.DATA_DIR)
        self.assertEqual(str(path), real)

    async def test_path_outside_data_dir_is_refused(self):
        outside = Path(self.tmp.name) / "evil.mp4"
        outside.write_bytes(self.data)
        store.write_json_file(self.pid, "source_video", "source_video.json", {"path": str(outside), "filename": "evil.mp4"})
        with self.assertRaises(video_recap.SourceMissing) as sm:
            video_recap.require_source(self.pid, core.DATA_DIR)
        self.assertEqual(sm.exception.code, "outside_data_dir")
