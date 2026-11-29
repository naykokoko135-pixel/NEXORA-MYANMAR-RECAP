"""Structured edit timeline: one JSON document describing every cut, transition, motion, text animation and sound cue.

The timeline is deterministic (same inputs -> same output) so segments can be resumed and hashed, and it is exported
as ``timeline.json`` / ``timeline.csv`` so a human editor can see exactly what the engine did.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

from . import VERSION

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:  # the profile modules live at the repository root
    sys.path.insert(0, str(_ROOT))
from auto_edit_profile import build_auto_edit_profile  # noqa: E402
from video_effects import EFFECT_PRESETS  # noqa: E402

MOTIONS = ("pushin", "panright", "pullout", "panleft", "drift")
XFADE_OK = {"fade", "dissolve", "wipeleft", "wiperight", "slideleft", "slideright", "smoothleft", "smoothright", "circleopen", "circleclose",
            "pixelize", "fadeblack"}
MOVING = {"wipeleft", "wiperight", "slideleft", "slideright", "smoothleft", "smoothright", "circleopen", "circleclose", "pixelize"}
ZOOM_BY_PROFILE = {"action": 0.16, "horror": 0.14, "romance": 0.07, "documentary": 0.07}
CATEGORY_ALIASES = {"international movies": "movie", "3d animation": "3d animation"}
SUBTITLE_MODES = ("my", "en", "both", "none")
_MY = re.compile(r"[က-႟ꩠ-ꩿ]")


def has_burmese(text: str) -> bool:
    return bool(_MY.search(text or ""))


def profile_for(category: str, platform: str, style: str = "auto") -> dict:
    key = style if style and style != "auto" else str(category or "default").strip().casefold()
    key = CATEGORY_ALIASES.get(key, key)
    prof = build_auto_edit_profile(key, platform)
    if prof["effect_preset"] not in EFFECT_PRESETS:
        prof["effect_preset"] = "cinematic"
    return prof


def _transition_cycle(profile: dict) -> list[str]:
    base = profile["transition"]
    if base == "cut":
        return ["cut"]
    seq = [base, "dissolve", "smoothleft", "fade", "smoothright", "dissolve"]
    out = []
    for t in seq:
        if t in XFADE_OK and t not in out:
            out.append(t)
    return out


def _motion_cycle(profile: dict) -> list[str]:
    first = profile.get("motion_preset", "pushin")
    first = first if first in MOTIONS else "pushin"
    return [first] + [m for m in MOTIONS if m != first]


def frames(seconds: float, fps: int) -> int:
    return int(round(float(seconds) * fps))


def build_segments(scenes: list[dict], *, seg_min=30.0, seg_max=120.0, max_scenes=12) -> list[dict]:
    """Group scenes into independently renderable segments, preferring to break at chapter (section) changes."""
    segs, cur = [], None
    for i, sc in enumerate(scenes):
        if cur is not None:
            dur = scenes[i - 1]["end"] - scenes[cur["scene_from"]]["start"]
            n = i - cur["scene_from"]
            chapter_break = sc["section"] != scenes[i - 1]["section"]
            if (chapter_break and dur >= seg_min) or dur >= seg_max or n >= max_scenes:
                cur["scene_to"] = i - 1
                cur["boundary"] = "chapter" if chapter_break else "dip"
                segs.append(cur)
                cur = None
        if cur is None:
            cur = {"index": len(segs), "scene_from": i}
    if cur is not None:
        cur["scene_to"] = len(scenes) - 1
        cur["boundary"] = "end"
        segs.append(cur)
    for s in segs:
        s["start"], s["end"] = scenes[s["scene_from"]]["start"], scenes[s["scene_to"]]["end"]
    return segs


def build_edit_timeline(scenes: list[dict], cues: list[dict], *, title: str, channel: str, category: str, platform: str, width: int, height: int,
                        fps: int = 24, assets: dict | None = None, subtitles: str = "my", style: str = "auto", transition_s: float = 0.6,
                        sfx: bool = True, cta: str = "", segment_seconds: float = 90.0) -> dict:
    if not scenes:
        raise ValueError("no scenes to edit")
    if subtitles not in SUBTITLE_MODES:
        raise ValueError(f"subtitles must be one of {SUBTITLE_MODES}")
    assets = assets or {}
    prof = profile_for(category, platform, style)
    trans_cycle, motion_cycle = _transition_cycle(prof), _motion_cycle(prof)
    zoom = ZOOM_BY_PROFILE.get(prof["category"], 0.11)
    out_scenes, cuts = [], 0
    for i, sc in enumerate(scenes):
        f0, f1 = frames(sc["start"], fps), frames(sc["end"], fps)
        if i + 1 == len(scenes):
            f1 = max(f1, f0 + 1)
        n = max(1, f1 - f0)
        chapter = i == 0 or sc["section"] != scenes[i - 1]["section"]
        asset = assets.get(sc.get("asset_id"))
        out_scenes.append({
            "i": i, "start": round(f0 / fps, 4), "end": round((f0 + n) / fps, 4), "f0": f0, "frames": n, "section": sc["section"], "label": sc.get("label", ""),
            "chapter_start": chapter, "asset_id": sc.get("asset_id") if asset else None, "asset": asset["path"] if asset else None,
            "motion": motion_cycle[(i + sc["section"]) % len(motion_cycle)], "zoom": round(zoom, 3), "effect": prof["effect_preset"],
            "hue": round((sc["section"] * 0.137 + 0.55) % 1.0, 4), "transition_in": None,
        })
    for i in range(1, len(out_scenes)):  # transitions are decided after durations are known so they can be clamped
        prev, cur = out_scenes[i - 1], out_scenes[i]
        kind = "fadeblack" if cur["chapter_start"] else trans_cycle[(i - 1) % len(trans_cycle)]
        want = 0.7 if kind == "fadeblack" else float(transition_s)
        if kind == "cut":
            cuts += 1
            cur["transition_in"] = {"type": "cut", "frames": 0, "seconds": 0.0}
            continue
        fr = min(frames(want, fps), int(0.4 * min(prev["frames"], cur["frames"])))
        cur["transition_in"] = {"type": kind, "frames": fr, "seconds": round(fr / fps, 4)} if fr >= 3 else {"type": "cut", "frames": 0, "seconds": 0.0}
    segs = build_segments(out_scenes, seg_max=segment_seconds)
    # a chapter boundary at a segment edge is realised as a dip-to-black on both sides (same look as an in-segment fadeblack)
    for s in segs:
        nxt = out_scenes[s["scene_to"] + 1] if s["scene_to"] + 1 < len(out_scenes) else None
        s["fade_in"] = 0.5 if s["index"] == 0 else (0.35 if s["index"] else 0.0)
        s["fade_out"] = 0.9 if nxt is None else 0.35
        if nxt is not None and nxt["transition_in"] and nxt["transition_in"]["type"] != "fadeblack":
            nxt["transition_in"] = {"type": "dip", "frames": 0, "seconds": 0.0, "segment_boundary": True}
    # sound cues
    cues_sfx = []
    if sfx:
        cues_sfx.append({"t": 0.35, "kind": "chime", "gain": 0.55})
        for sc in out_scenes[1:]:
            tin = sc["transition_in"]
            t0 = sc["start"] - tin["seconds"] / 2 if tin and tin["seconds"] else sc["start"]
            if tin["type"] in ("fadeblack", "dip"):
                cues_sfx.append({"t": round(max(sc["start"] - 0.2, 0.0), 3), "kind": "impact", "gain": 0.7})
            elif tin["type"] in MOVING:
                cues_sfx.append({"t": round(max(t0, 0.0), 3), "kind": "whoosh", "gain": 0.45})
        total_t = out_scenes[-1]["end"]
        cues_sfx.append({"t": round(max(total_t - 5.5, 0.0), 3), "kind": "chime", "gain": 0.5})
    total = out_scenes[-1]["end"]
    chapters = [{"start": s["start"], "title": s["label"] or f"Part {s['section'] + 1}", "section": s["section"]} for s in out_scenes if s["chapter_start"]]
    doc = {
        "version": VERSION, "title": title, "channel": channel, "platform": platform, "category": category, "width": width, "height": height, "fps": fps,
        "duration": total, "profile": prof, "subtitles": subtitles, "cta": cta, "scenes": out_scenes, "segments": segs, "chapters": chapters, "sfx": cues_sfx,
        "subtitle_cues": [{"start": round(c["start"], 3), "end": round(c["end"], 3), "my": c.get("my", ""), "en": c.get("en", "")} for c in cues],
        "counts": {"scenes": len(out_scenes), "segments": len(segs), "transitions": sum(1 for s in out_scenes if s["transition_in"] and s["transition_in"]["type"] not in ("cut",)),
                   "cuts": cuts, "sfx": len(cues_sfx), "motions": sorted({s["motion"] for s in out_scenes})},
    }
    doc["fingerprint"] = hashlib.sha1(json.dumps(doc, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
    return doc


def validate_timeline(doc: dict) -> list[str]:
    """Structural checks used by tests and QC: contiguous scenes, sane transitions, segments covering every scene exactly once."""
    issues, fps = [], doc["fps"]
    sc = doc["scenes"]
    for a, b in zip(sc, sc[1:]):
        if abs(a["end"] - b["start"]) > 1.5 / fps:
            issues.append(f"gap/overlap between scene {a['i']} and {b['i']}")
    for s in sc:
        t = s.get("transition_in")
        if t and t["frames"] > 0.4 * s["frames"] + 1:
            issues.append(f"transition into scene {s['i']} longer than 40% of the scene")
        if t and t["type"] not in XFADE_OK | {"cut", "dip"}:
            issues.append(f"unknown transition {t['type']}")
    covered = [i for g in doc["segments"] for i in range(g["scene_from"], g["scene_to"] + 1)]
    if covered != list(range(len(sc))):
        issues.append("segments do not cover every scene exactly once")
    return issues


def to_csv(doc: dict) -> str:
    rows = ["scene,start,end,section,chapter,motion,transition_in,transition_s,asset,label"]
    for s in doc["scenes"]:
        t = s["transition_in"] or {"type": "", "seconds": 0}
        label = '"' + str(s["label"]).replace('"', '""') + '"'
        rows.append(f"{s['i'] + 1},{s['start']:.3f},{s['end']:.3f},{s['section'] + 1},{int(s['chapter_start'])},{s['motion']},{t['type']},{t['seconds']},"
                    f"{Path(s['asset']).name if s['asset'] else 'generated'},{label}")
    return "\n".join(rows) + "\n"
