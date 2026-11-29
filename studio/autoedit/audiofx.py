"""Self-generated sound design (no third-party audio): sound effects, an ambient music bed, and the final narration-led mix.

Mix: narration (kept clear) + background music ducked by sidechain compression + sparse sound effects -> loudnorm -16 LUFS -> AAC.
A person may supply their own licensed music through NEXORA_BGM_DIR; otherwise a generated ambient pad is used.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

SR = 44100


class AudioError(RuntimeError):
    pass


def _ff(run, args, cwd=None):
    rc, err = run(["ffmpeg", "-y", "-v", "error", *args], cwd=cwd)
    if rc != 0:
        raise AudioError(f"ffmpeg audio step failed: {err[-300:]}")


def ensure_sfx(directory, run) -> dict:
    """Synthesise the effect library once. Returns {kind: path}."""
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    spec = {
        "whoosh": (["-f", "lavfi", "-i", f"anoisesrc=d=0.9:c=pink:r={SR}:a=0.7"],
                   "highpass=f=350,lowpass=f=7000,tremolo=f=5:d=0.25,afade=t=in:d=0.45:curve=qsin,afade=t=out:st=0.45:d=0.45:curve=qsin,volume=0.9"),
        "impact": (["-f", "lavfi", "-i", f"sine=f=46:d=1.8:r={SR}", "-f", "lavfi", "-i", f"anoisesrc=d=0.3:c=brown:r={SR}:a=0.9"],
                   "[0:a]afade=t=out:st=0.03:d=1.7:curve=exp[lo];[1:a]lowpass=f=1100,afade=t=out:d=0.3:curve=exp[hi];[lo][hi]amix=inputs=2:normalize=0,volume=1.4"),
        "chime": (["-f", "lavfi", "-i", f"sine=f=880:d=2.6:r={SR}", "-f", "lavfi", "-i", f"sine=f=1318.5:d=2.6:r={SR}", "-f", "lavfi", "-i", f"sine=f=1760:d=2.6:r={SR}"],
                  "[0:a]volume=0.5,afade=t=out:d=2.6:curve=exp[a];[1:a]volume=0.3,afade=t=out:d=2.0:curve=exp,apad=whole_dur=2.6[b];"
                  "[2:a]volume=0.2,afade=t=out:d=1.4:curve=exp,apad=whole_dur=2.6[c];[a][b][c]amix=inputs=3:normalize=0,afade=t=in:d=0.01"),
    }
    out = {}
    for kind, (inp, flt) in spec.items():
        p = d / f"{kind}.wav"
        if not (p.exists() and p.stat().st_size > 2000):
            key = "-filter_complex" if ";" in flt else "-af"
            _ff(run, [*inp, key, flt, "-ac", "1", "-ar", str(SR), "-c:a", "pcm_s16le", str(p)])
        out[kind] = str(p)
    return out


_CHORDS = [(220.0, 261.63, 329.63, 110.0), (174.61, 220.0, 261.63, 87.31), (196.0, 261.63, 329.63, 98.0), (196.0, 246.94, 293.66, 98.0)]


def ensure_bgm(path, run, user_dir: str | None = None) -> str:
    """Return a music file: the first audio file in ``user_dir`` if provided, else a generated ambient pad (about 63 s, loops cleanly)."""
    ud = user_dir if user_dir is not None else os.getenv("NEXORA_BGM_DIR", "")
    if ud and Path(ud).is_dir():
        files = sorted(p for p in Path(ud).iterdir() if p.suffix.lower() in (".mp3", ".wav", ".m4a", ".ogg", ".flac"))
        if files:
            return str(files[0])
    p = Path(path)
    if p.exists() and p.stat().st_size > 20000:
        return str(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    inputs, parts, n = [], [], 0
    for ci, chord in enumerate(_CHORDS):
        idx = []
        for f in chord:
            inputs += ["-f", "lavfi", "-i", f"sine=f={f}:d=18:r={SR}"]
            idx.append(n)
            n += 1
        parts.append("".join(f"[{i}:a]" for i in idx) + f"amix=inputs={len(idx)}:normalize=0,afade=t=in:d=3,afade=t=out:st=15:d=3[c{ci}]")
    chain, last = [], "c0"
    for ci in range(1, len(_CHORDS)):
        chain.append(f"[{last}][c{ci}]acrossfade=d=3[x{ci}]")
        last = f"x{ci}"
    fc = ";".join(parts + chain) + f";[{last}]lowpass=f=1400,tremolo=f=0.11:d=0.35,aecho=0.8:0.6:700:0.22,volume=0.45[m]"
    _ff(run, [*inputs, "-filter_complex", fc, "-map", "[m]", "-ac", "2", "-ar", str(SR), "-c:a", "libmp3lame", "-b:a", "128k", str(p)])
    return str(p)


def build_sfx_windows(cues: list[dict], total: float, sfx_files: dict, directory, run, window: float = 300.0) -> list[tuple[float, str]]:
    """Render the sound cues into time windows (flac, mostly silence) so no single ffmpeg graph needs hundreds of inputs.

    A window file is reused when the cues it contains are unchanged (content-hashed), which keeps re-runs cheap.
    """
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    out = []
    k = 0
    while k * window < total:
        w0 = k * window
        mine = [c for c in cues if w0 <= c["t"] < w0 + window and c["kind"] in sfx_files]
        if mine:
            h = hashlib.sha1(repr([(c["kind"], c["t"], c["gain"]) for c in mine]).encode()).hexdigest()[:10]
            p = d / f"sfx_{k:03d}_{h}.flac"
            if not p.exists():
                for old in d.glob(f"sfx_{k:03d}_*.flac"):
                    old.unlink(missing_ok=True)
                length = min(window, total - w0) + 3.0
                inputs = ["-f", "lavfi", "-t", f"{length:.3f}", "-i", f"anullsrc=r={SR}:cl=mono"]
                parts, labels = [], ["[0:a]"]
                for i, c in enumerate(mine, 1):
                    inputs += ["-i", sfx_files[c["kind"]]]
                    ms = int(round((c["t"] - w0) * 1000))
                    parts.append(f"[{i}:a]adelay={ms}|{ms},volume={c['gain']:.2f}[s{i}]")
                    labels.append(f"[s{i}]")
                fc = ";".join(parts + ["".join(labels) + f"amix=inputs={len(labels)}:normalize=0:duration=first,atrim=0:{length:.3f}[o]"])
                _ff(run, [*inputs, "-filter_complex", fc, "-map", "[o]", "-ac", "1", "-ar", str(SR), "-c:a", "flac", str(p)])
            out.append((w0, str(p)))
        k += 1
    return out


def mix_audio(narration, bgm, windows, total: float, out_m4a, run, *, bgm_volume=0.2, bgm_on=True, loudness=-16.0, cwd=None) -> str:
    """Narration + ducked music + effects -> one loudness-normalised AAC file exactly ``total`` seconds long."""
    inputs = ["-i", str(narration)]
    parts = [f"[0:a]aresample={SR},aformat=channel_layouts=stereo,apad,atrim=0:{total:.3f},asetpts=N/SR/TB"]
    mix_in = ["[vo]"]
    n = 1
    if bgm_on and bgm:
        inputs += ["-stream_loop", "-1", "-i", str(bgm)]
        parts[0] += ",asplit=2[vo][sc]"
        parts.append(f"[{n}:a]aresample={SR},aformat=channel_layouts=stereo,volume={bgm_volume:.3f},atrim=0:{total:.3f},asetpts=N/SR/TB,afade=t=in:d=2,afade=t=out:st={max(total - 3, 0):.3f}:d=3[bg]")
        parts.append("[bg][sc]sidechaincompress=threshold=0.03:ratio=8:attack=20:release=500[duck]")
        mix_in.append("[duck]")
        n += 1
    else:
        parts[0] += "[vo]"
    for w0, path in windows:
        inputs += ["-i", path]
        ms = int(round(w0 * 1000))
        parts.append(f"[{n}:a]aresample={SR},aformat=channel_layouts=stereo,adelay={ms}|{ms}[fx{n}]")
        mix_in.append(f"[fx{n}]")
        n += 1
    parts.append("".join(mix_in) + f"amix=inputs={len(mix_in)}:duration=first:normalize=0:dropout_transition=0,"
                 f"loudnorm=I={loudness}:TP=-1.5:LRA=11,aresample={SR},alimiter=limit=0.95,atrim=0:{total:.3f}[a]")
    _ff(run, [*inputs, "-filter_complex", ";".join(parts), "-map", "[a]", "-c:a", "aac", "-b:a", "160k", "-ar", str(SR), "-ac", "2", str(out_m4a)], cwd=cwd)
    return str(out_m4a)
