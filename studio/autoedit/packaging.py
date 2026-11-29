"""Asset package a person can import into CapCut (or any editor) by hand, plus an honest statement of CapCut integration status.

NEXORA does not talk to CapCut. It does not write CapCut project/draft files (an undocumented format that third-party tools reverse engineer),
does not automate a CapCut account, and does not bypass anything. The package contains ordinary MP4/MP3/SRT/PNG/WAV files and a JSON/CSV
description of the edit, which is the supported way to bring outside media into CapCut.
"""
from __future__ import annotations

import json
import time
import zipfile
from pathlib import Path

from . import timeline as T

CHECKED = "2026-11-29"


def capcut_status() -> dict:
    return {
        "integration": "asset_package_only",
        "official_automation_available": False,
        "verified_on_authorized_capcut_workflow": False,
        "claim": "NEXORA renders the finished MP4 itself. It does NOT integrate with CapCut. The package is import-ready media only.",
        "checked": CHECKED,
        "findings": [
            "No documented official CapCut editing, rendering or export API/SDK was found. Projects called 'CapCut API' / 'CapCut MCP' are unofficial draft-file generators "
            "and were not used (they rely on an undocumented format and CapCut's terms are reported to forbid reverse engineering and scripted interaction).",
            "Third-party coverage reports one official agent route: a CapCut plugin for ChatGPT/Codex that builds an editable draft inside CapCut. It is account/region dependent, "
            "has no documented API for other software, and was NOT verified or used by NEXORA.",
            "A page claiming a developer portal at developers.capcut.com could not be fetched from this environment and other sources report no such portal; treated as unconfirmed.",
            "CapCut export is done inside the CapCut app; there is no headless export, so NEXORA never depends on it.",
        ],
        "sources": ["https://voyager.so/resources/apps/capcut", "https://www.wireflow.ai/blog/capcut-api"],
        "next_step_to_verify": "A person with CapCut can import the package (see README_IMPORT.txt) and confirm each file type loads in their CapCut version.",
    }


README = """NEXORA asset package for CapCut (manual import)
================================================
Project : {title}
Platform: {platform}   Size: {w}x{h} @ {fps} fps   Length: {minutes:.1f} min
Built   : {built}

STATUS (please read)
  This is an ASSET PACKAGE, not a CapCut project. NEXORA already rendered the finished MP4 with its own engine.
  Nothing here was produced by or sent to CapCut, and no official CapCut automation is used or claimed.
  See capcut_status.json for what was checked.

FOLDERS
  audio/narration.mp3        Burmese narration (the master timing)
  audio/music_bed.mp3        generated ambient music bed (loop it under the narration)
  audio/sfx/*.wav            whoosh / impact / chime used by the edit (times in timeline/timeline.csv)
  subtitles/burmese.srt      Burmese captions  (make them yellow in CapCut: Text > Captions > Style)
  subtitles/english.srt      English captions
  subtitles/burmese_burned.ass   the exact yellow styled captions NEXORA burned in (libass format, for reference)
  images/                    licence-verified stills used by the edit (see CREDITS.txt)
  timeline/timeline.json     every scene, motion, transition, text event and sound cue
  timeline/timeline.csv      the same as a cue sheet you can read in a spreadsheet

HOW TO IMPORT (CapCut desktop / web; menus differ by version)
  1. New project, set the ratio to {ratio}.
  2. Import audio/narration.mp3 and the images, put the narration on the audio track.
  3. Import subtitles/burmese.srt through Text > Captions > Local captions (SRT import is reported to work on desktop/web, not on the phone app).
  4. Follow timeline.csv for each scene's start/end, motion (zoom/pan) and transition.
  If a file type does not import in your version, tell us: that is how the integration gets verified.

TIPS
  Burmese needs a Myanmar font in CapCut (e.g. Noto Sans Myanmar, included in NEXORA at studio/fonts, SIL OFL licence).
"""


def build_package(dest_zip, *, title: str, tl: dict, narration, srt_my=None, srt_en=None, ass_text: str | None = None, bgm=None, sfx_files: dict | None = None,
                  credits: list[dict] | None = None, videos: dict | None = None) -> dict:
    dest = Path(dest_zip)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    names = []

    def add(z, src, arcname, compress=True):
        if src and Path(src).exists():
            z.write(src, arcname, compress_type=zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED)
            names.append(arcname)

    ratio = "9:16" if tl["height"] > tl["width"] else "16:9" if tl["width"] > tl["height"] * 1.5 else "4:5 / 1:1"
    with zipfile.ZipFile(tmp, "w") as z:
        add(z, narration, "audio/narration.mp3", False)
        add(z, bgm, "audio/music_bed.mp3", False)
        for k, p in sorted((sfx_files or {}).items()):
            add(z, p, f"audio/sfx/{k}.wav")
        add(z, srt_my, "subtitles/burmese.srt")
        add(z, srt_en, "subtitles/english.srt")
        if ass_text:
            z.writestr("subtitles/burmese_burned.ass", ass_text)
            names.append("subtitles/burmese_burned.ass")
        used = {Path(s["asset"]).name: s["asset"] for s in tl["scenes"] if s.get("asset")}
        for n, p in used.items():
            add(z, p, f"images/{n}", False)
        z.writestr("timeline/timeline.json", json.dumps(tl, ensure_ascii=False, indent=1))
        z.writestr("timeline/timeline.csv", T.to_csv(tl))
        names += ["timeline/timeline.json", "timeline/timeline.csv"]
        for plat, p in (videos or {}).items():
            add(z, p, f"video/{plat}.mp4", False)
        if credits:
            z.writestr("CREDITS.txt", "\n".join(f"{c.get('title', '')} - {c.get('attribution', '')} ({c.get('license', '')}) {c.get('url', '')}" for c in credits) + "\n")
            names.append("CREDITS.txt")
        z.writestr("capcut_status.json", json.dumps(capcut_status(), indent=1))
        z.writestr("README_IMPORT.txt", README.format(title=title, platform=tl["platform"], w=tl["width"], h=tl["height"], fps=tl["fps"], minutes=tl["duration"] / 60,
                                                      built=time.strftime("%Y-%m-%d %H:%M"), ratio=ratio))
        names += ["capcut_status.json", "README_IMPORT.txt"]
    tmp.replace(dest)
    return {"path": str(dest), "files": names, "bytes": dest.stat().st_size}
