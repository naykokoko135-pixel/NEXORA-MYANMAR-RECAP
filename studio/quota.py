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
PROVIDERS = ("openai", "gemini")


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, default)))
    except ValueError:
        return default


def default_limit(provider: str) -> int:
    """Daily request budget. 0 = unknown (paid/unmetered keys): no estimate is shown."""
    return _env_int("GEMINI_DAILY_LIMIT", 20) if provider == "gemini" else _env_int("OPENAI_DAILY_LIMIT", 0)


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
    rec = {"until": until, "kind": kind, "reason": reason[:240], "at": time.time()}
    _update_pauses(lambda d: d.__setitem__(provider, rec))
    return rec


def clear_pause(provider: str):
    _update_pauses(lambda d: d.pop(provider, None))


def _update_pauses(mutate):
    """Read-modify-write of the pause map in one serialised transaction (two lanes pausing different providers must not overwrite each other)."""
    import json as _json
    with db.tx() as c:
        r = c.execute("SELECT value FROM kv WHERE key='ai_pause'").fetchone()
        try:
            d = _json.loads(r["value"]) if r else {}
        except Exception:
            d = {}
        mutate(d)
        c.execute("INSERT INTO kv(key,value,updated) VALUES('ai_pause',?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated",
                  (_json.dumps(d), time.time()))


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
    if provider == "openai" and any(k in t for k in ("insufficient_quota", "no credits", "billing", "exceeded your current quota")):
        kind, until = "credits", now + CREDITS_COOLDOWN_S
    elif "per day" in t or "daily" in t or "requests per day" in t or (ra and ra >= 3600):
        kind, until = "daily", (now + ra + 30) if ra else next_reset(now) + 60
    elif ra:
        kind, until = "rate", now + ra + 2
    else:
        kind, until = "rate", now + RATE_COOLDOWN_S
    return set_pause(provider, until, kind, (text or "")[:200])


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
    from . import providers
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
                    "window": "per day, resets 00:00 Pacific time" if pid == "gemini" else "billing credits (no daily window)"})
    from . import settings as _st
    ai = _st.ai_settings()
    routed = {ai["primary"]} | (set(PROVIDERS) if ai["fallback"] else set())  # only providers the router may actually use
    for p in out:
        p["routed"] = p["id"] in routed
    usable = [p for p in out if p["routed"] and p["configured"] and not p["paused"]]
    cfg = [p for p in out if p["routed"] and p["configured"]]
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
