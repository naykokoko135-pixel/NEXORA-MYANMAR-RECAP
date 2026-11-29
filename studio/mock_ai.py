"""Deterministic offline stand-in for the AI providers (NEXORA_AI_MOCK=1; tests, CI and the offline acceptance run).

It never contacts a network and never uses quota. It turns the SOURCE facts in the prompt into subtitle lines (English text is copied from the
source, so the local fact-check passes) and pairs them with plainly labelled placeholder Burmese narration. Output produced with it is
marked provider="mock" and the publisher refuses to publish it.
"""
import hashlib
import json
import re

PLACEHOLDER_MARKER = "စမ်းသပ်ရန် ဇာတ်လမ်းအပိုင်း"  # every mock Burmese line starts with this; used to detect mock text independently of bookkeeping
_DIG = str.maketrans("0123456789", "၀၁၂၃၄၅၆၇၈၉")


def _src(prompt: str) -> str:
    m = re.search(r"SOURCE:\n(.*?)(?:\n\s*\nPrevious section|\n\s*\nWrite about|\Z)", prompt, re.S)
    return m.group(1) if m else prompt


def respond(prompt: str, system: str = "", json_mode: bool = True) -> str:
    if "unsupported" in prompt and "SUBTITLE LINES" in prompt:
        return json.dumps({"unsupported": []})
    if not json_mode:
        return "ok"
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", _src(prompt)) if len(s.strip()) > 20] or ["The story continues."]
    m = re.search(r"about (\d+) Burmese characters", prompt)
    chars = int(int(m.group(1)) * 0.55) if m else 330  # compact placeholder text keeps the offline run short
    seed = int(hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:6], 16) % 900 + 100
    items, total, i = [], 0, 0
    while total < chars and i < 400:
        en = sents[i % len(sents)][:84].rstrip(" ,;:")
        my = f"{PLACEHOLDER_MARKER} {str(seed + i).translate(_DIG)} ကို အနှစ်ချုပ်၍ ပြောပြပါမည်။"
        items.append({"my": my, "en": en})
        total += len(my)
        i += 1
    return json.dumps(items, ensure_ascii=False)


def is_mock_text(sections) -> bool:
    """True if any section line carries the mock placeholder (defence in depth for documents saved before origins were tracked)."""
    for sec in sections or []:
        for it in (sec or {}).get("items", []):
            if PLACEHOLDER_MARKER in str((it or {}).get("my", "")):
                return True
    return False
