"""Resumable segment renderer.

timeline -> per-scene motion clips -> per-segment xfade chain + ASS text -> mixed audio -> stream-copy concat + mux.

Memory: one ffmpeg process at a time by default, <= 12 small inputs per process, still images pre-shrunk with Pillow, libx264 veryfast with a
short lookahead. Resume: every finished segment is recorded in ``manifest.json`` with a content hash; a re-run skips segments whose hash and
duration still match and re-renders only the rest.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import VERSION, assfx, audiofx
from .quota import Budget, RenderPaused

FONTS_DIR = Path(__file__).resolve().parents[1] / "fonts"
CLIP_CRF = 17


class EditError(RuntimeError):
    pass


def default_run(cmd, cwd=None, line_cb=None):
    p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out, err = p.communicate()
    return p.returncode, err[-2000:]


def probe_duration(path) -> float | None:
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True, timeout=60)
        return float(r.stdout.strip())
    except Exception:
        return None


def _ff(run, args, cwd=None, what="ffmpeg"):
    rc, err = run(["ffmpeg", "-y", "-v", "error", *args], cwd=cwd)
    if rc != 0:
        raise EditError(f"{what} failed: {err[-400:]}")


# ------------------------------------------------------------------------------------------------ visuals
def motion_expr(motion: str, zoom: float, n: int, fps: int) -> tuple[str, str, str]:
    p = f"(on/{max(n - 1, 1)})"
    cx, cy = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    if motion == "pushin":
        return f"1+{zoom}*{p}", cx, cy
    if motion == "pullout":
        return f"1+{zoom}*(1-{p})", cx, cy
    if motion == "panleft":
        return f"{1 + zoom}", f"(iw-iw/zoom)*(1-{p})", cy
    if motion == "panright":
        return f"{1 + zoom}", f"(iw-iw/zoom)*{p}", cy
    return (f"{1 + zoom * 0.8:.4f}+{zoom * 0.2:.4f}*sin(on/{fps * 3})", f"(iw-iw/zoom)*(0.5+0.4*sin(on/{fps * 4}))", f"(ih-ih/zoom)*(0.5+0.4*cos(on/{fps * 5}))")


def _hex(h, s=0.55, v=0.35):
    import colorsys
    r, g, b = colorsys.hsv_to_rgb(h % 1.0, s, v)
    return f"0x{int(r * 255):02x}{int(g * 255):02x}{int(b * 255):02x}"


def prepare_image(src, dst, W, H, factor) -> str:
    """Shrink oversized stills once (RAM friendly) and normalise to RGB JPEG; small images are left to ffmpeg to upscale."""
    from PIL import Image
    need_w, need_h = int(W * factor), int(H * factor)
    with Image.open(src) as im:
        im.draft("RGB", (need_w, need_h))
        im = im.convert("RGB")
        k = max(need_w / im.width, need_h / im.height)
        if k < 1:
            im = im.resize((max(2, int(im.width * k)), max(2, int(im.height * k))), Image.LANCZOS)
        im.save(dst, "JPEG", quality=92)
    return str(dst)


def scene_clip_cmd(sc: dict, n_frames: int, W: int, H: int, fps: int, img: str | None, out: str) -> list[str]:
    from video_effects import EFFECT_PRESETS
    effect = EFFECT_PRESETS.get(sc["effect"], EFFECT_PRESETS["cinematic"])
    tail = f"{effect},setsar=1,format=yuv420p"
    enc = ["-frames:v", str(n_frames), "-r", str(fps), "-c:v", "libx264", "-preset", "ultrafast", "-crf", str(CLIP_CRF), "-pix_fmt", "yuv420p", "-g", str(fps * 2),
           "-an", "-threads", "2", out]
    if img:
        factor = 2.0 if W * H <= 1_000_000 else 1.5
        bw, bh = int(W * factor) // 2 * 2, int(H * factor) // 2 * 2
        z, x, y = motion_expr(sc["motion"], sc["zoom"], n_frames, fps)
        vf = (f"scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},zoompan=z='{z}':x='{x}':y='{y}':d={n_frames}:s={W}x{H}:fps={fps},{tail}")
        return ["-framerate", str(fps), "-i", img, "-vf", vf, *enc]
    speed = {"pushin": 0.012, "pullout": 0.012, "panleft": 0.02, "panright": 0.02, "drift": 0.016}.get(sc["motion"], 0.015)
    src = f"gradients=s={W}x{H}:r={fps}:c0={_hex(sc['hue'])}:c1={_hex(sc['hue'] + 0.12, 0.6, 0.2)}:d={n_frames / fps + 0.5:.3f}:speed={speed}"
    return ["-f", "lavfi", "-i", src, "-vf", tail, *enc]


def xfade_plan(seg_scenes: list[dict]) -> tuple[list[int], list[tuple[str, int, int]], int]:
    """Clip lengths (scene + the overlap borrowed by the next transition) and xfade (type, frames, offset_frames) per join.

    Invariant: total output frames == sum of scene frames, so picture stays locked to the narration timeline.
    """
    trans = []
    for sc in seg_scenes[1:]:
        t = sc.get("transition_in") or {"type": "cut", "frames": 0}
        trans.append(("fade", 1) if t["type"] == "cut" else (t["type"], max(1, t["frames"])))
    lens = [sc["frames"] + (trans[k][1] if k < len(trans) else 0) for k, sc in enumerate(seg_scenes)]
    joins, d = [], lens[0]
    for k, (kind, tf) in enumerate(trans, 1):
        joins.append((kind, tf, d - tf))
        d += lens[k] - tf
    assert d == sum(s["frames"] for s in seg_scenes), (d, sum(s["frames"] for s in seg_scenes))
    return lens, joins, d


def segment_cmd(clips: list[str], joins, total_frames: int, ass_name: str, fps: int, fade_in: float, fade_out: float, crf: int, out: str) -> list[str]:
    parts, last = [], "0:v"
    for k, (kind, tf, off) in enumerate(joins, 1):
        parts.append(f"[{last}][{k}:v]xfade=transition={kind}:duration={tf / fps:.5f}:offset={off / fps:.5f}[x{k}]")
        last = f"x{k}"
    dur = total_frames / fps
    tail = f"ass={ass_name}:fontsdir=fonts"
    if fade_in > 0:
        tail += f",fade=t=in:st=0:d={fade_in:.3f}"
    if fade_out > 0:
        tail += f",fade=t=out:st={max(dur - fade_out, 0):.3f}:d={fade_out:.3f}"
    parts.append(f"[{last}]{tail},format=yuv420p[v]")
    inputs = []
    for c in clips:
        inputs += ["-i", c]
    return [*inputs, "-filter_complex", ";".join(parts), "-map", "[v]", "-frames:v", str(total_frames), "-r", str(fps), "-c:v", "libx264", "-preset", "veryfast",
            "-crf", str(crf), "-pix_fmt", "yuv420p", "-profile:v", "high", "-g", str(fps * 2), "-sc_threshold", "0", "-x264-params", "rc-lookahead=10:ref=2",
            "-an", "-threads", "2", out]


# ------------------------------------------------------------------------------------------------ manifest
class Manifest:
    def __init__(self, path: Path):
        self.path = path
        try:
            self.d = json.loads(path.read_text())
            if self.d.get("version") != VERSION:
                self.d = {}
        except Exception:
            self.d = {}
        self.d.setdefault("version", VERSION)
        self.d.setdefault("segments", {})

    def get(self, idx):
        return self.d["segments"].get(str(idx))

    def put(self, idx, rec):
        self.d["segments"][str(idx)] = rec
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.d))
        tmp.replace(self.path)


def _file_sig(path) -> str:
    try:
        st = Path(path).stat()
        return f"{Path(path).name}:{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return "missing"


def segment_hash(tl: dict, seg: dict, ass_text: str, crf: int) -> str:
    sc = tl["scenes"][seg["scene_from"]: seg["scene_to"] + 1]
    key = {"v": VERSION, "wh": [tl["width"], tl["height"], tl["fps"]], "crf": crf, "fade": [seg["fade_in"], seg["fade_out"]], "ass": ass_text,
           "scenes": [[s["frames"], s["motion"], s["zoom"], s["effect"], s["hue"], _file_sig(s["asset"]) if s["asset"] else "", s["transition_in"]] for s in sc]}
    return hashlib.sha1(json.dumps(key, sort_keys=True).encode()).hexdigest()


# ------------------------------------------------------------------------------------------------ main entry
def render_edit(tl: dict, narration: str, out_mp4: str, cache_dir: str, *, run=default_run, cancel=lambda: None, progress=lambda f, s="": None, log=print,
                crf: int = 24, workers: int = 1, budget: Budget | None = None, bgm: bool = True, bgm_volume: float = 0.2, bgm_dir: str | None = None,
                cta_line: str = "Subscribe for daily recaps", cta_line2: str = "", keep_cache: bool = False) -> dict:
    t_start = time.time()
    cache = Path(cache_dir)
    for sub in ("clips", "segments", "sfx"):
        (cache / sub).mkdir(parents=True, exist_ok=True)
    fonts = cache / "fonts"
    if not fonts.exists() or len(list(fonts.glob("*.ttf"))) < len(list(FONTS_DIR.glob("*.ttf"))):
        shutil.rmtree(fonts, ignore_errors=True)
        shutil.copytree(FONTS_DIR, fonts)
    W, H, fps, total = tl["width"], tl["height"], tl["fps"], tl["duration"]
    lay = assfx.Layout(W, H, tl["platform"])
    events = assfx.build_events(tl, lay, cta_line=cta_line, cta_line2=cta_line2)
    man = Manifest(cache / "manifest.json")
    segs = tl["segments"]
    resumed = rendered = 0
    log(f"[edit] {len(tl['scenes'])} scenes in {len(segs)} resumable segments, {W}x{H}@{fps}, {total / 60:.1f} min")
    factor = 2.0 if W * H <= 1_000_000 else 1.5
    for seg in segs:
        cancel()
        idx = seg["index"]
        sc = tl["scenes"][seg["scene_from"]: seg["scene_to"] + 1]
        ass_text = assfx.render_ass(lay, assfx.slice_events(events, seg["start"], seg["end"]))
        h = segment_hash(tl, seg, ass_text, crf)
        out_seg = cache / "segments" / f"seg_{idx:04d}.mp4"
        rec = man.get(idx)
        want = sum(s["frames"] for s in sc) / fps
        if rec and rec["hash"] == h and out_seg.exists():
            d = probe_duration(out_seg)
            if d is not None and abs(d - want) < 0.12:
                resumed += 1
                progress(0.85 * (idx + 1) / len(segs), f"segment {idx + 1}/{len(segs)} (resumed)")
                continue
        if budget:
            budget.before_segment()  # may raise RenderPaused: finished segments stay on disk
        t0 = time.time()
        (cache / f"seg_{idx:04d}.ass").write_text(ass_text, encoding="utf-8")
        lens, joins, total_frames = xfade_plan(sc)
        clip_paths = [cache / "clips" / f"s{idx:04d}_c{k:03d}.mp4" for k in range(len(sc))]
        jobs = []
        for k, s in enumerate(sc):
            img = None
            if s["asset"] and Path(s["asset"]).exists():
                try:
                    img = prepare_image(s["asset"], cache / "clips" / f"s{idx:04d}_c{k:03d}.jpg", W, H, factor)
                except Exception as e:
                    log(f"[edit] asset unusable ({Path(s['asset']).name}: {str(e)[:80]}); using generated background", )
            jobs.append((k, s, lens[k], img))

        def make(job):
            k, s, n, img = job
            cancel()
            _ff(run, scene_clip_cmd(s, n, W, H, fps, img, str(clip_paths[k])), what=f"scene {s['i']} clip")
            return k

        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                list(ex.map(make, jobs))
        else:
            for j in jobs:
                make(j)
        cancel()
        tmp = cache / "segments" / f"seg_{idx:04d}.part.mp4"
        rel = [str(p.relative_to(cache)) for p in clip_paths]
        _ff(run, segment_cmd(rel, joins, total_frames, f"seg_{idx:04d}.ass", fps, seg["fade_in"], seg["fade_out"], crf, str(tmp.relative_to(cache))), cwd=str(cache),
            what=f"segment {idx}")
        tmp.replace(out_seg)
        for p in cache.joinpath("clips").glob(f"s{idx:04d}_*"):
            p.unlink(missing_ok=True)
        d = probe_duration(out_seg)
        if d is None or abs(d - want) > 0.12:
            out_seg.unlink(missing_ok=True)
            raise EditError(f"segment {idx} has length {d} but {want:.3f}s was expected")
        man.put(idx, {"hash": h, "duration": d, "bytes": out_seg.stat().st_size})
        rendered += 1
        sec = time.time() - t0
        if budget:
            budget.after_segment(sec)
        progress(0.85 * (idx + 1) / len(segs), f"segment {idx + 1}/{len(segs)}")
        log(f"[edit] segment {idx + 1}/{len(segs)} done in {sec:.1f}s ({d:.1f}s of video)")
    # ---- audio
    cancel()
    progress(0.87, "mixing audio")
    sfx_files = audiofx.ensure_sfx(cache / "sfx", run) if tl["sfx"] else {}
    music = audiofx.ensure_bgm(cache / "bgm.mp3", run, bgm_dir) if bgm else None
    windows = audiofx.build_sfx_windows(tl["sfx"], total, sfx_files, cache / "sfx", run) if sfx_files else []
    mix_sig = hashlib.sha1(json.dumps([_file_sig(narration), _file_sig(music) if music else "", [w[1] for w in windows], total, bgm_volume, bgm], sort_keys=True).encode()).hexdigest()
    mix = cache / "mix.m4a"
    if not (mix.exists() and man.d.get("mix") == mix_sig):
        audiofx.mix_audio(narration, music, windows, total, mix, run, bgm_volume=bgm_volume, bgm_on=bgm)
        man.d["mix"] = mix_sig
        man.put("_", {})  # persist
    # ---- mux
    cancel()
    progress(0.95, "joining segments")
    lst = cache / "segments.txt"
    lst.write_text("".join(f"file '{(cache / 'segments' / f'seg_{s['index']:04d}.mp4').resolve()}'\n" for s in segs))
    out = Path(out_mp4)
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_name(out.stem + ".part.mp4")
    _ff(run, ["-f", "concat", "-safe", "0", "-i", str(lst), "-i", str(mix), "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart", str(part)],
        what="final mux")
    part.replace(out)
    if not keep_cache:
        shutil.rmtree(cache, ignore_errors=True)
    progress(1.0, "done")
    return {"path": str(out), "seconds": round(time.time() - t_start, 1), "segments": len(segs), "segments_rendered": rendered, "segments_resumed": resumed,
            "width": W, "height": H, "fps": fps, "duration": total}
