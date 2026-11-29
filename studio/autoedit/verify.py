"""Checks on the *actual output file*: burned-in yellow Burmese captions really appear, and picture/sound lengths match the timeline."""
from __future__ import annotations

import subprocess

from .engine import probe_duration


def frame_rgb(video, t: float, w: int, h: int) -> bytes:
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, timeout=120)
    return r.stdout if len(r.stdout) == w * h * 3 else b""


def yellow_pixels(rgb: bytes, w: int, h: int, y0: float = 0.5) -> int:
    """Count caption-yellow pixels (high R and G, low B) in the lower part of the frame."""
    n = 0
    start = int(h * y0) * w * 3
    px = memoryview(rgb)[start:]
    for i in range(0, len(px) - 2, 3):
        if px[i] > 225 and px[i + 1] > 190 and px[i + 2] < 90:
            n += 1
    return n


def check_burned_subtitles(video, tl: dict, samples: int = 4, min_pixels: int | None = None) -> dict:
    if min_pixels is None:  # caption size scales with the frame, so does the pixel count we expect (150 px at 720p)
        min_pixels = max(25, int(150 * tl["width"] * tl["height"] / (1280 * 720)))
    cues = [c for c in tl["subtitle_cues"] if c.get("my") and c["end"] - c["start"] >= 1.5]
    if tl["subtitles"] not in ("my", "both") or not cues:
        return {"ok": True, "skipped": True, "checked": 0, "hits": 0}
    step = max(1, len(cues) // samples)
    picks = [cues[i] for i in range(step // 2, len(cues), step)][:samples]
    hits = 0
    detail = []
    for c in picks:
        t = (c["start"] + c["end"]) / 2
        rgb = frame_rgb(video, t, tl["width"], tl["height"])
        n = yellow_pixels(rgb, tl["width"], tl["height"]) if rgb else 0
        detail.append({"t": round(t, 2), "yellow_px": n})
        hits += n >= min_pixels
    return {"ok": hits >= max(1, len(picks) - 1), "skipped": False, "checked": len(picks), "hits": hits, "detail": detail}


def check_lengths(video, tl: dict, tolerance: float = 0.15) -> dict:
    import json
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration,width,height", "-of", "json", str(video)], capture_output=True, text=True)
    st = {s["codec_type"]: s for s in json.loads(r.stdout or "{}").get("streams", [])}
    issues = []
    for kind in ("video", "audio"):
        if kind not in st:
            issues.append(f"no {kind} stream")
            continue
        d = float(st[kind].get("duration", 0))
        if abs(d - tl["duration"]) > tolerance:
            issues.append(f"{kind} is {d:.2f}s but the timeline is {tl['duration']:.2f}s")
    v = st.get("video")
    if v and (int(v["width"]), int(v["height"])) != (tl["width"], tl["height"]):
        issues.append(f"resolution {v['width']}x{v['height']} != {tl['width']}x{tl['height']}")
    return {"ok": not issues, "issues": issues, "duration": probe_duration(video)}
