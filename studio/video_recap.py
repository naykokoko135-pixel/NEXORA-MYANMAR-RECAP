"""Video-first recap source analysis.

Only user-owned, licensed, public-domain or otherwise authorised source videos may be uploaded.
The module probes real video streams, samples moving footage for multimodal scene analysis, and
maps narration scenes to source timestamps. It never creates still-image or graphic substitutes.
"""
import base64
import json
import os
import re
import subprocess
from pathlib import Path

import requests

from .base import config


MAX_SOURCE_BYTES = 500 * 1024 * 1024
MAX_ANALYSIS_FRAMES = 24


class VideoSourceError(RuntimeError):
    pass


def probe(path):
    p = Path(path)
    if not p.is_file() or p.stat().st_size < 16 or p.stat().st_size > MAX_SOURCE_BYTES:
        raise VideoSourceError("Video source is missing, empty, or exceeds the 500 MB limit")
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(p)],
            capture_output=True, text=True, timeout=45, check=True,
        )
        data = json.loads(r.stdout)
    except Exception as exc:
        raise VideoSourceError("ffprobe could not read this video file") from exc
    streams = [s for s in data.get("streams", []) if s.get("codec_type") == "video"]
    if not streams:
        raise VideoSourceError("Uploaded file has no video stream")
    v = streams[0]
    try:
        duration = float(data.get("format", {}).get("duration") or v.get("duration") or 0)
        width, height = int(v["width"]), int(v["height"])
    except (TypeError, ValueError, KeyError):
        raise VideoSourceError("Video metadata is incomplete")
    if duration < 5 or width < 160 or height < 120:
        raise VideoSourceError("Video must be at least 5 seconds and 160x120 pixels")
    return {"duration": duration, "width": width, "height": height, "codec": v.get("codec_name", ""),
            "size": p.stat().st_size, "fps": v.get("avg_frame_rate", "")}


def _extract_frames(path, duration, workdir):
    count = min(MAX_ANALYSIS_FRAMES, max(6, int(duration // 12) + 1))
    times = sorted({round(min(duration - 0.5, max(0.2, duration * i / count)), 2) for i in range(count)})
    frames = []
    for i, stamp in enumerate(times):
        out = Path(workdir) / f"analysis_{i:02d}.jpg"
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", str(stamp), "-i", str(path), "-frames:v", "1",
             "-vf", "scale=640:-2", "-q:v", "6", str(out)],
            capture_output=True, text=True, timeout=30,
        )
        if r.returncode == 0 and out.is_file() and out.stat().st_size:
            frames.append({"time": stamp, "path": out})
    if len(frames) < 3:
        raise VideoSourceError("Could not extract enough frames to analyse the video")
    return frames


def _gemini_batch(frames, title):
    key = os.getenv("GEMINI_API_KEY", "") or config.GEMINI_KEY
    if not key:
        raise VideoSourceError("Video analysis needs GEMINI_API_KEY; add it in Render environment settings")
    model = os.getenv("NEXORA_VISION_MODEL", "gemini-2.5-flash")
    parts = [{
        "text": (
            f"Analyse these sampled frames from the authorised source video '{title}'. "
            "The timestamp before each image is the exact source-video time in seconds. "
            "Describe only visible evidence; do not guess names or events not visible. "
            "Identify recurring visible characters by appearance/role, physical actions, setting, mood, "
            "and whether the moment is story-important. Return strict JSON only: "
            '{"frames":[{"time":0,"description":"...","characters":["..."],"actions":["..."],'
            '"setting":"...","mood":"...","importance":1}],"overall_summary":"..."} '
            "Keep frame times exactly as supplied. importance is an integer 1-5."
        )
    }]
    for frame in frames:
        parts.append({"text": f"Source timestamp: {frame['time']} seconds"})
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(frame["path"].read_bytes()).decode("ascii")}})
    try:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            params={"key": key},
            json={"contents": [{"role": "user", "parts": parts}],
                  "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json", "maxOutputTokens": 4096}},
            timeout=180,
        )
    except requests.RequestException as exc:
        raise VideoSourceError(f"Video vision request failed: {str(exc)[:160]}") from exc
    if r.status_code != 200:
        raise VideoSourceError(f"Video vision provider returned HTTP {r.status_code}: {r.text[:180]}")
    try:
        raw = "".join(x.get("text", "") for x in r.json()["candidates"][0]["content"]["parts"])
        data = json.loads(raw)
        rows = data.get("frames", [])
        if not isinstance(rows, list) or not rows:
            raise ValueError("empty frame analysis")
        return rows, str(data.get("overall_summary", ""))
    except Exception as exc:
        raise VideoSourceError("Vision model returned invalid scene-analysis JSON") from exc


def analyse(path, title, workdir):
    meta = probe(path)
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    frames = _extract_frames(path, meta["duration"], workdir)
    all_rows, summaries = [], []
    # Small batches keep image payloads and peak memory bounded on Render's 512 MB plan.
    for i in range(0, len(frames), 6):
        rows, summary = _gemini_batch(frames[i:i + 6], title)
        all_rows.extend(rows)
        if summary:
            summaries.append(summary)
    clean = []
    for row in all_rows:
        try:
            stamp = float(row.get("time"))
        except (TypeError, ValueError):
            continue
        clean.append({
            "time": max(0.0, min(meta["duration"] - 0.5, stamp)),
            "description": str(row.get("description", ""))[:700],
            "characters": [str(x)[:100] for x in row.get("characters", [])[:8]],
            "actions": [str(x)[:120] for x in row.get("actions", [])[:8]],
            "setting": str(row.get("setting", ""))[:180],
            "mood": str(row.get("mood", ""))[:120],
            "importance": max(1, min(5, int(row.get("importance", 1) or 1))),
        })
    clean.sort(key=lambda x: x["time"])
    if len(clean) < 3:
        raise VideoSourceError("AI did not return enough timestamped scene observations")
    narrative = "\n".join(
        f"[{x['time']:.1f}s] {x['description']} Characters: {', '.join(x['characters'])}. "
        f"Actions: {', '.join(x['actions'])}. Setting: {x['setting']}. Mood: {x['mood']}."
        for x in clean
    )
    return {"video": meta, "title": title, "frames": clean, "overall_summary": " ".join(summaries)[:2500],
            "story_notes": narrative[:18000], "analysis_method": "Gemini multimodal sampled-frame analysis"}


def choose_frame(scene, frames):
    """Choose the closest visual moment to the narration cue, with chronology as a deterministic tie-break."""
    text = (str(scene.get("en", "")) + " " + str(scene.get("my", ""))).lower()
    words = {w for w in re.findall(r"[a-z0-9]{3,}", text)}
    if not frames:
        raise VideoSourceError("No analysed source-video frames are available")
    ranked = []
    for i, frame in enumerate(frames):
        desc = " ".join([frame.get("description", ""), *frame.get("characters", []), *frame.get("actions", []), frame.get("setting", "")]).lower()
        tokens = set(re.findall(r"[a-z0-9]{3,}", desc))
        score = len(words & tokens)
        ranked.append((score, frame.get("importance", 1), -i, frame))
    return max(ranked, key=lambda x: (x[0], x[1], x[2]))[3]
