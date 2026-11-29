"""Burmese yellow, time-synced subtitles as ASS (libass shapes Myanmar with HarfBuzz; a bundled OFL font guarantees the glyphs exist).

* long sentences are split into several timed cues (time shared in proportion to text length) so a caption never exceeds two lines;
* Burmese has few spaces, so lines are broken at syllable boundaries (never inside a syllable / before an asat or virama).
"""
import re
from pathlib import Path

FONT_DIR = Path(__file__).resolve().parent / "fonts"
FONT_NAME = "Noto Sans Myanmar"
YELLOW = "&H0000FFFF"  # ASS colours are BGR: R=FF,G=FF,B=00
_MY = re.compile(r"[က-႟ꩠ-ꩿ]")
_BASE = set(range(0x1000, 0x1022)) | set(range(0x1023, 0x102B)) | {0x103F, 0x104E, 0x1050, 0x1051, 0x1052, 0x1053, 0x1054, 0x1055}
_STACK_OR_KILL = {0x1039, 0x103A}
_PUNCT = "။၊,.!?;:"


def _breaks(text: str) -> list[int]:
    """Indexes where a line may start (syllable or word boundaries)."""
    out = []
    for i, ch in enumerate(text):
        if i == 0:
            continue
        o = ord(ch)
        if ch == " ":
            out.append(i + 1)
        elif o in _BASE:
            nxt = ord(text[i + 1]) if i + 1 < len(text) else 0
            if ord(text[i - 1]) != 0x1039 and nxt not in _STACK_OR_KILL:
                out.append(i)
        elif not _MY.match(ch) and _MY.match(text[i - 1]):
            out.append(i)
    return out


def wrap_lines(text: str, width: int) -> list[str]:
    """Greedy wrap to ``width`` characters, breaking only at allowed boundaries."""
    text = re.sub(r"\s+", " ", text).strip()
    lines = []
    while len(text) > width:
        cands = [b for b in _breaks(text) if 0 < b <= width]
        cut = max(cands) if cands else width
        lines.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        lines.append(text)
    return lines


def split_cue(text: str, start: float, end: float, width: int, max_lines: int = 2) -> list[tuple[float, float, list[str]]]:
    """One narration sentence -> timed caption chunks of at most ``max_lines`` lines each."""
    lines = wrap_lines(text, width)
    if not lines:
        return []
    groups = [lines[i:i + max_lines] for i in range(0, len(lines), max_lines)]
    weights = [max(1, sum(len(x) for x in g)) for g in groups]
    total, span, t, out = sum(weights), max(end - start, 0.2), start, []
    for g, w in zip(groups, weights):
        d = span * w / total
        out.append((t, t + d, g))
        t += d
    return out


def _ts(t: float) -> str:
    cs = int(round(max(t, 0) * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02}:{s:02}.{cs:02}"


def _esc(t: str) -> str:
    return t.replace("\\", "\\\\").replace("{", "(").replace("}", ")")


def chars_per_line(W: int, H: int) -> int:
    return 22 if H > W else 44


def build_ass(cues, W: int, H: int, path, *, offset: float = 0.0, until: float | None = None, margin_v: int | None = None, end_card=None,
              card_from: float | None = None, total: float | None = None, style: str = "My") -> dict:
    """Write an ASS file. ``cues`` = [{start,end,my}] in project time; ``offset``/``until`` cut out one render segment (times are made segment-relative)."""
    fs = max(20, int(W * (0.062 if H > W else 0.04)))
    mv = margin_v if margin_v is not None else int(H * 0.07)
    head = ("[Script Info]\nScriptType: v4.00+\nWrapStyle: 2\nScaledBorderAndShadow: yes\n"
            f"PlayResX: {W}\nPlayResY: {H}\n\n[V4+ Styles]\n"
            "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
            f"Style: My,{FONT_NAME},{fs},{YELLOW},&H000000FF,&H8C000000,&H8C000000,-1,0,0,0,100,100,0,0,3,6,0,2,{int(W * 0.05)},{int(W * 0.05)},{mv},1\n"
            f"Style: En,DejaVu Sans,{int(fs * 0.8)},&H00FFFFFF,&H000000FF,&H8C000000,&H8C000000,-1,0,0,0,100,100,0,0,3,4,0,2,{int(W * 0.05)},{int(W * 0.05)},{mv},1\n"
            f"Style: Card,{FONT_NAME},{int(fs * 0.8)},&H00FFFFFF,&H000000FF,&HB0000000,&HB0000000,-1,0,0,0,100,100,0,0,3,8,0,5,{int(W * 0.04)},{int(W * 0.04)},0,1\n"
            "\n[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n")
    width, n, ev = chars_per_line(W, H), 0, []
    for c in cues:
        s, e = float(c["start"]), float(c["end"])
        if e <= offset or (until is not None and s >= until):
            continue
        for a, b, g in split_cue(str(c.get("my", "")), s, e, width):
            a, b = max(a, offset), min(b, until if until is not None else b)
            if b - a < 0.05:
                continue
            ev.append(f"Dialogue: 0,{_ts(a - offset)},{_ts(b - offset)},{style},,0,0,0,,{_esc(chr(10).join(g)).replace(chr(10), chr(92) + 'N')}")
            n += 1
    if end_card and card_from is not None and total is not None:
        a, b = max(card_from, offset), min(total, until if until is not None else total)
        if b > a:
            ev.append(f"Dialogue: 1,{_ts(a - offset)},{_ts(b - offset)},Card,,0,0,0,,{chr(92).join(['', 'N']).join(_esc(x) for x in end_card)}")
    Path(path).write_text(head + "\n".join(ev) + "\n", "utf-8")
    return {"cues": n}
