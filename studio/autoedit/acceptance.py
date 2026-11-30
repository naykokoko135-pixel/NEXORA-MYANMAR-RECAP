"""Acceptance run for the auto-editor on REAL media, through the production code path (runner.render_variants).

    python -m studio.autoedit.acceptance youtube25 --report /tmp/yt.json
    python -m studio.autoedit.acceptance facebook25
    python -m studio.autoedit.acceptance tiktok          # 25-min master -> real highlight cut, 4-7 min vertical

What is real: segmenting, motion/transitions, ASS captions, audio mix, highlight section selection, audio splicing, mux, pause/resume, QC checks.
What is stand-in (this sandbox has no network/TTS): narration is a speech-band tone burst per cue (so cue timing can be measured), images are generated
gradients registered as verified assets, and the duration limits are PR #228's 20-30 min for YouTube/Facebook (main still says 46-60).
Writes a JSON report with timing, peak memory, CPU seconds and every check; exit code 1 if any check fails.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import resource
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

SCEN = {
    "youtube25": {"platform": "youtube", "targets": ["youtube"], "master_min": 25, "expect": (20, 30), "size": (1280, 720)},
    "facebook25": {"platform": "facebook", "targets": ["facebook"], "master_min": 25, "expect": (20, 30), "size": (1280, 720)},
    "tiktok": {"platform": "youtube", "targets": ["tiktok"], "master_min": 25, "expect": (4, 7), "size": (720, 1280)},
}
SECTION_TITLES = ["နိဒါန်း", "Setting the scene", "ဇာတ်ဆောင်များ", "The turning point", "အကျပ်အတည်း", "Aftermath", "အဆုံးသတ်", "Themes"]


def make_master(d: Path, minutes: float, per_section=9):
    """Cues (~4.5-6 s each, sections of ~50 s) + narration where every cue is a tone burst at [start+0.2, end-0.4]."""
    MY = ["မင်္ဂလာပါ၊ ဒီနေ့ ရုပ်ရှင်ဇာတ်လမ်းကို ပြောပြပေးမယ်။", "ဇာတ်လိုက်က ရွာလေးတစ်ရွာမှာ အေးအေးချမ်းချမ်း နေထိုင်ခဲ့တာပါ၊ ဒါပေမယ့် တစ်နေ့မှာတော့ ဘဝက ပြောင်းလဲသွားပါတယ်။",
          "အဲဒီနောက်မှာ သူက ခရီးထွက်ဖို့ ဆုံးဖြတ်လိုက်ပါတယ်။", "လမ်းခရီးမှာ သူငယ်ချင်းအသစ်တွေနဲ့ တွေ့ဆုံခဲ့ပြီး စွန့်စားခန်းတွေ ကြုံတွေ့ခဲ့ရတယ်။"]
    total, cues, t, i = minutes * 60, [], 0.0, 0
    while True:
        dur = 4.5 + (i % 4) * 0.5
        if t + dur > total:
            break
        cues.append({"start": round(t, 3), "end": round(t + dur, 3), "my": MY[i % 4], "en": f"Narration line {i + 1}.", "sec": i // per_section})
        t += dur
        i += 1
    end = cues[-1]["end"]
    mp3 = d / "master.mp3"
    parts = []
    for k in range(0, len(cues), 40):  # chunked tone synthesis keeps each ffmpeg expression small
        chunk = cues[k:k + 40]
        a, z = chunk[0]["start"], chunk[-1]["end"]
        g = "+".join(f"between(t,{c['start'] - a + 0.2:.2f},{c['end'] - a - 0.4:.2f})" for c in chunk)
        f = d / f"part{k // 40:03d}.wav"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"aevalsrc='0.45*sin(2*PI*180*t)*(0.65+0.35*sin(2*PI*3*t))*({g})':d={z - a:.3f}:s=44100",
                        "-c:a", "pcm_s16le", str(f)], check=True)
        parts.append(f)
    lst = d / "parts.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in parts))
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c:a", "libmp3lame", "-b:a", "96k", str(mp3)], check=True)
    for p in parts:
        p.unlink()
    return cues, mp3, end


def silences(path, noise="-40dB", dur=0.25):
    r = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(path), "-af", f"silencedetect=n={noise}:d={dur}", "-f", "null", "-"], capture_output=True, text=True)
    st = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    en = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    if len(st) > len(en):
        en.append(1e9)
    return list(zip(st, en))


def narration_sync(audio, cues, tol=0.2) -> dict:
    """Every retimed cue's speech window [start+0.2, end-0.4] must be voiced in the (spliced) narration, within ``tol`` seconds."""
    sil = silences(audio)
    bad = []
    for c in cues:
        a, z = c["start"] + 0.2 + tol, c["end"] - 0.4 - tol
        if z <= a:
            continue
        if any(s < z and e > a for s, e in sil):
            bad.append(round(c["start"], 2))
    return {"ok": not bad, "cues": len(cues), "misaligned": bad[:10], "misaligned_count": len(bad)}


def loudness(path) -> float | None:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(path), "-af", "ebur128=peak=true", "-vn", "-f", "null", "-"], capture_output=True, text=True)
    m = re.findall(r"I:\s+(-?[\d.]+) LUFS", r.stderr)
    return float(m[-1]) if m else None


def probe(path) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name,width,height,r_frame_rate,duration,nb_frames:format=duration,size", "-of", "json", str(path)],
                       capture_output=True, text=True)
    j = json.loads(r.stdout)
    v = next(s for s in j["streams"] if s["codec_type"] == "video")
    a = next(s for s in j["streams"] if s["codec_type"] == "audio")
    n, d = v["r_frame_rate"].split("/")
    return {"vcodec": v["codec_name"], "acodec": a["codec_name"], "w": v["width"], "h": v["height"], "fps": round(int(n) / int(d), 3), "duration": float(j["format"]["duration"]),
            "frames": int(v.get("nb_frames") or 0), "bytes": int(j["format"]["size"])}


class RssSampler(threading.Thread):
    """Polls ffmpeg processes while the engine renders, so the peak reflects the engine only (not the harness's own helper ffmpegs)."""

    def __init__(self):
        super().__init__(daemon=True)
        self.peak_kb, self.peak_cmd, self.stop = 0, "", threading.Event()

    def run(self):
        while not self.stop.is_set():
            rows = [x.split(None, 1) for x in subprocess.run(["ps", "-C", "ffmpeg", "-o", "rss=,args="], capture_output=True, text=True).stdout.splitlines() if x.strip()]
            if rows:
                tot = sum(int(x[0]) for x in rows)  # sum: all concurrent ffmpegs
                if tot > self.peak_kb:
                    self.peak_kb, self.peak_cmd = tot, rows[0][1][:600]
            self.stop.wait(0.25)


def run(name: str, report_path: str | None, slice_s: float, master_min: float | None = None, limits: tuple | None = None) -> dict:
    sc = {**SCEN[name], **({"master_min": master_min} if master_min else {})}
    lo_hi = limits or (20, 30)
    if limits and name != "tiktok":
        sc["expect"] = limits
    root = Path(tempfile.mkdtemp(prefix=f"nexora-accept-{name}-"))
    os.environ["DATA_DIR"] = str(root / "data")
    os.environ.setdefault("NEXORA_RENDER_WORKERS", "1")
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from PIL import Image, ImageDraw
    from studio.base import config
    from studio import acceptance_fixture as fx, assets, core, db, pipeline, settings, store
    from studio.autoedit import quota, runner, verify
    core.configure()
    db.migrate()
    rep = {"scenario": name, "checks": {}, "started": time.strftime("%Y-%m-%d %H:%M:%S"), "slice_s": slice_s}
    t0 = time.time()
    config.PLATFORMS["youtube"] = {**config.PLATFORMS["youtube"], "min": lo_hi[0], "max": lo_hi[1], "target": 25}  # PR #228 spec (20-30 min)
    config.PLATFORMS["facebook"] = {**config.PLATFORMS["facebook"], "min": lo_hi[0], "max": lo_hi[1], "target": 25}
    for pl in ("youtube", "facebook"):
        settings.RULES[pl] = {**settings.RULES[pl], "min": lo_hi[0], "max": lo_hi[1], "target": 25}
    cues, mp3, end = make_master(root, sc["master_min"])
    rep["master"] = {"minutes": round(end / 60, 2), "cues": len(cues), "sections": cues[-1]["sec"] + 1}
    p = store.create_project(sc["platform"], "Acceptance Recap", research=dict(fx.SRC), config={"target_min": (lo_hi[0] + lo_hi[1]) / 2} if sc["platform"] != "tiktok" else None)
    pid = p["id"]
    pdir = store.project_path(pid)
    store.write_json_file(pid, "cues", "cues.json", {"cues": cues, "duration": end})
    store.save_file(pid, "audio_mp3", mp3, end)
    pipeline.save_script(pid, [{"title": SECTION_TITLES[i % len(SECTION_TITLES)], "kind": "story", "items": [{"my": "က", "en": "x"}]} for i in range(cues[-1]["sec"] + 1)], provider="fixture")
    for i, (c1, c2) in enumerate([((30, 60, 120), (200, 120, 40)), ((90, 20, 60), (30, 160, 150)), ((20, 90, 40), (220, 200, 80)), ((120, 40, 40), (40, 40, 140))]):
        im = Image.new("RGB", (1920, 1280), c1)
        d = ImageDraw.Draw(im)
        for y in range(1280):
            d.line([(0, y), (1920, y)], fill=tuple(int(c1[k] * (1 - y / 1280) + c2[k] * (y / 1280)) for k in range(3)))
        for k in range(30):
            d.ellipse([70 * k % 1800, (91 * k) % 1100, 70 * k % 1800 + 140, (91 * k) % 1100 + 140], outline=(255, 255, 255), width=3)
        buf = pdir / f"gen{i}.png"
        im.save(buf)
        a = assets.add_upload(pid, buf.read_bytes(), "own-work", "", f"generated test image {i}")
        with db.tx() as c:
            c.execute("UPDATE source_assets SET verified=1 WHERE id=?", (a["id"],))
    # --- render through the production path, in time slices, resuming exactly like the worker does after a pause
    budget_made = [0]
    real_make = runner.make_budget

    def sliced():
        budget_made[0] += 1
        return quota.Budget(max_run_s=slice_s, slice_resume_s=0)
    runner.make_budget = sliced if slice_s else real_make
    pauses, rounds = 0, 0
    sampler = RssSampler()
    sampler.start()
    while True:
        rounds += 1
        res = runner.render_variants(pid, sc["targets"], log=lambda *a: None)
        st = res[sc["targets"][0]]
        if st["state"] == "paused":
            pauses += 1
            continue
        break
    wall = time.time() - t0
    sampler.stop.set()
    kids, me = resource.getrusage(resource.RUSAGE_CHILDREN), resource.getrusage(resource.RUSAGE_SELF)
    plat = sc["targets"][0]
    rep["variant"] = st
    rep["pauses"], rep["rounds"] = pauses, rounds
    chk = rep["checks"]
    chk["state_done"] = st["state"] == "done"
    if st["state"] == "done":
        out = store.file_path(pid, f"video_{plat}")
        pr = probe(out)
        rep["output"] = {**pr, "file": out.name, "mb": round(pr["bytes"] / 1e6, 1)}
        lo, hi = sc["expect"]
        chk["codec_h264_aac"] = (pr["vcodec"], pr["acodec"]) == ("h264", "aac")
        chk["resolution"] = (pr["w"], pr["h"]) == sc["size"]
        chk["fps_30"] = abs(pr["fps"] - 30) < 0.01
        chk["duration_in_range"] = lo * 60 <= pr["duration"] <= hi * 60
        chk["frames_match_duration"] = abs(pr["frames"] - round(pr["duration"] * 30)) <= 30 if pr["frames"] else False
        chk["mode"] = {"youtube": "full", "facebook": "full", "tiktok": "highlight"}[plat]
        chk["mode_ok"] = st["mode"] == chk["mode"]
        cd_cues = cues
        if plat == "tiktok":
            from studio.autoedit import variants as V
            new_cues, spans = V.select_cut(cues, 5 * 60, 4 * 60, 7 * 60)  # same deterministic selection the runner used
            rep["highlight"] = {"spans": len(spans), "first_span_start": spans[0][0], "last_span_end": spans[-1][1], "source_end": end,
                                "sections_kept": sorted({c["src_sec"] for c in new_cues}), "sections_total": cues[-1]["sec"] + 1}
            chk["keeps_opening_and_closing"] = spans[0][0] == cues[0]["start"] and spans[-1][1] == cues[-1]["end"]
            chk["is_shorter_than_source"] = pr["duration"] < end * 0.5
            nar = pdir / "variants" / plat / "narration.mp3"
            sync = narration_sync(nar, new_cues)
            rep["narration_sync"] = sync
            chk["spliced_narration_in_sync_with_cues"] = sync["ok"]
            cd_cues = new_cues
        tl = {"width": pr["w"], "height": pr["h"], "duration": pr["duration"], "subtitles": "my", "subtitle_cues": [{"start": c["start"], "end": c["end"], "my": c["my"]} for c in cd_cues]}
        lens = verify.check_lengths(out, tl, tolerance=0.3)
        caps = verify.check_burned_subtitles(out, tl, samples=6)
        rep["lengths"], rep["captions"] = lens, caps
        chk["av_lengths_match"] = lens["ok"]
        chk["yellow_burmese_captions"] = caps["ok"]
        lu = loudness(out)
        rep["loudness_lufs"] = lu
        chk["loudness_near_-16"] = lu is not None and abs(lu + 16) <= 2.0
        from studio.autoedit import packaging
        zp = pdir / f"capcut_import_package_{plat}.zip"
        chk["package_written"] = zp.exists()
        if zp.exists():
            pv = packaging.verify_package(zp)
            rep["package"] = pv
            chk["package_contents_verified"] = pv["ok"]
    rep["resources"] = {"wall_s": round(wall, 1), "ffmpeg_cpu_s": round(kids.ru_utime + kids.ru_stime, 1), "python_cpu_s": round(me.ru_utime + me.ru_stime, 1),
                        "peak_ffmpeg_child_rss_mb": round(kids.ru_maxrss / 1024, 1), "peak_engine_ffmpeg_rss_mb": round(sampler.peak_kb / 1024, 1), "peak_ffmpeg_cmd": sampler.peak_cmd, "peak_python_rss_mb": round(me.ru_maxrss / 1024, 1)}
    if st["state"] == "done":
        mins = rep["output"]["duration"] / 60
        rep["resources"]["cpu_s_per_video_min"] = round((kids.ru_utime + kids.ru_stime) / mins, 1)
    rep["ok"] = all(v is True for k, v in chk.items() if isinstance(v, bool))
    if report_path:
        Path(report_path).write_text(json.dumps(rep, indent=1, ensure_ascii=False))
    return rep


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("scenario", choices=sorted(SCEN))
    ap.add_argument("--report")
    ap.add_argument("--master-min", type=float, help="debug: shorter master (the real acceptance uses 25)")
    ap.add_argument("--limits", help="debug: override the YouTube/Facebook min,max minutes, e.g. 2,6")
    ap.add_argument("--slice-seconds", type=float, default=0, help="force a pause after this much render time and resume (0 = no forced pauses)")
    a = ap.parse_args()
    rep = run(a.scenario, a.report, a.slice_seconds, a.master_min, tuple(float(x) for x in a.limits.split(",")) if a.limits else None)
    print(json.dumps({k: rep[k] for k in ("scenario", "ok", "checks", "resources", "pauses") if k in rep}, indent=1))
    sys.exit(0 if rep["ok"] else 1)


if __name__ == "__main__":
    main()
