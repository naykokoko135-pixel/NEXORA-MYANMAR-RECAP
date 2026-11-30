"""Build a portable NEXORA edit package for mobile handoff and archiving.

This is an interchange bundle (media + editable timeline metadata), not a native
CapCut project file. NEXORA performs the final render itself.
"""
import json
import re
import zipfile
from pathlib import Path

from . import assets as assets_mod, core, store


def _safe_stem(value: str) -> str:
    stem = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(value or "recap")).strip("-_")
    return (stem or "recap")[:48]


def build(project_id: int) -> Path:
    row = store.get_row(project_id)
    if not row:
        raise KeyError(project_id)
    project = store.get_project(project_id, with_files=False)
    cfg = json.loads(row["config_json"] or "{}")
    timeline = store.read_json_file(project_id, "scenes", {}) or {}
    plan = store.read_json_file(project_id, "editing_plan", {}) or {}
    root = store.project_path(project_id)
    root.mkdir(parents=True, exist_ok=True)
    archive = root / f"{_safe_stem(row['title'])}_nexora_edit_package.zip"
    assets = []
    for item in assets_mod.db.query("SELECT * FROM source_assets WHERE project_id=? AND verified=1 ORDER BY id", (project_id,)):
        path = Path(item["local_path"]) if item["local_path"] else None
        if path and core.is_within(path, core.DATA_DIR) and path.is_file():
            name = f"assets/{item['id']}_{_safe_stem(item['title'])}{path.suffix.lower() or '.bin'}"
            assets.append({
                "id": item["id"], "title": item["title"], "file": name,
                "origin": item["origin"], "page_url": item["page_url"],
                "license": item["license"], "license_url": item["license_url"],
                "attribution": item["attribution"],
                "attribution_required": bool(item["attribution_required"]),
            })
        else:
            assets.append({
                "id": item["id"], "title": item["title"], "file": None,
                "origin": item["origin"], "page_url": item["page_url"],
                "license": item["license"], "license_url": item["license_url"],
                "attribution": item["attribution"],
                "attribution_required": bool(item["attribution_required"]),
                "note": "Verified asset is not currently available as a local file.",
            })
    manifest = {
        "format": "nexora-edit-package-v1",
        "project": {"id": project_id, "title": row["title"], "platform": row["platform"],
                    "date": row["date"], "category": row["category"], "year": row["year"]},
        "output": {"width": core.output_size(cfg.get("format", "landscape_16_9"), cfg.get("resolution", "720p"))[0],
                   "height": core.output_size(cfg.get("format", "landscape_16_9"), cfg.get("resolution", "720p"))[1],
                   "resolution": cfg.get("resolution", "720p"), "format": cfg.get("format")},
        "tracks": {
            "video": [{"scene": s.get("i"), "start": s.get("start"), "end": s.get("end"),
                       "asset_id": s.get("asset_id"), "motion": s.get("motion"),
                       "transition_in": s.get("transition_in"), "transition_out": s.get("transition_out"),
                       "title_anim": s.get("title_anim")} for s in timeline.get("scenes", [])],
            "narration": "audio/narration.mp3",
            "subtitles": {"burmese": "subtitles/burmese.srt", "english": "subtitles/english.srt"},
        },
        "assets": assets,
        "notes": [
            "This portable package contains NEXORA's editable scene plan and media files.",
            "It is not a native CapCut project file and does not automate the CapCut app.",
            "Only verified source assets are included; retain the supplied attribution and license information.",
        ],
    }
    readme = (
        "# NEXORA Mobile Edit Package\n\n"
        f"Project: {row['title']}\nPlatform: {row['platform']}\n\n"
        "Contents: editable scene timeline, deterministic editing plan, Burmese narration, "
        "Burmese and English SRT subtitles, verified source assets with license/attribution metadata, "
        "and the final MP4 when available.\n\n"
        "The final MP4 is rendered by NEXORA. This ZIP is a portable interchange/backup bundle, "
        "not a native CapCut project file. No CapCut account automation or unofficial API is used.\n"
    )
    files = [
        ("source/source.json", "source"),
        ("script/script.json", "script"),
        ("timeline/scenes.json", "scenes"),
        ("timeline/editing_plan.json", "editing_plan"),
        ("audio/narration.mp3", "audio_mp3"),
        ("subtitles/burmese.srt", "srt_my"),
        ("subtitles/english.srt", "srt_en"),
        ("video/final.mp4", "video"),
        ("metadata/credits.json", "credits"),
    ]
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        zf.writestr("README.md", readme)
        zf.writestr("project_manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        zf.writestr("timeline/editing_plan.json", json.dumps(plan, ensure_ascii=False, indent=2))
        zf.writestr("timeline/scenes.json", json.dumps(timeline, ensure_ascii=False, indent=2))
        for arcname, kind in files:
            path = store.file_path(project_id, kind)
            if path and path.is_file():
                zf.write(path, arcname, compress_type=zipfile.ZIP_STORED if kind == "video" else zipfile.ZIP_DEFLATED)
        for item, meta in zip(assets_mod.db.query("SELECT * FROM source_assets WHERE project_id=? AND verified=1 ORDER BY id", (project_id,)), assets):
            if meta.get("file"):
                path = Path(item["local_path"])
                if path.is_file() and core.is_within(path, core.DATA_DIR):
                    zf.write(path, meta["file"], compress_type=zipfile.ZIP_STORED)
        zf.writestr("licenses/asset_licenses.json", json.dumps(assets, ensure_ascii=False, indent=2))
    store.save_file(project_id, "edit_package", archive)
    return archive
