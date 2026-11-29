"""ASS (libass) text layer: yellow Burmese subtitles plus animated cinematic title / chapter / outro cards.

libass shapes Burmese correctly (verified in tests with a bundled Noto Sans Myanmar); ffmpeg's drawtext cannot, so every piece
of on-screen text goes through ASS. Latin text uses a bundled Noto Sans because the Myanmar font has no Latin glyphs.
"""
from __future__ import annotations

import re

from .timeline import has_burmese

FONT_MY, FONT_LATIN = "Noto Sans Myanmar", "Noto Sans"
YELLOW = "&H0000FFFF"  # ASS colours are &HAABBGGRR
WHITE = "&H00FFFFFF"
# combining marks / virama / asat: they do not take horizontal space of their own
_MARKS = re.compile("[\u102b-\u103e\u1056-\u1059\u105e-\u1060\u1062-\u1064\u1067-\u106d\u1071-\u1074\u1082-\u108d\u108f\u109a-\u109d]")
_PUNCT = re.compile(r"(?<=[။၊.!?;])\s*")


def clusters(s: str) -> int:
    return len(_MARKS.sub("", s))


def ass_time(t: float) -> str:
    cs = int(round(max(t, 0.0) * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02}:{s:02}.{cs:02}"


def esc(text: str) -> str:
    t = str(text or "").replace("\\", "＼").replace("{", "(").replace("}", ")")
    return re.sub(r"\s*\n\s*", r"\\N", t.strip())


def _split_hard(piece: str, limit: int) -> list[str]:
    """Last resort for a long run without spaces: cut only at syllable starts so no cluster is torn apart."""
    out, cur = [], ""
    for i, ch in enumerate(piece):
        starts = "\u1000" <= ch <= "\u1021" and i > 0 and piece[i - 1] != "\u1039" and (i + 1 >= len(piece) or piece[i + 1] not in "\u103a\u1039")
        if starts and clusters(cur) >= limit:
            out.append(cur)
            cur = ""
        cur += ch
    if cur:
        out.append(cur)
    return out


def chunk_text(text: str, limit: int) -> list[str]:
    """Split a long sentence into readable caption chunks (<= limit clusters) at punctuation, then spaces."""
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text:
        return []
    if clusters(text) <= limit:
        return [text]
    chunks, cur = [], ""
    for part in [p for p in _PUNCT.split(text) if p.strip()]:
        for word in part.split(" "):
            if not word:
                continue
            if clusters(word) > limit:
                if cur:
                    chunks.append(cur)
                    cur = ""
                chunks += _split_hard(word, limit)
                continue
            cand = f"{cur} {word}".strip()
            if clusters(cand) <= limit:
                cur = cand
            else:
                chunks.append(cur)
                cur = word
        if cur and re.search(r"[။.!?]$", cur):  # prefer ending a caption at a full stop
            chunks.append(cur)
            cur = ""
    if cur:
        chunks.append(cur)
    return [c for c in chunks if c.strip()]


class Layout:
    """All sizes derive from the short side of the frame so 9:16, 16:9 and 4:5 all look right."""

    def __init__(self, width: int, height: int, platform: str = "youtube"):
        self.w, self.h = width, height
        self.s = min(width, height) / 720.0
        self.vertical = height > width
        self.sub_fs = round(44 * self.s)
        self.margin_v = round(height * (0.17 if (platform == "tiktok" and self.vertical) else 0.11 if self.vertical else 0.075))
        self.limit = max(18, int(width * 0.86 / (self.sub_fs * 0.30)))  # clusters per caption chunk (<= ~1.4 lines)
        self.title_fs = round(min(width, height) * 0.088)
        self.card_fs = round(min(width, height) * 0.07)
        self.small_fs = round(min(width, height) * 0.036)


def header(lay: Layout) -> str:
    o, sh = round(3.2 * lay.s, 1), round(1.2 * lay.s, 1)
    fmt = ("Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,"
           "BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding")

    def st(name, font, fs, color=WHITE, align=2, mv=0, outline=o, shadow=sh, bold=-1, spacing=0):
        ml = round(lay.w * 0.06)
        return f"Style: {name},{font},{fs},{color},&H000000FF,&H00000000,&H78000000,{bold},0,0,0,100,100,{spacing},0,1,{outline},{shadow},{align},{ml},{ml},{mv},1"

    styles = [
        st("SubMy", FONT_MY, lay.sub_fs, YELLOW, 2, lay.margin_v, o, sh),
        st("SubEn", FONT_LATIN, round(lay.sub_fs * 0.78), WHITE, 2, lay.margin_v, o * 0.8, sh),
        st("TitleLatin", FONT_LATIN, lay.title_fs, WHITE, 5, 0, o * 1.3, sh * 2),
        st("TitleMy", FONT_MY, lay.title_fs, WHITE, 5, 0, o * 1.3, sh * 2),
        st("CardLatin", FONT_LATIN, lay.card_fs, WHITE, 5, 0, o, sh * 1.5),
        st("CardMy", FONT_MY, lay.card_fs, WHITE, 5, 0, o, sh * 1.5),
        st("Kicker", FONT_LATIN, lay.small_fs, "&H0000D7FF", 5, 0, o * 0.6, 0, spacing=round(6 * lay.s)),
        st("Tag", FONT_LATIN, lay.small_fs, WHITE, 7, round(lay.h * 0.04), o * 0.6, 0),
        st("TagMy", FONT_MY, lay.small_fs, WHITE, 7, round(lay.h * 0.04), o * 0.6, 0),
        st("Mark", FONT_LATIN, round(lay.small_fs * 0.9), "&H66FFFFFF", 9, round(lay.h * 0.04), o * 0.4, 0),
        st("Accent", FONT_LATIN, 20, "&H0000D7FF", 5, 0, 0, 0),
    ]
    return (f"[Script Info]\nScriptType: v4.00+\nPlayResX: {lay.w}\nPlayResY: {lay.h}\nWrapStyle: 0\nScaledBorderAndShadow: yes\nYCbCr Matrix: None\n\n"
            f"[V4+ Styles]\nFormat: {fmt}\n" + "\n".join(styles) + "\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")


def ev(start, end, style, text, layer=0) -> dict:
    return {"start": float(start), "end": float(end), "style": style, "text": text, "layer": layer}


def subtitle_events(cues: list[dict], lay: Layout, mode: str = "my") -> list[dict]:
    """Burmese (yellow) and/or English captions split into readable chunks timed proportionally inside each narration cue."""
    out = []
    if mode == "none":
        return out
    for c in cues:
        a, z = float(c["start"]), float(c["end"])
        if z <= a:
            continue
        for lang, style in (("my", "SubMy"), ("en", "SubEn")):
            if mode not in (lang, "both"):
                continue
            text = c.get(lang, "")
            if not text:
                continue
            en_limit = max(24, int(lay.limit * 0.85)) if lang == "en" else lay.limit
            parts = chunk_text(text, en_limit)
            if not parts:
                continue
            weights = [max(1, clusters(p)) for p in parts]
            tot, t = float(sum(weights)), a
            for i, (p, wgt) in enumerate(zip(parts, weights)):
                d = (z - a) * wgt / tot
                e = z if i == len(parts) - 1 else t + d
                mv = ""
                if mode == "both" and lang == "en":
                    mv = f"\\an8\\pos({lay.w // 2},{round(lay.h * 0.06)})"
                out.append(ev(t, e, style, "{\\fad(90,90)" + mv + "}" + esc(p)))
                t = e
    return out


def _style_for(text: str, latin: str, my: str) -> str:
    return my if has_burmese(text) else latin


def title_card(title: str, channel: str, lay: Layout, t0=0.4, dur=3.6) -> list[dict]:
    cx, cy = lay.w // 2, lay.h // 2
    st = _style_for(title, "TitleLatin", "TitleMy")
    big = (f"{{\\an5\\pos({cx},{cy - round(lay.h * 0.02)})\\fad(450,500)\\fscx88\\fscy88\\blur8\\t(0,900,\\fscx100\\fscy100\\blur0)\\t({int(dur * 1000) - 700},{int(dur * 1000)},\\fscx104\\fscy104)}}"
           + esc(title))
    bar_w = round(lay.w * 0.34)
    bar = (f"{{\\an5\\pos({cx},{cy + round(lay.title_fs * 1.15)})\\fad(300,400)\\fscx0\\t(150,1000,\\fscx100)\\p1\\c&H0000D7FF&\\bord0\\shad0}}"
           f"m 0 0 l {bar_w} 0 {bar_w} {round(4 * lay.s)} 0 {round(4 * lay.s)}{{\\p0}}")
    kick = (f"{{\\an5\\pos({cx},{cy + round(lay.title_fs * 1.9)})\\fad(500,500)\\fsp{round(20 * lay.s)}\\t(0,1400,\\fsp{round(6 * lay.s)})}}" + esc(channel.upper()))
    return [ev(t0, t0 + dur, st, big, 1), ev(t0, t0 + dur, "Accent", bar, 1), ev(t0 + 0.3, t0 + dur, "Kicker", kick, 1)]


def chapter_card(label: str, number: int, lay: Layout, t0: float, dur=2.8) -> list[dict]:
    cx, cy = lay.w // 2, round(lay.h * 0.42)
    ms = int(dur * 1000)
    st = _style_for(label, "CardLatin", "CardMy")
    kick = f"{{\\an5\\pos({cx},{cy - round(lay.card_fs * 1.2)})\\fad(300,400)\\fsp{round(14 * lay.s)}\\t(0,900,\\fsp{round(5 * lay.s)})}}PART {number}"
    main = f"{{\\an5\\move({cx - round(lay.w * 0.12)},{cy},{cx},{cy},0,650)\\fad(420,450)\\blur5\\t(0,650,\\blur0)}}" + esc(label)
    bar_w = round(lay.w * 0.18)
    bar = (f"{{\\an5\\pos({cx},{cy + round(lay.card_fs * 1.15)})\\fad(300,400)\\fscx0\\t(200,{min(ms, 1100)},\\fscx100)\\p1\\c&H0000D7FF&\\bord0\\shad0}}"
           f"m 0 0 l {bar_w} 0 {bar_w} {round(3 * lay.s)} 0 {round(3 * lay.s)}{{\\p0}}")
    return [ev(t0, t0 + dur, "Kicker", kick, 1), ev(t0, t0 + dur, st, main, 1), ev(t0, t0 + dur, "Accent", bar, 1)]


def tag_events(label: str, t0: float, dur: float, lay: Layout) -> list[dict]:
    """Small chapter tag (top-left) that slides in after the chapter card and fades out."""
    x, y = round(lay.w * 0.05), round(lay.h * 0.04)
    st = _style_for(label, "Tag", "TagMy")
    return [ev(t0, t0 + dur, st, f"{{\\an7\\move({x - round(lay.w * 0.05)},{y},{x},{y},0,450)\\fad(350,450)}}" + esc(label), 1)]


def watermark(channel: str, t_end: float, lay: Layout) -> list[dict]:
    x, y = lay.w - round(lay.w * 0.04), round(lay.h * 0.04)
    return [ev(0, t_end, "Mark", f"{{\\an9\\pos({x},{y})}}" + esc(channel), 0)]


def outro_card(channel: str, line1: str, line2: str, lay: Layout, t0: float, dur=4.5) -> list[dict]:
    cx, cy = lay.w // 2, lay.h // 2
    ms = int(dur * 1000)
    st1, st2 = _style_for(line1, "CardLatin", "CardMy"), _style_for(line2, "Kicker", "TagMy")
    a = f"{{\\an5\\pos({cx},{cy - round(lay.card_fs * 0.6)})\\fad(500,700)\\fscx90\\fscy90\\t(0,900,\\fscx100\\fscy100)}}" + esc(channel)
    b = f"{{\\an5\\pos({cx},{cy + round(lay.card_fs * 0.7)})\\fad(700,700)\\t(0,{ms},\\fsp{round(4 * lay.s)})}}" + esc(line1)
    out = [ev(t0, t0 + dur, "TitleLatin", a, 1), ev(t0 + 0.2, t0 + dur, st1, b, 1)]
    if line2:
        out.append(ev(t0 + 0.5, t0 + dur, st2, f"{{\\an5\\pos({cx},{cy + round(lay.card_fs * 2.0)})\\fad(600,700)}}" + esc(line2), 1))
    return out


def build_events(tl: dict, lay: Layout, *, cta_line: str = "Subscribe for daily recaps", cta_line2: str = "") -> list[dict]:
    """Every on-screen text event for the whole timeline, in absolute seconds."""
    total = tl["duration"]
    events = watermark(tl["channel"], total, lay) if tl.get("channel") else []
    events += title_card(tl["title"], tl["channel"], lay)
    first = True
    for s in tl["scenes"]:
        if not s["chapter_start"]:
            continue
        if first:  # the intro title card already covers the first chapter
            first = False
            events += tag_events(s["label"] or "Part 1", 4.4, 4.0, lay) if s["label"] else []
            continue
        label = s["label"] or f"Part {s['section'] + 1}"
        t0 = s["start"] + (s["transition_in"]["seconds"] / 2 if s["transition_in"] else 0) + 0.25
        events += chapter_card(label, s["section"] + 1, lay, t0)
        events += tag_events(label, t0 + 2.8, 4.0, lay)
    if total > 12:
        events += outro_card(tl["channel"], cta_line, cta_line2, lay, total - 5.0, 4.5)
    events += subtitle_events(tl["subtitle_cues"], lay, tl["subtitles"])
    return [e for e in events if e["end"] > e["start"] and e["start"] < total]


def slice_events(events: list[dict], t0: float, t1: float) -> list[dict]:
    """Events overlapping [t0, t1), shifted to segment-local time. Cut edges drop the fade so there is no flicker."""
    out = []
    for e in events:
        if e["end"] <= t0 or e["start"] >= t1:
            continue
        s, z = max(e["start"], t0), min(e["end"], t1)
        text = e["text"]
        if e["start"] < t0 or e["end"] > t1:
            text = re.sub(r"\\fad\(\d+,\d+\)", "", text)
        out.append({**e, "start": s - t0, "end": z - t0, "text": text})
    return out


def render_ass(lay: Layout, events: list[dict]) -> str:
    lines = [header(lay)]
    for e in sorted(events, key=lambda x: (x["layer"], x["start"])):
        lines.append(f"Dialogue: {e['layer']},{ass_time(e['start'])},{ass_time(e['end'])},{e['style']},,0,0,0,,{e['text']}\n")
    return "".join(lines)
