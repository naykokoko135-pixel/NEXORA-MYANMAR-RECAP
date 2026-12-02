"""Automatic edit decisions: per-scene motion, transition and title animation, plus generated sound effects.

Everything is deterministic (no AI request, no randomness) so segments can be resumed and re-rendered identically. The decisions are
written into scenes.json / editing_plan.json and are what the renderer and the CapCut-compatible package both use.
"""
import subprocess
from pathlib import Path

MOTIONS = ("zoom_in", "pan_left", "zoom_out", "pan_right", "pan_up", "zoom_in")
GRADIENT = {"zoom_in": ("radial", 0.02), "zoom_out": ("circular", 0.015), "pan_left": ("linear", 0.03), "pan_right": ("linear", 0.025), "pan_up": ("linear", 0.02)}
MAX_SFX = 24


def annotate(scenes, vertical=False):
    """Fill missing edit fields in place (never overwrites values already chosen/edited) and return the scenes."""
    prev_sec = None
    for i, sc in enumerate(scenes):
        sec = sc.get("section", 0)
        first = sec != prev_sec
        prev_sec = sec
        sc.setdefault("first", first)
        sc.setdefault("motion", MOTIONS[i % len(MOTIONS)])
        # Reference style: hard cuts; only the opening fades in and the ending fades out (no dip-to-black on every cut).
        sc.setdefault("transition_in", "dip_black" if i == 0 else "cut")
        sc.setdefault("transition_out", "dip_black" if i == len(scenes) - 1 else "cut")
        sc.setdefault("fade", 0.25 if vertical else 0.4)
        sc.setdefault("title_anim", "slide_up" if first else "none")
    return scenes


def sfx_events(scenes):
    """Whoosh at every section change (and the opening); capped so the mix filter stays small."""
    ev = [round(max(0.0, sc["start"] - 0.12), 2) for sc in scenes if sc.get("first")]
    return ev[:MAX_SFX]


def ensure_whoosh(path) -> Path:
    p = Path(path)
    if p.exists() and p.stat().st_size > 1000:
        return p
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=d=0.8:c=pink:a=0.6:r=44100",
                    "-af", "highpass=f=250,lowpass=f=5000,afade=t=in:d=0.35,afade=t=out:st=0.35:d=0.45", "-ac", "1", str(p)], check=True, timeout=60)
    return p


def plan_doc(scenes, total, platform):
    return {"platform": platform, "total_s": round(total, 3), "sfx": [{"t": t, "type": "whoosh"} for t in sfx_events(scenes)],
            "scenes": [{k: sc.get(k) for k in ("i", "start", "end", "section", "label", "asset_id", "motion", "transition_in", "transition_out", "fade", "title_anim")} for sc in scenes]}
