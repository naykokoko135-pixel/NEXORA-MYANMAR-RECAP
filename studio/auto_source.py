"""Automatic, title-led discovery of a reusable moving-video source.

This module deliberately has no user-upload or source-URL workflow. It searches approved
providers for a video whose reuse licence is verified, then attaches it to the existing
project. It never substitutes still images or downloads unlicensed streaming media.
"""
import re
import shutil
import tempfile
from pathlib import Path

from . import core, store, video_recap
from .base import research as research_mod


def attach_project_source(project_id: int) -> dict:
    """Discover and attach a verified moving-video source to an existing project."""
    row = store.get_row(project_id)
    if not row:
        raise RuntimeError("Project not found")
    title = str(row["title"] or "").strip()
    if not title:
        raise RuntimeError("Project title is empty")

    research = store.research_of(project_id) or {}
    if not research or not research.get("country"):
        research = research_mod.resolve_title(title, row["platform"])
    category = str(row["category"] or research.get("category") or "")
    country = str(row["country"] or research.get("country") or "")
    if not category or category not in core.CATEGORIES:
        raise RuntimeError("The title category could not be verified")
    if not country:
        raise RuntimeError("The title origin could not be verified")
    if country.strip().casefold() == "india" or country.strip().upper() in {"IN", "IND"}:
        raise RuntimeError("Indian-origin titles are excluded")

    from licensed_source_router import discover_and_download_licensed_source

    aliases = [research.get("alt"), research.get("wiki_title"), research.get("original_title")]
    with tempfile.TemporaryDirectory(prefix="nexora-project-source-") as temp_dir:
        source_path, source_meta, provider = discover_and_download_licensed_source(
            title, temp_dir, alternate_titles=[x for x in aliases if x]
        )
        source_path = Path(source_path)
        if not source_path.is_file() or source_path.stat().st_size > video_recap.MAX_SOURCE_BYTES:
            raise RuntimeError("No usable moving-video source was found")
        if source_path.suffix.lower() not in {".mp4", ".webm", ".mov", ".avi", ".mpg"}:
            raise RuntimeError("The discovered source uses an unsupported video format")
        probe = video_recap.probe(source_path)
        if probe.get("duration", 0) < 180:
            raise RuntimeError("The discovered source is too short for a full recap")

        project_dir = store.project_path(project_id)
        final_path = project_dir / ("source_video" + source_path.suffix.lower())
        shutil.copyfile(source_path, final_path)
        license_name = str(source_meta.get("license") or "").strip()
        attribution = str(source_meta.get("attribution") or source_meta.get("artist") or "").strip()
        attribution = " ".join(re.sub(r"<[^>]*>", " ", attribution).split())[:300]
        source_url = str(source_meta.get("source_page") or "").strip()[:500]
        record = {
            "path": str(final_path), "filename": source_path.name, "title": title,
            "license": license_name[:120], "attribution": attribution,
            "source_url": source_url,
            "attribution_required": license_name.upper().startswith("CC BY"),
            "rights_declaration": False, "rights_basis": "server_license_metadata",
            "license_metadata_verified": True, "rights_verified": False,
            "source_provider": provider, **probe,
        }
        store.write_json_file(project_id, "source_video", "source_video.json", record, probe["duration"])
        store.save_file(project_id, "source_video_media", final_path, probe["duration"])
        return {"path": str(final_path), "provider": provider, "license": license_name,
                "attribution": attribution, "source_url": source_url, "duration": probe["duration"]}
