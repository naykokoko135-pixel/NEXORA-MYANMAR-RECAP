"""End-to-end acceptance through the REAL HTTP API with an uploaded source video.

    python -m studio.e2e_upload_acceptance --platform tiktok --out /path/report_dir [--source file.mp4]

login -> create project -> multipart upload of the source video -> run pipeline (research/analysis, script, voice, srt, timeline, render, qc,
publish draft) -> poll -> download the MP4 through the API. AI and TTS are the deterministic MOCKS (NEXORA_AI_MOCK=1: no quota, placeholder
text/tones), so this proves the pipeline, upload attachment, renderer and export; it does NOT prove real AI story matching or real Burmese speech.
Without --source a synthetic 12-scene clip (distinct visuals + tones per scene) is generated with ffmpeg.
    CI can pass a separately verified public-domain source to exercise licensed-video upload and rendering.
"""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def make_synthetic_source(path: Path, seconds_per_scene=12, scenes=12, size="640x360"):
    parts = []
    srcs = ["testsrc2", "mandelbrot", "smptebars", "rgbtestsrc", "gradients", "cellauto", "life", "sierpinski"]
    for i in range(scenes):
        s = srcs[i % len(srcs)]
        extra = ":rate=30" if s in ("mandelbrot", "sierpinski", "cellauto") else ""
        out = path.parent / f"_s{i:02d}.mp4"
        vf = f"hue=h={i * 30},drawtext=text='SCENE {i + 1}':fontsize=64:fontcolor=white:box=1:boxcolor=black@0.5:x=(w-tw)/2:y=(h-th)/2"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"{s}=size={size}{extra}", "-f", "lavfi", "-i", f"sine=f={200 + 60 * i}:sample_rate=44100",
                        "-t", str(seconds_per_scene), "-vf", f"{vf},fps=30,format=yuv420p", "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", "-b:a", "96k", "-shortest", str(out)], check=True)
        parts.append(out)
    lst = path.parent / "_list.txt"
    lst.write_text("".join(f"file '{p.resolve()}'\n" for p in parts))
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(path)], check=True)
    for p in parts:
        p.unlink(missing_ok=True)
    lst.unlink(missing_ok=True)
    return path


async def run(a):
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="nexora-e2e-"))
    os.environ.update({"DATA_DIR": str(root / "data"), "WORK_DIR": str(root / "work"), "OUT_DIR": str(root / "out"), "STATE_DIR": str(root / "state"),
                       "VOICE_PROFILE_DB_PATH": str(root / "voices"), "NEXORA_ADMIN_PASSWORD": "e2e-admin-password-123"})
    if a.live_ai:
        os.environ.pop("NEXORA_AI_MOCK", None)
        if not any(os.getenv(k) for k in ("GEMINI_API_KEY_1", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3", "GEMINI_API_KEY")):
            raise RuntimeError("--live-ai requires a configured Gemini API key for full-video analysis")
    else:
        os.environ["NEXORA_AI_MOCK"] = "1"
        for k in ("GEMINI_API_KEY", "OPENAI_API_KEY", "RENDER"):
            os.environ.pop(k, None)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from aiohttp import FormData, web
    from aiohttp.test_utils import TestClient, TestServer
    from studio import api, core, db, settings, worker, store

    core.configure(data_dir=root / "data", work_dir=root / "work" / "studio")
    db.migrate()
    src = Path(a.source) if a.source else make_synthetic_source(out / "e2e_source.mp4")
    report = {"mode": "live-ai+real-tts through real HTTP API" if a.live_ai else "mock-ai+mock-tts through real HTTP API",
              "live_ai": bool(a.live_ai), "platform": a.platform, "title": a.title, "source": str(src), "source_user_provided": bool(a.source), "steps": []}
    app = api.mount(web.Application(), start_engine=True)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        r = await client.post("/api/auth/login", json={"password": "e2e-admin-password-123"})
        assert r.status == 200, await r.text()
        h = {"X-CSRF-Token": (await r.json())["csrf"]}
        r = await client.post("/api/projects", headers=h, json={"title": a.title, "platform": a.platform, "category": a.category, "country": a.country, "autostart": False})
        assert r.status in (200, 201), await r.text()
        pid = (await r.json())["id"]
        fd = FormData()
        fd.add_field("title", a.title)
        fd.add_field("file", src.read_bytes(), filename=src.name, content_type="video/mp4")
        r = await client.post(f"/api/projects/{pid}/video-source", headers=h, data=fd)
        report["upload"] = {"status": r.status, "body": await r.json()}
        assert r.status == 201, report["upload"]
        r = await client.post(f"/api/projects/{pid}/run", headers=h, json={"from_stage": "research"})
        assert r.status == 200, await r.text()
        t0, last = time.time(), None
        while time.time() - t0 < a.timeout:
            await asyncio.sleep(3)
            detail = await (await client.get(f"/api/projects/{pid}", headers=h)).json()
            p = detail["project"]
            cur = (p.get("status"), p.get("stage"), round(p.get("progress", 0)))
            if cur != last:
                print("  ", cur, flush=True)
                last = cur
            if p.get("status") in ("ready_to_publish", "published", "failed", "cancelled"):
                break
            resume = db.one("SELECT MIN(not_before) t FROM jobs WHERE project_id=? AND status='queued'", (pid,)) if p.get("status") == "paused" else None
            if resume and (resume["t"] or 0) > t0 + a.timeout:  # cannot resume inside this run: fail now instead of idling
                break
        report.update(final_status=p.get("status"), error=p.get("error"), elapsed_s=round(time.time() - t0, 1))
        files = {f["kind"]: f for f in p.get("files", [])}
        report["files"] = {k: {"size": f.get("size"), "duration": f.get("duration")} for k, f in files.items()}
        if "video" in files:
            r = await client.get(f"/api/files/{files['video']['id']}/download", headers=h)
            data = await r.read()
            report["download"] = {"status": r.status, "bytes": len(data)}
            mp4 = out / f"{a.platform}_recap_e2e.mp4"
            mp4.write_bytes(data)
            report["mp4"] = str(mp4)
        report["log_tail"] = [f"[{l.get('stage')}] {l.get('msg')}"[:260] for l in detail.get("logs", [])[-80:]]
        # Export the actual content artifacts so acceptance reviews story, voice and captions,
        # not just the MP4 container and successful pipeline status.
        artifact_map = {
            "narration_mp3": ("audio_mp3", "narration.mp3"),
            "subtitles_burmese": ("srt_my", "subtitles_my.srt"),
            "subtitles_english": ("srt_en", "subtitles_en.srt"),
            "video_analysis": ("video_analysis", "video_analysis.json"),
            "script": ("script", "script.json"),
            "script_text": ("script_txt", "script.txt"),
            "voice_cues": ("cues", "voice_cues.json"),
            "qc_report": ("qc", "qc_report.json"),
        }
        report["content_artifacts"] = {}
        for label, (kind, filename) in artifact_map.items():
            source_file = store.file_path(pid, kind)
            if source_file and Path(source_file).is_file():
                dest = out / filename
                dest.write_bytes(Path(source_file).read_bytes())
                report["content_artifacts"][label] = {"file": filename, "size": dest.stat().st_size}
        cues_doc = store.read_json_file(pid, "cues") or {}
        report["voice"] = {k: cues_doc.get(k) for k in ("engine", "quality", "voice", "duration", "notes")}
        report["content_qc_required"] = True
    finally:
        await client.close()
        worker.engine.stop()
    (out / f"{a.platform}_e2e_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), "utf-8")
    print(json.dumps({k: report.get(k) for k in ("final_status", "error", "elapsed_s", "mp4", "download")}, ensure_ascii=False, indent=1, default=str))
    return 0 if report.get("final_status") in ("ready_to_publish", "published") and report.get("mp4") else 1


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", default="tiktok", choices=["youtube", "facebook", "tiktok"])
    ap.add_argument("--source", default="")
    ap.add_argument("--out", required=True)
    ap.add_argument("--timeout", type=int, default=1800)
    ap.add_argument("--live-ai", action="store_true", help="Use real Gemini/OpenAI routing and real Burmese neural TTS; never enable mock mode")
    ap.add_argument("--title", default="E2E Upload Test")
    ap.add_argument("--category", default="International Movies", choices=["Anime", "3D Animation", "Cartoon", "Donghua", "International Movies", "Drama", "TV Series"])
    ap.add_argument("--country", default="US")
    return asyncio.run(run(ap.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
