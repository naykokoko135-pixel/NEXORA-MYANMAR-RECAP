"""AI quota accounting and pause/resume for free-tier providers (Gemini Free, an exhausted OpenAI key).

Why this exists: Gemini Free allows only ~20 requests per *day* (resets at midnight Pacific time) and a depleted OpenAI key answers
HTTP 429 forever. Retrying in a loop burns the little quota that is left and fails every job. Instead:

* every request that reached the provider is counted per quota-day (``ai_calls``) so the dashboard can show used / remaining;
* the first HTTP 429 puts that provider on a *pause* until the time the provider itself reports (``retry in 1h31m``), or until the next
  Pacific midnight for daily limits, or for a fixed cool-down when an OpenAI key has no credits;
* while every configured provider is paused no request is sent at all; jobs are re-queued for the reset time and keep their saved progress.
"""
import datetime as dt
import os
import re
import time
from zoneinfo import ZoneInfo

from . import db

PT = ZoneInfo("America/Los_Angeles")  # Google's free-tier daily quotas reset at midnight Pacific time
CREDITS_COOLDOWN_S = 6 * 3600          # an OpenAI key without credits: re-test a few times a day, not on every call
RATE_COOLDOWN_S = 90                   # per-minute limit without a Retry-After hint
PROVIDERS = ("gemini", "groq", "cloudflare", "openrouter", "deepseek", "cohere", "openai")  # priority order; providers.CATALOG must match


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, default)))
    except ValueError:
        return default


def default_limit(provider: str) -> int:
    """Daily request budget. 0 = unknown (paid/unmetered keys): no estimate is shown."""
    return _env_int(f"{provider.upper()}_DAILY_LIMIT", 20 if provider == "gemini" else 0)


# ------------------------------------------------------------------------------------------------ time
def quota_day(ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(ts if ts is not None else time.time(), PT).strftime("%Y-%m-%d")


def next_reset(ts: float | None = None) -> float:
    now = dt.datetime.fromtimestamp(ts if ts is not None else time.time(), PT)
    nxt = (now + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return nxt.timestamp()


def parse_retry_after(text: str) -> float | None:
    """'Please retry in 1h31m30s' / 'retry in 36.5s' / '"retryDelay": "36s"' / 'try again in 20s' -> seconds."""
    t = (text or "").lower()
    m = re.search(r'retry(?:\s*delay)?\W{0,4}(?:in|after)?\W{0,4}((?:\d+(?:\.\d+)?\s*[hms]\s*)+)', t) or re.search(r"try again in\s*((?:\d+(?:\.\d+)?\s*[hms]\s*)+)", t)
    if not m:
        return None
    total = 0.0
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*([hms])", m.group(1)):
        total += float(num) * {"h": 3600, "m": 60, "s": 1}[unit]
    return total or None


# ------------------------------------------------------------------------------------------------ ledger
def limit(provider: str) -> int:
    learned = (db.kv_get("ai_limits", {}) or {}).get(provider)
    return int(learned) if learned else default_limit(provider)


def record(provider: str, ok: bool, status: int = 0, purpose: str = ""):
    """Count one request that reached the provider (a 429 is stored but not counted against the budget)."""
    with db.tx() as c:
        c.execute("INSERT INTO ai_calls(provider,ts,day,ok,status,purpose) VALUES(?,?,?,?,?,?)", (provider, time.time(), quota_day(), int(ok), status, purpose[:60]))
        c.execute("DELETE FROM ai_calls WHERE ts < ?", (time.time() - 14 * 86400,))


def used_today(provider: str) -> int:
    r = db.one("SELECT COUNT(*) n FROM ai_calls WHERE provider=? AND day=? AND status<>429", (provider, quota_day()))
    return r["n"] if r else 0


def remaining(provider: str) -> int | None:
    lim = limit(provider)
    if not lim:
        return None
    p = get_pause(provider)
    if p and p["kind"] == "daily":
        return 0
    return max(0, lim - used_today(provider))


# ------------------------------------------------------------------------------------------------ pause
def _pauses() -> dict:
    return db.kv_get("ai_pause", {}) or {}


def get_pause(provider: str) -> dict | None:
    p = _pauses().get(provider)
    if p and p.get("until", 0) > time.time():
        return p
    return None


def set_pause(provider: str, until: float, kind: str, reason: str) -> dict:
    d = _pauses()
    d[provider] = {"until": until, "kind": kind, "reason": reason[:240], "at": time.time()}
    db.kv_set("ai_pause", d)
    return d[provider]


def clear_pause(provider: str):
    d = _pauses()
    if provider in d:
        del d[provider]
        db.kv_set("ai_pause", d)


def on_http_429(provider: str, text: str, retry_after_header: float | None = None) -> dict:
    """Decide how long to stay away from ``provider`` after an HTTP 429 and remember it."""
    t = (text or "").lower()
    now = time.time()
    m = re.search(r"limit:\s*(\d+)\s*requests?\s*per\s*day", t)
    if m:
        lim = db.kv_get("ai_limits", {}) or {}
        lim[provider] = int(m.group(1))
        db.kv_set("ai_limits", lim)
    ra = retry_after_header or parse_retry_after(text)
    strong = ("insufficient_quota", "no credits", "insufficient balance", "payment required", "trial key", "per month", "monthly", "billing")
    # Gemini puts "check your plan and billing details" in EVERY 429, including per-minute limits: it is not evidence of an empty balance.
    evidence = t.replace("check your plan and billing details", "")
    per_day_quota_id = "perday" in t  # e.g. GenerateRequestsPerDayPerProjectPerModel-FreeTier
    if any(k in evidence for k in strong) or (provider == "openai" and "exceeded your current quota" in t and "per day" not in t):
        kind, until = "credits", now + CREDITS_COOLDOWN_S  # balance/monthly caps do not reset soon: re-test a few times a day
    elif per_day_quota_id or "per day" in t or "daily" in t or "requests per day" in t or (ra and ra >= 3600):
        # a daily quota id often comes with a seconds-long retryDelay; that hint would only provoke more 429s
        use_hint = ra and not (per_day_quota_id and ra < 3600)
        kind, until = "daily", (now + ra + 30) if use_hint else next_reset(now) + 60
    elif ra:
        kind, until = "rate", now + ra + 2
    else:
        kind, until = "rate", now + RATE_COOLDOWN_S
    return set_pause(provider, until, kind, (text or "")[:200])


# ------------------------------------------------------------------------------------------------ per key + model (Gemini)
# Free-tier limits are per project AND per model, so one 429 says nothing about the other models or keys. Slots are shared by the
# video-analysis path and the text router: ``gemini:<key fingerprint>`` and ``gemini:<key fingerprint>|<model>``.
def _slot(fp: str, model: str = "") -> str:
    return f"gemini:{fp}|{model}" if model else f"gemini:{fp}"


def pair_pause(fp: str, model: str) -> dict | None:
    """The pause that applies to this key + model: the key as a whole, or just this model on it."""
    return get_pause(_slot(fp)) or get_pause(_slot(fp, model))


def pause_pair(fp: str, model: str, text: str, retry_after, *, fps, models, key_wide: bool = False) -> dict:
    """Pause only what the 429 is about. Gemini as a whole is paused only once no key in ``fps`` has a model in ``models`` left."""
    ids = re.findall(r'"quotaId"\s*:\s*"([\w-]+)"', text or "")
    key_wide = key_wide or any("PerModel" not in q for q in ids)
    paused = on_http_429(_slot(fp, "" if key_wide else model), text, retry_after)
    if paused["kind"] == "credits" and not key_wide:
        set_pause(_slot(fp), paused["until"], paused["kind"], paused["reason"])
    every = [pair_pause(f, m) for f in (fps or [fp]) for m in models]
    if every and all(every):
        first = min(every, key=lambda p: p["until"])
        set_pause("gemini", first["until"], first["kind"], first["reason"])
    return paused


def fmt_wait(seconds: float) -> str:
    s = int(max(0, seconds))
    h, m = divmod(s // 60, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m {s % 60:02d}s" if m else f"{s}s"


# ------------------------------------------------------------------------------------------------ dashboard view
def pending_calls_estimate() -> dict:
    """Requests still needed to finish every script that is not written yet (no network; uses the saved research + saved sections)."""
    from . import store
    from .base import script as script_mod
    need, projects = 0, 0
    for r in db.query("SELECT id,platform FROM projects WHERE status IN ('draft','queued','running','paused') ORDER BY id"):
        if store.file_path(r["id"], "script"):
            continue
        src = store.research_of(r["id"])
        if not src or not src.get("plot"):
            continue
        try:
            _, secs = script_mod.plan(src, r["platform"])
        except Exception:
            continue
        llm_secs = sum(1 for s in secs if s[2] not in script_mod.FIXED_KINDS)
        left = max(0, llm_secs - store.script_sections_count(r["id"]))
        if left:
            need += left
            projects += 1
    return {"calls": need, "projects": projects}


def overview() -> dict:
    from . import providers, settings
    now = time.time()
    pend = pending_calls_estimate()
    out = []
    for pid in PROVIDERS:
        cfgd = providers.configured(pid)
        p = get_pause(pid)
        lim, used, rem = limit(pid), used_today(pid), remaining(pid)
        last429 = db.one("SELECT ts FROM ai_calls WHERE provider=? AND status=429 ORDER BY id DESC LIMIT 1", (pid,))
        out.append({"id": pid, "configured": cfgd, "daily_limit": lim or None, "used_today": used, "remaining_est": rem,
                    "reset_at": next_reset(now), "reset_in_s": round(next_reset(now) - now),
                    "paused": bool(p), "paused_until": p["until"] if p else None, "pause_kind": p["kind"] if p else None, "pause_reason": p["reason"] if p else None,
                    "last_429_at": last429["ts"] if last429 else None,
                    "window": "per day, resets 00:00 Pacific time" if pid == "gemini" else "provider-specific limits (see provider console)"})
    ai_cfg = settings.ai_settings()
    eligible = set(ai_cfg["order"] if ai_cfg["fallback"] else [ai_cfg["primary"]])
    usable = [p for p in out if p["id"] in eligible and p["configured"] and not p["paused"]]
    cfg = [p for p in out if p["id"] in eligible and p["configured"]]
    if not cfg:
        state = "not_configured"
    elif usable:
        state = "ok" if all(p["remaining_est"] is None or p["remaining_est"] > 0 for p in usable) else "exhausted"
    else:
        state = "paused"
    resume = min((p["paused_until"] for p in cfg if p["paused_until"]), default=None) if state == "paused" else None
    # budget across the providers that can still answer today
    known = [p["remaining_est"] for p in usable if p["remaining_est"] is not None]
    budget = sum(known) if known and len(known) == len(usable) else None
    days = None
    if budget is not None and pend["calls"]:
        lim_total = sum((p["daily_limit"] or 0) for p in usable)
        days = 0 if pend["calls"] <= budget else 1 + (pend["calls"] - budget - 1) // lim_total if lim_total else None
    return {"state": state, "providers": out, "pending_calls": pend["calls"], "pending_projects": pend["projects"], "budget_remaining": budget,
            "resume_at": resume, "extra_days_needed": days, "now": now}
