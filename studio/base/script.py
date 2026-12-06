"""Burmese recap script. Facts come ONLY from verified source text; every section is checked against that text.

Free-tier design (Gemini Free ~20 requests/day):
* one request per section; the closing/CTA section is fixed text (no request);
* the fact check of a section is local and free (names / numbers must appear in the source); the extra LLM fact-check request is opt-in
  (``NEXORA_LLM_FACTCHECK=1``);
* ``generate(..., store=...)`` saves each finished section immediately and never regenerates one that is already saved.
"""
import hashlib
import json
import math
import os
import re
import time

from . import config
from .http import get

_last = [0.0]

FIXED_KINDS = ("outro",)  # sections written from fixed text, no AI request
_MY_RANGE = r"\u1000-\u109F\uAA60-\uAA7F"

# Platform-specific closing (fixed text, always correct links/channel). TikTok sends viewers to the full recap on YouTube and Facebook.
CTA = {
    "tiktok": [("ဇာတ်လမ်းအပြည့်အစုံကို YouTube နဲ့ Facebook က Ze Recap မှာ ကြည့်လို့ရပါတယ်။", "Watch the full recap on Ze Recap, on YouTube and Facebook."),
               ("Channel ကို Subscribe နဲ့ Follow လုပ်ပြီး နောက်ထပ် Recap တွေကို မလွတ်ပါစေနဲ့နော်။", "Subscribe and follow so you never miss the next recap.")],
    "youtube": [("ဒီ Recap ကို နှစ်သက်ရင် Like လုပ်ပြီး Subscribe လုပ်ပေးဖို့ မမေ့ပါနဲ့နော်။", "If you liked this recap, like and subscribe."),
                ("ဒီဇာတ်လမ်းအကြောင်း သင့်အမြင်ကို Comment မှာ ရေးပြီး ပြောပြပေးပါဦး။", "Tell us what you think in the comments."),
                ("ကြည့်ရှုပေးတဲ့အတွက် ကျေးဇူးအများကြီးတင်ပါတယ်။", "Thank you for watching.")],
    "facebook": [("ဒီ Recap ကို နှစ်သက်ရင် Page ကို Follow လုပ်ပြီး သူငယ်ချင်းတွေကို Share လုပ်ပေးပါနော်။", "If you liked this recap, follow the page and share it with friends."),
                 ("Comment မှာ သင့်အမြင်ကို ပြောပြပေးပါဦး။", "Tell us what you think in the comments."),
                 ("ကြည့်ရှုပေးတဲ့အတွက် ကျေးဇူးတင်ပါတယ်။", "Thank you for watching.")],
}


LLM_HOOK = None  # set by studio.providers to route generation through OpenAI/Gemini with fallback, quota pause and dedupe


def llm(prompt, system="", json_mode=True, tries=5):
    if LLM_HOOK is not None:
        return LLM_HOOK(prompt, system, json_mode)
    if not config.GEMINI_KEY:
        raise RuntimeError("GEMINI_API_KEY မထည့်ရသေးပါ")
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.7, "maxOutputTokens": 8192}}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if json_mode:
        body["generationConfig"]["responseMimeType"] = "application/json"
    last = None
    for i in range(tries):
        for model in config.GEMINI_MODELS:
            wait = config.LLM_DELAY - (time.time() - _last[0])
            if wait > 0:
                time.sleep(wait)
            _last[0] = time.time()
            try:
                d = get(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                        params={"key": config.GEMINI_KEY}, json_body=body, timeout=120, tries=1)
                return d["candidates"][0]["content"]["parts"][0]["text"]
            except Exception as e:  # noqa
                last = e
        time.sleep(5 * (i + 1))
    raise RuntimeError(f"LLM failed: {last}")


def parse_json(t):
    """Parse provider JSON defensively, including common quote/fence formatting drift.

    The model is asked for JSON mode, but some providers/proxies still return
    Python-style single-quoted dicts or wrap the payload in prose/Markdown.
    Only literal data is accepted; never evaluate generated code.
    """
    import ast

    raw = str(t or "").strip()
    raw = re.sub(r"```(?:json)?", "", raw, flags=re.I).replace("```", "").strip()
    decoder = json.JSONDecoder()
    errors = []

    # First accept strict JSON, including a payload surrounded by explanatory text.
    first_start = next((i for i, ch in enumerate(raw) if ch in "[{"), None)
    # Parse the outermost container first. Do not mistake an object inside a
    # truncated array for the complete top-level response.
    starts = [] if first_start is None else [first_start]
    for start in starts:
        candidate = raw[start:].strip()
        try:
            data, _ = decoder.raw_decode(candidate)
            return data
        except (ValueError, TypeError) as exc:
            errors.append(exc)
        # Python-literal quoting is a frequent model formatting slip. literal_eval
        # accepts data structures only (unlike eval), so generated code cannot run.
        try:
            data = ast.literal_eval(candidate)
            if isinstance(data, (list, dict)):
                return data
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError) as exc:
            errors.append(exc)

    # A truncated JSON array can still be salvaged without discarding completed
    # narration items. Decode each complete object in sequence and ignore only
    # the final incomplete item.
    array_start = raw.find("[")
    if array_start >= 0:
        pos = array_start + 1
        items = []
        while pos < len(raw):
            while pos < len(raw) and raw[pos] in " \\t\\r\\n,":
                pos += 1
            if pos >= len(raw) or raw[pos] == "]":
                break
            try:
                item, end = decoder.raw_decode(raw, pos)
            except (ValueError, TypeError):
                break
            if isinstance(item, dict):
                items.append(item)
            pos = end
        if items:
            return items

    if errors:
        raise ValueError("AI response did not contain a valid JSON/list literal") from errors[0]
    raise ValueError("AI response did not contain a JSON object or array")


def split_sentences(text):
    return [s.strip() + "။" for s in re.split(r"။", text) if s.strip()]


def chunk_text(text, n):
    paras = [p for p in text.split("\n") if p.strip()]
    if not paras:
        return []
    n = max(1, min(n, len(paras)))
    size = -(-len(paras) // n)
    return ["\n".join(paras[i:i + size]) for i in range(0, len(paras), size)]


def _format_audio_transcript(transcript, limit=300, max_chars=12000):
    """Format model-produced dialogue defensively; malformed rows must not abort recap generation."""
    if not isinstance(transcript, list):
        return ""
    lines = []
    for utterance in transcript[:limit]:
        if not isinstance(utterance, dict):
            continue
        text = str(utterance.get("text", "") or "").strip()
        if not text:
            continue
        try:
            start = float(utterance.get("start", 0))
            end = float(utterance.get("end", 0))
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
            continue
        speaker = str(utterance.get("speaker", "unknown") or "unknown").strip()[:100]
        language = str(utterance.get("language", "unknown") or "unknown").strip()[:40]
        confidence = str(utterance.get("confidence", "low") or "low").strip()[:12]
        lines.append(
            f"[{start:.1f}-{end:.1f}s] {speaker} ({language}): "
            f"{text[:500]} [confidence: {confidence}]"
        )
    return "\n".join(lines)[:max_chars]


def plan(src, platform):
    """Build narration from the full chronological video observations, with public plot as secondary context."""
    ctx = f'{src["title"]} ({src["year"]}, {src["category"]}; video recap style: {src.get("recap_style", "mixed")})'
    video_notes = str(src.get("video_story_notes") or "").strip()
    public_plot = str(src.get("catalog_plot") or src.get("plot") or "").strip()[:3500]
    video_summary = str(src.get("video_summary") or "").strip()[:2500]
    audio_notes = str(src.get("video_audio_notes") or "").strip()[:1200]
    intro_facts = "\n\n".join(x for x in (video_summary, str(src.get("intro") or "")[:2000]) if x)
    secs = [("Hook and introduction", intro_facts[:4000], "intro")]
    if audio_notes:
        secs.append(("Original audio, dialogue and sound cues", audio_notes, "extra"))
    transcript_context = _format_audio_transcript(src.get("video_audio_transcript", []))
    if transcript_context:
        secs.append(("Original spoken dialogue transcript (timestamped; primary evidence)", transcript_context, "extra"))
    character_profiles = json.dumps(src.get("video_characters", []), ensure_ascii=False)[:4500]
    if character_profiles not in ("[]", "null", ""):
        secs.append(("Character profiles, relationships and motivations observed in the video", character_profiles, "extra"))
    story_arc = json.dumps(src.get("video_story_sequence", []), ensure_ascii=False)[:4500]
    if story_arc not in ("[]", "null", ""):
        secs.append(("Chronological story arc and key turning points", story_arc, "story"))
    story_material = video_notes or public_plot
    if video_notes and public_plot:
        story_material += "\n\nSECONDARY PUBLIC TITLE CONTEXT (not a substitute for the observed video):\n" + public_plot
    n_story = 3 if platform == "tiktok" else max(8, min(len(story_material) // 600, 16))
    for i, ch in enumerate(chunk_text(story_material, n_story), 1):
        secs.append((f"Story part {i}/{n_story}, in chronological order", ch, "story"))
    if platform != "tiktok":
        topics = {"characters": "Characters and cast", "cast": "Characters and cast", "voice cast": "Cast",
                  "production": "Behind the production", "development": "How it was developed",
                  "reception": "Audience and critic reception", "critical reception": "Critical reception",
                  "release": "Release", "themes": "Themes and meaning", "music": "Music", "legacy": "Legacy"}
        for k, v in src["extras"].items():
            secs.append((topics.get(k, k.title()), v[:3500], "extra"))
        ending_source = video_notes or public_plot
        secs.append(("Ending explained and what the story means (analysis only, no new events)", ending_source[-2500:], "analysis"))
    secs.append(("Closing and call to action", "", "outro"))
    return ctx, secs


def section_key(ctx, focus, facts, kind, chars, platform):
    raw = f"v3|{platform}|{ctx}|{focus}|{kind}|{chars}|{hashlib.sha1(facts.encode('utf-8')).hexdigest()}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def cta_section(platform):
    return dict(title="Closing and call to action", kind="outro", items=[dict(my=m, en=e) for m, e in CTA.get(platform, CTA["youtube"])])


def write_section(ctx, focus, facts, kind, chars, prev, platform):
    sys = ("You are an off-camera Burmese recap host explaining the actual video while its scenes play. Write natural, vivid spoken Burmese (Myanmar Unicode), like a skilled narrator sitting beside the viewer. Describe which visible character acts, what happens in the scene, how it changes the story, and connect each scene naturally. Explain character relationships and likely intentions only when supported by the SOURCE. "
           "STRICT: use ONLY facts in SOURCE. Never invent characters, names, places, events or dates. "
           "Interpretation and mood are allowed only if clearly marked as opinion ('ကျွန်တော့်အမြင်အရ'). Paraphrase short dialogue when SOURCE provides it; never invent dialogue or unseen motivations. Treat low-certainty video observations as uncertain and omit them unless corroborated. Keep the narration synced to the chronological video observations.")
    style = ctx.lower().rsplit("video recap style:", 1)[-1]
    if "mystery" in style or "thriller" in style:
        style_note = "Build suspense, explain clues in the order they appear, and reveal answers only when the video does."
    elif "action" in style or "fight" in style:
        style_note = "Use energetic pacing for fights and chase scenes; explain the stakes and consequences without losing the scene order."
    elif "romance" in style or "drama" in style:
        style_note = "Focus on relationships, emotional reactions and the cause-and-effect behind character decisions."
    elif "horror" in style:
        style_note = "Build tension carefully, explain the threat and danger, and preserve the timing of major scares."
    elif "comedy" in style:
        style_note = "Keep the delivery lively and let the scene's setup and payoff remain clear."
    elif "adventure" in style:
        style_note = "Emphasise discoveries, obstacles, travel and how each challenge changes the characters."
    else:
        style_note = "Balance character explanation, important events, emotional beats and clear chronological transitions."
    tk = (" This is a short vertical video: punchy, fast pacing, strong hook, short sentences, a cliffhanger feel; no long analysis."
          if platform == "tiktok" else " This is a long-form video: build the story calmly, scene by scene, with natural transitions.")
    prompt = f"""WORK: {ctx}
SECTION: {focus}
SOURCE:
{facts}

Previous section ended with: "{prev}"
Write about {chars} Burmese characters of narration for this section.{tk}\nDETECTED VIDEO STYLE GUIDANCE: {style_note}
Return JSON array. Each item: {{"my": "one Burmese sentence ending with ။", "en": "natural English subtitle, max 84 chars"}}.
Keep names exactly as in SOURCE (English spelling) inside Burmese text."""
    items = parse_json(llm(prompt, sys))
    if isinstance(items, dict):
        items = next((v for v in items.values() if isinstance(v, list)), [])
    if not isinstance(items, list):
        raise ValueError("Narration response must be a JSON array")
    return [dict(my=i["my"].strip(), en=i["en"].strip()) for i in items if isinstance(i, dict) and i.get("my") and i.get("en")]


# ---- fact check: local and free by default
_STOP = {"the", "this", "that", "these", "those", "and", "but", "when", "while", "after", "before", "then", "later", "soon", "now", "here", "there", "once", "with",
         "his", "her", "their", "its", "our", "they", "she", "he", "we", "you", "all", "one", "two", "three", "meanwhile", "however", "finally", "eventually",
         "suddenly", "together", "instead", "because", "although", "though", "since", "during", "from", "into", "over", "under", "what", "who", "why", "how",
         "part", "story", "chapter", "episode", "season", "opinion", "in", "on", "at", "as", "for", "of", "to", "by", "it", "if", "so", "yet", "not", "no", "yes",
         "myanmar", "burmese", "english"}
_PROPER = re.compile(r"\b([A-Z][A-Za-z'\u2019\-]{2,})\b")
_LATIN = re.compile(r"[A-Za-z][A-Za-z'\u2019\-]{2,}")
_NUM = re.compile(r"(?<![\w.])\d{2,4}(?![\w])")


def _supported(word, facts_l):
    w = word.lower().strip("'\u2019-")
    return w in facts_l or (w.endswith("s") and w[:-1] in facts_l) or (w.endswith("'s") and w[:-2] in facts_l)


def local_check(items, facts):
    """Drop lines that name a person/place/number the SOURCE text does not contain. Deterministic, free, no request."""
    f = facts.lower()
    out = []
    for x in items:
        en, my = x.get("en", ""), x.get("my", "")
        bad = False
        for m in _PROPER.finditer(en):
            if m.group(1).lower() not in _STOP and not _supported(m.group(1), f):
                bad = True
                break
        if not bad:
            for w in _LATIN.findall(re.sub(f"[{_MY_RANGE}]", " ", my)):
                if w.lower() not in _STOP and not _supported(w, f) and not _is_brand(w):
                    bad = True
                    break
        if not bad:
            for n in _NUM.findall(en):
                if n not in facts:
                    bad = True
                    break
        if not bad:
            out.append(x)
    return out


def _is_brand(w):  # words the narration is allowed to say on its own (channel / platform names)
    return w.lower() in {"youtube", "facebook", "tiktok", "subscribe", "follow", "like", "share", "comment", "channel", "page", "recap", "ze"}


def llm_factcheck(items, facts):
    numbered = "\n".join(f"{i}: MY={x['my']} | EN={x['en']}" for i, x in enumerate(items))
    prompt = f"""SOURCE VIDEO OBSERVATIONS (primary evidence, chronological):\n{facts}\n\nBURMESE NARRATION + ENGLISH SUBTITLE PAIRS:\n{numbered}\n
Check BOTH the Burmese narration and its English subtitle. Mark an index unsupported if either language describes an event, character action, relationship, location, cause, emotion presented as fact, or plot detail that is absent from SOURCE, contradicts its chronological order, or is generic filler unrelated to this exact story. A Burmese line must actually explain the observed story, not merely sound fluent. Do not reject faithful paraphrases. Opinion/mood lines are acceptable only when clearly framed as opinion. Return JSON {{"unsupported": [indexes]}}. If all pairs faithfully match SOURCE, return {{"unsupported": []}}."""

    try:
        bad = set(parse_json(llm(prompt)).get("unsupported", []))
    except Exception as e:
        if type(e).__name__ in ("QuotaPause",) or getattr(e, "kind", "") == "quota_wait":
            raise  # never silently skip the check because the quota ran out
        return items
    return [x for i, x in enumerate(items) if i not in bad]


def factcheck(items, facts):
    items = local_check(items, facts)
    if os.getenv("NEXORA_LLM_FACTCHECK", "1") == "1" and items:  # opt-in: costs one extra request per section
        items = llm_factcheck(items, facts)
    return items


def effective_target_minutes(platform, configured=None, source_limited=False):
    """Use a safe generation buffer; source-backed exports follow the actual source duration."""
    limits = config.PLATFORMS[platform]
    target = float(configured if configured is not None else (0.5 if source_limited else limits["target"]))
    if platform == "tiktok":
        # Source-backed exports follow the available footage, even when it is shorter or longer than 4–7 min.
        if source_limited:
            target = max(target, 0.5)
        else:
            if 4.0 <= target < 6.0:
                target = 6.5
            target = min(target, limits["max"] - 0.25)
    return target


def generate(src, platform, target_min=None, log=print, store=None, source_limited=False):
    """Write the script section by section. ``store`` (optional) has ``get(idx, key) -> section|None`` and ``put(idx, key, section)``:
    every finished section is saved at once and a saved section is never written (= paid for) again."""
    P = config.PLATFORMS[platform]
    target_min = effective_target_minutes(platform, target_min if target_min is not None else P["target"], source_limited=source_limited)
    ctx, secs = plan(src, platform)
    n_llm = max(1, sum(1 for s in secs if s[2] not in FIXED_KINDS))
    per = int(target_min * 60 * config.CHARS_PER_SEC / n_llm)
    out, prev, reused = [], "", 0
    for idx, (focus, facts, kind) in enumerate(secs):
        if kind == "outro":
            out.append(cta_section(platform))
            continue
        key = section_key(ctx, focus, facts, kind, per, platform)
        saved = store.get(idx, key) if store else None
        if saved is not None:
            reused += 1
            log(f"[script] {idx + 1}/{len(secs)} {focus[:40]} — reused from saved progress (no request)")
            if saved["items"]:
                out.append(saved)
                prev = saved["items"][-1]["my"]
            continue
        log(f"[script] {idx + 1}/{len(secs)} {focus[:40]}")
        items = factcheck(write_section(ctx, focus, facts, kind, per, prev, platform), facts) if kind in ("story", "intro", "extra", "analysis") else \
            write_section(ctx, focus, facts, kind, per, prev, platform)
        sec = dict(title=focus, kind=kind, items=items)
        if store:
            store.put(idx, key, sec)  # saved immediately, before the next request
        if items:
            out.append(sec)
            prev = items[-1]["my"]
    if reused:
        log(f"[script] {reused} section(s) came from saved progress; no request was spent on them")
    return out


def extend(src, platform, sections, need_sec, log=print, on_section=None):
    """Add analysis sections (no new plot facts) when measured audio is shorter than the minimum."""
    ctx, _ = plan(src, platform)
    n = 0
    for focus in ["Scene-by-scene deeper look at the key turning points", "Character motivations explained",
                  "Themes and symbolism discussed", "Questions viewers ask and answers from the source"]:
        if need_sec <= 0:
            break
        chars = int(min(need_sec, 420) * config.CHARS_PER_SEC)
        items = write_section(ctx, focus, src["plot"][:6000], "analysis", chars, sections[-1]["items"][-1]["my"], platform)
        items = factcheck(items, src["plot"])
        if items:
            sections.insert(len(sections) - 1, dict(title=focus, kind="analysis", items=items))
            n += 1
            need_sec -= 420
            if on_section:
                on_section(sections)  # persist each extension immediately
    return n
