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
from . import quota, settings, store, core, db, resilience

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
    "gemini": {"label": "Google Gemini", "kind": "gemini", "env": ("GEMINI_API_KEY_1", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3", "GEMINI_API_KEY"), "models": list(dict.fromkeys(config.GEMINI_MODELS + [config.GEMINI_DEFAULT_MODEL]))},
    "groq": {"label": "Groq", "kind": "chat", "url": "https://api.groq.com/openai/v1/chat/completions", "env": ("GROQ_API_KEY",),
             "models": ["openai/gpt-oss-120b"]},
    "cloudflare": {"label": "Cloudflare Workers AI", "kind": "cloudflare", "env": ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"),
                   "models": ["@cf/meta/llama-3.3-70b-instruct-fp8-fast", "@cf/meta/llama-3.1-8b-instruct"]},
    "openrouter": {"label": "OpenRouter", "kind": "chat", "url": "https://openrouter.ai/api/v1/chat/completions", "env": ("OPENROUTER_API_KEY",),
                   "models": ["openrouter/free"]},
    "deepseek": {"label": "DeepSeek", "kind": "chat", "url": "https://api.deepseek.com/chat/completions", "env": ("DEEPSEEK_API_KEY",), "models": ["deepseek-chat", "deepseek-reasoner"]},
    "cohere": {"label": "Cohere", "kind": "cohere", "url": "https://api.cohere.com/v2/chat", "env": ("COHERE_API_KEY",), "models": ["command-r-plus-08-2024", "command-r-08-2024"]},
    "openai": {"label": "OpenAI", "kind": "chat", "url": "https://api.openai.com/v1/chat/completions", "env": ("OPENAI_API_KEY_1", "OPENAI_API_KEY_2", "OPENAI_API_KEY"),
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


def _env(name: str) -> str:
    """Environment value with whitespace/newlines/wrapping quotes removed (a pasted ' key\n' must not crash the HTTP client)."""
    return resilience.clean_secret(os.getenv(name, ""))


def _provider_keys(provider: str) -> list[str]:
    """Return configured credentials in priority order; never expose their values outside this module."""
    keys = []
    for name in CATALOG[provider]["env"]:
        value = _env(name)
        if value and value not in keys:
            keys.append(value)
    if provider == "gemini":
        legacy = resilience.clean_secret(config.GEMINI_KEY)
        if legacy and legacy not in keys:
            keys.append(legacy)
    return keys


def _secrets(provider: str) -> list:
    return _provider_keys(provider)


def key_for(provider: str) -> str:
    keys = _provider_keys(provider)
    return keys[0] if keys else ""


def configured(provider: str) -> bool:
    if provider == "cloudflare":
        return all(_env(e) for e in CATALOG[provider]["env"])
    return bool(_provider_keys(provider))


def key_fingerprint(provider: str) -> str:
    """Opaque id of all installed credentials; a changed key set invalidates stale breaker state."""
    return resilience.fingerprint("|".join(_provider_keys(provider)))


def key_status(provider: str) -> dict:
    """Masked per-slot status; values are never returned."""
    variables = {name: resilience.key_status((name,))["variables"][name] for name in CATALOG[provider]["env"]}
    states = [state["state"] for state in variables.values()]
    present = sum(state == "present" for state in states)
    if present:
        overall = "present"
    elif "malformed" in states:
        overall = "malformed"
    elif "empty" in states:
        overall = "empty"
    else:
        overall = "missing"
    return {"state": overall, "variables": variables, "configured_slots": present}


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
    if status in (401, 403) or (status == 400 and any(m in t for m in ("api key not valid", "api_key_invalid", "api key expired"))):
        return "auth"  # Google reports an invalid or expired key as HTTP 400
    if status == 404:
        return "model_missing"  # unknown/retired model id or wrong endpoint
    if status == 408:
        return "timeout"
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
    except requests.exceptions.InvalidHeader as e:  # malformed key (control characters) never reaches the network
        raise ProviderError(provider, "auth", "API key is malformed (contains characters not allowed in an HTTP header)")
    except requests.Timeout as e:
        raise ProviderError(provider, "timeout", f"request timed out after {timeout}s")
    except (requests.RequestException, ValueError) as e:
        raise ProviderError(provider, "network", _redact(f"{type(e).__name__}: {e}", provider)[:200])


def _call_chat(provider, prompt, system, model, timeout=120, api_key=None):
    """OpenAI-compatible /chat/completions (OpenAI, Groq, OpenRouter, DeepSeek)."""
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    h = {"Authorization": f"Bearer {api_key or key_for(provider)}"}
    if provider == "openrouter":
        h["X-Title"] = "NEXORA Myanmar Recap"
    r = _post(provider, CATALOG[provider]["url"], h, {"model": model, "messages": msgs, "temperature": 0.7}, timeout)
    if r.status_code != 200:
        raise _err(provider, r, None)
    try:
        out = r.json()["choices"][0]["message"]["content"]
    except Exception:
        raise ProviderError(provider, "bad_request", "malformed response (not the expected JSON shape)", status=200)
    if not isinstance(out, str) or not out.strip():
        raise ProviderError(provider, "bad_request", "empty response from model", status=200)
    return out


def _call_openai(prompt, system, model, timeout=120):  # kept for callers/tests of the original two-provider router
    return _call_chat("openai", prompt, system, model, timeout)


def _call_cloudflare(prompt, system, model, timeout=120, api_key=None):
    acct = _env("CLOUDFLARE_ACCOUNT_ID")
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    r = _post("cloudflare", f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/run/{model}", {"Authorization": f"Bearer {api_key or _env('CLOUDFLARE_API_TOKEN')}"},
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


def _call_cohere(prompt, system, model, timeout=120, api_key=None):
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    r = _post("cohere", CATALOG["cohere"]["url"], {"Authorization": f"Bearer {api_key or key_for('cohere')}"}, {"model": model, "messages": msgs}, timeout)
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


def _call_gemini(prompt, system, model, json_mode, timeout=GEMINI_TIMEOUT, api_key=None):
    model = config.GEMINI_RETIRED.get(model, model)  # a stored/typed retired model name would otherwise 404 forever
    key = api_key or key_for("gemini")
    with _gem_lock:  # free-tier pacing shared by all worker threads
        wait = config.LLM_DELAY - (time.time() - _gem_last[0])
        if wait > 0:
            time.sleep(wait)
        _gem_last[0] = time.time()
    text = (f"{system}\n\n" if system else "") + prompt + ("\n\nRespond with raw JSON only, no markdown." if json_mode else "")
    body = {"model": model, "input": text, "store": False, "generation_config": {"max_output_tokens": 8192}}
    r = _post("gemini", GEMINI_URL, {"x-goog-api-key": key, "Content-Type": "application/json", "Accept": "application/json"}, body, timeout)
    if r.status_code != 200:
        raise _err("gemini", r, None)
    try:
        out = _gemini_text(r.json())
    except (ValueError, TypeError):  # invalid JSON, or null "steps"/"content" fields
        out = ""
    if not out:
        raise ProviderError("gemini", "bad_request", "malformed or empty response (no model_output text)", status=200)
    return out


def _call(provider, prompt, system, json_mode, model, api_key=None):
    if json_mode and provider != "gemini":
        prompt += "\n\nRespond with raw JSON only, no markdown."
    kind = CATALOG[provider]["kind"]
    if kind == "gemini":
        return _call_gemini(prompt, system, model, json_mode, api_key=api_key)
    if kind == "cloudflare":
        return _call_cloudflare(prompt, system, model, api_key=api_key)
    if kind == "cohere":
        return _call_cohere(prompt, system, model, api_key=api_key)
    return _call_chat(provider, prompt, system, model, api_key=api_key)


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
    try:
        return _complete_routed(prompt, system, json_mode, cfg, usable, retries, purpose)
    except ProviderError as exc:
        out = _gemini_other_models(prompt, system, json_mode, cfg["models"]["gemini"]) if "gemini" in usable else None
        if out is None:
            raise exc
        store.clear_alert("ai_quota")
        return out


def _complete_routed(prompt, system, json_mode, cfg, usable, retries, purpose):
    if not usable:
        store.raise_alert("ai_not_configured", "error", "No eligible AI provider is configured. Set a supported provider key in the server environment and check the selected provider order.")
        raise ProviderError("none", "not_configured", "No AI provider configured (set OPENAI_API_KEY or GEMINI_API_KEY)")
    live = [p for p in usable if not quota.get_pause(p)]
    if not live:
        raise QuotaPause(min(quota.get_pause(p)["until"] for p in usable), "No request was sent.")
    open_c = {p: resilience.state(p, key_fingerprint(p), cfg["models"][p]) for p in live}
    if all(open_c.values()):  # every candidate is suspended: fail fast, send nothing
        detail = "; ".join(f"{p}: {c['kind']} until {core.fmt_bkk(c['until'])}" for p, c in open_c.items())
        k = next(iter(open_c.values()))["kind"]
        raise ProviderError("all", k if k in ("auth", "model_missing") else "server", f"All providers are suspended by their circuit breakers; no request was sent. {detail}")
    key = hashlib.sha256(f"{system}\x00{prompt}\x00{json_mode}".encode("utf-8")).hexdigest()
    return _singleflight(key, lambda: _complete_live(prompt, system, json_mode, cfg, usable, retries, purpose))


def _retryable(kind: str) -> bool:
    return kind in resilience.TRANSIENT_KINDS


def gemini_models(preferred: str) -> list[str]:
    names = [preferred, *config.GEMINI_FALLBACK_MODELS]
    return list(dict.fromkeys(config.GEMINI_RETIRED.get(m, m) for m in names if m))


def _gemini_other_models(prompt, system, json_mode, preferred) -> str | None:
    """Last resort after every provider failed: Gemini's other models, on every key. None when none of them answered.

    Only used when Google reported the preferred model's limit as per model, so a project-wide or unexplained quota pause still
    means "send nothing", and plain outages keep the router's bounded request count.
    """
    keys, models = _provider_keys("gemini"), gemini_models(preferred)
    fps = [resilience.fingerprint(k) for k in keys]
    if not any(quota.pair_pause(fp, models[0]) for fp in fps):
        return None
    for model in models[1:]:
        for key, fp in zip(keys, fps):
            if quota.pair_pause(fp, model) or not resilience.allow("gemini", fp, model):
                continue
            try:
                out = _call("gemini", prompt, system, json_mode, model, api_key=key)
            except ProviderError as exc:
                _event("gemini", "error", exc.status, exc.kind, f"fallback model {model}: {exc}", purpose="model_fallback")
                if exc.kind == "quota":
                    quota.pause_pair(fp, model, exc.text or str(exc), exc.retry_after, fps=fps, models=models)
                else:
                    resilience.record_failure("gemini", exc.kind, status=exc.status, key_fp=fp, model=model, detail=str(exc), per_key=True)
                continue
            resilience.record_success("gemini", model, fp)
            quota.record("gemini", True, 200, "model_fallback")
            _record("gemini", True)
            _event("gemini", "fallback", kind="served", to="gemini", detail=f"{models[0]} unavailable; {model} answered", purpose="model_fallback")
            return out
    return None


def _call_with_key_rotation(provider, prompt, system, json_mode, model):
    """Try every configured key for this provider before falling back to another provider."""
    keys = _provider_keys(provider)
    if not keys:  # Cloudflare also requires an account id; other providers need at least one key
        return _call(provider, prompt, system, json_mode, model)
    last_error = None
    for index, api_key in enumerate(keys, 1):
        try:
            return _call(provider, prompt, system, json_mode, model, api_key=api_key)
        except ProviderError as exc:
            last_error = exc
            if provider == "gemini" and exc.kind == "quota" and "PerModel" in (exc.text or ""):
                quota.pause_pair(resilience.fingerprint(api_key), model, exc.text, exc.retry_after,
                                 fps=[resilience.fingerprint(k) for k in keys], models=gemini_models(model))
            # These failures can be credential-specific. Keep trying the next key before pausing/falling back.
            if exc.kind not in ("auth", "quota", "server", "network", "timeout"):
                raise
            _event(provider, "key_fallback", exc.status, exc.kind,
                   f"credential slot {index} failed; trying next configured key", purpose="key_rotation")
    if last_error is not None:
        raise last_error
    raise ProviderError(provider, "not_configured", "No API key configured")


def _complete_live(prompt, system, json_mode, cfg, usable, retries, purpose):
    errors, kinds, tried = [], [], []
    for prov in usable:
        if quota.get_pause(prov):
            continue  # paused by an earlier 429 (possibly a moment ago in another lane): do not send anything
        model = cfg["models"][prov]
        fp = key_fingerprint(prov)
        if not resilience.allow(prov, fp, model):
            c = resilience.state(prov, fp, model)
            errors.append(f"{prov}: skipped, circuit open ({c['kind']}) until {core.fmt_bkk(c['until'])}")
            kinds.append(c["kind"])
            continue
        for attempt in range(retries + 1):
            try:
                out = _call_with_key_rotation(prov, prompt, system, json_mode, model)
                _record(prov, True)
                quota.record(prov, True, 200, purpose)
                resilience.record_success(prov, model, fp)
                store.clear_alert("ai_not_configured")
                store.clear_alert("ai_quota")
                store.clear_alert(f"ai_auth_{prov}")
                if tried:
                    _event(tried[-1], "fallback", kind="served", to=prov, detail=f"{tried[-1]} failed; {prov} answered", purpose=purpose)
                return out
            except ProviderError as e:
                _record(prov, False, e)
                errors.append(_redact(str(e), prov))
                kinds.append(e.kind)
                _event(prov, "error", e.status, e.kind, str(e), purpose=purpose)
                if e.kind != "not_configured":
                    quota.record(prov, False, e.status or 0, purpose)
                if e.kind == "quota":
                    p = quota.on_http_429(prov, e.text or str(e), e.retry_after)
                    wait = p["until"] - time.time()
                    _event(prov, "paused", e.status, p["kind"], f"paused until {core.fmt_bkk(p['until'])}", purpose=purpose)
                    if p["kind"] == "rate" and wait <= SHORT_WAIT_MAX_S and attempt < retries:
                        resilience.sleep(max(1.0, wait))
                        later = quota.get_pause(prov)
                        if later and later["until"] > time.time():
                            resilience.sleep(max(1.0, later["until"] - time.time()))
                        continue
                    break  # daily limit / no credits: stay away until the reset, try the other provider now
                opened = resilience.record_failure(prov, e.kind, status=e.status, key_fp=fp, model=model, detail=str(e))
                if opened:
                    _event(prov, "circuit_open", e.status, e.kind, f"requests suspended until {core.fmt_bkk(opened['until'])}", purpose=purpose)
                    if e.kind == "auth":
                        store.raise_alert(f"ai_auth_{prov}", "error", f"{CATALOG[prov]['label']} rejected its API key (HTTP {e.status or 'n/a'}). Requests are suspended until the key is replaced.")
                    break
                if not _retryable(e.kind) or attempt >= retries:
                    break  # auth / model_missing / bad_request: retrying the same provider cannot help; fall back
                resilience.sleep(resilience.backoff_delay(attempt, e.retry_after))
        tried.append(prov)
    paused = [quota.get_pause(p) for p in usable if quota.get_pause(p)]
    if paused and len(paused) == len(usable):
        until = min(p["until"] for p in paused)
        store.raise_alert("ai_quota", "warn", f"AI quota reached on every provider; jobs are paused until {core.fmt_bkk(until)} and keep their saved progress.")
        raise QuotaPause(until, " | ".join(errors)[:160])
    kind = kinds[0] if kinds and len(set(kinds)) == 1 and kinds[0] in ("auth", "model_missing") else "server"
    hint = {"auth": " Every provider rejected its API key (401/403): replace the keys in the server environment.",
            "model_missing": " Every provider reported the model as not found (404): check the configured model ids in Studio > Settings."}.get(kind, "")
    raise ProviderError("all", kind, "All providers failed: " + " | ".join(errors)[:500] + hint)


def test(provider: str) -> dict:
    if provider not in quota.PROVIDERS:
        raise ValueError("Unknown provider")
    if not configured(provider):
        return {"ok": False, "latency_ms": 0, "error": "not_configured", "configured": False}
    p = quota.get_pause(provider)
    if p:  # do not spend (or provoke) a request while the provider is limited
        return {"ok": False, "latency_ms": 0, "error": f"paused until {core.fmt_bkk(p['until'])} ({p['kind']}); no request was sent", "configured": True}
    model = settings.ai_settings()["models"][provider]
    c = resilience.state(provider, key_fingerprint(provider), model)
    if c:
        return {"ok": False, "latency_ms": 0, "error": f"circuit open ({c['kind']}) until {core.fmt_bkk(c['until'])}; no request was sent", "configured": True}
    t0 = time.time()
    try:
        _call(provider, "Reply with the single word: ok", "", False, model)
        resilience.record_success(provider, model, key_fingerprint(provider))
        _record(provider, True)
        quota.record(provider, True, 200, "test")
        return {"ok": True, "latency_ms": int((time.time() - t0) * 1000), "error": None, "configured": True}
    except ProviderError as e:
        _record(provider, False, e)
        quota.record(provider, False, e.status or 0, "test")
        resilience.record_failure(provider, e.kind, status=e.status, key_fp=key_fingerprint(provider), model=model, detail=str(e))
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
                      "paused_until": p["until"] if p else None, "pause_kind": p["kind"] if p else None, "key_status": key_status(pid),
                      "circuit": (lambda c: {"kind": c["kind"], "until": c["until"], "reason": c.get("reason", "")} if c else None)(resilience.state(pid, key_fingerprint(pid), cfg["models"][pid])), "used_today": quota.used_today(pid), "remaining_est": quota.remaining(pid)})
    return {"primary": cfg["primary"], "fallback": cfg["fallback"], "order": cfg["order"], "providers": provs, "history": history(40)}


def install_script_hook():
    """Route the existing script generator through this router (Telegram/GitHub-Actions flows are unaffected)."""
    from .base import script
    script.LLM_HOOK = complete
