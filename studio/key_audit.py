"""CI smoke test of every configured provider key: one tiny request each. Prints names and statuses only, never a key or a response body.

    python -m studio.key_audit      # exit 0: a Gemini key+model works; 1: none does; 2: no Gemini key configured

Each run spends one request per distinct Gemini key and model from the daily quota. A passing text request does not prove that
full-video analysis will work.
"""
import os
import re
import sys

import requests

from . import providers, resilience, video_recap

GEMINI_SLOTS = providers.CATALOG["gemini"]["env"]
# Thinking models spend output tokens before they answer: a very small budget returns HTTP 200 with no text.
MAX_OUTPUT_TOKENS = 256
PROMPT = "Reply with exactly OK."


def check_gemini(key: str, model: str) -> str:
    try:
        r = requests.post(f"{video_recap.GEMINI_FILES}/v1beta/models/{model}:generateContent", headers={"x-goog-api-key": key},
                          json={"contents": [{"parts": [{"text": PROMPT}]}], "generationConfig": {"temperature": 0, "maxOutputTokens": MAX_OUTPUT_TOKENS}}, timeout=35)
        if r.status_code != 200:
            ids = re.findall(r'"quotaId"\s*:\s*"([\w-]{1,100})"', r.text)
            return f"HTTP_{r.status_code}" + (f" ({', '.join(ids)})" if ids else "")
        candidate = (r.json().get("candidates") or [{}])[0]
        text = "".join(p.get("text", "") for p in (candidate.get("content") or {}).get("parts", []))
        return "PASS" if text.strip() else f"EMPTY (finishReason={candidate.get('finishReason', 'none')})"
    except (requests.RequestException, ValueError, AttributeError) as exc:
        return f"ERROR_{type(exc).__name__}"


def audit_gemini(out=print) -> int:
    seen, configured, passed = {}, 0, 0
    for slot in GEMINI_SLOTS:
        key = resilience.clean_secret(os.getenv(slot, ""))
        if not key:
            out(f"{slot}: MISSING")
            continue
        configured += 1
        if key in seen:
            out(f"{slot}: same value as {seen[key]}; not tested twice")
            continue
        seen[key] = slot
        results = {m: check_gemini(key, m) for m in video_recap.vision_models()}
        for model, status in results.items():
            out(f"{slot} | {model} | {status}")
        good = sum(s == "PASS" for s in results.values())
        passed += good
        out(f"{slot} SUMMARY: {good}/{len(results)} model checks passed")
    if not configured:
        out("No Gemini API key secrets are configured.")
        return 2
    if not passed:
        out("No configured Gemini key passed any small model request; skipping video upload.")
        return 1
    out("PASS: at least one Gemini key/model pair is usable.")
    return 0


def audit_text_providers(out=print):
    """Optional providers used for script writing; their results never fail the audit and none replaces Gemini video analysis."""
    for name, meta in providers.CATALOG.items():
        if name == "gemini":
            continue
        slots = ("CLOUDFLARE_API_TOKEN",) if name == "cloudflare" else meta["env"]
        for slot in slots:
            key = resilience.clean_secret(os.getenv(slot, ""))
            if not key or (name == "cloudflare" and not os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()):
                out(f"{slot} | {name} | MISSING")
                continue
            model = meta["models"][0]
            try:
                if meta["kind"] == "chat":
                    answer = providers._call_chat(name, PROMPT, "", model, timeout=35, api_key=key)
                else:
                    answer = {"cohere": providers._call_cohere, "cloudflare": providers._call_cloudflare}[name](PROMPT, "", model, timeout=35)
                status = "PASS" if answer.strip() else "EMPTY"
            except providers.ProviderError as exc:
                status = f"HTTP_{exc.status}" if exc.status else f"ERROR_{exc.kind}"
            out(f"{slot} | {name} | {model} | {status}")


def main() -> int:
    code = audit_gemini()
    audit_text_providers()
    return code


if __name__ == "__main__":
    sys.exit(main())
