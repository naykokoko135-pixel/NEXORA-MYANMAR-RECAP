"""Glue between the studio pipeline and the autoedit engine (project files, config, quota ledger, packaging, per-platform variants)."""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from pathlib import Path

from . import assfx, engine, packaging, timeline as T, variants as V, verify
from .quota import Budget, RenderPaused, from_env

FPS = 30  # default output frame rate (720p30); configurable per project with the "fps" setting
EDIT_DEFAULTS = {"auto_edit": True, "edit_subtitles": "my", "edit_style": "auto", "export_platforms": [], "fps": FPS}
_variant_lock = threading.Lock()


# ------------------------------------------------------------------------------------------------ config + helpers
def options(cfg: dict) -> dict:
    o = {**EDIT_DEFAULTS, **{k: cfg[k] for k in EDIT_DEFAULTS if k in cfg}}
    o["auto_edit"] = bool(o["auto_edit"])
    o["fps"] = int(o["fps"]) if int(o["fps"]) in (24, 25, 30) else FPS
    return o


def cta_lines(platform: str, channel: str) -> tuple[str, str]:
    if platform == "tiktok":
        return "ဇာတ်လမ်းအပြည့်အစုံကို YouTube နဲ့ Facebook မှာ ဆက်ကြည့်ပါ", f"YouTube · Facebook · {channel}"
    return "Subscribe for daily recaps", f"YouTube · Facebook · {channel}"


def _ledger_key() -> str:
    from .. import core
    return f"render_used:{core.bkk_date()}"


def make_budget() -> Budget:
    from .. import core, db

    def used():
        return float(db.kv_get(_ledger_key(), 0) or 0)

    def add(sec):
        db.kv_set(_ledger_key(), used() + sec)

    def until_reset():
        now = core.bkk_now()
        nxt = (now + __import__("datetime").timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
        return (nxt - now).total_seconds()
    return from_env(used, add, until_reset)


def _workers() -> int:
    try:
        return max(1, int(os.getenv("NEXORA_RENDER_WORKERS", "1")))
    except ValueError:
        return 1


def scenes_from_cues(cues: list[dict], titles: list[str], usable_asset_ids: list) -> list[dict]:
    from ..base import render as base
    scenes = base.make_scenes([{"start": c["start"], "end": c["end"], "my": c.get("my", ""), "en": c.get("en", ""), "sec": c.get("sec", 0)} for c in cues])
    for i, sc in enumerate(scenes):
        sc["section"] = sc.pop("sec", 0)
        sc["label"] = titles[sc["section"]] if sc["section"] < len(titles) else ""
        sc["asset_id"] = usable_asset_ids[i % len(usable_asset_ids)] if usable_asset_ids else None
        sc["i"] = i
    return scenes


def timeline_for(*, cues, scenes, asset_map, cfg, platform, title, W, H, category="") -> dict:
    fps = int(options(cfg)["fps"])
    from ..base import config
    o = options(cfg)
    l1, l2 = cta_lines(platform, config.CHANNEL_NAME)
    tl = T.build_edit_timeline(scenes, cues, title=title, channel=config.CHANNEL_NAME, category=category, platform=platform, width=W, height=H, fps=fps, assets=asset_map,
                               subtitles=o["edit_subtitles"], style=o["edit_style"], cta=l1)
    tl["cta2"] = l2
    return tl


def project_timeline(pid: int, row=None, cfg=None) -> dict:
    """Edit timeline for a project's own platform, built from its saved cues, scenes and authorised assets."""
    from .. import core, pipeline, store
    row = row or store.get_row(pid)
    cfg = cfg if cfg is not None else json.loads(row["config_json"] or "{}")
    cd = pipeline.cues_doc(pid)
    if not cd:
        raise pipeline.StageError("No narration timing for the edit timeline", recoverable=False)
    W, H = core.output_size(cfg["format"], cfg["resolution"])
    sc = (store.read_json_file(pid, "scenes") or {}).get("scenes") or pipeline.build_scenes(pid)["scenes"]
    return timeline_for(cues=cd["cues"], scenes=sc, asset_map=pipeline._asset_map(pid), cfg=cfg, platform=row["platform"], title=row["title"], W=W, H=H,
                        category=row["category"] or "")


# ------------------------------------------------------------------------------------------------ stages
def stage_timeline_edit(ctx):
    tl = project_timeline(ctx.pid, ctx.row, ctx.cfg)
    bad = T.validate_timeline(tl)
    if bad:
        from ..pipeline import StageError
        raise StageError("Edit timeline invalid: " + "; ".join(bad[:3]), recoverable=False)
    from .. import store
    store.write_json_file(ctx.pid, "edit_timeline", "timeline_edit.json", tl)
    c = tl["counts"]
    ctx.log(f"Edit timeline: {c['scenes']} scenes, {c['transitions']} transitions, motions {', '.join(c['motions'])}, {c['sfx']} sound cues, {c['segments']} resumable segments "
            f"(style '{tl['profile']['category']}')")


def _quota_pause(ctx, p: RenderPaused):
    from .. import pipeline, store
    if p.kind == "quota":
        store.raise_alert("render_quota", "warn", p.reason[:250])
    raise pipeline.StagePause(p.reason, p.resume_after_s, p.kind)


def stage_render_edit(ctx):
    """Automatic edit + export. Resumable: finished segments survive pauses, crashes and restarts."""
    from .. import core, pipeline, store, worker
    from ..base import config
    if store.file_path(ctx.pid, "video"):
        ctx.log("Video already rendered; keeping it")
        return
    mp3 = store.file_path(ctx.pid, "audio_mp3")
    if not mp3:
        raise pipeline.StageError("Missing narration for rendering", recoverable=False)
    tl = project_timeline(ctx.pid, ctx.row, ctx.cfg)
    store.write_json_file(ctx.pid, "edit_timeline", "timeline_edit.json", tl)
    pdir = store.project_path(ctx.pid)
    cache = pdir / "edit_cache" / ctx.platform
    slug = re.sub(r"[^a-z0-9]+", "-", ctx.row["title"].lower()).strip("-")[:40] or "video"
    out = pdir / f"{ctx.platform}_{slug}_{ctx.row['date']}.mp4"
    l1, l2 = tl["cta"], tl.get("cta2", "")
    ctx.log(f"Auto-editing {tl['width']}x{tl['height']} H.264/AAC MP4: {tl['counts']['scenes']} scenes, {tl['counts']['segments']} segments; waiting for render slot")
    with worker.render_slot:
        ctx.check_cancel()
        ctx.log("Render slot acquired")
        try:
            meta = engine.render_edit(tl, str(mp3), str(out), str(cache), run=worker.cancellable_run(ctx), cancel=ctx.check_cancel,
                                      progress=lambda f, s="": ctx.progress(f, s or "rendering"), log=ctx.log, workers=_workers(), budget=make_budget(),
                                      cta_line=l1, cta_line2=l2, keep_cache=True)
        except RenderPaused as p:
            _quota_pause(ctx, p)
        except pipeline.Cancelled:
            raise
        except Exception as e:
            out.unlink(missing_ok=True)
            raise pipeline.StageError(f"Auto-edit render failed: {e}", recoverable=True)
    store.clear_alert("render_quota")
    store.save_file(ctx.pid, "video", out, core.ffprobe_duration(out))
    ctx.log(f"Edited {out.name}: {out.stat().st_size / 1e6:.1f} MB in {meta['seconds']}s ({meta['segments_rendered']} segments rendered, {meta['segments_resumed']} resumed)")
    write_edit_assets(ctx.pid, ctx.platform, tl, cache, ctx.log)
    shutil.rmtree(cache, ignore_errors=True)
    wanted = [p for p in options(ctx.cfg)["export_platforms"] if p in core.PLATFORMS and p != ctx.platform]
    if wanted:
        ctx.log("Starting per-platform variants: " + ", ".join(wanted))
        start_variants(ctx.pid, wanted)


def write_edit_assets(pid: int, platform: str, tl: dict, cache: Path, log=print):
    """Editing assets next to the video: styled ASS captions, cue sheet, and the CapCut import package (plain media files for manual import; NOT a CapCut project or integration)."""
    from .. import pipeline, store
    pdir = store.project_path(pid)
    lay = assfx.Layout(tl["width"], tl["height"], platform)
    ass_text = assfx.render_ass(lay, assfx.subtitle_events(tl["subtitle_cues"], lay, "my"))
    ass = pdir / "burmese_captions.ass"
    ass.write_text(ass_text, "utf-8")
    store.save_file(pid, "ass_my", ass)
    csv = pdir / "timeline_cuesheet.csv"
    csv.write_text(T.to_csv(tl), "utf-8")
    store.save_file(pid, "edit_csv", csv)
    credits = [a for a in pipeline.assets_mod.list_assets(pid) if a["verified"]]
    used = {s["asset_id"] for s in tl["scenes"] if s.get("asset_id")}
    sfx_dir = cache / "sfx"
    sfx = {p.stem: str(p) for p in sfx_dir.glob("*.wav")} if sfx_dir.exists() else {}
    bgm = cache / "bgm.mp3"
    res = packaging.build_package(pdir / f"capcut_import_package_{platform}.zip", title=tl["title"], tl=tl, narration=store.file_path(pid, "audio_mp3"),
                                  srt_my=store.file_path(pid, "srt_my"), srt_en=store.file_path(pid, "srt_en"), ass_text=ass_text, bgm=bgm if bgm.exists() else None,
                                  sfx_files=sfx, credits=[c for c in credits if c["id"] in used])
    store.save_file(pid, "capcut_package", res["path"])
    log(f"CapCut import package: {len(res['files'])} files, {res['bytes'] / 1e6:.1f} MB (ordinary media files for manual import; NOT a CapCut project and not CapCut integration)")


# ------------------------------------------------------------------------------------------------ per-platform variants
def variant_status(pid: int) -> dict:
    from .. import db
    return db.kv_get(f"variants:{pid}", {}) or {}


def _set_status(pid: int, platform: str | None, **kw):
    from .. import db
    st = variant_status(pid)
    if platform:
        st.setdefault("platforms", {}).setdefault(platform, {}).update(kw)
    else:
        st.update(kw)
    st["updated"] = time.time()
    db.kv_set(f"variants:{pid}", st)


def start_variants(pid: int, platforms: list[str]) -> dict:
    """Run variants in a background thread (serialised with all other renders by the studio's render slot)."""
    from .. import core
    platforms = [p for p in platforms if p in core.PLATFORMS]
    if not platforms:
        raise ValueError("choose at least one of youtube, facebook, tiktok")
    if not _variant_lock.acquire(blocking=False):
        raise ValueError("variants are already being rendered; wait for them to finish")
    _set_status(pid, None, state="running", requested=platforms, platforms={p: {"state": "queued"} for p in platforms}, error="")

    def work():
        try:
            render_variants(pid, platforms)
        except Exception as e:  # reported through status, never lost
            _set_status(pid, None, state="failed", error=str(e)[:400])
        finally:
            _variant_lock.release()
    threading.Thread(target=work, name=f"variants-{pid}", daemon=True).start()
    return variant_status(pid)


def render_variants(pid: int, platforms: list[str], run=None, log=print, budget=None) -> dict:
    from .. import core, pipeline, store, worker
    from ..base import config, subs
    row = store.get_row(pid)
    cfg = json.loads(row["config_json"] or "{}")
    cd = pipeline.cues_doc(pid)
    mp3 = store.file_path(pid, "audio_mp3")
    if not (cd and mp3):
        raise pipeline.StageError("Narration and timing are needed before variants can be made", recoverable=False)
    run = run or engine.default_run
    budget = budget or make_budget()
    doc = pipeline.script_doc(pid)
    titles = [s["title"] for s in (doc or {}).get("sections", [])]
    usable = [a for a in pipeline.assets_mod.list_assets(pid) if a["verified"] and a["local_path"]]
    amap = pipeline._asset_map(pid)
    results, paused = {}, None
    for plat in platforms:
        pdir = store.project_path(pid)
        vdir = pdir / "variants" / plat
        vdir.mkdir(parents=True, exist_ok=True)
        pl = V.plan(cd["duration"], plat, config.PLATFORMS[plat])
        if pl["mode"] == "skip":
            results[plat] = {"state": "skipped", "detail": pl["reason"]}
            _set_status(pid, plat, **results[plat])
            continue
        try:
            _set_status(pid, plat, state="running", mode=pl["mode"])
            if pl["mode"] == "highlight":
                cues, spans = V.select_cut(cd["cues"], pl["target_s"], pl["min_s"], pl["max_s"])
                audio = vdir / "narration.mp3"
                if not audio.exists():
                    V.splice_audio(mp3, spans, audio, run)
            else:
                cues, audio = cd["cues"], mp3
            fmt = {"tiktok": "vertical_9_16"}.get(plat, cfg.get("format") if plat == row["platform"] else "landscape_16_9")
            W, H = core.output_size(fmt, cfg.get("resolution", "720p"))
            scenes = scenes_from_cues(cues, titles, [a["id"] for a in usable])
            vcfg = {**cfg, "format": fmt}
            tl = timeline_for(cues=cues, scenes=scenes, asset_map=amap, cfg=vcfg, platform=plat, title=row["title"], W=W, H=H, category=row["category"] or "")
            slug = re.sub(r"[^a-z0-9]+", "-", row["title"].lower()).strip("-")[:40] or "video"
            out = pdir / f"{plat}_{slug}_{row['date']}_{'cut' if pl['mode'] == 'highlight' else 'full'}.mp4"
            cache = vdir / "cache"
            l1, l2 = tl["cta"], tl.get("cta2", "")
            with worker.render_slot:
                meta = engine.render_edit(tl, str(audio), str(out), str(cache), run=run, progress=lambda f, s="": _set_status(pid, plat, progress=round(f, 3), step=s), log=log,
                                          workers=_workers(), budget=budget, cta_line=l1, cta_line2=l2, keep_cache=True)
            dur = core.ffprobe_duration(out)
            store.save_file(pid, f"video_{plat}", out, dur)
            pj = vdir / "subtitles_my.srt"
            pe = vdir / "subtitles_en.srt"
            tlin = [{"start": c["start"], "end": c["end"], "en": c.get("en") or c.get("my", ""), "my": c.get("my", "")} for c in cues]
            subs.write_srt(tlin, pj, "my")
            subs.write_srt(tlin, pe, "en")
            ass_text = assfx.render_ass(assfx.Layout(W, H, plat), assfx.subtitle_events(tl["subtitle_cues"], assfx.Layout(W, H, plat), "my"))
            sfx = {p.stem: str(p) for p in (cache / "sfx").glob("*.wav")} if (cache / "sfx").exists() else {}
            bg = cache / "bgm.mp3"
            pk = packaging.build_package(pdir / f"capcut_import_package_{plat}.zip", title=row["title"], tl=tl, narration=audio, srt_my=pj, srt_en=pe, ass_text=ass_text,
                                         bgm=bg if bg.exists() else None, sfx_files=sfx)
            store.save_file(pid, f"package_{plat}", pk["path"])
            shutil.rmtree(cache, ignore_errors=True)
            results[plat] = {"state": "done", "mode": pl["mode"], "duration": dur, "size_mb": round(out.stat().st_size / 1e6, 1), "file": out.name,
                             "segments_resumed": meta["segments_resumed"]}
            _set_status(pid, plat, **results[plat])
        except RenderPaused as p:
            paused = p
            results[plat] = {"state": "paused", "detail": p.reason, "resume_after_s": p.resume_after_s}
            _set_status(pid, plat, **results[plat])
            break
        except Exception as e:
            results[plat] = {"state": "failed", "detail": str(e)[:300]}
            _set_status(pid, plat, **results[plat])
    _set_status(pid, None, state="paused" if paused else ("done" if all(r["state"] in ("done", "skipped") for r in results.values()) else "failed"))
    return results
