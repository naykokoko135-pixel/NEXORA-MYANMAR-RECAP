"""Studio video renderer: ffmpeg + libx264 (H.264) + AAC, any aspect ratio / resolution.

Visuals are (a) authorised still images (Commons/Openverse/user uploads) with a slow zoom and visible attribution when
required, or (b) self-generated animated graphics. Nothing is presented as footage from the movie.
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
from . import subtitles_ass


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


def band_height(W: int, H: int) -> int:
    """Vertical videos use the reference layout: black bars, picture in a central band, caption box over its lower part."""
    return _even(W) if H > W else H


def _clip(args):
    i, sc, total, title, sec_title, W, H, fps, wd, asset, channel, run, cancel = args
    cancel()
    f0, f1 = round(sc["start"] * fps), round(sc["end"] * fps)
    frames = max(1, f1 - f0)  # frame-exact: boundaries are rounded once, so segment lengths never drift
    d = frames / fps
    out = Path(wd) / f"c{i:05d}.mp4"
    Bh = band_height(W, H)
    fs = max(18, int(min(W, Bh) * 0.06))
    max_title = 26 if H > W else 48
    vf = []
    if asset:
        bw, bh = _even(W * 1.5), _even(Bh * 1.5)
        src = ["-i", asset["path"]]
        vf.append(f"scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},"
                  f"zoompan=z='min(1.0+0.0006*on,1.12)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={W}x{Bh}:fps={fps}")
        vf.append("drawbox=x=0:y=0:w=iw:h=ih*0.2:color=black@0.5:t=fill")
    else:
        hue = (sc.get("section", 0) * 0.137 + 0.55) % 1.0
        src = ["-f", "lavfi", "-i", f"gradients=s={W}x{Bh}:r={fps}:c0={base._hex(hue)}:c1={base._hex(hue + 0.12, 0.6, 0.2)}:d={d + 1:.3f}:speed=0.015"]
    if base.FONT:
        vf += [f"drawtext=fontfile={base.FONT}:text='{_esc(ascii_safe(title, max_title))}':fontsize={fs}:fontcolor=white@0.92:x=w*0.05:y=h*0.05",
               f"drawtext=fontfile={base.FONT}:text='{_esc(sec_title)}':fontsize={int(fs * 0.6)}:fontcolor=white@0.7:x=w*0.05:y=h*0.05+{int(fs * 1.45)}",
               f"drawtext=fontfile={base.FONT}:text='{_esc(channel)}':fontsize={int(fs * 0.5)}:fontcolor=white@0.5:x=w-tw-w*0.04:y=h*0.95"]
        if asset and asset.get("attribution_required"):
            credit = ascii_safe(f"Image: {asset.get('title', '')} - {asset.get('attribution', '')} ({asset.get('license', '')})", 110)
            vf += ["drawbox=x=0:y=ih*0.90:w=iw:h=ih*0.045:color=black@0.55:t=fill",
                   f"drawtext=fontfile={base.FONT}:text='{_esc(credit)}':fontsize={max(12, int(fs * 0.38))}:fontcolor=white@0.9:x=w*0.02:y=h*0.905"]
    done_w = sc["end"] / max(total, 1)
    vf.append("drawbox=x=0:y=ih-8:w=iw:h=8:color=white@0.15:t=fill")
    vf.append(f"drawbox=x=0:y=ih-8:w=iw*{done_w:.5f}:h=8:color=white@0.85:t=fill")
    vf.append(f"fade=t=in:d=0.4,fade=t=out:st={max(d - 0.4, 0):.3f}:d=0.4")
    if Bh != H:
        vf.append(f"pad={W}:{H}:0:{(H - Bh) // 2}:black")
    cmd = ["ffmpeg", "-y", "-v", "error", "-threads", THREADS, *src, "-frames:v", str(frames), "-vf", ",".join(vf), "-r", str(fps), "-c:v", "libx264", "-preset", "veryfast",
           "-threads", THREADS, "-crf", "26", "-pix_fmt", "yuv420p", "-an", str(out)]
    rc, err = run(cmd)
    if rc != 0:
        raise RuntimeError(f"scene {i} render failed: {err[-300:]}")
    return out


def plan_segments(scenes, fps, seg_s=None):
    """Group consecutive scenes into ~seg_s second segments. Returns [(first_scene, last_scene_exclusive, start_s, end_s)]."""
    seg_s = seg_s or SEGMENT_S
    out, a = [], 0
    for i, sc in enumerate(scenes):
        if sc["end"] - scenes[a]["start"] >= seg_s or i == len(scenes) - 1:
            out.append((a, i + 1, scenes[a]["start"], sc["end"]))
            a = i + 1
    return out


def parse_srt(path) -> list:
    """Minimal SRT reader -> [{start,end,my}] (project time), so English captions can use the same segment-relative ASS path."""
    out, txt = [], Path(path).read_text("utf-8", errors="replace").replace("\r", "")
    for blk in re.split(r"\n\s*\n", txt.strip()):
        ln = [x for x in blk.split("\n") if x.strip()]
        for i, x in enumerate(ln):
            m = re.match(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)", x.strip())
            if m:
                g = [int(v) for v in m.groups()]
                out.append({"start": g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000, "end": g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000, "my": " ".join(ln[i + 1:])})
                break
    return out


def _file_id(p) -> str:
    try:
        st = Path(p).stat()
        return f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        return "-"


def _signature(scenes, W, H, fps, crf, cues, end_card, extra="", segments=None) -> str:
    # Include every scene field (crop, motion, transitions, text, asset refs, timing) and exact segment plan.
    raw = json.dumps(scenes, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    raw += f"|{W}x{H}@{fps}|{crf}|{extra}|{json.dumps(end_card, sort_keys=True, ensure_ascii=False, default=str)}"
    raw += "|" + json.dumps(cues or [], sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    raw += "|" + json.dumps(segments or [], sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _duration(path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True, timeout=60)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def _segment_ok(path, expect_s) -> bool:
    p = Path(path)
    return p.exists() and p.stat().st_size > 2000 and abs(_duration(p) - expect_s) < 0.25


def render(scenes, audio, srt_en, out_mp4, *, title, channel, W, H, workdir, burn_subs=True, assets=None, fps=24, bgm=True, crf=24,
           progress=lambda f, s="": None, run=default_run, cancel=lambda: None, workers=1, log=print, cues=None, end_card=None, segment_s=None):
    """Segmented, low-memory render: scenes -> ~5 min verified video-only segments (resumable) -> one audio mix -> stream-copy mux.

    Subtitles: with ``cues`` (Burmese) a yellow time-synced ASS track is burned per segment; otherwise the English SRT is used.
    A segment that already exists in ``workdir`` and passes an ffprobe length check is reused, so a restart continues where it stopped.
    """
    wd = Path(workdir)
    wd.mkdir(parents=True, exist_ok=True)
    assets = assets or {}
    total_frames = round(scenes[-1]["end"] * fps)
    total = total_frames / fps
    segs = plan_segments(scenes, fps, segment_s)
    en_cues = parse_srt(srt_en) if (burn_subs and not cues and srt_en and Path(srt_en).exists()) else []
    mode = "none" if not burn_subs else ("my" if cues else ("en" if en_cues else "none"))
    sig = _signature(scenes, W, H, fps, crf, (cues if mode == "my" else en_cues) or None, end_card,
                     extra=f"sub={mode}|audio={_file_id(audio)}|bgm={int(bool(bgm))}", segments=segs)
    mf = wd / "manifest.json"
    done = {}
    try:
        old = json.loads(mf.read_text())
        if old.get("sig") == sig:
            done = old.get("done", {})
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
        if done.get(str(k)) and _segment_ok(seg, expect):
            log(f"[render] segment {k + 1}/{len(segs)} already verified; reusing")
            progress(0.85 * (k + 1) / len(segs), f"segment {k + 1}/{len(segs)} (reused)")
            continue
        cdir = wd / f"clips_{k:03d}"
        shutil.rmtree(cdir, ignore_errors=True)
        cdir.mkdir()
        jobs = [(i, scenes[i], total, title, f"Part {scenes[i].get('section', 0) + 1}", W, H, fps, cdir, assets.get(scenes[i].get("asset_id")), channel, run, cancel) for i in range(a, b)]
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
        use = cues if mode == "my" else en_cues
        if use or end_card:  # the end card is independent of the caption source ("none" only switches captions off)
            ass = wd / f"subs_{k:03d}.ass"
            mv = int((H - band_height(W, H)) / 2 + band_height(W, H) * 0.07) if H > W else None
            card_from = total - 8.0 if end_card else None
            subtitles_ass.build_ass(use or [], W, H, ass, offset=s_start, until=s_end, margin_v=mv, end_card=end_card, card_from=card_from, total=total,
                                    style="My" if mode == "my" else "En")
            shutil.copy(subtitles_ass.FONT_DIR / "NotoSansMyanmar-Bold.ttf", wd / "NotoSansMyanmar-Bold.ttf")
            vf, cwd = f"subtitles={ass.name}:fontsdir=.", str(wd)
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
        mf.write_text(json.dumps({"sig": sig, "done": done}))
        progress(0.85 * (k + 1) / len(segs), f"segment {k + 1}/{len(segs)}")
    cancel()
    # audio is mixed once (audio-only: tiny memory), then everything is stream-copied together
    mix = wd / "mix.m4a"
    if not (done.get("audio") and mix.exists() and mix.stat().st_size > 1000):
        ain = ["-i", str(audio)]
        if bgm:
            b = base.ensure_bgm(wd / "bgm.mp3")
            ain += ["-stream_loop", "-1", "-i", str(b)]
            fc = ("[1:a]volume=0.3[bg];[0:a]asplit[vo][sc];[bg][sc]sidechaincompress=threshold=0.04:ratio=10:attack=20:release=400[duck];"
                  "[vo][duck]amix=inputs=2:duration=first:normalize=0,loudnorm=I=-16:TP=-1.5:LRA=11[a]")
        else:
            fc = "[0:a]loudnorm=I=-16:TP=-1.5:LRA=11[a]"
        rc, err = run(["ffmpeg", "-y", "-v", "error", "-threads", THREADS, *ain, "-filter_complex", fc, "-map", "[a]", "-t", f"{total:.3f}", "-c:a", "aac", "-b:a", "128k", "-ar", "44100", str(mix)])
        if rc != 0:
            raise RuntimeError("audio mix failed: " + err[-400:])
        done["audio"] = True
        mf.write_text(json.dumps({"sig": sig, "done": done}))
    progress(0.92, "joining segments")
    lst = wd / "segments.txt"
    lst.write_text("".join(f"file '{p.resolve()}'\n" for p in seg_paths))
    rc, err = run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-i", str(mix), "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                   "-movflags", "+faststart", str(out_mp4)])
    if rc != 0:
        raise RuntimeError("final mux failed: " + err[-400:])
    progress(1.0, "done")
    return {"path": str(out_mp4), "seconds": round(time.time() - t0, 1), "width": W, "height": H, "scenes": len(scenes), "segments": len(segs)}
