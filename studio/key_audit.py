"""CI smoke test of every configured provider key: one tiny request each. Prints names and statuses only, never a key or a response body.

    python -m studio.key_audit      # exit 0: a Gemini key+model works; 1: none does; 2: no Gemini key configured

Each run spends one request per distinct Gemini key and model from the daily quota. A passing text request does not prove that
full-video analysis will work.
"""
import argparse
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


def audit_text_providers(out=print) -> bool:
    """Exercise every configured text-provider credential against its model fallbacks.

    Missing optional credentials are reported but do not fail. A configured credential must pass at least one
    supported model. These providers generate text only; none substitutes for Gemini's full-video analysis.
    """
    all_ok = True
    for name, meta in providers.CATALOG.items():
        if name == "gemini":
            continue
        slots = ("CLOUDFLARE_API_TOKEN",) if name == "cloudflare" else meta["env"]
        models = list(dict.fromkeys(meta["models"]))
        for slot in slots:
            key = resilience.clean_secret(os.getenv(slot, ""))
            if not key or (name == "cloudflare" and not os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()):
                out(f"{slot} | {name} | MISSING")
                continue
            passed = []
            for model in models:
                try:
                    answer = providers._call(name, PROMPT, "", False, model, api_key=key)
                    status = "PASS" if answer.strip() else "EMPTY"
                except providers.ProviderError as exc:
                    status = f"HTTP_{exc.status}" if exc.status else f"ERROR_{exc.kind}"
                except Exception as exc:
                    status = f"ERROR_{type(exc).__name__}"
                out(f"{slot} | {name} | {model} | {status}")
                if status == "PASS":
                    passed.append(model)
            if passed:
                out(f"{slot} SUMMARY: {len(passed)}/{len(models)} models passed")
            else:
                all_ok = False
                out(f"{slot} SUMMARY: no model passed")
    return all_ok

def main(argv=()) -> int:
    parser = argparse.ArgumentParser(description="Audit configured AI provider credentials.")
    parser.add_argument(
        "--config-only",
        action="store_true",
        help="Check that Gemini is configured without sending quota-consuming API requests.",
    )
    args = parser.parse_args(list(argv))
    if args.config_only:
        gemini_slots = [slot for slot in GEMINI_SLOTS if resilience.clean_secret(os.getenv(slot, ""))]
        if not gemini_slots:
            print("FAIL: no Gemini API key is configured.")
            return 2
        print(f"PASS: Gemini credentials configured in {len(gemini_slots)} slot(s); no provider requests sent.")
        for name, meta in providers.CATALOG.items():
            if name == "gemini":
                continue
            slots = ("CLOUDFLARE_API_TOKEN",) if name == "cloudflare" else meta["env"]
            configured_slots = [
                slot for slot in slots
                if resilience.clean_secret(os.getenv(slot, ""))
            ]
            if name == "cloudflare" and not resilience.clean_secret(os.getenv("CLOUDFLARE_ACCOUNT_ID", "")):
                configured_slots = []
            print(f"{name}: {'configured' if configured_slots else 'not configured'}")
        return 0
    code = audit_gemini()
    text_ok = audit_text_providers()
    if code:
        return code
    if not text_ok:
        print("WARNING: one or more optional text-provider credentials are configured but unavailable on every tested model.")
        print("The Studio may continue with healthy providers; unavailable providers must remain marked degraded and must not be counted as usable.")
        if os.getenv("NEXORA_REQUIRE_ALL_TEXT_PROVIDERS", "0").strip().lower() in {"1", "true", "yes", "on"}:
            print("NEXORA_REQUIRE_ALL_TEXT_PROVIDERS is enabled; failing the strict all-providers gate.")
            return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
