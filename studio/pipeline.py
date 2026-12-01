"""The ten pipeline stages. Each stage is idempotent: it recomputes only what is missing/invalidated and records real outputs.

research -> script -> voice -> srt -> assets -> timeline -> render -> qc -> publish -> notify

A stage raises ``StageError(recoverable=...)``. Recoverable errors (network, quota, transient ffmpeg) are retried by the worker with
backoff; non-recoverable ones (unverifiable title, invalid script) fail the job at once so a human can change the input.
Nothing here marks a video "completed"/"published" unless the file exists and passed QC / the platform API answered.
"""
import json
import re
import shutil
import threading
import time
from pathlib import Path

from .base import config, render as base, research as research_mod, script as script_mod, subs
from . import db, kaggle_render, assets as assets_mod, core, editing, notifier, publisher, qcx, renderer, settings, store, voice, video_recap
from . import providers

_video_hash_lock = threading.Lock()

INDIA = {"hi", "ta", "te", "ml", "kn", "bn", "mr", "pa", "ur", "gu", "IN"}
NEXT_STAGE = {s: core.STAGES[i + 1] for i, s in enumerate(core.STAGES[:-1])}
# outputs produced by a stage (used to invalidate downstream work when an earlier stage is re-run)
STAGE_OUTPUTS = {"research": ["source"], "script": ["script", "script_txt"], "voice": ["audio_mp3", "audio_wav", "cues"], "srt": ["srt_en", "srt_my"],
                 "timeline": ["scenes"], "render": ["video"], "qc": ["qc"], "publish": ["metadata", "credits"]}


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
        store.joblog(self.job["id"], level, msg)
        core.log.info(msg, extra={"job": self.job["id"], "project": self.pid})

    def progress(self, frac, step=""):
        store.set_job_progress(self.job["id"], max(0.0, min(1.0, frac)) * 100, step)
        i = core.STAGES.index(self.job["stage"])
        store.update_project(self.pid, progress=round((i + max(0.0, min(1.0, frac))) / len(core.STAGES) * 100, 1))


# ------------------------------------------------------------------------------------------------ research
def validate_source(src: dict, platform: str) -> list[dict]:
    """Concrete, user-visible checks. A title is accepted only when every check passes."""
    cat, country = src.get("category") or "", str(src.get("country") or "")
    genres = [str(g).lower() for g in (src.get("genres") or [])]
    animated = "16" in genres or "animation" in genres or src.get("hint") == "anime" or src.get("catalog") in ("AniList", "Jikan/MyAnimeList", "Blender Open Movies")
    if src.get("catalog") == "TVmaze":
        animated = "anime" in genres
    checks = [
        {"name": "not an Indian title", "ok": country not in INDIA, "detail": f"origin: {country or 'unknown'}"},
        {"name": "category is allowed", "ok": cat in core.CATEGORIES, "detail": cat or "missing"},
        {"name": "Wikipedia source found", "ok": bool(src.get("wiki_url")), "detail": src.get("wiki_url") or "no article"},
        {"name": "enough factual source text", "ok": len(src.get("plot", "")) >= (1200 if platform == "tiktok" else 600) and
            len(src.get("plot", "")) + len(src.get("intro", "")) +
            (0 if platform == "tiktok" else sum(len(v) for v in (src.get("extras") or {}).values())) >= config.PLATFORMS[platform]["min_source"],
         "detail": f"plot {len(src.get('plot', ''))} chars; TikTok requires plot + intro only"},
    ]
    if cat == "Donghua":
        checks.append({"name": "Donghua is Chinese-origin", "ok": country in ("CN", "zh", "TW", "HK"), "detail": country})
    if cat == "Anime":
        checks.append({"name": "Anime is Japanese-origin", "ok": country in ("JP", "ja"), "detail": country})
    if cat in ("3D Animation", "Cartoon", "Anime", "Donghua"):
        checks.append({"name": "animated work (not live-action)", "ok": animated, "detail": "genre/catalog says animation" if animated else "no animation genre"})
    if cat in ("Drama", "TV Series"):
        checks.append({"name": "live-action series category excludes animation", "ok": not animated, "detail": ""})
    if cat == "Drama" and genres and src.get("catalog") == "TVmaze":
        checks.append({"name": "Drama has the Drama genre", "ok": "drama" in genres, "detail": ", ".join(genres)})
    if cat == "International Movies":
        checks.append({"name": "live-action category excludes animation", "ok": "16" not in genres and "animation" not in genres, "detail": ""})
    return checks


def source_view(src: dict, platform: str, source_id: str = "") -> dict:
    checks = validate_source(src, platform)
    ok = all(c["ok"] for c in checks)
    status = "verified" if ok else ("excluded" if not checks[0]["ok"] else "insufficient_sources")
    refs = [{"name": "Wikipedia", "url": src.get("wiki_url", "")}] if src.get("wiki_url") else []
    if src.get("url"):
        refs.insert(0, {"name": src.get("catalog") or "Catalog", "url": src["url"]})
    return {"verified": ok, "status": status, "title": src.get("title"), "original_title": src.get("alt") or src.get("title"), "year": src.get("year"),
            "country": src.get("country"), "category": src.get("category"), "genres": [g for g in src.get("genres", []) if isinstance(g, str)],
            "wiki_url": src.get("wiki_url"), "plot_chars": len(src.get("plot", "")), "sources": refs, "views_30d": src.get("views", 0),
            "checks": checks, "source_id": source_id}


def stage_research(ctx: Ctx):
    src = store.research_of(ctx.pid)
    if not src or not src.get("plot"):
        ctx.log(f"Resolving '{ctx.row['title']}' against catalogs + Wikipedia")
        ckey = f"resolve|{ctx.row['title']}|{ctx.row['category'] or ''}"
        src = store.cache_get_research(ckey)
        if src:
            ctx.log("Research served from the local cache (no network requests)")
        else:
            try:
                src = research_mod.resolve_title(ctx.row["title"], ctx.platform, ctx.log)
            except Exception as e:
                raise StageError(f"Research failed: {e}", recoverable=_is_network(e))
            if src.get("plot"):
                store.cache_put_research(ckey, src)
        if ctx.row["category"]:
            src["category"] = ctx.row["category"]
    ctx.check_cancel()
    view = source_view(src, ctx.platform)
    bad = [c for c in view["checks"] if not c["ok"]]
    if bad:
        raise StageError("Title rejected: " + "; ".join(f"{c['name']} ({c['detail']})" for c in bad), recoverable=False)
    src["source_refs"] = view["sources"]
    # A recap is grounded in the actual source video, not a poster/image slideshow.
    source_meta = store.read_json_file(ctx.pid, "source_video")
    source_path = Path(source_meta.get("path", "")) if source_meta else None
    if not source_path or not source_path.is_file() or not core.is_within(source_path, core.DATA_DIR):
        raise StageError("Upload an owned/licensed source video in Recap Studio before starting this recap. Still images and generated graphics are not accepted.", recoverable=False)
    analysis = store.read_json_file(ctx.pid, "video_analysis")
    if not analysis or analysis.get("path_size") != source_path.stat().st_size:
        ctx.log("Analysing the complete original video with multimodal AI (visual scenes and audible dialogue)")
        try:
            analysis = video_recap.analyse(source_path, src.get("title") or ctx.row["title"], core.work_dir(ctx.pid) / "video_analysis")
        except video_recap.VideoSourceError as e:
            raise StageError(f"Original-video analysis failed: {e}", recoverable=_is_network(e))
        analysis["path_size"] = source_path.stat().st_size
        store.write_json_file(ctx.pid, "video_analysis", "video_analysis.json", analysis)
    # Add timestamped visual observations as a second factual grounding source for the narrator.
    src["plot"] = (src.get("plot", "") + "\n\nFULL-VIDEO AI ANALYSIS — BEST-FIT RECAP STYLE: " + analysis.get("recap_style", "mixed") + "\nVIDEO SUMMARY: " + analysis.get("overall_summary", "") + "\nAUDIO / DIALOGUE NOTES: " + analysis.get("audio_notes", "") + "\nCHRONOLOGICAL VISUAL AND DIALOGUE OBSERVATIONS (timestamps in seconds):\n" + analysis["story_notes"])[:24000]
    store.set_research(ctx.pid, src)
    store.write_json_file(ctx.pid, "source", "source.json", {k: v for k, v in view.items()} | {"fetched": time.time()})
    ctx.log(f"Verified: {src['title']} ({src.get('year')}) [{src.get('category')}] from {', '.join(src.get('sources', []))}")
    ctx.progress(1.0, "verified")


# ------------------------------------------------------------------------------------------------ script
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


def stage_script(ctx: Ctx):
    doc = script_doc(ctx.pid)
    if doc and doc.get("sections"):
        existing_minutes = script_stats(doc["sections"])["est_minutes"]
        # A previous short TikTok draft should not permanently block regeneration after
        # the duration-buffer fix. Preserve human edits; regenerate only AI drafts.
        if ctx.platform == "tiktok" and not doc.get("edited") and doc.get("provider") != "fixture" and existing_minutes < 4.5:
            ctx.log(f"Existing TikTok script is only ~{existing_minutes:.1f} min; regenerating with a 6.5 min target buffer")
        else:
            ctx.log("Script already exists" + (" (manually edited)" if doc.get("edited") else "") + "; keeping it")
            ctx.progress(1.0, "script ready")
            return
    src = store.research_of(ctx.pid)
    if not src:
        raise StageError("No verified research for this project; run the research stage first", recoverable=False)
    providers.install_script_hook()
    ctx.log(f"Generating Burmese script (~{ctx.cfg['target_min']} min) with AI provider router")
    try:
        sections = script_mod.generate(src, ctx.platform, script_mod.effective_target_minutes(ctx.platform, ctx.cfg["target_min"]), ctx.log, store=_SectionStore(ctx.pid))
    except providers.QuotaPause as e:
        n = store.script_sections_count(ctx.pid)
        raise StagePause(e.until, f"AI quota reached; {n} script section(s) saved, resuming {core.fmt_bkk(e.until)}")
    except providers.ProviderError as e:
        raise StageError(str(e), recoverable=e.kind != "not_configured" and e.kind != "auth")
    except Exception as e:
        raise StageError(f"Script generation failed: {e}", recoverable=_is_network(e))
    ctx.check_cancel()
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
    P = config.PLATFORMS[ctx.platform]
    vs = settings.voice_settings()
    pdir, wd = store.project_path(ctx.pid), core.work_dir(ctx.pid) / "tts"
    out_mp3, out_wav = pdir / "narration.mp3", (pdir / "narration.wav") if ctx.cfg.get("export_wav") else None
    profile = _profile(ctx.cfg.get("voice_profile") or "")
    src = store.research_of(ctx.pid)
    res = None
    for attempt in range(4):
        shutil.rmtree(wd, ignore_errors=True)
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
            while dur > P["max"] * 60 and len(sections) > 3:
                sections.pop(-2)
                dur -= 60  # rough; real duration is re-measured on the next loop
            save_script(ctx.pid, sections, provider=doc.get("provider"), edited=doc.get("edited", False))
            ctx.log("Narration longer than the platform maximum; trimmed middle sections and re-synthesizing")
    output_min = P.get("output_min", P["min"])
    if not res or not (output_min * 60 <= res["duration"] <= P["max"] * 60):
        got = f"{res['duration'] / 60:.1f} min" if res else "none"
        raise StageError(f"Narration length ({got}) is below the minimum usable {output_min:g} min or above {P['max']} min.", recoverable=False)
    if res["duration"] < P["min"] * 60:
        ctx.log(f"TikTok target not reached; exporting the verified-source narration at its available length ({res['duration'] / 60:.1f} min).", "warn")
    store.save_file(ctx.pid, "audio_mp3", out_mp3, res["duration"])
    if out_wav is not None and out_wav.exists():
        store.save_file(ctx.pid, "audio_wav", out_wav, res["duration"])
    store.write_json_file(ctx.pid, "cues", "cues.json", {"cues": res["timeline"], "duration": res["duration"], "engine": res["engine"], "quality": res["quality"],
                                                           "voice": res["voice"], "notes": res["notes"]})
    shutil.rmtree(wd, ignore_errors=True)
    a = qcx.check_audio(out_mp3, ctx.platform, res["duration"])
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
    meta = store.read_json_file(ctx.pid, "source_video")
    analysis = store.read_json_file(ctx.pid, "video_analysis")
    if not meta or not analysis or not Path(meta.get("path", "")).is_file():
        raise StageError("No analysed source video. Upload an authorised moving-video file; still images are disabled.", recoverable=False)
    ctx.log(f"Video-only source ready: {analysis['video']['duration']:.1f}s, {analysis['video']['width']}x{analysis['video']['height']}, {len(analysis['frames'])} AI-analysed moments")
    ctx.progress(1.0, "video source analysed")
def build_scenes(pid: int) -> dict:
    cd = cues_doc(pid)
    if not cd:
        raise StageError("No narration timing for the scene timeline", recoverable=False)
    analysis = store.read_json_file(pid, "video_analysis")
    if not analysis or not analysis.get("frames"):
        raise StageError("The source video has not been analysed; refusing image or graphic fallback", recoverable=False)
    timeline = [{"start": c["start"], "end": c["end"], "my": c.get("my", ""), "en": c.get("en", ""), "sec": c.get("sec", 0)} for c in cd["cues"]]
    scenes = base.make_scenes(timeline)
    doc = script_doc(pid)
    titles = [s["title"] for s in (doc or {}).get("sections", [])]
    for i, sc in enumerate(scenes):
        sc["section"] = sc.pop("sec", 0)
        sc["label"] = titles[sc["section"]] if sc["section"] < len(titles) else ""
        chosen = video_recap.choose_frame(sc, analysis["frames"])
        sc["asset_id"] = 1
        clip_len = max(0.1, sc["end"] - sc["start"])\n        source_duration = float(analysis["video"]["duration"])\n        sc["video_start"] = max(0.0, min(chosen["time"] - 1.0, max(0.0, source_duration - clip_len - 0.05)))
        sc["video_observation"] = chosen.get("description", "")[:240]
        sc["i"] = i
    return {"scenes": scenes, "total": scenes[-1]["end"] if scenes else 0.0, "has_scenes": bool(scenes), "media_mode": "video_only"}
def stage_timeline(ctx: Ctx):
    tl = build_scenes(ctx.pid)
    editing.annotate(tl["scenes"], vertical=ctx.cfg.get("format") == "vertical_9_16")
    store.write_json_file(ctx.pid, "scenes", "scenes.json", tl)
    store.write_json_file(ctx.pid, "editing_plan", "editing_plan.json", editing.plan_doc(tl["scenes"], tl["total"], ctx.platform))
    ctx.log(f"Video-only timeline: {len(tl['scenes'])} moving-footage scenes over {tl['total'] / 60:.1f} min; AI matched each narration cue to an analysed source-video timestamp")
    ctx.progress(1.0, "video timeline ready")
def _asset_map(pid: int) -> dict:
    meta = store.read_json_file(pid, "source_video")
    path = Path(meta.get("path", "")) if meta else None
    if not path or not path.is_file() or not core.is_within(path, core.DATA_DIR):
        return {}
    return {1: {"path": str(path), "media_type": "video", "title": meta.get("title", "Authorised source video"),
                "attribution": meta.get("attribution", ""), "license": meta.get("license", "User-declared authorised use"),
                "attribution_required": bool(meta.get("attribution_required", False)), "duration": float(meta.get("duration", 0))}}

