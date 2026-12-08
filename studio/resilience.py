"""Resilience primitives for AI providers: key hygiene, jittered exponential backoff and a persisted circuit breaker.

Nothing here returns, logs or stores a secret value. Credentials are identified by a short one-way fingerprint so a breaker opened for a
rejected key closes automatically once the operator installs a different key; a breaker opened for a missing model closes when the
configured model id changes.
"""
import hashlib
import random
import threading
import time

from . import db

AUTH_COOLDOWN_S = 6 * 3600     # 401/403: the key is wrong; do not retest until the key changes (or this long passes)
MODEL_COOLDOWN_S = 3600        # 404: the configured model id does not exist for this account
TRANSIENT_THRESHOLD = 3        # consecutive server/network/timeout failures before the breaker opens
TRANSIENT_BASE_S = 60
TRANSIENT_CAP_S = 900
BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 30.0
TRANSIENT_KINDS = ("server", "network", "timeout")

_lock = threading.Lock()
_PLACEHOLDERS = ("your_api_key", "your-api-key", "changeme", "change_me", "xxxx", "<key>", "replace_me", "paste_here", "example")


def sleep(seconds: float):  # single seam so tests never really sleep
    time.sleep(seconds)


def backoff_delay(attempt: int, retry_after: float | None = None, base: float = BACKOFF_BASE_S, cap: float = BACKOFF_CAP_S, rng=random.random) -> float:
    """Full-jitter exponential backoff bounded by ``cap``; a server Retry-After acts as a floor (also bounded by ``cap``)."""
    jittered = rng() * min(cap, base * (2 ** max(0, attempt)))
    floor = float(retry_after) if retry_after and retry_after > 0 else 0.0
    return min(cap, max(jittered, floor))


def clean_secret(value: str) -> str:
    """Strip whitespace/newlines and one pair of wrapping quotes that often sneak into dashboard-pasted env values."""
    v = (value or "").strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1].strip()
    return v


def fingerprint(value: str) -> str:
    v = clean_secret(value)
    return hashlib.sha256(v.encode("utf-8")).hexdigest()[:10] if v else ""


def _var_state(raw) -> dict:
    if raw is None:
        return {"state": "missing", "issues": []}
    v = clean_secret(raw)
    if not v:
        return {"state": "empty", "issues": ["variable is set but blank"]}
    issues = []
    if raw != raw.strip():
        issues.append("had leading/trailing whitespace (ignored)")
    if raw.strip() != v:
        issues.append("was wrapped in quotes (ignored)")
    bad = False
    if any(c.isspace() for c in v):
        issues.append("contains internal whitespace")
        bad = True
    if any(p in v.lower() for p in _PLACEHOLDERS):
        issues.append("looks like a placeholder")
        bad = True
    if len(v) < 8:
        issues.append("unusually short")
        bad = True
    return {"state": "malformed" if bad else "present", "issues": issues}


def key_status(env_names, environ=None) -> dict:
    """Masked, value-free assessment of one provider's variables: names and states only (never values or lengths)."""
    import os
    env = environ if environ is not None else os.environ
    variables = {n: _var_state(env.get(n)) for n in env_names}
    states = [v["state"] for v in variables.values()]
    for s in ("missing", "empty", "malformed"):
        if s in states:
            return {"state": s, "variables": variables}
    return {"state": "present", "variables": variables}


# ------------------------------------------------------------------ circuit breaker (persisted so it survives restarts)
def _all() -> dict:
    return db.kv_get("ai_circuit", {}) or {}


def _save(d: dict):
    db.kv_set("ai_circuit", d)


def reset():
    with _lock:
        _save({})


def state(provider: str, key_fp: str = "", model: str = "") -> dict | None:
    """The open-circuit record, or None when requests may be sent."""
    with _lock:
        e = _all().get(provider)
    if not e or e.get("until", 0) <= time.time():
        return None
    if e["kind"] == "auth" and key_fp and e.get("key_fp") and e["key_fp"] != key_fp:
        return None  # the operator replaced the key
    if e["kind"] == "model_missing" and model and e.get("model") and e["model"] != model:
        return None  # the operator picked another model id
    if e["kind"] in TRANSIENT_KINDS and model and e.get("model") and e["model"] != model:
        return None  # a transient outage on one model must not block trying a different model
    return e


def allow(provider: str, key_fp: str = "", model: str = "") -> bool:
    return state(provider, key_fp, model) is None


def _open(d: dict, provider: str, kind: str, seconds: float, key_fp: str, model: str, detail: str) -> dict:
    prev = d.get(provider, {})
    d[provider] = {"kind": kind, "until": time.time() + seconds, "key_fp": key_fp, "model": model, "reason": (detail or "")[:200],
                   "trips": int(prev.get("trips", 0)) + 1, "failures": 0, "at": time.time()}
    return d[provider]


def record_success(provider: str):
    with _lock:
        d = _all()
        if provider in d:
            del d[provider]
            _save(d)


def record_failure(provider: str, kind: str, status: int = 0, key_fp: str = "", model: str = "", detail: str = "") -> dict | None:
    """Update breaker state after a failed request. Returns the open record when this failure opened the circuit."""
    if kind not in ("auth", "model_missing") and kind not in TRANSIENT_KINDS:
        return None  # quota has its own pause; bad_request is request-specific
    with _lock:
        d = _all()
        if kind == "auth":
            opened = _open(d, provider, "auth", AUTH_COOLDOWN_S, key_fp, "", detail or f"HTTP {status}")
        elif kind == "model_missing":
            opened = _open(d, provider, "model_missing", MODEL_COOLDOWN_S, "", model, detail or "model not found")
        else:
            e = d.setdefault(provider, {"kind": kind, "until": 0, "failures": 0, "trips": 0})
            if e.get("until", 0) <= time.time() and e.get("kind") != kind:
                e["kind"] = kind
            e["failures"] = int(e.get("failures", 0)) + 1
            e["reason"] = (detail or "")[:200]
            opened = None
            if e["failures"] >= TRANSIENT_THRESHOLD:
                secs = min(TRANSIENT_CAP_S, TRANSIENT_BASE_S * (2 ** int(e.get("trips", 0))))
                opened = _open(d, provider, kind, secs, "", model, detail)
        _save(d)
        return opened


def snapshot() -> dict:
    now = time.time()
    return {p: {"kind": e["kind"], "open_for_s": max(0, round(e.get("until", 0) - now)), "reason": e.get("reason", ""), "trips": e.get("trips", 0)}
            for p, e in _all().items() if e.get("until", 0) > now}
