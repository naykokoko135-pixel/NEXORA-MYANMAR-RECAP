"""AI provider router: OpenAI + Gemini with configurable models, automatic fallback and free-tier protection.

API keys are read from the server environment only and are never returned by any API.

Free-tier protection (see quota.py): every request is counted per quota-day; the first HTTP 429 pauses that provider until the time it
reports (or the next Pacific midnight for daily limits); while all configured providers are paused no request is sent and callers get a
``QuotaPause`` so the job can be re-queued for the reset time with its progress saved. Identical concurrent requests are sent once.
"""
import hashlib
import os
import threading
import time

import requests

from .base import config
from . import quota, settings, store, core, db

# Same endpoint/shape as the production gemini_script_provider.py: newer Flash models are served through the Interactions API.
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
GEMINI_TIMEOUT = 240
SHORT_WAIT_MAX_S = 90  # a per-minute limit that clears within this time is waited out once instead of pausing the job
_gem_lock = threading.Lock()
_gem_last = [0.0]
_stats_lock = threading.Lock()

# Provider catalog. Endpoints/shapes follow each vendor's public API docs; model names are only DEFAULTS (editable in Studio > Settings) because
# free-tier model lists change often. None of these has been called with a live key from this repository's tests.
CATALOG = {
    "gemini": {"label": "Google Gemini", "kind": "gemini", "env": ("GEMINI_API_KEY",), "models": list(dict.fromkeys(config.GEMINI_MODELS + [config.GEMINI_DEFAULT_MODEL]))},
    "groq": {"label": "Groq", "kind": "chat", "url": "https://api.groq.com/openai/v1/chat/completions", "env": ("GROQ_API_KEY",),
             "models": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"]},
    "cloudflare": {"label": "Cloudflare Workers AI", "kind": "cloudflare", "env": ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"),
                   "models": ["@cf/meta/llama-3.3-70b-instruct-fp8-fast", "@cf/meta/llama-3.1-8b-instruct"]},
    "openrouter": {"label": "OpenRouter", "kind": "chat", "url": "https://openrouter.ai/api/v1/chat/completions", "env": ("OPENROUTER_API_KEY",),
                   "models": ["meta-llama/llama-3.3-70b-instruct:free", "google/gemma-2-9b-it:free"]},
    "deepseek": {"label": "DeepSeek", "kind": "chat", "url": "https://api.deepseek.com/chat/completions", "env": ("DEEPSEEK_API_KEY",), "models": ["deepseek-chat", "deepseek-reasoner"]},
    "cohere": {"label": "Cohere", "kind": "cohere", "url": "https://api.cohere.com/v2/chat", "env": ("COHERE_API_KEY",), "models": ["command-r-plus-08-2024", "command-r-08-2024"]},
    "openai": {"label": "OpenAI", "kind": "chat", "url": "https://api.openai.com/v1/chat/completions", "env": ("OPENAI_API_KEY",),
               "models": list(dict.fromkeys(([os.environ["OPENAI_MODEL"]] if os.environ.get("OPENAI_MODEL") else []) + ["gpt-4.1-mini", "gpt-4.1", "gpt-4o-mini", "gpt-4o"]))},
}
assert tuple(CATALOG) == quota.PROVIDERS


class ProviderError(RuntimeError):
    def __init__(self, provider, kind, message, *, status=0, text="", retry_after=None):
        super().__init__(f"{provider}: {message}")
        self.provider, self.kind = provider, kind  # kind: not_configured|quota|quota_wait|auth|server|bad_request|network
        self.status, self.text, self.retry_after = status, text, retry_after


class QuotaPause(ProviderError):
    """Every configured provider is rate/quota limited. The caller must stop, keep its saved progress and resume at ``until``."""

    def __init__(self, until: float, detail: str = ""):
        self.until = until
        super().__init__("all", "quota_wait", f"AI quota reached; paused until {core.fmt_bkk(until)} (in {quota.fmt_wait(until - time.time())}). {detail}".strip())


def mock_enabled() -> bool:
    """Deterministic offline provider for tests/acceptance. Never active on Render, never produces publishable output."""
    return os.getenv("NEXORA_AI_MOCK") == "1" and not os.getenv("RENDER")


def _secrets(provider: str) -> list:
    return [os.getenv(e, "") for e in CATALOG[provider]["env"] if os.getenv(e, "")]


def key_for(provider: str) -> str:
    if provider == "gemini":
        return os.getenv("GEMINI_API_KEY", "") or config.GEMINI_KEY
    return os.getenv(CATALOG[provider]["env"][0], "")


def configured(provider: str) -> bool:
    if provider == "gemini":
        return bool(key_for("gemini"))
    return all(os.getenv(e, "") for e in CATALOG[provider]["env"])


def _redact(text: str, provider: str = "") -> str:
    """Remove every configured secret (of ANY provider) from text that may be logged, stored or returned."""
    text = text or ""
    secrets = [x for p in CATALOG for x in _secrets(p)] + [key_for(p) for p in CATALOG] + ([config.GEMINI_KEY] if config.GEMINI_KEY else [])
    for sec in sorted({x for x in secrets if x and len(x) >= 6}, key=len, reverse=True):
        text = text.replace(sec, "***")
    return text


def _classify(status: int, text: str) -> str:
    t = (text or "").lower()
    if status in (429, 402) or "quota" in t or "resource_exhausted" in t or "rate limit" in t or "insufficient_quota" in t:
        return "quota"
    if status in (401, 403):
        return "auth"
    if status >= 500:
        return "server"
    return "bad_request"


def _retry_after_header(r) -> float | None:
    try:
        return float(r.headers.get("Retry-After"))
    except (TypeError, ValueError, AttributeError):
        return None


def _err(provider, r, shown):
    txt = _redact(r.text, provider)
    return ProviderError(provider, _classify(r.status_code, r.text), f"HTTP {r.status_code} {txt[:200]}", status=r.status_code, text=txt, retry_after=_retry_after_header(r))


def _post(provider, url, headers, body, timeout):
    try:
        return requests.post(url, headers=headers, json=body, timeout=timeout)
    except requests.RequestException as e:
        raise ProviderError(provider, "network", _redact(str(e), provider)[:200])


def _call_chat(provider, prompt, system, model, timeout=120):
    """OpenAI-compatible /chat/completions (OpenAI, Groq, OpenRouter, DeepSeek)."""
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    h = {"Authorization": f"Bearer {key_for(provider)}"}
    if provider == "openrouter":
        h["X-Title"] = "NEXORA Myanmar Recap"
    r = _post(provider, CATALOG[provider]["url"], h, {"model": model, "messages": msgs, "temperature": 0.7}, timeout)
    if r.status_code != 200:
        raise _err(provider, r, None)
    try:
        return r.json()["choices"][0]["message"]["content"] or ""
    except Exception:
        raise ProviderError(provider, "bad_request", "unexpected response shape", status=200)


def _call_openai(prompt, system, model, timeout=120):  # kept for callers/tests of the original two-provider router
    return _call_chat("openai", prompt, system, model, timeout)


def _call_cloudflare(prompt, system, model, timeout=120):
    acct = os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    r = _post("cloudflare", f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/run/{model}", {"Authorization": f"Bearer {os.getenv('CLOUDFLARE_API_TOKEN', '')}"},
              {"messages": msgs, "max_tokens": 4096}, timeout)
    if r.status_code != 200:
        raise _err("cloudflare", r, None)
    try:
        out = r.json()["result"]["response"]
    except Exception:
        out = None
    if not out:
        raise ProviderError("cloudflare", "bad_request", "unexpected response shape", status=200)
    return out if isinstance(out, str) else str(out)


def _call_cohere(prompt, system, model, timeout=120):
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    r = _post("cohere", CATALOG["cohere"]["url"], {"Authorization": f"Bearer {key_for('cohere')}"}, {"model": model, "messages": msgs}, timeout)
    if r.status_code != 200:
        raise _err("cohere", r, None)
    try:
        out = "".join(c.get("text", "") for c in r.json()["message"]["content"])
    except Exception:
        out = ""
    if not out.strip():
        raise ProviderError("cohere", "bad_request", "unexpected response shape", status=200)
    return out


def _gemini_text(result: dict) -> str:
    chunks = []
    for step in result.get("steps", []) if isinstance(result, dict) else []:
        if isinstance(step, dict) and step.get("type") == "model_output":
            for part in step.get("content", []):
                if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                    chunks.append(str(part["text"]).strip())
    return "\n".join(c for c in chunks if c).strip()


def _call_gemini(prompt, system, model, json_mode, timeout=GEMINI_TIMEOUT):
    model = config.GEMINI_RETIRED.get(model, model)  # a stored/typed retired model name would otherwise 404 forever
    key = key_for("gemini")
    with _gem_lock:  # free-tier pacing shared by all worker threads
        wait = config.LLM_DELAY - (time.time() - _gem_last[0])
        if wait > 0:
            time.sleep(wait)
        _gem_last[0] = time.time()
    text = (f"{system}\n\n" if system else "") + prompt + ("\n\nRespond with raw JSON only, no markdown." if json_mode else "")
    body = {"model": model, "input": text, "store": False, "generation_config": {"max_output_tokens": 8192}}
    try:
        r = requests.post(GEMINI_URL, headers={"x-goog-api-key": key, "Content-Type": "application/json", "Accept": "application/json"},
                          json=body, timeout=timeout)
    except requests.RequestException as e:
        raise ProviderError("gemini", "network", _redact(str(e), "gemini")[:200])
    if r.status_code != 200:
        raise _err("gemini", r, None)
    try:
        out = _gemini_text(r.json())
    except (ValueError, TypeError):  # invalid JSON, or null "steps"/"content" fields
        out = ""
    if not out:
        raise ProviderError("gemini", "bad_request", "unexpected response shape (no model_output text)", status=200)
    return out


def _call(provider, prompt, system, json_mode, model):
    if json_mode and provider != "gemini":
        prompt += "\n\nRespond with raw JSON only, no markdown."
    kind = CATALOG[provider]["kind"]
    if kind == "gemini":
        return _call_gemini(prompt, system, model, json_mode)
    if kind == "cloudflare":
        return _call_cloudflare(prompt, system, model)
    if kind == "cohere":
        return _call_cohere(prompt, system, model)
    return _call_chat(provider, prompt, system, model)


def stats() -> dict:
    return db.kv_get("ai_stats", {}) or {}


def _record(provider, ok, err=None):
    with _stats_lock:
        s = stats()
        d = s.setdefault(provider, {"calls": 0, "failures": 0, "last_ok": None, "last_error": None, "last_error_at": None})
        d["calls"] += 1
        if ok:
            d["last_ok"] = time.time()
        else:
            d["failures"] += 1
            d["last_error"], d["last_error_at"] = str(err)[:240], time.time()
        db.kv_set("ai_stats", s)


def _event(provider, event, status=0, kind="", detail="", to="", purpose=""):
    """Fallback / error history shown on the dashboard. Details are redacted and truncated; never contains a key."""
    try:
        with db.tx() as c:
            c.execute("INSERT INTO ai_events(ts,provider,event,status,kind,detail,to_provider,purpose) VALUES(?,?,?,?,?,?,?,?)",
                      (time.time(), provider, event, status or 0, kind, _redact(detail, provider)[:240], to, purpose[:40]))
            c.execute("DELETE FROM ai_events WHERE ts < ?", (time.time() - 30 * 86400,))
    except Exception:
        pass


def history(limit=60) -> list:
    return db.query("SELECT ts,provider,event,status,kind,detail,to_provider,purpose FROM ai_events ORDER BY id DESC LIMIT ?", (limit,))


# ------------------------------------------------------------------------------------------------ duplicate suppression
_sf_lock = threading.Lock()
_sf: dict = {}


def _singleflight(key: str, fn):
    """Identical concurrent requests (two lanes asking the same prompt) are sent once and share the answer."""
    with _sf_lock:
        ent = _sf.get(key)
        mine = ent is None
        if mine:
            ent = _sf[key] = {"ev": threading.Event(), "out": None, "err": None}
    if mine:
        try:
            ent["out"] = fn()
            return ent["out"]
        except BaseException as e:
            ent["err"] = e
            raise
        finally:
            ent["ev"].set()
            with _sf_lock:
                _sf.pop(key, None)
    if not ent["ev"].wait(timeout=GEMINI_TIMEOUT * 3):
        raise ProviderError("all", "timeout", "Timed out waiting for an identical in-flight AI request")
    if ent["err"] is not None:
        raise ent["err"]
    return ent["out"]


# ------------------------------------------------------------------------------------------------ router
def _live_order(exclude_providers=(), force_fallback: bool = False) -> tuple[list, list]:
    cfg = settings.ai_settings()
    order = cfg["order"] if (cfg["fallback"] or force_fallback) else [cfg["primary"]]
    excluded = set(exclude_providers or ())
    usable = [p for p in order if p not in excluded and configured(p)]
    return cfg, usable


def complete(prompt: str, system: str = "", json_mode: bool = True, *, retries: int = 2,
             purpose: str = "script", exclude_providers=(), force_fallback: bool = False) -> str:
    """Generate text with the primary provider, falling back to the other on quota/API errors.

    Raises ``QuotaPause`` (no request sent) when every configured provider is paused, or became limited during this call.
    """
    if mock_enabled():
        from . import mock_ai
        _record("mock", True)
        return mock_ai.respond(prompt, system, json_mode)
    cfg, usable = _live_order(exclude_providers, force_fallback)
    if not usable:
        store.raise_alert("ai_not_configured", "error", "No eligible AI provider is configured. Set a supported provider key in the server environment and check the selected provider order.")
        raise ProviderError("none", "not_configured", "No AI provider configured (set OPENAI_API_KEY or GEMINI_API_KEY)")
    live = [p for p in usable if not quota.get_pause(p)]
    if not live:
        raise QuotaPause(min(quota.get_pause(p)["until"] for p in usable), "No request was sent.")
    key = hashlib.sha256(f"{system}\x00{prompt}\x00{json_mode}".encode("utf-8")).hexdigest()
    return _singleflight(key, lambda: _complete_live(prompt, system, json_mode, cfg, usable, retries, purpose))


def _complete_live(prompt, system, json_mode, cfg, usable, retries, purpose):
    errors, tried = [], []
    for prov in usable:
        if quota.get_pause(prov):
            continue  # paused by an earlier 429 (possibly a moment ago in another lane): do not send anything
        model = cfg["models"][prov]
        for attempt in range(retries + 1):
            try:
                out = _call(prov, prompt, system, json_mode, model)
                _record(prov, True)
                quota.record(prov, True, 200, purpose)
                store.clear_alert("ai_not_configured")
                store.clear_alert("ai_quota")
                if tried:
                    _event(tried[-1], "fallback", kind="served", to=prov, detail=f"{tried[-1]} failed; {prov} answered", purpose=purpose)
                return out
            except ProviderError as e:
                _record(prov, False, e)
                errors.append(_redact(str(e), prov))
                _event(prov, "error", e.status, e.kind, str(e), purpose=purpose)
                if e.kind != "not_configured":
                    quota.record(prov, False, e.status or 0, purpose)
                if e.kind == "quota":
                    p = quota.on_http_429(prov, e.text or str(e), e.retry_after)
                    wait = p["until"] - time.time()
                    _event(prov, "paused", e.status, p["kind"], f"paused until {core.fmt_bkk(p['until'])}", purpose=purpose)
                    if p["kind"] == "rate" and wait <= SHORT_WAIT_MAX_S and attempt < retries:
                        time.sleep(max(1.0, wait))
                        later = quota.get_pause(prov)
                        if later and later["until"] > time.time():
                            time.sleep(max(1.0, later["until"] - time.time()))
                        continue
                    break  # daily limit / no credits: stay away until the reset, try the other provider now
                if e.kind in ("auth", "bad_request"):
                    break  # retrying the same provider will not help; fall back
                time.sleep(2 * (attempt + 1))
        tried.append(prov)
    paused = [quota.get_pause(p) for p in usable if quota.get_pause(p)]
    if paused and len(paused) == len(usable):
        until = min(p["until"] for p in paused)
        store.raise_alert("ai_quota", "warn", f"AI quota reached on every provider; jobs are paused until {core.fmt_bkk(until)} and keep their saved progress.")
        raise QuotaPause(until, " | ".join(errors)[:160])
    raise ProviderError("all", "server", "All providers failed: " + " | ".join(errors)[:500])


def test(provider: str) -> dict:
    if provider not in quota.PROVIDERS:
        raise ValueError("Unknown provider")
    if not configured(provider):
        return {"ok": False, "latency_ms": 0, "error": "not_configured", "configured": False}
    p = quota.get_pause(provider)
    if p:  # do not spend (or provoke) a request while the provider is limited
        return {"ok": False, "latency_ms": 0, "error": f"paused until {core.fmt_bkk(p['until'])} ({p['kind']}); no request was sent", "configured": True}
    model = settings.ai_settings()["models"][provider]
    t0 = time.time()
    try:
        _call(provider, "Reply with the single word: ok", "", False, model)
        _record(provider, True)
        quota.record(provider, True, 200, "test")
        return {"ok": True, "latency_ms": int((time.time() - t0) * 1000), "error": None, "configured": True}
    except ProviderError as e:
        _record(provider, False, e)
        quota.record(provider, False, e.status or 0, "test")
        if e.kind == "quota":
            quota.on_http_429(provider, e.text or str(e), e.retry_after)
        return {"ok": False, "latency_ms": int((time.time() - t0) * 1000), "error": str(e)[:240], "configured": True}


def overview() -> dict:
    cfg, st = settings.ai_settings(), stats()
    provs = []
    for pid, meta in CATALOG.items():
        d = st.get(pid, {})
        p = quota.get_pause(pid)
        err24 = db.one("SELECT COUNT(*) n FROM ai_calls WHERE provider=? AND ts>? AND status NOT IN (0,200)", (pid, time.time() - 86400))["n"]
        provs.append({"id": pid, "label": meta["label"], "configured": configured(pid), "needs": list(meta["env"]), "model": cfg["models"][pid], "primary": cfg["primary"] == pid,
                      "priority": cfg["order"].index(pid) + 1, "models_suggested": meta["models"], "last_ok": d.get("last_ok"), "last_error": d.get("last_error"),
                      "last_error_at": d.get("last_error_at"), "calls": d.get("calls", 0), "failures": d.get("failures", 0), "errors_24h": err24,
                      "paused_until": p["until"] if p else None, "pause_kind": p["kind"] if p else None, "used_today": quota.used_today(pid), "remaining_est": quota.remaining(pid)})
    return {"primary": cfg["primary"], "fallback": cfg["fallback"], "order": cfg["order"], "providers": provs, "history": history(40)}


def install_script_hook():
    """Route the existing script generator through this router (Telegram/GitHub-Actions flows are unaffected)."""
    from .base import script
    script.LLM_HOOK = complete
