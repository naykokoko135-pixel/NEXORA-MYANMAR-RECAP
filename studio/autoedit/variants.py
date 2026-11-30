"""Per-platform variants from one source: a full-length cut where the platform wants it, a highlight cut where it must be shorter.

Honesty rules: a variant is only produced if the narration can legitimately fill the platform's length range. A 5-minute source is never
padded into a 46-minute YouTube video; it is reported as skipped with the reason.
"""
from __future__ import annotations

from .engine import EditError

GAP = 0.45  # seconds of silence between kept sections in a highlight cut


def sections_of(cues: list[dict]) -> list[list[dict]]:
    out: list[list[dict]] = []
    for c in cues:
        if out and out[-1][0].get("sec", 0) == c.get("sec", 0):
            out[-1].append(c)
        else:
            out.append([c])
    return out


def plan(duration: float, platform: str, limits: dict) -> dict:
    """limits = {min, max, target} in minutes. Returns {"mode": full|highlight|skip, ...}."""
    lo, hi, tgt = limits["min"] * 60, limits["max"] * 60, limits["target"] * 60
    if lo <= duration <= hi:
        return {"mode": "full", "platform": platform}
    if duration > hi:
        return {"mode": "highlight", "platform": platform, "target_s": tgt, "min_s": lo, "max_s": hi}
    return {"mode": "skip", "platform": platform, "reason": f"narration is {duration / 60:.1f} min, shorter than the {limits['min']} min minimum for {platform}; "
                                                         "it will not be padded with filler"}


def select_cut(cues: list[dict], target_s: float, min_s: float, max_s: float) -> tuple[list[dict], list[tuple[float, float]]]:
    """Keep the opening and closing sections plus evenly spread middle sections until about ``target_s``.

    Returns (retimed cues, source spans) where spans are the (start, end) pieces of the original narration to splice, in order.
    """
    secs = sections_of(cues)
    n = len(secs)
    if n < 3:
        raise EditError("the script has fewer than 3 sections, so a highlight cut cannot be chosen")
    lens = [s[-1]["end"] - s[0]["start"] for s in secs]
    allow = min(sum(lens) / n, 45.0)  # seconds kept from each chosen section
    k = max(3, min(n, round(target_s / (allow + GAP))))
    idx = sorted({round(j * (n - 1) / (k - 1)) for j in range(k)})

    def take(i):
        out = []
        for c in secs[i]:
            out.append(c)
            if out[-1]["end"] - out[0]["start"] >= allow:
                break
        return out

    chosen = {i: take(i) for i in idx}

    def total():
        return sum(ch[-1]["end"] - ch[0]["start"] for ch in chosen.values()) + GAP * (len(chosen) - 1)

    while total() < min_s + 8:  # too short: add whole sections that are not chosen yet, nearest to the biggest gap first
        free = [i for i in range(n) if i not in chosen]
        if not free:
            break
        have = sorted(chosen)
        gaps = [(have[j + 1] - have[j], have[j]) for j in range(len(have) - 1)]
        _, left = max(gaps)
        chosen[min(free, key=lambda i: abs(i - (left + 1)))] = secs[min(free, key=lambda i: abs(i - (left + 1)))]
    while total() > max_s - 4 and len(chosen) > 3:  # too long: drop the longest middle section
        drop = max((i for i in chosen if i not in (0, n - 1)), key=lambda i: chosen[i][-1]["end"] - chosen[i][0]["start"])
        del chosen[drop]
    if not (min_s <= total() <= max_s):
        raise EditError(f"could not build a highlight cut inside {min_s / 60:.0f}-{max_s / 60:.0f} min (got {total() / 60:.1f} min)")
    out, spans, cursor = [], [], 0.0
    for new_sec, i in enumerate(sorted(chosen)):
        ch = chosen[i]
        a, z = ch[0]["start"], ch[-1]["end"]
        spans.append((a, z))
        for c in ch:
            out.append({**c, "start": round(cursor + c["start"] - a, 3), "end": round(cursor + c["end"] - a, 3), "sec": new_sec, "src_sec": c.get("sec", 0)})
        cursor += (z - a) + GAP
    return out, spans


def splice_audio(src, spans: list[tuple[float, float]], out_path, run, gap: float = GAP) -> float:
    """Cut the narration to the chosen spans (with short silences between) and encode to MP3. Returns the new duration."""
    # One seeked input per span (-ss/-t before -i). Fanning a single input out to many atrim branches makes ffmpeg buffer the
    # whole narration as PCM (~450 MB for 25 min), which does not fit Render Free's 512 MB.
    cmd, parts, labels = ["ffmpeg", "-y", "-v", "error"], [], []
    for k, (a, z) in enumerate(spans):
        cmd += ["-ss", f"{a:.3f}", "-t", f"{z - a:.3f}", "-i", str(src)]
        parts.append(f"[{k}:a]asetpts=PTS-STARTPTS,aformat=sample_rates=44100:channel_layouts=mono[p{k}]")
        labels.append(f"[p{k}]")
        if k < len(spans) - 1:
            parts.append(f"anullsrc=r=44100:cl=mono,atrim=0:{gap},asetpts=PTS-STARTPTS[g{k}]")
            labels.append(f"[g{k}]")
    fc = ";".join(parts) + ";" + "".join(labels) + f"concat=n={len(labels)}:v=0:a=1[o]"
    rc, err = run(cmd + ["-filter_complex", fc, "-map", "[o]", "-c:a", "libmp3lame", "-b:a", "128k", str(out_path)])
    if rc != 0:
        raise EditError("could not splice narration: " + err[-300:])
    return sum(z - a for a, z in spans) + gap * (len(spans) - 1)
