"""Studio video renderer: authorised moving source-video clips only, with H.264/AAC output.
Still images, posters, gradients and generated graphics are rejected as recap footage.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .base import render as base
from . import editing, subtitles_ass


def ascii_safe(text: str, limit: int = 60) -> str:
    """drawtext uses DejaVu (no Burmese glyphs): keep Latin text only, single line, bounded length."""
    t = re.sub(r"[^\x20-\x7E -ɏ‐-―‘-”]", "", str(text or ""))
    t = re.sub(r"\s+", " ", t).strip()
    return (t[: limit - 1] + "…") if len(t) > limit else t


def _even(n) -> int:
    n = int(round(n))
    return n - n % 2


def _esc(t: str) -> str:
    return base._esc(ascii_safe(t, 200))


def default_run(cmd, cwd=None, line_cb=None):
    p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out, err = p.communicate()
    return p.returncode, err


SEGMENT_S = float(os.getenv("NEXORA_SEGMENT_S", "300"))  # each segment is rendered, verified and kept on its own (low memory, resumable)
THREADS = os.getenv("NEXORA_FFMPEG_THREADS", "2")
FPS = int(os.getenv("NEXORA_FPS", "30"))  # 30 fps at 720p (1280x720 / 720x1280)


def band_height(W: int, H: int) -> int:
    """Vertical videos use the reference layout: black bars, picture in a central band, caption box over its lower part."""
    return _even(W) if H > W else H


def _motion_zoompan(motion, frames, W, Bh, fps):
    n = max(frames, 1)
    z, x, y = "1.0", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    if motion == "zoom_out":
        z = "max(1.15-0.0007*on,1.0)"
    elif motion == "pan_left":
        z, x = "1.12", f"(iw-iw/zoom)*(1-on/{n})"
    elif motion == "pan_right":
        z, x = "1.12", f"(iw-iw/zoom)*on/{n}"
    elif motion == "pan_up":
        z, y = "1.12", f"(ih-ih/zoom)*(1-on/{n})"
    else:
        z = "min(1.0+0.0007*on,1.15)"
    return f"zoompan=z='{z}':x='{x}':y='{y}':d={frames}:s={W}x{Bh}:fps={fps}"


def _transition_filters(sc, d):
    """Reference style: hard cuts between scenes. Fades only for the opening/closing (dip_black) or an explicitly requested "fade"."""
    f = sc.get("fade", 0.4)
    kin, kout = sc.get("transition_in", "cut"), sc.get("transition_out", "cut")
    out = []
    if kin in ("fade", "dip_black", "flash"):
        col = "white" if kin == "flash" else "black"
        din = f * 0.6 if kin == "flash" else (f * 1.5 if kin == "dip_black" else f)
        out.append(f"fade=t=in:d={min(din, d / 2):.3f}:color={col}")
    if kout in ("fade", "dip_black"):
        dout = f * 1.5 if kout == "dip_black" else f
        out.append(f"fade=t=out:st={max(d - dout, 0):.3f}:d={min(dout, d / 2):.3f}")
    return out


def fit_font(label: str, base_size: int, W: int, margin: float = 0.9) -> int:
    """Largest font size <= base_size whose estimated text width stays inside the frame (drawtext never wraps)."""
    n = max(1, len(label))
    return max(14, min(int(base_size), int(W * margin / (0.6 * n))))


def _clip(args):
    i, sc, total, title, sec_title, W, H, fps, wd, asset, channel, run, cancel, video_only = args
    cancel()
    f0, f1 = round(sc["start"] * fps), round(sc["end"] * fps)
    frames = max(1, f1 - f0)  # frame-exact: boundaries are rounded once, so segment lengths never drift
    d = frames / fps
    out = Path(wd) / f"c{i:05d}.mp4"
    Bh = H if video_only else band_height(W, H)
    fs = max(18, int(min(W, Bh) * 0.06))
    max_title = 26 if H > W else 48
    motion = sc.get("motion", "zoom_in")
    vf = []
    if asset and asset.get("media_type") == "video" and asset.get("path"):
        clip_start = max(0.0, float(sc.get("video_start", 0.0) or 0.0))
        bw, bh = _even(W), _even(Bh)
        src = (["-stream_loop", "-1"] if d > max(0.0, float(asset.get("duration", 0) or 0) - clip_start) else []) + ["-ss", f"{clip_start:.3f}", "-i", asset["path"]]
        vf.append(f"scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},fps={fps},setpts=PTS-STARTPTS")
    elif video_only:
        raise RuntimeError(f"scene {i} has no authorised moving-video source; image and generated-graphic fallbacks are disabled")
    elif asset:
        bw, bh = _even(W * 1.5), _even(Bh * 1.5)
        src = ["-i", asset["path"]]
        vf.append(f"scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},{_motion_zoompan(motion, frames, W, Bh, fps)}")
        vf.append("drawbox=x=0:y=0:w=iw:h=ih*0.2:color=black@0.5:t=fill")
    else:
        hue = (sc.get("section", 0) * 0.137 + 0.55) % 1.0
        gtype, gspeed = editing.GRADIENT.get(motion, ("linear", 0.02))
        src = ["-f", "lavfi", "-i", f"gradients=s={W}x{Bh}:r={fps}:c0={base._hex(hue)}:c1={base._hex(hue + 0.12, 0.6, 0.2)}:d={d + 1:.3f}:speed={gspeed}:type={gtype}"]
    if base.FONT and not video_only:
        # cinematic text: the small title eases in on every scene; the section card slides up and fades on the first scene of a section
        vf += [f"drawtext=fontfile={base.FONT}:text='{_esc(ascii_safe(title, max_title))}':fontsize={fs}:fontcolor=white:alpha='0.92*min(1,t/0.5)':x='w*0.05-(1-min(1,t/0.6))*w*0.05':y=h*0.05",
               f"drawtext=fontfile={base.FONT}:text='{_esc(sec_title)}':fontsize={int(fs * 0.6)}:fontcolor=white@0.7:x=w*0.05:y=h*0.05+{int(fs * 1.45)}",
               f"drawtext=fontfile={base.FONT}:text='{_esc(channel)}':fontsize={int(fs * 0.5)}:fontcolor=white@0.5:x=w-tw-w*0.04:y=h*0.95"]
        label = ascii_safe(sc.get("label", ""), 40 if H > W else 60)
        if sc.get("title_anim") == "slide_up" and label and d > 1.5:
            hold = min(3.2, d - 0.6)
            vf.append(f"drawtext=fontfile={base.FONT}:text='{_esc(label)}':fontsize={fit_font(label, fs * 1.25, W)}:fontcolor=white:borderw=3:bordercolor=black@0.6:"
                      f"x=(w-tw)/2:y='h*0.30+(1-min(1,t/0.7))*h*0.06':alpha='if(lt(t,0.7),t/0.7,if(gt(t,{hold:.2f}),max(0,({hold + 0.6:.2f}-t)/0.6),1))':enable='lt(t,{hold + 0.6:.2f})'")
        if asset and asset.get("attribution_required"):
            credit_kind = "Video" if asset.get("media_type") == "video" else "Image"
            credit = ascii_safe(f"{credit_kind}: {asset.get('title', '')} - {asset.get('attribution', '')} ({asset.get('license', '')})", 110)
            vf += ["drawbox=x=0:y=ih*0.90:w=iw:h=ih*0.045:color=black@0.55:t=fill",
                   f"drawtext=fontfile={base.FONT}:text='{_esc(credit)}':fontsize={max(12, int(fs * 0.38))}:fontcolor=white@0.9:x=w*0.02:y=h*0.905"]
    if base.FONT and video_only:
        label = ascii_safe(sc.get("label", ""), 40 if H > W else 60)
        if sc.get("title_anim") == "slide_up" and label and d > 1.5 and i > 0:
            hold = min(2.4, d - 0.6)
            vf.append(f"drawtext=fontfile={base.FONT}:text='{_esc(label)}':fontsize={fit_font(label, fs * 1.1, W)}:fontcolor=white:borderw=3:bordercolor=black@0.6:"
                      f"x=(w-tw)/2:y=h*0.18:alpha='if(lt(t,0.5),t/0.5,if(gt(t,{hold:.2f}),max(0,({hold + 0.5:.2f}-t)/0.5),1))':enable='lt(t,{hold + 0.5:.2f})'")
    if not video_only:
        done_w = sc["end"] / max(total, 1)
        vf.append("drawbox=x=0:y=ih-8:w=iw:h=8:color=white@0.15:t=fill")
        vf.append(f"drawbox=x=0:y=ih-8:w=iw*{done_w:.5f}:h=8:color=white@0.85:t=fill")
    vf += _transition_filters(sc, d)
    if Bh != H:
        vf.append(f"pad={W}:{H}:0:{(H - Bh) // 2}:black")
    cmd = ["ffmpeg", "-y", "-v", "error", "-threads", THREADS, *src, "-t", f"{d:.3f}", "-frames:v", str(frames), "-vf", ",".join(vf), "-r", str(fps), "-c:v", "libx264", "-preset", "veryfast",
           "-threads", THREADS, "-crf", "26", "-pix_fmt", "yuv420p", "-an", str(out)]
    rc, err = run(cmd)
    if rc != 0:
        raise RuntimeError(f"scene {i} render failed: {err[-300:]}")
    return out


def _original_audio_bed(scenes, source, wd, run, cancel):
    """Original soundtrack aligned to each scene's source timestamps, built one short ffmpeg call per scene (a single N-way asplit over
    hundreds of scenes would exhaust a 512 MB instance). Returns a mono WAV path, or None when the source has no audio."""
    if not source or not source.get("has_audio"):
        return None
    bed = Path(wd) / "orig_bed"
    shutil.rmtree(bed, ignore_errors=True)
    bed.mkdir(parents=True)
    names = []
    for k, sc in enumerate(scenes):
        cancel()
        d = max(0.05, float(sc["end"]) - float(sc["start"]))
        out = bed / f"o{k:05d}.wav"
        rc, err = run(["ffmpeg", "-y", "-v", "error", "-threads", THREADS, "-ss", f"{max(0.0, float(sc.get('video_start', 0.0) or 0.0)):.3f}", "-i", source["path"],
                       "-t", f"{d:.3f}", "-vn", "-ac", "1", "-ar", "24000", "-af", f"apad=whole_dur={d:.3f},atrim=duration={d:.3f},afade=t=in:d=0.04,afade=t=out:st={max(d - 0.04, 0):.3f}:d=0.04",
                       "-c:a", "pcm_s16le", str(out)])
        if rc != 0 or not out.exists():
            raise RuntimeError(f"original-audio extraction failed for scene {k}: {err[-200:]}")
        names.append(out)
    lst = bed / "list.txt"
    lst.write_text("".join(f"file '{n.resolve()}'\n" for n in names))
    joined = Path(wd) / "orig_bed.wav"
    rc, err = run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)])
    shutil.rmtree(bed, ignore_errors=True)
    if rc != 0 or not joined.exists():
        raise RuntimeError("original-audio bed concat failed: " + err[-200:])
    return joined


def plan_segments(scenes, fps, seg_s=None):
    """Group consecutive scenes into ~seg_s second segments. Returns [(first_scene, last_scene_exclusive, start_s, end_s)]."""
    seg_s = seg_s or SEGMENT_S
    out, a = [], 0
    for i, sc in enumerate(scenes):
        if sc["end"] - scenes[a]["start"] >= seg_s or i == len(scenes) - 1:
            out.append((a, i + 1, scenes[a]["start"], sc["end"]))
            a = i + 1
    return out


def _render_extra(title, channel, burn_subs, srt_en=None, assets=None, segment_s=None):
    srt_hash = hashlib.sha1(Path(srt_en).read_bytes()).hexdigest() if srt_en and Path(srt_en).is_file() else ""
    asset_rows = []
    for aid, asset in sorted((assets or {}).items(), key=lambda x: str(x[0])):
        path = Path(asset.get("path", "")) if isinstance(asset, dict) else Path("")
        digest = ""
        if path.is_file():
            h = hashlib.sha1()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    h.update(block)
            digest = h.hexdigest()
        meta = {k: asset.get(k) for k in ("title", "attribution", "license", "attribution_required", "media_type")} if isinstance(asset, dict) else {}
        asset_rows.append([str(aid), digest, meta])
    return json.dumps({"title": title, "channel": channel, "burn_subs": bool(burn_subs), "srt": srt_hash, "assets": asset_rows, "segment_s": segment_s}, ensure_ascii=False, sort_keys=True)



def _audio_signature(audio, bgm, sfx) -> str:
    p = Path(audio) if audio else None
    digest = hashlib.sha1(p.read_bytes()).hexdigest() if p and p.is_file() else ""
    raw = json.dumps({"audio": digest, "bgm": bool(bgm), "sfx": bool(sfx)}, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()

def _signature(scenes, W, H, fps, crf, cues, end_card, extra="") -> str:
    raw = json.dumps([[round(s["start"], 3), round(s["end"], 3), s.get("section"), s.get("asset_id"), s.get("video_start"), s.get("motion"), s.get("transition_in"), s.get("transition_out"), s.get("fade"), s.get("title_anim"), s.get("label")] for s in scenes], separators=(",", ":"))
    raw += f"|{W}x{H}@{fps}|{crf}|{extra}|{json.dumps(end_card)}|" + json.dumps([[c.get("start"), c.get("end"), c.get("my")] for c in (cues or [])], ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _duration(path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True, timeout=60)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def signature_of(scenes, W, H, fps, crf, cues, end_card, burn_subs=True, title="", channel="", assets=None, segment_s=None):
    """Public: what a remote worker must echo so the control plane can tell its segments belong to the current inputs."""
    editing.annotate(scenes, vertical=H > W)
    extra = _render_extra(title, channel, burn_subs, assets=assets, segment_s=segment_s)
    return _signature(scenes, W, H, fps or FPS, crf, cues if burn_subs else None, end_card, extra=extra)


def _segment_ok(path, expect_s) -> bool:
    p = Path(path)
    return p.exists() and p.stat().st_size > 2000 and abs(_duration(p) - expect_s) < 0.25


def render(scenes, audio, srt_en, out_mp4, *, title, channel, W, H, workdir, burn_subs=True, assets=None, video_only=True, fps=None, bgm=True, crf=24,
           progress=lambda f, s="": None, run=default_run, cancel=lambda: None, workers=1, log=print, cues=None, end_card=None, segment_s=None, sfx=True, only=None, segments_only=False):
    """Segmented, low-memory render: scenes -> ~5 min verified video-only segments (resumable) -> one audio mix -> stream-copy mux.

    Subtitles: with ``cues`` (Burmese) a yellow time-synced ASS track is burned per segment; otherwise the English SRT is used.
    A segment that already exists in ``workdir`` and passes an ffprobe length check is reused, so a restart continues where it stopped.
    """
    fps = fps or FPS
    wd = Path(workdir)
    wd.mkdir(parents=True, exist_ok=True)
    assets = assets or {}
    if video_only and (not scenes or any(s.get("asset_id") not in assets or assets[s.get("asset_id")].get("media_type") != "video" or s.get("video_start") is None for s in scenes)):
        raise RuntimeError("Video-only renderer requires an authorised moving-video source and a source timestamp for every scene; still-image/graphic fallback is forbidden")
    editing.annotate(scenes, vertical=H > W)
    total_frames = round(scenes[-1]["end"] * fps)
    total = total_frames / fps
    segs = plan_segments(scenes, fps, segment_s)
    sig = _signature(scenes, W, H, fps, crf, cues if burn_subs else None, end_card, extra=_render_extra(title, channel, burn_subs, srt_en, assets, segment_s))
    mf = wd / "manifest.json"
    audio_sig = _audio_signature(audio, bgm, sfx)
    done = {}
    try:
        old = json.loads(mf.read_text())
        if old.get("sig") == sig:
            done = old.get("done", {})
            if old.get("audio_sig") != audio_sig:
                done.pop("audio", None)
    except (OSError, ValueError):
        pass
    if not done:  # input changed (or first run): stale segments must not leak into this video
        for f in wd.glob("seg_*.mp4"):
            f.unlink(missing_ok=True)
    log(f"[render] {len(scenes)} scenes in {len(segs)} segment(s) of ~{(segment_s or SEGMENT_S) / 60:.0f} min, {total / 60:.1f} min total, {W}x{H}@{fps}, "
        f"threads={THREADS}, workers={workers}, assets used: {sum(1 for s in scenes if s.get('asset_id') in assets)}")
    t0 = time.time()
    seg_paths = []
    for k, (a, b, s_start, s_end) in enumerate(segs):
        cancel()
        seg = wd / f"seg_{k:03d}.mp4"
        f0, f1 = round(s_start * fps), round(s_end * fps)
        expect = (f1 - f0) / fps
        seg_paths.append(seg)
        if only is not None and k not in only:
            continue
        if done.get(str(k)) and _segment_ok(seg, expect):
            log(f"[render] segment {k + 1}/{len(segs)} already verified; reusing")
            progress(0.85 * (k + 1) / len(segs), f"segment {k + 1}/{len(segs)} (reused)")
            continue
        cdir = wd / f"clips_{k:03d}"
        shutil.rmtree(cdir, ignore_errors=True)
        cdir.mkdir()
        jobs = [(i, scenes[i], total, title, f"Part {scenes[i].get('section', 0) + 1}", W, H, fps, cdir, assets.get(scenes[i].get("asset_id")), channel, run, cancel, video_only) for i in range(a, b)]
        clips = []
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            for f in [ex.submit(_clip, j) for j in jobs]:
                clips.append(f.result())
        lst = cdir / "clips.txt"
        lst.write_text("".join(f"file '{c.resolve()}'\n" for c in clips))
        raw = cdir / "raw.mp4"
        rc, err = run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(raw)])
        if rc != 0:
            raise RuntimeError(f"segment {k + 1} concat failed: {err[-300:]}")
        vf, cwd = "null", None
        if burn_subs and cues:
            ass = wd / f"subs_{k:03d}.ass"
            mv = int((H - band_height(W, H)) / 2 + band_height(W, H) * 0.07) if H > W else None
            card_from = total - 8.0 if end_card else None
            subtitles_ass.build_ass(cues, W, H, ass, offset=s_start, until=s_end, margin_v=mv, end_card=end_card, card_from=card_from, total=total)
            shutil.copy(subtitles_ass.FONT_DIR / "NotoSansMyanmar-Bold.ttf", wd / "NotoSansMyanmar-Bold.ttf")
            vf, cwd = f"subtitles={ass.name}:fontsdir=.", str(wd)
        elif burn_subs and srt_en:
            fs = 20 if W > H else 14
            style = f"FontName=DejaVu Sans,FontSize={fs},Bold=1,Outline=2,Shadow=1,MarginV={int(H * 0.08)},MarginL=20,MarginR=20,Alignment=2"
            vf, cwd = (f"setpts=PTS+{s_start:.3f}/TB,subtitles={Path(srt_en).name}:force_style='{style}',setpts=PTS-STARTPTS",
                       str(Path(srt_en).parent))
        if end_card and not (burn_subs and cues):
            card_ass = wd / f"card_{k:03d}.ass"
            card_from = total - 8.0
            subtitles_ass.build_ass([], W, H, card_ass, offset=s_start, until=s_end,
                                    end_card=end_card, card_from=card_from, total=total)
            shutil.copy(subtitles_ass.FONT_DIR / "NotoSansMyanmar-Bold.ttf", wd / "NotoSansMyanmar-Bold.ttf")
            card_filter = f"subtitles={card_ass.name}:fontsdir=."
            vf = card_filter if vf == "null" else f"{vf},{card_filter}"
            cwd = str(wd)
        enc = ["ffmpeg", "-y", "-v", "error", "-threads", THREADS, "-i", str(raw.resolve()), "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-threads", THREADS, "-crf", str(crf),
               "-pix_fmt", "yuv420p", "-profile:v", "high", "-r", str(fps), "-an", str(seg.resolve())]
        if vf == "null":
            enc[enc.index("-vf"):enc.index("-vf") + 2] = []
        rc, err = run(enc, cwd=cwd)
        if rc != 0:
            raise RuntimeError(f"segment {k + 1} encode failed: {err[-400:]}")
        shutil.rmtree(cdir, ignore_errors=True)
        if not _segment_ok(seg, expect):
            seg.unlink(missing_ok=True)
            raise RuntimeError(f"segment {k + 1} failed verification (length {_duration(seg):.2f}s, expected {expect:.2f}s)")
        done[str(k)] = True
        mf.write_text(json.dumps({"sig": sig, "done": done, "audio_sig": audio_sig}))
        progress(0.85 * (k + 1) / len(segs), f"segment {k + 1}/{len(segs)}")
    cancel()
    if segments_only:  # remote worker: video-only segments + manifest; the control plane mixes audio and muxes
        return {"sig": sig, "segments": [{"i": k, "name": p.name, "ok": _segment_ok(p, (round(sg[3] * fps) - round(sg[2] * fps)) / fps), "expect_s": (round(sg[3] * fps) - round(sg[2] * fps)) / fps}
                                         for k, (p, sg) in enumerate(zip(seg_paths, segs)) if only is None or k in only], "total_segments": len(segs), "fps": fps}
    # audio is mixed once (audio-only: tiny memory), then everything is stream-copied together
    mix = wd / "mix.m4a"
    if not (done.get("audio") and mix.exists() and mix.stat().st_size > 1000):
        ain = ["-i", str(audio)]
        ev = editing.sfx_events(scenes) if sfx else []
        source_video = next((a for a in assets.values() if a.get("media_type") == "video" and a.get("has_audio")), None)
        orig = _original_audio_bed(scenes, source_video, wd, run, cancel) if source_video else None
        n_keys = (1 if bgm else 0) + (1 if orig else 0)
        parts, mix_in = [], ["[vo]"]
        # Pad narration to the full source-backed timeline. The source soundtrack and/or BGM
        # carries on after the last spoken line; the video is never cut to narration length.
        parts.append(f"[0:a]apad=whole_dur={total:.3f}[voicepad]")
        if n_keys:  # narration is the sidechain key that ducks the music and the original soundtrack
            parts.append("[voicepad]asplit=" + str(n_keys + 1) + "[vo]" + "".join(f"[key{k}]" for k in range(n_keys)))
        else:
            parts.append("[voicepad]anull[vo]")
        ki = 0
        if bgm:
            b = base.ensure_bgm(wd / "bgm.mp3")
            ain += ["-stream_loop", "-1", "-i", str(b)]
            bi = len([x for x in ain if x == "-i"]) - 1
            parts += [f"[{bi}:a]volume=0.08[bg]", f"[bg][key{ki}]sidechaincompress=threshold=0.04:ratio=10:attack=20:release=400[duck]"]
            mix_in.append("[duck]")
            ki += 1
        if orig:
            ain += ["-i", str(orig)]
            oi = len([x for x in ain if x == "-i"]) - 1
            # the film's own audio stays audible in pauses and drops under the narration
            parts += [f"[{oi}:a]volume=0.12[oa]", f"[oa][key{ki}]sidechaincompress=threshold=0.03:ratio=8:attack=15:release=350[origduck]"]
            mix_in.append("[origduck]")
        if ev:
            w = editing.ensure_whoosh(wd / "whoosh.wav")
            ain += ["-i", str(w)]
            wi = len([x for x in ain if x == "-i"]) - 1
            parts.append(f"[{wi}:a]asplit={len(ev)}" + "".join(f"[w{k}]" for k in range(len(ev))) if len(ev) > 1 else f"[{wi}:a]anull[w0]")
            for k, t in enumerate(ev):
                ms = int(t * 1000)
                parts.append(f"[w{k}]adelay={ms}|{ms},volume=0.15[x{k}]")
                mix_in.append(f"[x{k}]")
        parts.append("".join(mix_in) + f"amix=inputs={len(mix_in)}:duration=first:normalize=0,alimiter=limit=0.95,loudnorm=I=-16:TP=-1.5:LRA=11[a]")
        fc = ";".join(parts)
        rc, err = run(["ffmpeg", "-y", "-v", "error", "-threads", THREADS, *ain, "-filter_complex", fc, "-map", "[a]", "-t", f"{total:.3f}", "-c:a", "aac", "-b:a", "128k", "-ar", "44100", str(mix)])
        if rc != 0:
            raise RuntimeError("audio mix failed: " + err[-400:])
        done["audio"] = True
        mf.write_text(json.dumps({"sig": sig, "done": done, "audio_sig": audio_sig}))
    progress(0.92, "joining segments")
    lst = wd / "segments.txt"
    lst.write_text("".join(f"file '{p.resolve()}'\n" for p in seg_paths))
    rc, err = run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-i", str(mix), "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                   "-movflags", "+faststart", str(out_mp4)])
    if rc != 0:
        raise RuntimeError("final mux failed: " + err[-400:])
    progress(1.0, "done")
    return {"path": str(out_mp4), "seconds": round(time.time() - t0, 1), "width": W, "height": H, "scenes": len(scenes), "segments": len(segs)}
