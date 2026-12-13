"""The ten pipeline stages. Each stage is idempotent: it recomputes only what is missing/invalidated and records real outputs.

research -> script -> voice -> srt -> assets -> timeline -> render -> qc -> publish -> notify

A stage raises ``StageError(recoverable=...)``. Recoverable errors (network, quota, transient ffmpeg) are retried by the worker with
backoff; non-recoverable ones (unverifiable title, invalid script) fail the job at once so a human can change the input.
Nothing here marks a video "completed"/"published" unless the file exists and passed QC / the platform API answered.
"""
import json
import os
import hashlib
import re
import shutil
import threading
import time
from pathlib import Path

from .base import config, render as base, research as research_mod, script as script_mod, subs
from . import db, kaggle_render, assets as assets_mod, core, editing, notifier, publisher, qcx, renderer, settings, store, voice, video_recap, auto_source
from . import providers

_video_hash_lock = threading.Lock()
SCENE_MAX_S = float(os.getenv("NEXORA_MAX_SCENE_S", "7"))  # reference pacing: a new source shot roughly every 5-7 seconds

INDIA = {"hi", "ta", "te", "ml", "kn", "bn", "mr", "pa", "ur", "gu", "IN"}
NEXT_STAGE = {s: core.STAGES[i + 1] for i, s in enumerate(core.STAGES[:-1])}
# outputs produced by a stage (used to invalidate downstream work when an earlier stage is re-run)
STAGE_OUTPUTS = {"research": ["source"], "script": ["script", "script_txt"], "voice": ["audio_mp3", "audio_wav", "cues"], "srt": ["srt_en", "srt_my"],
                 "timeline": ["scenes"], "render": ["video", "render_provenance"], "qc": ["qc"], "publish": ["metadata", "credits"]}


class StageError(RuntimeError):
    def __init__(self, msg, recoverable=True):
        super().__init__(msg)
        self.recoverable = recoverable


class StagePause(Exception):
    """The stage cannot continue until ``until`` (AI quota). Progress is saved; the worker re-queues without using a retry attempt."""

    def __init__(self, until: float, msg: str, kind: str = "quota"):
        super().__init__(msg)
        self.until, self.kind = until, kind  # kind: 'quota' (AI limit, notifies once) | 'wait' (polling a remote job, silent)


class _SectionStore:
    """Adapter so script.generate() saves every finished section immediately and reuses it on any retry."""

    def __init__(self, pid):
        self.pid = pid

    def get(self, idx, key):
        return store.get_script_section(self.pid, idx, key)

    def put(self, idx, key, section):
        store.put_script_section(self.pid, idx, key, section)


class Cancelled(Exception):
    pass


class Ctx:
    """Everything a stage needs: the project, a logger bound to the job, progress + cancellation hooks."""

    def __init__(self, job, project_id, check_cancel, render_slot=None):
        self.job, self.pid = job, project_id
        self.check_cancel = check_cancel
        self.render_slot = render_slot
        self.row = store.get_row(project_id)
        self.cfg = json.loads(self.row["config_json"] or "{}")
        self.platform = self.row["platform"]

    def log(self, msg, level="info"):
        if self.job.get("id") not in (None, 0):
            store.joblog(self.job["id"], level, msg)
        core.log.info(msg, extra={"job": self.job.get("id"), "project": self.pid})

    def progress(self, frac, step=""):
        store.set_job_progress(self.job["id"], max(0.0, min(1.0, frac)) * 100, step)
        i = core.STAGES.index(self.job["stage"])
        store.update_project(self.pid, progress=round((i + max(0.0, min(1.0, frac))) / len(core.STAGES) * 100, 1))


# ------------------------------------------------------------------------------------------------ research
def validate_source(src: dict, platform: str) -> list[dict]:
    """Concrete, user-visible checks. A title is accepted only when every check passes."""
    cat, country = src.get("category") or "", str(src.get("country") or "").strip()
    country_lower, country_upper = country.lower(), country.upper()
    country_code = {"india": "IN", "china": "CN", "japan": "JP", "taiwan": "TW", "hong kong": "HK"}.get(country_lower, country_upper)
    is_india = country_lower in ("india", "republic of india") or country_code in {"IN", "IND"} or country_upper in {x.upper() for x in INDIA}
    genres = [str(g).lower() for g in (src.get("genres") or [])]
    animated = cat in ("3D Animation", "Cartoon", "Anime", "Donghua") or "16" in genres or "animation" in genres or src.get("hint") == "anime" or src.get("catalog") in ("AniList", "Jikan/MyAnimeList", "Blender Open Movies") or src.get("visual_medium") in ("anime", "2d_cartoon", "3d_animation")
    if src.get("visual_medium") == "live_action":
        animated = False
    if src.get("catalog") == "TVmaze":
        animated = "anime" in genres or src.get("visual_medium") in ("anime", "2d_cartoon", "3d_animation")
    checks = [
        {"name": "not an Indian title", "ok": not is_india and bool(country), "detail": f"origin: {country or 'unknown — enter country of origin'}"},
        {"name": "category is allowed", "ok": cat in core.CATEGORIES, "detail": cat or "missing"},
        {"name": "verified factual source found", "ok": bool(src.get("wiki_url")) or (bool(src.get("video_analysis_ready")) and len(src.get("video_story_notes", "")) >= 500), "detail": src.get("wiki_url") or "full-video AI analysis"},
        {"name": "enough factual source text", "ok": len(src.get("plot", "") + src.get("video_story_notes", "")) >= (1200 if platform == "tiktok" else 600) and
            len(src.get("plot", "")) + len(src.get("video_story_notes", "")) + len(src.get("intro", "")) +
            (0 if platform == "tiktok" else sum(len(v) for v in (src.get("extras") or {}).values())) >= config.PLATFORMS[platform]["min_source"],
         "detail": f"catalog plot {len(src.get('plot', ''))} chars + video observations {len(src.get('video_story_notes', ''))} chars"},
    ]
    if cat == "Donghua":
        checks.append({"name": "Donghua is Chinese-origin", "ok": country_code in ("CN", "ZH", "TW", "HK"), "detail": country})
    if cat == "Anime":
        checks.append({"name": "Anime is Japanese-origin", "ok": country_code in ("JP", "JA"), "detail": country})
    if src.get("video_analysis_ready") and src.get("visual_medium") not in ("live_action", "anime", "2d_cartoon", "3d_animation"):
        checks.append({"name": "verified visual medium", "ok": False, "detail": src.get("visual_medium") or "AI could not classify the source video"})
    if src.get("visual_medium") == "mixed":
        checks.append({"name": "single consistent visual medium", "ok": False, "detail": "parts of the video were classified as different media"
                       + (f" (segments in order: {', '.join(src['segment_media'])})" if src.get("segment_media") else "")
                       + "; choose a matching single-medium category"})
    if cat in ("3D Animation", "Cartoon", "Anime", "Donghua"):
        checks.append({"name": "animated work (not live-action)", "ok": animated, "detail": src.get("visual_medium") or ("genre/catalog says animation" if animated else "no animation evidence")})
    if cat == "3D Animation":
        medium = src.get("visual_medium")
        pending_analysis = not src.get("video_analysis_ready") and medium in (None, "", "unknown")
        checks.append({"name": "3D animation footage", "ok": medium == "3d_animation" or pending_analysis,
                       "detail": medium or ("pending full-video medium check" if pending_analysis else src.get("catalog", "3D medium not verified"))})
    if src.get("video_analysis_ready") and cat == "Anime":
        checks.append({"name": "Anime source medium", "ok": src.get("visual_medium") == "anime", "detail": src.get("visual_medium")})
    if src.get("video_analysis_ready") and cat == "Donghua":
        checks.append({"name": "Donghua source medium", "ok": src.get("visual_medium") in ("anime", "2d_cartoon", "3d_animation"), "detail": src.get("visual_medium")})
    if src.get("video_analysis_ready") and cat == "Cartoon":
        checks.append({"name": "Cartoon source medium", "ok": src.get("visual_medium") in ("2d_cartoon", "3d_animation"), "detail": src.get("visual_medium")})
    if cat in ("Drama", "TV Series"):
        checks.append({"name": "live-action series category excludes animation", "ok": not animated, "detail": ""})
    if cat == "Drama" and genres and src.get("catalog") == "TVmaze":
        checks.append({"name": "Drama has the Drama genre", "ok": "drama" in genres, "detail": ", ".join(genres)})
    if cat == "International Movies":
        checks.append({"name": "live-action category excludes animation", "ok": not animated, "detail": src.get("visual_medium") or ", ".join(genres)})
    return checks


def source_view(src: dict, platform: str, source_id: str = "") -> dict:
    checks = validate_source(src, platform)
    ok = all(c["ok"] for c in checks)
    status = "verified" if ok else ("excluded" if not checks[0]["ok"] else "insufficient_sources")
    refs = [{"name": "Wikipedia", "url": src.get("wiki_url", "")}] if src.get("wiki_url") else []
    if src.get("url"):
        refs.insert(0, {"name": src.get("catalog") or "Catalog", "url": src["url"]})
    if src.get("source_video_url"):
        refs.insert(0, {"name": "Source video", "url": src["source_video_url"]})
    return {"verified": ok, "status": status, "title": src.get("title"), "original_title": src.get("alt") or src.get("title"), "year": src.get("year"),
            "country": src.get("country"), "category": src.get("category"), "genres": [g for g in src.get("genres", []) if isinstance(g, str)],
            "wiki_url": src.get("wiki_url"), "plot_chars": len(src.get("plot", "")), "sources": refs, "views_30d": src.get("views", 0),
            "checks": checks, "source_id": source_id}


def _analysis_story_scenes(analysis: dict) -> list[dict]:
    """Return timestamped observations from either supported analysis schema.

    video_recap.analyse() persists normalized observations under frames;
    Gemini's raw response uses scenes. Accept both without falling back to
    prose summaries when timestamped observations are available.
    """
    if not isinstance(analysis, dict):
        return []
    for key in ("frames", "scenes"):
        value = analysis.get(key)
        if isinstance(value, list):
            rows = [row for row in value if isinstance(row, dict) and
                    str(row.get("description") or row.get("summary") or row.get("dialogue") or "").strip()]
            if rows:
                return rows
    return []


def stage_research(ctx: Ctx):
    if video_recap.upload_in_progress(ctx.pid):
        raise StagePause(time.time() + 3, "Waiting for the source-video upload to finish", kind="wait")
    # Source footage is discovered automatically from the project title; users do not
    # need to upload a file or enter a source URL.
    try:
        source_meta, source_path = video_recap.require_source(ctx.pid, core.DATA_DIR)
    except video_recap.SourceMissing as e:
        if e.code not in {"not_attached", "file_missing"}:
            raise StageError("The project's video source is unavailable or unsafe; automatic discovery was not attempted.", recoverable=False)
        ctx.log("No source attached; automatically searching for a reusable moving-video source")
        try:
            auto_source.attach_project_source(ctx.pid)
            source_meta, source_path = video_recap.require_source(ctx.pid, core.DATA_DIR)
        except Exception as discover_error:
            raise StageError(
                "Automatic video discovery could not find a reusable moving-video source for this title. "
                "The recap was not replaced with still images or generated graphics. "
                f"Discovery detail: {str(discover_error)[:180]}",
                recoverable=True if _is_network(discover_error) else False,
            )
    source_hash = _sha256_file(source_path)
    analysis = store.read_json_file(ctx.pid, "video_analysis")
    if not analysis or analysis.get("source_sha256") != source_hash:
        ctx.log("Analysing the complete original video with multimodal AI (visual scenes and audible dialogue)")
        try:
            analysis = video_recap.analyse(source_path, ctx.row["title"], core.work_dir(ctx.pid) / "video_analysis")
        except providers.QuotaPause as e:
            limit = re.search(r"\[[^\[\]]+\]$", str(e))  # "[model; quota id]" of the request that was refused
            raise StagePause(e.until, f"AI quota reached during video analysis; resuming {core.fmt_bkk(e.until)}" + (f" {limit.group()}" if limit else ""))
        except video_recap.VideoSourceError as e:
            raise StageError(f"Original-video analysis failed: {e}", recoverable=_is_network(e))
        analysis["path_size"] = source_path.stat().st_size
        analysis["source_sha256"] = source_hash
        store.write_json_file(ctx.pid, "video_analysis", "video_analysis.json", analysis)
    ctx.check_cancel()

    src = store.research_of(ctx.pid)
    if not src or not src.get("plot"):
        ckey = f"resolve|{ctx.row['title']}|{ctx.row['category'] or ''}"
        src = store.cache_get_research(ckey)
        if src:
            ctx.log("Title/catalog context served from the local cache")
        else:
            try:
                src = research_mod.resolve_title(ctx.row["title"], ctx.platform, ctx.log)
            except research_mod.TitleExcluded as exc:
                raise StageError(str(exc), recoverable=False)
            except Exception as exc:
                # The complete uploaded video can stand on its own when a public plot article is unavailable.
                ctx.log(f"Public title research unavailable; using full-video analysis as the primary source: {str(exc)[:140]}", "warn")
                src = {}
    src = dict(src or {})
    src["title"] = ctx.row["title"]
    src["alt"] = src.get("alt") or src["title"]
    src["year"] = src.get("year") or ctx.row.get("year")
    src["country"] = src.get("country") or ctx.row.get("country") or ""
    src["category"] = ctx.row.get("category") or src.get("category") or ""
    src["genres"] = src.get("genres") if isinstance(src.get("genres"), list) else []
    src["intro"] = src.get("intro") if isinstance(src.get("intro"), str) else ""
    src["plot"] = src.get("plot") if isinstance(src.get("plot"), str) else ""
    # Keep the catalog plot separate so retries never append video observations repeatedly.
    if not isinstance(src.get("catalog_plot"), str):
        src["catalog_plot"] = re.split(r"\n\nFULL-VIDEO AI ANALYSIS", src["plot"], maxsplit=1)[0]
    src["plot"] = src["catalog_plot"]
    src["extras"] = src.get("extras") if isinstance(src.get("extras"), dict) else {}
    src["sources"] = src.get("sources") if isinstance(src.get("sources"), list) else []

    if analysis.get("title_match") == "no":
        raise StageError("The uploaded video appears not to match the selected title. Check the title and source file before continuing.", recoverable=False)
    if analysis.get("title_match") != "yes":
        ctx.log("The video title could not be independently identified; continuing based on your title", "warn")
    src["recap_style"] = analysis.get("recap_style", "mixed")
    src["visual_medium"] = analysis.get("visual_medium", "unknown")
    src["segment_media"] = analysis.get("segment_media", [])
    src["video_summary"] = str(analysis.get("overall_summary", ""))[:2500]
    src["video_audio_notes"] = str(analysis.get("audio_notes", ""))[:2400]
    src["video_audio_transcript"] = analysis.get("audio_transcript", [])
    src["video_analysis_ready"] = True
    src["video_story_notes"] = analysis.get("story_notes", "")
    src["source_video_url"] = source_meta.get("source_url", "")
    src["video_characters"] = analysis.get("characters", [])
    src["video_story_sequence"] = analysis.get("story_sequence", [])
    # Keep the timestamped scene objects as the primary script evidence; story_sequence strings are only summaries.
    src["video_frames"] = _analysis_story_scenes(analysis)
    if not src.get("intro"):
        src["intro"] = analysis.get("overall_summary", "")
    existing_sources = src.get("sources") if isinstance(src.get("sources"), list) else []
    src["sources"] = list(dict.fromkeys([*existing_sources, "User-provided source video", "Gemini full-video analysis"]))

    view = source_view(src, ctx.platform)
    bad = [c for c in view["checks"] if not c["ok"]]
    if bad:
        raise StageError("Title/video rejected: " + "; ".join(f"{c['name']} ({c['detail']})" for c in bad), recoverable=False)
    src["source_refs"] = view["sources"]
    store.set_research(ctx.pid, src)
    store.write_json_file(ctx.pid, "source", "source.json", {k: v for k, v in view.items()} | {"fetched": time.time()})
    ctx.log(f"Verified from full video: {src['title']} ({src.get('year')}) [{src.get('category')}] — {len(_analysis_story_scenes(analysis))} timestamped scenes; style={src['recap_style']}")
    ctx.progress(1.0, "full-video analysis verified")


def script_doc(pid: int) -> dict | None:
    return store.read_json_file(pid, "script")


def script_stats(sections) -> dict:
    items = [it for s in sections for it in s.get("items", [])]
    chars = sum(len(i.get("my", "")) for i in items)
    return {"sentences": len(items), "my_chars": chars, "est_minutes": round(chars / config.CHARS_PER_SEC / 60, 1)}


def save_script(pid: int, sections, provider=None, edited=False) -> dict:
    row = store.get_row(pid)
    doc = {"sections": sections, "provider": provider, "edited": edited, "saved": time.time()}
    store.write_json_file(pid, "script", "script.json", doc)
    txt = store.project_path(pid) / "script_my.txt"
    txt.write_text("\n\n".join(f"{s['title']}\n" + " ".join(i["my"] for i in s["items"]) for s in sections), "utf-8")
    store.save_file(pid, "script_txt", txt)
    return doc


def validate_sections(sections) -> list:
    if not isinstance(sections, list) or not sections or len(sections) > 60:
        raise ValueError("sections must be a list of 1-60 sections")
    out = []
    for s in sections:
        if not isinstance(s, dict) or not isinstance(s.get("items"), list):
            raise ValueError("each section needs a title and items")
        items = []
        for it in s["items"]:
            my, en = str((it or {}).get("my", "")).strip(), str((it or {}).get("en", "")).strip()
            if not my:
                continue
            if len(my) > 800 or len(en) > 600:
                raise ValueError("a sentence is too long (max 800 Burmese / 600 English characters)")
            items.append({"my": my, "en": en})
        if items:
            out.append({"title": str(s.get("title", "Part"))[:120], "kind": str(s.get("kind", "story"))[:20], "items": items})
    if not out:
        raise ValueError("script has no sentences")
    return out


def _remove_exact_duplicate_script_sentences(sections):
    """Drop exact repeated Burmese narration lines across AI-generated sections, preserving first occurrence/order.

    Section-level generation is resumable; providers can repeat a line at a section boundary after a retry.
    Keep the earliest occurrence and retain section metadata. Empty sections are removed.
    """
    seen = set()
    cleaned = []
    removed = 0
    for section in sections:
        kept = []
        for item in section.get("items", []):
            text = re.sub(r"\s+", " ", str(item.get("my", "")).strip())
            if not text:
                continue
            if text in seen:
                removed += 1
                continue
            seen.add(text)
            kept.append(item)
        if kept:
            updated = dict(section)
            updated["items"] = kept
            cleaned.append(updated)
    return cleaned, removed


def _source_target_minutes(source_minutes: float, requested_minutes: float) -> float:
    """Use the available source duration; the configured target is a preference, not a hard cap."""
    if source_minutes <= 0:
        return float(requested_minutes)
    return max(0.5, float(source_minutes) * 0.98)


def _source_voice_cap(source_minutes: float, platform_max: float) -> float:
    """Never exceed the unique source duration; source-backed projects may exceed old platform targets."""
    if source_minutes <= 0:
        return float(platform_max)
    return max(0.5, float(source_minutes) * 0.98)


def _voice_duration_limits(source_minutes: float, requested_minutes: float, platform_min: float, platform_max: float) -> tuple[float, float]:
    """Allow a small synthesis tolerance while keeping narration close to the source's full duration."""
    source_cap = _source_voice_cap(source_minutes, platform_max)
    # Narration may be shorter than the source; the renderer continues with unique source footage
    # and the original soundtrack instead of rejecting or looping the clip.
    return 0.5, source_cap


def stage_script(ctx: Ctx):
    analysis = store.read_json_file(ctx.pid, "video_analysis") or {}
    source_minutes = float((analysis.get("video") or {}).get("duration", 0) or 0) / 60.0
    source_target = _source_target_minutes(source_minutes, float(ctx.cfg["target_min"]))
    # Any attached source determines the available runtime. The configured duration is only a preference.
    source_limited = bool(source_minutes)
    target_min = source_target
    doc = script_doc(ctx.pid)
    if doc and doc.get("sections"):
        existing_minutes = script_stats(doc["sections"])["est_minutes"]
        # A previous short TikTok draft should not permanently block regeneration after
        # the duration-buffer fix. Preserve human edits; regenerate only AI drafts.
        if ctx.platform == "tiktok" and target_min >= 4.5 and not doc.get("edited") and doc.get("provider") != "fixture" and existing_minutes < 4.5:
            ctx.log(f"Existing TikTok script is only ~{existing_minutes:.1f} min; regenerating to the source-supported target")
        else:
            ctx.log("Script already exists" + (" (manually edited)" if doc.get("edited") else "") + "; keeping it")
            ctx.progress(1.0, "script ready")
            return
    src = store.research_of(ctx.pid)
    if not src:
        raise StageError("No verified research for this project; run the research stage first", recoverable=False)
    providers.install_script_hook()
    if target_min < float(ctx.cfg["target_min"]):
        ctx.log(f"Source video is {source_minutes:.1f} min; adapting narration target to {target_min:.1f} min so footage is not looped or repeated")
    ctx.log(f"Generating Burmese script (~{target_min:.1f} min) with AI provider router")
    try:
        sections = script_mod.generate(src, ctx.platform, target_min=target_min, log=ctx.log,
                                       store=_SectionStore(ctx.pid), source_limited=source_limited)
    except providers.QuotaPause as e:
        n = store.script_sections_count(ctx.pid)
        raise StagePause(e.until, f"AI quota reached; {n} script section(s) saved, resuming {core.fmt_bkk(e.until)}")
    except providers.ProviderError as e:
        raise StageError(str(e), recoverable=e.kind != "not_configured" and e.kind != "auth")
    except Exception as e:
        raise StageError(f"Script generation failed: {e}", recoverable=_is_network(e))
    ctx.check_cancel()
    sections, duplicate_count = _remove_exact_duplicate_script_sentences(sections)
    if duplicate_count:
        ctx.log(f"Removed {duplicate_count} exact duplicate Burmese narration sentence(s) across resumed/generated sections before QC", "warn")
    q = qcx.check_script(sections, ctx.platform)
    if not q["ok"]:
        raise StageError("Script QC failed: " + "; ".join(q["issues"]), recoverable=True)
    st = providers.stats()
    last = max(st.items(), key=lambda kv: kv[1].get("last_ok") or 0)[0] if st else None
    save_script(ctx.pid, sections, provider=last)
    store.clear_script_sections(ctx.pid)  # the finished script is the source of truth now
    ctx.log(f"Script saved: {q['sentences']} sentences" + (f"; warnings: {'; '.join(q['warnings'])}" if q["warnings"] else ""))
    ctx.progress(1.0, "script saved")


# ------------------------------------------------------------------------------------------------ voice / srt
def _profile(name: str):
    if not name:
        return None
    from .base import voices
    return voices.get_profile(name)


def stage_voice(ctx: Ctx):
    mp3, cues = store.file_path(ctx.pid, "audio_mp3"), store.read_json_file(ctx.pid, "cues")
    if mp3 and cues:
        ctx.log("Narration already exists; keeping it")
        ctx.progress(1.0, "narration ready")
        return
    doc = script_doc(ctx.pid)
    if not doc:
        raise StageError("No script to narrate", recoverable=False)
    sections = doc["sections"]
    P = dict(config.PLATFORMS[ctx.platform])
    analysis = store.read_json_file(ctx.pid, "video_analysis") or {}
    source_minutes = float((analysis.get("video") or {}).get("duration", 0) or 0) / 60.0
    if source_minutes:
        requested_target = float(ctx.cfg.get("target_min", P["min"]))
        P["min"], P["max"] = _voice_duration_limits(source_minutes, requested_target, float(P["min"]), float(P["max"]))
        P["output_min"] = 0.5
    vs = settings.voice_settings()
    pdir, wd = store.project_path(ctx.pid), core.work_dir(ctx.pid) / "tts"
    out_mp3, out_wav = pdir / "narration.mp3", (pdir / "narration.wav") if ctx.cfg.get("export_wav") else None
    profile = _profile(ctx.cfg.get("voice_profile") or "")
    src = store.research_of(ctx.pid)
    res = None
    # AI extensions can arrive in small sections; allow enough bounded passes to
    # reach the requested long-form target without ever exceeding the source cap.
    for attempt in range(12):
        # wd is not cleared here: sentences finished before an interruption are reused (file names hash the text and voice settings)
        try:
            res = voice.build_narration(sections, ctx.cfg["voice"], profile, wd, out_mp3, out_wav, user_rate=vs["rate"], user_pitch=vs["pitch"],
                                        log=ctx.log, progress=lambda f: ctx.progress(0.9 * f, "synthesizing narration"), check_cancel=ctx.check_cancel)
        except voice.VoiceError as e:
            raise StageError(str(e), recoverable=True)
        dur = res["duration"]
        if P["min"] * 60 <= dur <= P["max"] * 60:
            break
        if dur < P["min"] * 60:
            need = P["min"] * 60 + 20 - dur
            ctx.log(f"Narration is {dur / 60:.1f} min < {P['min']} min; adding analysis sections from the verified source ({need:.0f}s needed)")
            added = 0
            try:
                providers.install_script_hook()
                added = script_mod.extend(src, ctx.platform, sections, need, ctx.log,
                                          on_section=lambda secs: save_script(ctx.pid, secs, provider=doc.get("provider"), edited=doc.get("edited", False))) if src else 0
            except providers.QuotaPause as e:
                raise StagePause(e.until, f"AI quota reached while extending the script; progress saved, resuming {core.fmt_bkk(e.until)}")
            except Exception as e:
                ctx.log(f"Could not extend script: {str(e)[:150]}", "warn")
            if not added:
                break
            save_script(ctx.pid, sections, provider=doc.get("provider"), edited=doc.get("edited", False))
        else:
            # Trim narration rows, not only section objects: short-source E2E and
            # compact scripts often contain a single section with many sentences.
            total_items = sum(len(section.get("items", [])) for section in sections)
            keep_items = max(8, int(total_items * (P["max"] * 60 / max(dur, 1.0)) * 0.92))
            while total_items > keep_items:
                candidates = [
                    (len(section.get("items", [])), index)
                    for index, section in enumerate(sections)
                    if len(section.get("items", [])) > 1
                ]
                if not candidates:
                    break
                _, section_index = max(candidates)
                items = sections[section_index]["items"]
                items.pop(len(items) // 2)
                total_items -= 1
            save_script(ctx.pid, sections, provider=doc.get("provider"), edited=doc.get("edited", False))
            ctx.log(f"Narration longer than the platform maximum; trimmed middle narration rows to {total_items} and re-synthesizing")
    output_min = P.get("output_min", P["min"])
    if not res or not (output_min * 60 <= res["duration"] <= P["max"] * 60):
        got = f"{res['duration'] / 60:.1f} min" if res else "none"
        raise StageError(f"Narration length ({got}) is below the minimum usable {output_min:g} min or above {P['max']} min.", recoverable=False)
    if res["duration"] < P["min"] * 60:
        ctx.log(f"Platform duration target reduced to fit the source video; exporting the verified narration at {res['duration'] / 60:.1f} min.", "warn")
    store.save_file(ctx.pid, "audio_mp3", out_mp3, res["duration"])
    if out_wav is not None and out_wav.exists():
        store.save_file(ctx.pid, "audio_wav", out_wav, res["duration"])
    store.write_json_file(ctx.pid, "cues", "cues.json", {"cues": res["timeline"], "duration": res["duration"], "engine": res["engine"], "quality": res["quality"],
                                                           "voice": res["voice"], "notes": res["notes"]})
    shutil.rmtree(wd, ignore_errors=True)
    a = qcx.check_audio(out_mp3, ctx.platform, res["duration"], limits=P)
    for w in a.get("warnings", []):
        ctx.log("Audio warning: " + w, "warn")
    if not a["ok"]:
        raise StageError("Audio QC failed: " + "; ".join(a["issues"]), recoverable=False)
    ctx.log(f"Narration {res['duration'] / 60:.2f} min via {res['engine']} ({res['quality']} quality)" + (f"; notes: {'; '.join(res['notes'])}" if res["notes"] else ""))
    ctx.progress(1.0, "narration ready")


def cues_doc(pid: int) -> dict | None:
    return store.read_json_file(pid, "cues")


def write_srts(pid: int, cues, langs=("en", "my")) -> dict:
    pdir = store.project_path(pid)
    rep = {}
    for lang in langs:
        p = pdir / f"subtitles_{lang}.srt"
        timeline = [{"start": c["start"], "end": c["end"], "en": c.get("en") or c.get("my", ""), "my": c.get("my", "")} for c in cues]
        rep[lang] = subs.write_srt(timeline, p, lang)
        store.save_file(pid, f"srt_{lang}", p, None)
    return rep


def stage_srt(ctx: Ctx):
    cd = cues_doc(ctx.pid)
    if not cd:
        raise StageError("No narration timing available for subtitles", recoverable=False)
    langs = [l for l in ctx.cfg.get("srt_langs", ["en", "my"]) if l in ("en", "my")] or ["en"]
    b = ctx.cfg.get("burn_subs")
    if b in ("en", "my") and b not in langs:
        langs.append(b)
    rep = write_srts(ctx.pid, cd["cues"], langs)
    q = qcx.check_subtitles({l: store.file_path(ctx.pid, f"srt_{l}") for l in langs}, cd["duration"])
    if not q["ok"]:
        raise StageError("Subtitle QC failed: " + "; ".join(q["issues"]), recoverable=False)
    ctx.log("SRT written: " + ", ".join(f"{l} {r['cues']} cues" for l, r in rep.items()))
    ctx.progress(1.0, "subtitles ready")


# ------------------------------------------------------------------------------------------------ assets / timeline
def stage_assets(ctx: Ctx):
    try:
        meta, path = video_recap.require_source(ctx.pid, core.DATA_DIR)
    except video_recap.SourceMissing as e:
        raise StageError(str(e), recoverable=False)
    analysis = store.read_json_file(ctx.pid, "video_analysis")
    if not analysis:
        raise StageError("The source video has not been analysed yet; run the research stage first.", recoverable=False)
    ctx.log(f"Video-only source ready: {analysis['video']['duration']:.1f}s, {analysis['video']['width']}x{analysis['video']['height']}, {len(analysis['frames'])} AI-analysed scenes")
    ctx.progress(1.0, "video source analysed")


def build_scenes(pid: int) -> dict:
    cd = cues_doc(pid)
    if not cd:
        raise StageError("No narration timing for the scene timeline", recoverable=False)
    analysis = store.read_json_file(pid, "video_analysis")
    if not analysis or not analysis.get("frames"):
        raise StageError("The source video has not been analysed; refusing image or graphic fallback", recoverable=False)
    timeline = [{"start": c["start"], "end": c["end"], "my": c.get("my", ""), "en": c.get("en", ""), "sec": c.get("sec", 0)} for c in cd["cues"]]
    scenes = base.make_scenes(timeline, max_len=SCENE_MAX_S)
    doc = script_doc(pid)
    titles = [x["title"] for x in (doc or {}).get("sections", [])]
    source_duration = float(analysis["video"]["duration"])
    total_narration = max(0.1, scenes[-1]["end"] if scenes else 0.1)
    export_duration = max(0.5, source_duration * 0.98)
    if total_narration > export_duration:
        raise StageError("Narration is longer than the usable source-video duration. Shorten the narration; source footage will never be looped.", recoverable=False)
    # Continue with unique source footage after narration ends. This preserves the source's
    # available runtime while the original soundtrack remains audible beneath/after narration.
    if export_duration - total_narration > 0.25:
        cursor = total_narration
        while cursor < export_duration - 0.05:
            end = min(export_duration, cursor + SCENE_MAX_S)
            scenes.append({"start": cursor, "end": end, "my": "", "en": "Original source footage continuation",
                           "sec": max(0, len(titles) - 1), "source_continuation": True})
            cursor = end
    total_export = scenes[-1]["end"] if scenes else export_duration
    last_video_start = -1.0
    last_video_time = -1.0
    for i, sc in enumerate(scenes):
        sc["section"] = sc.pop("sec", 0)
        sc["label"] = titles[sc["section"]] if sc["section"] < len(titles) else ""
        expected_time = (sc["start"] / total_export) * source_duration
        # Bring original spoken dialogue into the visual-match query as well as the narration cue.
        # This lets the selector prefer footage whose observed dialogue/action fits what is being discussed.
        transcript = analysis.get("audio_transcript") or []
        dialogue_window = max(10.0, min(24.0, (sc["end"] - sc["start"]) * 2.0))
        matching_utterances = [
            u for u in transcript
            if isinstance(u, dict)
            and abs(((float(u.get("start", expected_time)) + float(u.get("end", u.get("start", expected_time)))) / 2) - expected_time) <= dialogue_window
            and str(u.get("text", "")).strip()
            and "[inaudible]" not in str(u.get("text", "")).lower()
        ]
        sc["source_dialogue"] = " ".join(str(u.get("text", "")).strip() for u in matching_utterances)[:500]
        chosen = video_recap.choose_frame(sc, analysis["frames"], expected_time=expected_time, after_time=last_video_time, remaining_scenes=len(scenes) - i - 1)
        last_video_time = float(chosen["time"])
        sc["asset_id"] = 1
        clip_len = max(0.1, sc["end"] - sc["start"])
        max_start = max(0.0, source_duration - clip_len - 0.05)
        # Keep the semantic match close to the expected chronological position, so one late frame
        # cannot become the source for every remaining narration cue.
        window = max(20.0, source_duration * 0.02)
        matched_time = max(expected_time - window, min(float(chosen["time"]), expected_time + window))
        min_step = min(clip_len, max(0.5, clip_len * 0.8))
        sc["video_start"] = min(max_start, max(0.0, matched_time - 1.0, last_video_start + min_step))
        last_video_start = sc["video_start"]
        sc["video_observation"] = chosen.get("description", "")[:240]
        sc["i"] = i
    return {"scenes": scenes, "total": total_export, "source_duration": source_duration, "narration_duration": total_narration,
            "has_scenes": bool(scenes), "media_mode": "video_only"}


def stage_timeline(ctx: Ctx):
    tl = build_scenes(ctx.pid)
    editing.annotate(tl["scenes"], vertical=ctx.cfg.get("format") == "vertical_9_16")
    store.write_json_file(ctx.pid, "scenes", "scenes.json", tl)
    store.write_json_file(ctx.pid, "editing_plan", "editing_plan.json", editing.plan_doc(tl["scenes"], tl["total"], ctx.platform))
    ctx.log(f"Video-only timeline: {len(tl['scenes'])} moving-footage scenes over {tl['total'] / 60:.1f} min; narration cues mapped to AI-analysed source-video moments")
    ctx.progress(1.0, "video timeline ready")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _asset_map(pid: int) -> dict:
    meta = video_recap.source_for_project(pid)
    path = Path(meta.get("path", "")) if meta else None
    if not path or not path.is_file() or not core.is_within(path, core.DATA_DIR):
        return {}
    return {1: {"path": str(path), "media_type": "video", "title": meta.get("title", "Source video"),
                "attribution": meta.get("attribution", ""), "license": meta.get("license", "User-provided source"),
                "attribution_required": bool(meta.get("attribution_required", False)), "duration": float(meta.get("duration", 0)), "has_audio": bool(meta.get("has_audio", False))}}


# ------------------------------------------------------------------------------------------------ render / qc
def stage_render(ctx: Ctx):
    existing = store.file_path(ctx.pid, "video")
    try:
        source_meta, source_path = video_recap.require_source(ctx.pid, core.DATA_DIR)
    except video_recap.SourceMissing as e:
        raise StageError(f"Cannot render: {e}", recoverable=False)
    source_hash = _sha256_file(source_path)
    analysis = store.read_json_file(ctx.pid, "video_analysis") or {}
    if analysis.get("source_sha256") != source_hash:
        raise StageError("Source video changed after analysis; rerun the full-video research stage before rendering.", recoverable=False)
    tl = store.read_json_file(ctx.pid, "scenes")
    cd, srt = cues_doc(ctx.pid), store.file_path(ctx.pid, "srt_en")
    mp3 = store.file_path(ctx.pid, "audio_mp3")
    if not (tl and tl.get("scenes") and cd and mp3):
        raise StageError("Missing timeline/narration for rendering", recoverable=False)
    video_assets = _asset_map(ctx.pid)
    if not tl or tl.get("media_mode") != "video_only" or not video_assets or any(sc.get("asset_id") not in video_assets or sc.get("video_start") is None for sc in tl.get("scenes", [])):
        raise StageError("Video-only render blocked: every scene must reference an analysed moving-video source timestamp; no image/graphic fallback is permitted.", recoverable=False)
    if existing:
        provenance = store.read_json_file(ctx.pid, "render_provenance") or {}
        valid_existing = (
            provenance.get("media_mode") == "video_only"
            and provenance.get("source_sha256") == source_hash
            and provenance.get("video_sha256") == _sha256_file(existing)
        )
        if valid_existing:
            ctx.log("Existing MP4 retained: source-video and render-provenance hashes match")
            return
        ctx.log("Removing an old or unverified MP4; it will be rebuilt from moving source-video clips only", "warn")
        store.invalidate_kinds(ctx.pid, ["video", "render_provenance"])
        existing = None
    W, H = core.output_size(ctx.cfg["format"], ctx.cfg["resolution"])
    mode = ctx.cfg.get("burn_subs")
    burn = (mode == "my") or (mode == "en" and srt is not None)
    cues = cd["cues"] if mode == "my" else None
    end_card = None
    if ctx.platform == "tiktok":  # short-form is a trailer that sends viewers to the full recaps (never the same file as the long videos)
        end_card = ["Full recap on YouTube:", "youtube.com/@ze.recab.channel", "Facebook:", "facebook.com/share/1CSZfXHwPd"]
    wd = core.work_dir(ctx.pid) / "render"  # kept between attempts: verified segments are reused (renderer checks a signature of the inputs)
    out = store.project_path(ctx.pid) / f"{ctx.platform}_{re.sub(r'[^a-z0-9]+', '-', ctx.row['title'].lower()).strip('-')[:40] or 'video'}_{ctx.row['date']}.mp4"
    wd.mkdir(parents=True, exist_ok=True)
    if mode == "en" and srt:
        shutil.copy(srt, wd / "subs.srt")
    # Kaggle worker does not receive the English SRT; keep English burn-in local.
    use_kaggle = False  # remote workers are disabled until they support secure source-video transfer
    if use_kaggle:
        spec = dict(scenes=tl["scenes"], cues=cues, title=ctx.row["title"], channel=config.CHANNEL_NAME, W=W, H=H, fps=renderer.FPS, crf=24, burn=burn, end_card=end_card,
                    segment_s=renderer.SEGMENT_S, assets=video_assets, wd=str(wd))
        try:
            res = kaggle_render.advance(spec, ctx.pid, ctx.log)
        except kaggle_render.Wait as w:
            raise StagePause(w.until, w.msg, kind="wait")
        ctx.log("Kaggle segments verified; assembling audio + final MP4 on the control plane" if res == "done" else "Kaggle unavailable: rendering locally")
    elif kaggle_render.backend() == "kaggle":
        ctx.log(f"Kaggle render requested but not usable ({kaggle_render.why_disabled()}); rendering locally")
    ctx.log(f"Rendering {W}x{H} H.264/AAC MP4 ({len(tl['scenes'])} scenes, low-memory segments); waiting for render slot")
    from . import worker
    with worker.render_slot:
        ctx.check_cancel()
        ctx.log("Render slot acquired")
        try:
            meta = renderer.render(tl["scenes"], mp3, (wd / "subs.srt") if mode == "en" and srt else None, out, title=ctx.row["title"], channel=config.CHANNEL_NAME, W=W, H=H,
                                   workdir=wd, burn_subs=burn, assets=video_assets, video_only=True, progress=lambda f, s="": ctx.progress(f, s or "rendering"),
                                   run=worker.cancellable_run(ctx), cancel=ctx.check_cancel, workers=1, log=ctx.log, cues=cues, end_card=end_card)
        except Cancelled:
            raise
        except Exception as e:
            out.unlink(missing_ok=True)
            raise StageError(f"Render failed: {e}", recoverable=True)
    if not out.exists() or out.stat().st_size < 10000:
        raise StageError("Render finished but the MP4 file is missing or empty", recoverable=True)
    shutil.rmtree(wd, ignore_errors=True)
    if _sha256_file(source_path) != source_hash:
        out.unlink(missing_ok=True)
        raise StageError("Source video changed while rendering; discard this MP4 and rerun from analysis.", recoverable=False)
    store.save_file(ctx.pid, "video", out, core.ffprobe_duration(out))
    store.write_json_file(ctx.pid, "render_provenance", "render_provenance.json", {
        "media_mode": "video_only", "source_sha256": source_hash, "video_sha256": _sha256_file(out),
        "scene_count": len(tl["scenes"]), "created": time.time(),
    })
    ctx.log(f"Rendered {out.name}: {out.stat().st_size / 1e6:.1f} MB in {meta['seconds']}s ({meta['segments']} segment(s)); source/render hashes recorded for QC")


def stage_qc(ctx: Ctx):
    tl = store.read_json_file(ctx.pid, "scenes")
    if not tl or tl.get("media_mode") != "video_only" or any(sc.get("video_start") is None for sc in tl.get("scenes", [])):
        raise StageError("QC blocked: this project was not rendered from analysed moving-video footage.", recoverable=False)
    v = store.file_path(ctx.pid, "video")
    provenance = store.read_json_file(ctx.pid, "render_provenance") or {}
    source_meta = video_recap.source_for_project(ctx.pid)
    source_path = Path(source_meta.get("path", "")) if source_meta else None
    if (not v or not source_path or not source_path.is_file()
            or provenance.get("media_mode") != "video_only"
            or provenance.get("source_sha256") != _sha256_file(source_path)
            or provenance.get("video_sha256") != _sha256_file(v)):
        store.invalidate_kinds(ctx.pid, ["video", "render_provenance"])
        raise StageError("QC blocked: MP4 provenance does not match the current original video. Re-render from source footage.", recoverable=False)
    cd = cues_doc(ctx.pid)
    if not v:
        raise StageError("No video to check", recoverable=False)
    W, H = core.output_size(ctx.cfg["format"], ctx.cfg["resolution"])
    src_min = float(((store.read_json_file(ctx.pid, "video_analysis") or {}).get("video") or {}).get("duration", 0) or 0) / 60.0
    source_limited = bool(src_min and src_min * 0.65 < float(ctx.cfg["target_min"]))  # same rule stage_script uses to cap narration
    expected_video_duration = float((tl or {}).get("total") or (cd or {}).get("duration") or 0) or None
    q = qcx.check_video(v, ctx.platform, W, H, expect_duration=expected_video_duration, source_limited=source_limited)
    sc = qcx.check_script((script_doc(ctx.pid) or {}).get("sections", []), ctx.platform)
    report = {"video": q, "script": sc, "checked": time.time()}
    store.write_json_file(ctx.pid, "qc", "qc.json", report)
    if not q["ok"]:
        store.invalidate_kinds(ctx.pid, ["video"])  # a failed video must not be left looking finished
        # Not retryable in place: the failed MP4 was removed, so retrying QC alone cannot succeed. Re-run from the render stage.
        raise StageError("Video QC failed: " + "; ".join(q["issues"]) + ". Re-run the project from the render stage after fixing the cause.", recoverable=False)
    ctx.log(f"Video QC passed: {q['duration_min']} min, {q['width']}x{q['height']}, {q['codec']}, {q['size_mb']} MB, fully decoded={q['fully_decoded']}")
    ctx.progress(1.0, "qc passed")


# ------------------------------------------------------------------------------------------------ publish / notify
def _no_duplicate_upload(ctx: Ctx, path):
    """The same video file must never be used for two platforms (each platform gets its own script, narration and edit)."""
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    d = h.hexdigest()
    with _video_hash_lock:
        seen = db.kv_get("video_hashes", {}) or {}
        other = seen.get(d)
        if other and (other["platform"] != ctx.platform or other["project"] != ctx.pid):
            raise StageError(f"This exact video file was already prepared for {other['platform']} (project {other['project']}); the same video is never reused on another platform. "
                             "Regenerate the script/narration for this platform.", recoverable=False)
        seen[d] = {"platform": ctx.platform, "project": ctx.pid}
        db.kv_set("video_hashes", seen)


def stage_publish(ctx: Ctx):
    tl = store.read_json_file(ctx.pid, "scenes")
    if not tl or tl.get("media_mode") != "video_only":
        raise StageError("Publish blocked: only video-only recap exports may be published.", recoverable=False)
    qc = store.read_json_file(ctx.pid, "qc") or {}
    if not (qc.get("video") or {}).get("ok"):
        raise StageError("Publish blocked: the current video has not passed MP4 quality control.", recoverable=False)
    v = store.file_path(ctx.pid, "video")
    provenance = store.read_json_file(ctx.pid, "render_provenance") or {}
    source_meta = video_recap.source_for_project(ctx.pid)
    source_path = Path(source_meta.get("path", "")) if source_meta else None
    if (not v or not source_path or not source_path.is_file()
            or provenance.get("media_mode") != "video_only"
            or provenance.get("source_sha256") != _sha256_file(source_path)
            or provenance.get("video_sha256") != _sha256_file(v)):
        raise StageError("Publish blocked: this MP4 has no matching original-video render provenance. Re-run QC from the authorised source video.", recoverable=False)
    project = store.get_project(ctx.pid, with_files=False)
    # Recap scenes use only the uploaded source video; legacy still-image assets are never credited as footage.
    source_meta = video_recap.source_for_project(ctx.pid) or {}
    credits = ([{"title": source_meta.get("title", "User-provided source video"),
                 "attribution": source_meta.get("attribution", ""),
                 "license": source_meta.get("license", "User-provided source"),
                 "page_url": source_meta.get("source_url", "")}]
               if source_meta.get("attribution_required") else [])
    _no_duplicate_upload(ctx, v)
    meta = publisher.build_metadata(project, store.research_of(ctx.pid), credits, ctx.cfg)
    mode = settings.effective_publish_mode(ctx.cfg.get("publish_mode", "draft"))
    if (script_doc(ctx.pid) or {}).get("provider") == "mock":
        mode = "draft"  # placeholder narration from the offline mock provider must never be uploaded
        ctx.log("Script was produced by the offline mock AI provider: publishing is forced to draft", "warn")
    res = publisher.publish(project, v, meta, mode, ctx.log)
    store.write_json_file(ctx.pid, "metadata", "publish.json", res)
    store.write_json_file(ctx.pid, "credits", "credits.json", {"credits": credits})
    ctx.log(f"Publish: {res['status']} — {res['detail'][:160]}")
    if res["status"] == "failed":
        store.raise_alert(f"publish_{ctx.platform}", "warn", f"{ctx.platform} upload failed; draft prepared: {res['detail'][:140]}")
    else:
        store.clear_alert(f"publish_{ctx.platform}")
    ctx.progress(1.0, res["status"])


def stage_notify(ctx: Ctx):
    tl = store.read_json_file(ctx.pid, "scenes")
    if not tl or tl.get("media_mode") != "video_only" or not store.file_path(ctx.pid, "video"):
        raise StageError("Notify blocked: no verified video-only recap export is available.", recoverable=False)
    pub = store.read_json_file(ctx.pid, "metadata", {}) or {}
    status = "published" if pub.get("status") in ("uploaded", "verified") else "ready_to_publish"
    store.update_project(ctx.pid, status=status, stage="notify", progress=100, error="")
    qc = (store.read_json_file(ctx.pid, "qc", {}) or {}).get("video", {})
    msg = (f"✅ {ctx.platform.title()} recap ready: {ctx.row['title']}\n{qc.get('duration_min', '?')} min • {qc.get('width')}x{qc.get('height')} • {qc.get('size_mb', '?')} MB • QC passed\n"
           f"Publish: {pub.get('status', 'n/a')}" + (f" {pub.get('url')}" if pub.get("url") else " (draft — upload manually)"))
    # Telegram is an alert channel only; editing, previewing and downloading stay in Studio.
    studio_url = "https://nexora-myanmar-recap-bot.onrender.com/studio/"
    msg += f"\nProject: #{ctx.pid}\nOpen in Studio: {studio_url}"
    sent = notifier.send(msg)
    ctx.log("Telegram status alert sent" if sent else "Telegram not configured or unreachable; alert skipped", "info" if sent else "warn")
    ctx.progress(1.0, "done")


STAGE_FUNCS = {"research": stage_research, "script": stage_script, "voice": stage_voice, "srt": stage_srt, "assets": stage_assets,
               "timeline": stage_timeline, "render": stage_render, "qc": stage_qc, "publish": stage_publish, "notify": stage_notify}


def _is_network(e: Exception) -> bool:
    s = f"{type(e).__name__} {e}".lower()
    return any(k in s for k in ("timeout", "timed out", "http 500", "request failed (", "gemini is suspended for every video model (server", "connection", "temporarily", "502", "503", "504", "429", "reset", "network", "unreachable", "max retries", "proxy", "invalid json", "incomplete or invalid", "did not cover the beginning", "gap in the video", "fewer than five valid", "not enough chronological"))
