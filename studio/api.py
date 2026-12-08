"""aiohttp HTTP API + static SPA for NEXORA Studio. Contract: studio/API.md.

Mounted into the existing bot web app (see ``mount``), so the Telegram webhook and /health keep working unchanged.
Security: server-side sessions (HttpOnly, SameSite=Strict cookie), CSRF header on every write, role check (viewer = read-only),
per-IP rate limits, strict upload validation, security headers, and no secret ever leaves the server.
"""
import re
import asyncio
import hmac
import json
import os
import secrets
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from aiohttp import web

from .base import research as research_mod, state as legacy_state
from . import assets as assets_mod, core, db, editing, edit_package, kaggle_render, notifier, object_storage, pipeline, providers, publisher, quota, security, settings, store, voice, worker, video_recap

STATIC = Path(__file__).parent / "static"

def _video_upload_lock(project_id: int):
    return video_recap.project_upload_lock(project_id)

PUBLIC = {"/auth/login", "/auth/session", "/health"}
routes = web.RouteTableDef()
_source_cache: dict[str, tuple[float, dict]] = {}


class ApiError(Exception):
    def __init__(self, status, msg, code="error", headers=None, details=None):
        super().__init__(msg)
        self.status, self.msg, self.code, self.headers = status, msg, code, headers or {}
        self.details = details or {}


def jr(data, status=200, **kw):
    return web.json_response(data, status=status, dumps=lambda d: json.dumps(d, ensure_ascii=False, default=str), **kw)


def ip_of(req) -> str:
    xf = req.headers.get("X-Forwarded-For", "")
    return (xf.split(",")[0].strip() if xf else req.remote) or "?"


async def body(req) -> dict:
    try:
        d = await req.json()
    except Exception:
        raise ApiError(400, "Request body must be valid JSON", "bad_json")
    if not isinstance(d, dict):
        raise ApiError(400, "Request body must be a JSON object", "bad_json")
    return d


def need_confirm(req):
    if req.query.get("confirm") != "1":
        raise ApiError(400, "Confirmation required: add ?confirm=1", "confirm_required")


def pid_of(req) -> int:
    try:
        pid = int(req.match_info["id"])
    except ValueError:
        raise ApiError(404, "Not found", "not_found")
    if not store.get_row(pid):
        raise ApiError(404, "Project not found", "not_found")
    return pid


def limit(req, key, n, window=60):
    ok, retry = security.limiter.hit(f"{key}:{ip_of(req)}", n, window)
    if not ok:
        raise ApiError(429, "Too many requests", "rate_limited", {"Retry-After": str(retry)})


async def th(fn, *a, **kw):
    return await asyncio.to_thread(fn, *a, **kw)


# ------------------------------------------------------------------------------------------------ middleware
@web.middleware
async def guard(req: web.Request, handler):
    path = req.path[len("/api"):] if req.path.startswith("/api") else req.path
    try:
        limit(req, "api", 600)
        sid = req.cookies.get(security.COOKIE)
        sess = await th(security.get_session, sid) if sid else None
        req["session"], req["sid"] = sess, sid  # noqa
        if path not in PUBLIC and not path.startswith("/internal/"):
            if not sess:
                raise ApiError(401, "Login required", "unauthenticated")
            if req.method not in ("GET", "HEAD"):
                if not security.csrf_ok(sess, req.headers.get("X-CSRF-Token")):
                    raise ApiError(403, "Invalid or missing CSRF token", "csrf")
                if sess["role"] != "admin":
                    raise ApiError(403, "Read-only account", "read_only")
        return await handler(req)
    except ApiError as e:
        return jr({"error": e.msg, "code": e.code, **(e.details if isinstance(e.details, dict) else {})}, e.status, headers=e.headers)
    except web.HTTPException as e:
        if e.status >= 400:
            return jr({"error": e.reason, "code": "http_" + str(e.status)}, e.status)
        raise
    except KeyError as e:
        return jr({"error": "Not found", "code": "not_found"}, 404)
    except ValueError as e:
        return jr({"error": str(e), "code": "invalid"}, 400)
    except LookupError as e:
        return jr({"error": str(e) if str(e) != "not_configured" else "Not configured on the server", "code": "not_configured"}, 409)
    except providers.ProviderError as e:
        return jr({"error": str(e), "code": e.kind}, 502)
    except Exception:
        core.log.exception("unhandled API error on %s %s", req.method, req.path)
        return jr({"error": "Internal server error", "code": "internal"}, 500)


@web.middleware
async def headers_mw(req, handler):
    resp = await handler(req)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    resp.headers.setdefault("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                            "font-src https://fonts.gstatic.com; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'")
    if req.headers.get("X-Forwarded-Proto") == "https" or req.secure:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=15552000")
    if req.path.startswith("/api"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


# ------------------------------------------------------------------------------------------------ auth
@routes.get("/health")
async def health(req):
    return jr({"ok": True, "version": core.VERSION})


@routes.get("/auth/session")
async def auth_session(req):
    s = req["session"]
    return jr({"configured": security.configured(), "authenticated": bool(s), "role": s["role"] if s else None, "csrf": s["csrf"] if s else None})


@routes.post("/auth/login")
async def auth_login(req):
    ip = ip_of(req)
    wait = security.login_blocked(ip)
    if wait:
        raise ApiError(429, "Too many failed logins", "rate_limited", {"Retry-After": str(wait)})
    if not security.configured():
        raise ApiError(503, "Server has no NEXORA_ADMIN_PASSWORD configured (min 12 characters)", "not_configured")
    role = security.check_password((await body(req)).get("password", ""))
    if not role:
        security.login_failed(ip)
        await th(db.audit, "anonymous", "login_failed", ip)
        await asyncio.sleep(0.4)
        raise ApiError(401, "Incorrect password", "bad_credentials")
    security.login_succeeded(ip)
    sid, csrf = await th(security.create_session, role, ip)
    await th(db.audit, role, "login", ip)
    r = jr({"role": role, "csrf": csrf})
    r.set_cookie(security.COOKIE, sid, max_age=security.SESSION_TTL, httponly=True, samesite="Strict", path="/",
                 secure=req.secure or req.headers.get("X-Forwarded-Proto") == "https")
    return r


@routes.post("/auth/logout")
async def auth_logout(req):
    await th(security.destroy_session, req.get("sid"))
    r = jr({"ok": True})
    r.del_cookie(security.COOKIE, path="/")
    return r


# ------------------------------------------------------------------------------------------------ dashboard / system
def _recent_videos(n=6):
    rows = db.query("""SELECT f.id file_id, f.project_id, f.size, f.duration, f.created, p.title, p.platform FROM project_files f
                       JOIN projects p ON p.id=f.project_id WHERE f.kind='video' ORDER BY f.created DESC LIMIT ?""", (n,))
    return [{"project_id": r["project_id"], "title": r["title"], "platform": r["platform"], "file_id": r["file_id"], "size": r["size"], "duration": r["duration"], "created": r["created"]} for r in rows]


def automation_view() -> dict:
    a = settings.automation()
    today = core.bkk_date()
    projects, _ = store.list_projects(date=today, limit=20)
    hist = {}
    for p in db.query("SELECT id,platform,title,status,date FROM projects WHERE origin='auto' ORDER BY date DESC, id DESC LIMIT 120"):
        hist.setdefault(p["date"], []).append({"platform": p["platform"], "title": p["title"], "status": p["status"], "project_id": p["id"]})
    history = []
    for d, ps in list(hist.items())[:14]:
        sts = {p["status"] for p in ps}
        done = {"ready_to_publish", "published", "completed"}
        status = "running" if sts & {"draft", "queued", "running", "paused"} else "completed" if sts <= done else "failed" if sts <= {"failed", "cancelled"} else "partial"
        history.append({"date": d, "status": status, "projects": ps})
    return {"state": a["state"], "schedule": a["schedule"], "tz": core.TZ_NAME, "next_run": core.next_run_after(a["schedule"]) if a["state"] == "running" else None, "last_run_date": a.get("last_run_date"), "publish_mode": a["publish_mode"],
            "platforms": a["platforms"], "retry": a["retry"], "storage": a["storage"], "today": {"date": today, "picks": store.picks_for(today), "projects": projects},
            "workers": worker.engine.status(), "history": history}


@routes.get("/dashboard")
async def dashboard(req):
    def build():
        tg = notifier.info()
        a = automation_view()
        projects, _ = store.list_projects(limit=6)
        running = [store.job_with_title(r["id"]) for r in db.query("SELECT id FROM jobs WHERE status='running' ORDER BY id")]
        return {"now": time.time(), "tz": core.TZ_NAME,
                "backend": {"ok": True, "version": core.VERSION, "uptime_s": round(time.time() - core.STARTED, 1), "studio_workers": worker.engine.status()["running"], "db_schema": db.schema_version()},
                "telegram": {k: tg[k] for k in ("configured", "connected", "bot_username", "webhook_url", "pending_updates", "error", "chat_configured")},
                "providers": providers.overview()["providers"], "quota": quota.overview(), "ai_history": providers.history(15), "render_backend": kaggle_render.status(),
                "automation": {"state": a["state"], "schedule": a["schedule"], "next_run": a["next_run"], "last_run_date": a["last_run_date"], "today": {"date": a["today"]["date"], "picks": a["today"]["picks"]}},
                "jobs": store.job_counts(), "recent_projects": projects, "recent_videos": _recent_videos(), "recent_errors": store.recent_errors(8), "running_jobs": running,
                "alerts": store.alerts(), "resources": core.resources_brief()}
    return jr(await th(build))


@routes.get("/system")
async def system(req):
    return jr(await th(core.system_info))


@routes.post("/internal/tick")
async def internal_tick(req):
    tok = os.getenv("NEXORA_CRON_TOKEN", "")
    if len(tok) < 16 or not hmac.compare_digest(req.headers.get("X-NEXORA-Cron-Token", ""), tok):
        raise ApiError(403, "Invalid cron token", "forbidden")
    # GitHub Actions can safely re-enable draft-only automation after a Render restart.
    # This is opt-in via a Render environment flag; ordinary ticks never change a user's stopped state.
    auto_start = os.getenv("NEXORA_CRON_AUTO_START", "").strip().lower() in ("1", "true", "yes", "on")
    if auto_start and settings.automation()["state"] != "running":
        await th(worker.set_automation_state, "running")
    await th(worker.engine.tick)
    return jr({"ok": True, "automation": settings.automation()["state"], "auto_start_enabled": auto_start, "workers": worker.engine.status()})


# ------------------------------------------------------------------------------------------------ research
def _cache_source(src: dict) -> str:
    now = time.time()
    for k in [k for k, (t, _) in _source_cache.items() if now - t > 3600]:
        _source_cache.pop(k, None)
    if len(_source_cache) > 50:
        _source_cache.pop(min(_source_cache, key=lambda k: _source_cache[k][0]), None)
    sid = secrets.token_urlsafe(12)
    _source_cache[sid] = (now, src)
    return sid


def catalog_search(q: str, category: str) -> list[dict]:
    out = []
    errors = []
    try:
        gq = 'query($s:String){Page(perPage:10){media(type:ANIME,search:$s,isAdult:false){title{romaji english native} startDate{year} countryOfOrigin format genres siteUrl}}}'
        for m in research_mod.get("https://graphql.anilist.co", json_body={"query": gq, "variables": {"s": q}})["data"]["Page"]["media"]:
            cat = "Donghua" if m["countryOfOrigin"] == "CN" else "Anime"
            out.append({"title": m["title"]["english"] or m["title"]["romaji"], "original_title": m["title"]["native"] or m["title"]["romaji"], "year": (m["startDate"] or {}).get("year"),
                        "country": m["countryOfOrigin"], "category": cat, "genres": m["genres"], "kind": m["format"], "catalog": "AniList", "url": m["siteUrl"], "source_urls": [m["siteUrl"]]})
    except Exception as e:
        errors.append(f"AniList: {str(e)[:100]}")
    from .base import config
    if config.TMDB_ENABLED:
        try:
            for r in research_mod.tmdb("/search/multi", query=q)["results"][:10]:
                if r.get("media_type") not in ("movie", "tv"):
                    continue
                c = research_mod._tm(r, r["media_type"], "film" if r["media_type"] == "movie" else "TV series")
                anim = 16 in (c["genres"] or [])
                cat = category if category in ("Cartoon", "3D Animation") and anim else ("Cartoon" if anim else "International Movies")
                out.append({"title": c["title"], "original_title": c["alt"] or c["title"], "year": c["year"], "country": c["country"], "category": cat, "genres": ["Animation"] if anim else [],
                            "kind": c["kind"], "catalog": "TMDB", "url": c["url"], "source_urls": [c["url"]]})
        except Exception as e:
            errors.append(f"TMDB: {str(e)[:100]}")
    else:
        errors.append("TMDB_API_READ_ACCESS_TOKEN (or TMDB_API_KEY) is not configured (movies/cartoons/3D need it)")
    try:  # key-less live-action series catalog
        for r in research_mod.get("https://api.tvmaze.com/search/shows", params={"q": q})[:6]:
            c = research_mod._tvmaze_item(r["show"])
            if "Anime" in c["genres"] or (r["show"].get("language") or "").lower() in research_mod.INDIA_NAMES:
                continue
            out.append({"title": c["title"], "original_title": c["title"], "year": c["year"], "country": c["country"], "category": "Drama" if "Drama" in c["genres"] else "TV Series",
                        "genres": c["genres"], "kind": "tv", "catalog": "TVmaze", "url": c["url"], "source_urls": [c["url"]]})
    except Exception as e:
        errors.append(f"TVmaze: {str(e)[:100]}")
    real = [e for e in errors if "not configured" not in e]
    if not out and real:
        raise RuntimeError("; ".join(real))
    for r in out:
        r["excluded"] = str(r["country"]) in pipeline.INDIA
        r["exclusion_reason"] = "Indian titles are excluded" if r["excluded"] else None
    if category in core.CATEGORIES:
        out = [r for r in out if r["category"] == category or (category == "3D Animation" and r["category"] == "Cartoon" and r["catalog"] == "TMDB")]
    return out


@routes.get("/research/search")
async def r_search(req):
    limit(req, "research", 30)
    q = req.query.get("q", "").strip()
    if not (2 <= len(q) <= 120):
        raise ApiError(400, "Search text must be 2-120 characters", "invalid")
    cat = req.query.get("category", "")
    try:
        results = await th(catalog_search, q, cat)
    except RuntimeError as e:
        raise ApiError(502, f"Catalog lookup failed: {e}", "upstream")
    return jr({"results": results})


@routes.post("/research/verify")
async def r_verify(req):
    limit(req, "research", 30)
    d = await body(req)
    title, platform = str(d.get("title", "")).strip(), d.get("platform", "youtube")
    if not title or len(title) > 200 or platform not in core.PLATFORMS:
        raise ApiError(400, "title and a valid platform are required", "invalid")

    def work():
        try:
            src = research_mod.resolve_title(title, platform)
        except Exception as e:
            return {"verified": False, "status": "not_found", "title": title, "original_title": title, "year": d.get("year"), "country": None, "category": d.get("category"), "genres": [],
                    "wiki_url": None, "plot_chars": 0, "sources": [], "views_30d": 0, "checks": [{"name": "title found in catalogs + Wikipedia", "ok": False, "detail": str(e)[:200]}], "source_id": ""}
        if d.get("category") in core.CATEGORIES:
            src["category"] = d["category"]
        v = pipeline.source_view(src, platform)
        if v["verified"]:
            src["source_refs"] = v["sources"]
            v["source_id"] = _cache_source(src)
        return v
    return jr(await th(work))


def _auto_discover_project(platform: str) -> dict:
    """Find a verified non-Indian title and an explicitly reusable full video, then queue its recap.

    Only exact-title source videos with an explicitly allowlisted, verified license are downloaded. Other links remain discovery-only. DRM, paywalls, login walls and access-control bypass are never used.
    """
    used = legacy_state.used_titles() | {legacy_state.norm(r["title"]) for r in db.query("SELECT title FROM projects")}
    from licensed_source_router import discover_and_download_public_source

    failures = []
    discovery_leads = []
    attempted = 0
    for category in core.CATEGORIES:
        try:
            candidates = research_mod.candidates(category)
            candidates = sorted(candidates, key=lambda item: -(item.get("popularity") or 0))
        except Exception as exc:
            failures.append(f"{category}: catalog unavailable ({type(exc).__name__})")
            continue
        for candidate in candidates:
            title = " ".join(str(candidate.get("title") or "").split())
            if not title or legacy_state.norm(title) in used:
                continue
            country = str(candidate.get("country") or "").strip()
            language = str(candidate.get("language") or "").strip().lower()
            if not country or country.upper() in pipeline.INDIA or country.casefold() == "india" or language in pipeline.INDIA or language in {"hindi", "tamil", "telugu", "malayalam", "kannada", "bengali", "marathi", "punjabi", "urdu", "gujarati"}:
                continue
            attempted += 1
            if attempted > 30:
                break
            try:
                verified = research_mod.verify(candidate, platform)
            except Exception as exc:
                failures.append(f"{title}: title verification failed ({type(exc).__name__})")
                continue
            if not verified:
                continue
            verified["category"] = category
            try:
                with tempfile.TemporaryDirectory(prefix="nexora-auto-source-") as temp_dir:
                    source_path, source_meta, provider = discover_and_download_public_source(
                        title, temp_dir, alternate_titles=[verified.get("alt"), verified.get("wiki_title")]
                    )
                    source_path = Path(source_path)
                    if not source_path.is_file() or source_path.stat().st_size > video_recap.MAX_SOURCE_BYTES:
                        raise ValueError(f"licensed source exceeds the {video_recap.source_limit_mb()} MB source-video limit")
                    if source_path.suffix.lower() not in {".mp4", ".webm", ".mov", ".avi", ".mpg"}:
                        raise ValueError("licensed source container is not supported")
                    # Do not reject a valid short source because it cannot meet the
                    # platform's preferred target. Export the actual available duration.
                    probe = video_recap.probe(source_path)
                    project = store.create_project(
                        platform, verified["title"], category=category, year=verified.get("year"),
                        country=str(verified.get("country") or country), origin="auto", research=verified,
                    )
                    pid = project["id"]
                    project_dir = store.project_path(pid)
                    final_path = project_dir / ("source_video" + source_path.suffix.lower())
                    shutil.copyfile(source_path, final_path)
                    attribution = str(source_meta.get("attribution") or source_meta.get("artist") or "").strip()
                    attribution = re.sub(r"<[^>]*>", " ", attribution)
                    attribution = " ".join(attribution.split())[:300]
                    source_url = str(source_meta.get("source_page") or "").strip()[:500]
                    record = {
                        "path": str(final_path), "filename": source_path.name, "title": verified["title"],
                        "license": str(source_meta.get("license") or "Unverified license")[:120],
                        "attribution": attribution, "source_url": source_url,
                        "attribution_required": str(source_meta.get("license") or "").upper().startswith("CC BY"),
                        "license_url": str(source_meta.get("license_url") or source_meta.get("license_uri") or ""),
                        "license_verified": source_meta.get("license_verified") is True,
                        "download_enabled": source_meta.get("download_enabled") is True,
                        "rights_declaration": False, "rights_basis": "verified_license_operator_attribution_review",
                        "license_metadata_verified": source_meta.get("license_verified") is True,
                        "rights_verified": False,
                        "source_provider": provider, **probe,
                    }
                    store.write_json_file(pid, "source_video", "source_video.json", record, probe["duration"])
                    store.save_file(pid, "source_video_media", final_path, probe["duration"])
                    job = worker.enqueue_from_stage(pid, "research", trigger="auto_discovery")
                    return {"project": store.get_project(pid), "job": store.job_to_api(job),
                            "source": {"provider": provider, "license": record["license"], "attribution": attribution,
                                       "source_url": source_url, "duration": probe["duration"]}}
            except Exception as exc:
                leads = getattr(exc, "discovery_results", []) or []
                for lead in leads:
                    item = {**lead, "matched_title": title}
                    if item.get("url") and item["url"] not in {x.get("url") for x in discovery_leads}:
                        discovery_leads.append(item)
                failures.append(f"{title}: no reusable licensed video")
                continue
        if attempted > 30:
            break
    detail = "; ".join(failures[-5:])
    raise ApiError(404, "No directly downloadable public full video was found. Review the listed public source leads manually.", "licensed_source_unavailable", details={"attempted_titles": attempted, "discovery_results": discovery_leads[:20], "failure_summary": detail})


@routes.post("/research/auto-discover")
async def r_auto_discover(req):
    # Discovery scans up to 30 titles; allow a few retries without an hour-long lockout.
    limit(req, "auto_discover", 5, 600)
    d = await body(req)
    platform = str(d.get("platform") or "youtube").lower()
    if platform not in core.PLATFORMS:
        raise ApiError(400, "platform must be youtube, facebook or tiktok", "invalid")
    try:
        result = await th(_auto_discover_project, platform)
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(502, f"Automatic licensed-source discovery failed ({type(exc).__name__})", "auto_discovery_failed")
    await th(db.audit, req["session"]["role"], "auto_discovery_start", f"{result['project']['id']} {result['project']['title']}")
    return jr({"ok": True, **result}, 201)


@routes.get("/research/trends")
async def r_trends(req):
    limit(req, "research", 30)
    cat = req.query.get("category", "Anime")
    if cat not in core.CATEGORIES:
        raise ApiError(400, "Unknown category", "invalid")

    def work():
        used = legacy_state.used_titles() | {legacy_state.norm(r["title"]) for r in db.query("SELECT title FROM projects")}
        items = []
        for c in sorted(research_mod.candidates(cat), key=lambda x: -(x.get("popularity") or 0))[:20]:
            if str(c.get("country")) in pipeline.INDIA:
                continue
            items.append({"title": c["title"], "year": c.get("year"), "country": c.get("country"), "popularity": c.get("popularity"), "catalog": c.get("catalog"), "url": c.get("url"),
                          "used_before": legacy_state.norm(c["title"]) in used})
        return items
    try:
        items = await th(work)
    except Exception as e:
        raise ApiError(502, f"Trend sources unavailable: {str(e)[:160]}", "upstream")
    return jr({"category": cat, "items": items, "fetched_at": time.time()})


@routes.get("/research/today")
async def r_today(req):
    today = core.bkk_date()
    picks = await th(store.picks_for, today)
    return jr({"date": today, "picks": picks, "distinct": len({p["title"] for p in picks}) == len(picks) and len({p["category"] for p in picks}) == len(picks)})


# ------------------------------------------------------------------------------------------------ projects
def project_detail(pid: int) -> dict:
    return {"project": store.get_project(pid), "jobs": store.list_jobs(project_id=pid, limit=100), "assets": assets_mod.list_assets(pid), "logs": store.project_logs(pid),
            "source": store.read_json_file(pid, "source")}


@routes.get("/projects")
async def p_list(req):
    q = req.query
    items, total = await th(store.list_projects, q.get("platform"), q.get("date"), q.get("status"), q.get("limit", 50))
    return jr({"projects": items, "total": total})


@routes.post("/projects")
async def p_create(req):
    d = await body(req)
    platform, title = d.get("platform"), d.get("title", "")
    research = None
    if d.get("source_id"):
        ent = _source_cache.get(str(d["source_id"]))
        if not ent:
            raise ApiError(400, "source_id expired; verify the title again", "invalid")
        research = ent[1]
        title = research.get("title") or title
    p = await th(store.create_project, platform, title, category=d.get("category") or (research or {}).get("category", ""), year=(research or {}).get("year"),
                 country=str(d.get("country") or (research or {}).get("country") or "")[:80], origin="manual", config=d.get("config") or {}, research=research)
    if d.get("autostart"):
        await th(store.enqueue, p["id"], p["platform"], "research", trigger="manual")
        p = store.get_project(p["id"])
    await th(db.audit, req["session"]["role"], "project_create", f"{p['id']} {p['title']}")
    return jr(p, 201)


@routes.get("/projects/{id}")
async def p_get(req):
    return jr(await th(project_detail, pid_of(req)))


@routes.delete("/projects/{id}")
async def p_delete(req):
    need_confirm(req)
    pid = pid_of(req)
    if db.one("SELECT 1 FROM jobs WHERE project_id=? AND status='running'", (pid,)):
        raise ApiError(409, "A job is running for this project; cancel it first", "busy")
    n = await th(store.delete_project, pid)
    await th(db.audit, "admin", "project_delete", str(pid))
    return jr({"ok": True, "deleted_files": n})


@routes.post("/projects/{id}/run")
async def p_run(req):
    pid = pid_of(req)
    lock = _video_upload_lock(pid)
    if not lock.acquire(blocking=False):
        raise ApiError(409, "A source video upload is in progress; retry after it finishes", "video_upload_busy")
    try:
        d = await body(req) if req.can_read_body else {}
        job = await th(worker.enqueue_from_stage, pid, d.get("from_stage") or "research", "manual", bool(d.get("force")))
    finally:
        lock.release()
    return jr({"ok": True, "job": store.job_to_api(job)})


@routes.post("/projects/{id}/cancel")
async def p_cancel(req):
    n = await th(worker.cancel_project, pid_of(req))
    return jr({"ok": True, "cancelled_jobs": n})


# ---- script
def script_view(pid: int) -> dict:
    doc = pipeline.script_doc(pid)
    if not doc:
        raise ApiError(404, "No script yet", "no_script")
    src = store.research_of(pid) or {}
    srcs = src.get("source_refs") or []
    return {"sections": doc["sections"], "provider": doc.get("provider"), "verified": bool(src.get("wiki_url")), "sources": srcs, "stats": pipeline.script_stats(doc["sections"]), "edited": bool(doc.get("edited"))}


def invalidate_from(pid: int, stage: str):
    if db.one("SELECT 1 FROM jobs WHERE project_id=? AND status='running'", (pid,)):
        raise ApiError(409, "A job is running for this project; cancel it first", "busy")
    store.cancel_queued("project_id=?", (pid,))
    for st in core.STAGES[core.STAGES.index(stage):]:
        store.invalidate_kinds(pid, pipeline.STAGE_OUTPUTS.get(st, []))
    with db.tx() as c:
        c.execute("UPDATE projects SET run=run+1, status='draft', stage='', progress=0 WHERE id=?", (pid,))


@routes.get("/projects/{id}/script")
async def s_get(req):
    return jr(await th(script_view, pid_of(req)))


@routes.put("/projects/{id}/script")
async def s_put(req):
    pid = pid_of(req)
    sections = pipeline.validate_sections((await body(req)).get("sections"))
    old = pipeline.script_doc(pid) or {}

    def work():
        invalidate_from(pid, "voice")
        store.invalidate_kinds(pid, ["cues"])
        pipeline.save_script(pid, sections, provider=old.get("provider"), edited=True)
        return script_view(pid)
    return jr(await th(work))


@routes.post("/projects/{id}/script/regenerate")
async def s_regen(req):
    pid = pid_of(req)
    lock = _video_upload_lock(pid)
    if not lock.acquire(blocking=False):
        raise ApiError(409, "A source-video upload is in progress", "video_upload_busy")
    try:
        job = await th(worker.enqueue_from_stage, pid, "script", "manual", True)
    finally:
        lock.release()
    return jr({"ok": True, "job": store.job_to_api(job)})


# ---- subtitles
def subs_view(pid: int) -> dict:
    cd = pipeline.cues_doc(pid)
    if not cd:
        raise ApiError(404, "No narration/subtitle timing yet", "no_subtitles")
    mp3 = store.get_file_by_kind(pid, "audio_mp3")
    rep = {}
    for lang in ("en", "my"):
        p = store.file_path(pid, f"srt_{lang}")
        if p:
            try:
                v = pipeline.subs.validate_srt(p)
                rep[lang] = {"ok": v["ok"], "cues": v["cues"], "issues": v["issues"][:10]}
            except Exception as e:
                rep[lang] = {"ok": False, "cues": 0, "issues": [str(e)[:100]]}
    return {"cues": [{"i": i + 1, "start": c["start"], "end": c["end"], "my": c.get("my", ""), "en": c.get("en", "")} for i, c in enumerate(cd["cues"])], "duration": cd.get("duration"),
            "audio_url": f"/api/files/{mp3['id']}/download?inline=1" if mp3 else None, "srt": rep}


def save_cues(pid: int, cues: list):
    cd = pipeline.cues_doc(pid)
    if not cd:
        raise ApiError(404, "No narration timing yet", "no_subtitles")
    if not isinstance(cues, list) or not (1 <= len(cues) <= 5000):
        raise ValueError("cues must be a list of 1-5000 items")
    out, prev_end, dur = [], 0.0, float(cd.get("duration") or 0)
    for i, c in enumerate(cues, 1):
        try:
            s, e = round(float(c["start"]), 3), round(float(c["end"]), 3)
        except Exception:
            raise ValueError(f"cue {i}: start/end must be numbers (seconds)")
        if s < 0 or e <= s:
            raise ValueError(f"cue {i}: end must be after start (and start ≥ 0)")
        if s < prev_end - 0.001:
            raise ValueError(f"cue {i}: overlaps the previous cue")
        if dur and e > dur + 1.0:
            raise ValueError(f"cue {i}: ends after the narration audio ({dur:.1f}s)")
        old = cd["cues"][i - 1] if i - 1 < len(cd["cues"]) else {}
        my, en = str(c.get("my", "")).strip()[:800], str(c.get("en", "")).strip()[:600]
        if not (my or en):
            raise ValueError(f"cue {i}: needs Burmese or English text")
        out.append({"start": s, "end": e, "my": my, "en": en, "sec": old.get("sec", out[-1]["sec"] if out else 0)})
        prev_end = e
    cd["cues"] = out
    cd["edited"] = True
    store.write_json_file(pid, "cues", "cues.json", cd)
    pipeline.write_srts(pid, out)
    for k in ("scenes", "video", "qc", "metadata"):  # derived from timing; must be rebuilt
        store.invalidate_kinds(pid, [k])
    store.update_project(pid, status="draft")


@routes.get("/projects/{id}/subtitles")
async def sub_get(req):
    return jr(await th(subs_view, pid_of(req)))


@routes.put("/projects/{id}/subtitles")
async def sub_put(req):
    pid = pid_of(req)
    cues = (await body(req)).get("cues")

    def work():
        save_cues(pid, cues)
        return subs_view(pid)
    return jr(await th(work))


@routes.post("/projects/{id}/subtitles/shift")
async def sub_shift(req):
    pid = pid_of(req)
    try:
        sec = float((await body(req)).get("seconds"))
    except Exception:
        raise ApiError(400, "seconds must be a number", "invalid")
    if abs(sec) > 30:
        raise ApiError(400, "seconds must be between -30 and 30", "invalid")

    def work():
        cd = pipeline.cues_doc(pid)
        if not cd:
            raise ApiError(404, "No timing yet", "no_subtitles")
        cues = [{**c, "start": max(0.0, c["start"] + sec), "end": max(0.01, c["end"] + sec)} for c in cd["cues"]]
        save_cues(pid, cues)
        return subs_view(pid)
    return jr(await th(work))


# ---- files / timeline / publish
@routes.get("/projects/{id}/files")
async def p_files(req):
    files = await th(store.list_files, pid_of(req))
    return jr({"files": files, "total_size": sum(f["size"] for f in files)})


@routes.get("/projects/{id}/timeline")
async def p_timeline(req):
    pid = pid_of(req)
    tl = await th(store.read_json_file, pid, "scenes")
    if not tl:
        return jr({"scenes": [], "total": 0, "has_scenes": False})
    titles = {a["id"]: a["title"] for a in assets_mod.list_assets(pid)}
    plan = await th(store.read_json_file, pid, "editing_plan", {})
    return jr({"scenes": [{"i": s["i"], "start": s["start"], "end": s["end"], "section": s["section"],
                           "asset_id": s.get("asset_id"), "asset_title": titles.get(s.get("asset_id")), "label": s.get("label", ""),
                           "motion": s.get("motion", "zoom_in"), "transition_in": s.get("transition_in", "fade"),
                           "transition_out": s.get("transition_out", "fade"), "fade": s.get("fade", 0.4),
                           "title_anim": s.get("title_anim", "none")}
                          for s in tl["scenes"]], "total": tl["total"], "has_scenes": True,
                "editing_plan": plan or {"platform": store.get_row(pid)["platform"], "total_s": tl["total"]}})


@routes.put("/projects/{id}/timeline")
async def p_timeline_update(req):
    pid = pid_of(req)
    data = await body(req)
    rows = data.get("scenes")
    if not isinstance(rows, list) or not rows or len(rows) > 5000:
        raise ApiError(400, "scenes must contain 1-5000 timeline edits", "invalid_timeline")
    if db.one("SELECT 1 FROM jobs WHERE project_id=? AND status IN ('queued','running')", (pid,)):
        raise ApiError(409, "Stop the active project job before editing its timeline", "project_busy")

    def work():
        tl = store.read_json_file(pid, "scenes")
        if not tl or not tl.get("scenes"):
            raise ApiError(404, "No generated timeline exists yet", "no_timeline")
        current = tl["scenes"]
        if len(rows) != len(current):
            raise ApiError(409, "Timeline scene count changed; reload before saving", "stale_timeline")
        allowed = {
            "motion": set(editing.MOTIONS),
            "transition_in": {"fade", "flash", "dip_black"},
            "transition_out": {"fade", "dip_black"},
            "title_anim": {"none", "slide_up"},
        }
        seen = set()
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("i"), int):
                raise ApiError(400, "Every scene edit needs an integer scene index", "invalid_timeline")
            idx = row["i"]
            if idx < 0 or idx >= len(current) or idx in seen:
                raise ApiError(400, "Scene indexes must be unique and in range", "invalid_timeline")
            seen.add(idx)
            scene = current[idx]
            for key, choices in allowed.items():
                if key in row:
                    value = row[key]
                    if value not in choices:
                        raise ApiError(400, f"Invalid {key} for scene {idx}", "invalid_timeline")
                    scene[key] = value
            if "fade" in row:
                try:
                    fade = float(row["fade"])
                except (TypeError, ValueError):
                    raise ApiError(400, "fade must be a number", "invalid_timeline")
                duration = max(0.01, float(scene["end"]) - float(scene["start"]))
                if not 0.05 <= fade <= min(1.5, duration / 2):
                    raise ApiError(400, "fade is outside the allowed scene duration", "invalid_timeline")
                scene["fade"] = round(fade, 3)
        if seen != set(range(len(current))):
            raise ApiError(400, "Every scene must be included in the timeline update", "invalid_timeline")
        store.write_json_file(pid, "scenes", "scenes.json", tl)
        store.write_json_file(pid, "editing_plan", "editing_plan.json",
                              editing.plan_doc(current, tl.get("total", current[-1]["end"]), store.get_row(pid)["platform"]))
        store.invalidate_kinds(pid, ["video", "qc", "metadata", "credits"])
        return {"ok": True, "scenes": len(current), "editing_plan": store.read_json_file(pid, "editing_plan", {})}
    return jr(await th(work))


@routes.get("/projects/{id}/edit-package")
async def p_edit_package(req):
    pid = pid_of(req)
    path = await th(edit_package.build, pid)
    response = web.FileResponse(path)
    response.headers["Content-Disposition"] = f'attachment; filename="{path.name}"'
    response.headers["Cache-Control"] = "no-store"
    return response


@routes.get("/projects/{id}/publish")
async def p_publish(req):
    pid = pid_of(req)
    d = await th(store.read_json_file, pid, "metadata")
    if not d:
        return jr({"mode": settings.effective_publish_mode(json.loads(store.get_row(pid)["config_json"]).get("publish_mode", "draft")), "status": "not_ready", "url": None, "detail": "The video has not reached the publish stage yet.", "metadata": None})
    return jr({k: d.get(k) for k in ("mode", "status", "url", "detail", "metadata")})


def _file_or_404(fid: int):
    f = store.get_file(fid)
    if not f or not f["path"]:
        raise ApiError(404, "File not found", "not_found")
    p = store.file_path(f["project_id"], f["kind"])
    if not p or not core.is_within(p, core.PROJECTS_DIR) or not p.exists():
        raise ApiError(404, "File not found", "not_found")
    return f, p


@routes.get("/files/{id}/download")
async def f_download(req):
    try:
        f, p = _file_or_404(int(req.match_info["id"]))
    except ValueError:
        raise ApiError(404, "Not found", "not_found")
    inline = req.query.get("inline") == "1" and f["kind"] in ("audio_mp3", "audio_wav", "video")
    r = web.FileResponse(p)
    r.headers["Content-Disposition"] = f'{"inline" if inline else "attachment"}; filename="{p.name}"'
    return r


@routes.delete("/files/{id}")
async def f_delete(req):
    need_confirm(req)
    f, _ = _file_or_404(int(req.match_info["id"]))
    if db.one("SELECT 1 FROM jobs WHERE project_id=? AND status='running'", (f["project_id"],)):
        raise ApiError(409, "A job is running for this project", "busy")
    await th(store.delete_file_row, f["id"])
    await th(db.audit, "admin", "file_delete", f"{f['id']} {f['kind']}")
    return jr({"ok": True})


# ------------------------------------------------------------------------------------------------ jobs / queues
@routes.get("/jobs")
async def j_list(req):
    q = req.query
    jobs = await th(store.list_jobs, q.get("status"), q.get("platform"), int(q["project_id"]) if q.get("project_id", "").isdigit() else None, q.get("limit", 50))
    return jr({"jobs": jobs, "counts": store.job_counts()})


def _jid(req):
    try:
        j = store.job_with_title(int(req.match_info["id"]))
    except ValueError:
        j = None
    if not j:
        raise ApiError(404, "Job not found", "not_found")
    return j


@routes.get("/jobs/{id}")
async def j_get(req):
    j = _jid(req)
    return jr({"job": j, "logs": await th(store.job_logs, j["id"])})


@routes.post("/jobs/{id}/retry")
async def j_retry(req):
    j = _jid(req)
    lock = _video_upload_lock(j["project_id"])
    if not lock.acquire(blocking=False):
        raise ApiError(409, "A source-video upload is in progress", "video_upload_busy")
    try:
        job = await th(worker.retry_job, j["id"])
    finally:
        lock.release()
    return jr({"ok": True, "job": job})


@routes.post("/jobs/{id}/cancel")
async def j_cancel(req):
    j = _jid(req)
    if not await th(worker.cancel_job, j["id"]):
        raise ApiError(409, "Only queued or running jobs can be cancelled", "invalid_state")
    return jr({"ok": True})


@routes.get("/queues")
async def queues(req):
    def work():
        out = {}
        for lane in (*core.PLATFORMS, "system"):
            c = {r["status"]: r["n"] for r in db.query("SELECT status, COUNT(*) n FROM jobs WHERE platform=? GROUP BY status", (lane,))}
            cur = db.one("SELECT id FROM jobs WHERE platform=? AND status='running' ORDER BY id LIMIT 1", (lane,))
            out[lane] = {"queued": c.get("queued", 0), "running": c.get("running", 0), "failed": c.get("failed", 0), "current": store.job_with_title(cur["id"]) if cur else None}
        rj = db.one("SELECT id FROM jobs WHERE status='running' AND stage='render' LIMIT 1")
        return {"queues": {k: v for k, v in out.items() if k in core.PLATFORMS}, "render_slot": {"busy": worker.render_slot.locked(), "job_id": rj["id"] if rj else None}}
    return jr(await th(work))


# ------------------------------------------------------------------------------------------------ platforms
@routes.get("/platforms")
async def pf_get(req):
    return jr({"platforms": await th(settings.platforms), "cta_defaults": {"youtube_url": settings.YOUTUBE_URL, "facebook_url": settings.FACEBOOK_URL}, "rules": settings.RULES})


@routes.get("/platforms/status")
async def pf_status(req):
    return jr({"platforms": {p: publisher.capability(p) for p in core.PLATFORMS}})


@routes.put("/platforms/{p}")
async def pf_put(req):
    p = req.match_info["p"]
    if p not in core.PLATFORMS:
        raise ApiError(404, "Unknown platform", "not_found")
    cfg = await th(settings.set_platform, p, await body(req))
    await th(db.audit, "admin", "platform_update", p)
    return jr(cfg)


# ------------------------------------------------------------------------------------------------ voice
@routes.get("/voice/presets")
async def v_presets(req):
    gpu = voice.clone_configured()
    return jr({"presets": settings.voice_presets(), "offline_fallback": {"available": voice.espeak_available(), "note": "Offline espeak-ng Burmese is used only when internet TTS is unreachable. It is robotic (low quality)."},
               "gpu": {"configured": gpu, "clone_supported": gpu, "note": voice.clone_status()["note"]}})


@routes.post("/voice/preview")
async def v_preview(req):
    limit(req, "tts", 20)
    d = await body(req)
    vs = settings.voice_settings()
    voice_key = settings.resolve_voice(d.get("voice") or vs["default_voice"])
    try:
        r = await th(voice.preview, d.get("text", ""), voice_key, vs["rate"], vs["pitch"], None)
    except voice.VoiceError as e:
        raise ApiError(502, str(e), "tts_unavailable")
    return jr({"ok": True, "engine": r["engine"], "quality": r["quality"], "duration": r["duration"], "audio_url": f"/api/voice/preview-audio/{r['id']}", "note": r["note"]})


@routes.get("/voice/preview-audio/{pid}")
async def v_preview_audio(req):
    pid = req.match_info["pid"]
    if not pid.isalnum() or len(pid) != 32:
        raise ApiError(404, "Not found", "not_found")
    p = core.PREVIEW_DIR / f"{pid}.mp3"
    if not p.exists():
        raise ApiError(404, "Preview expired", "not_found")
    return web.FileResponse(p, headers={"Content-Type": "audio/mpeg"})


@routes.get("/voice/profiles")
async def vp_list(req):
    from .base import voices

    def work():
        return {"profiles": [voice.profile_view(p) for p in voices.listing()], "clone": voice.clone_status()}
    return jr(await th(work))


async def _read_upload(req, field="file", max_bytes=security.MAX_UPLOAD_BYTES):
    if not (req.content_type or "").startswith("multipart/"):
        raise ApiError(400, "multipart/form-data required", "invalid")
    fields, data = {}, None
    reader = await req.multipart()
    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name == field:
            buf = bytearray()
            while True:
                chunk = await part.read_chunk(256 * 1024)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > max_bytes:
                    raise ApiError(413, f"File too large (max {max_bytes // 1024 // 1024} MB)", "too_large")
            data = bytes(buf)
        elif part.name:
            fields[part.name] = (await part.text())[:500]
    if not data:
        raise ApiError(400, "No file uploaded", "invalid")
    return fields, data


@routes.post("/voice/profiles")
async def vp_add(req):
    limit(req, "upload", 10)
    f, data = await _read_upload(req)
    name = security.safe_name(f.get("name", ""))
    if not name:
        raise ApiError(400, "Profile name is required (letters, digits, - and _)", "invalid")
    if f.get("consent") != "yes":
        raise ApiError(400, "You must confirm you have the right to use this voice (consent=yes)", "consent_required")
    ext = security.sniff_audio(data[:16])
    if not ext:
        raise ApiError(400, "Unsupported or corrupt audio. Use ogg, mp3, wav, m4a or flac.", "invalid_file")

    def work():
        from .base import voices
        tmp = core.work_dir(0) / f"upl_{secrets.token_hex(6)}.{ext}"
        tmp.write_bytes(data)
        try:
            dur = core.ffprobe_duration(tmp)
        finally:
            tmp.unlink(missing_ok=True)
        if not dur or dur < 1 or dur > 600:
            raise ValueError("Audio must be readable and between 1 second and 10 minutes long")
        voices.add(name, data, ext=ext, meta={"owner": "web", "consent": True})
        return voice.profile_view(voices.get_profile(name))
    p = await th(work)
    await th(db.audit, "admin", "voice_profile_add", name)
    return jr({"ok": True, "profile": p})


@routes.delete("/voice/profiles/{name}")
async def vp_del(req):
    need_confirm(req)
    from .base import voices
    name = security.safe_name(req.match_info["name"])
    try:
        await th(voices.delete, name)
    except RuntimeError:
        raise ApiError(404, "Profile not found", "not_found")
    await th(db.audit, "admin", "voice_profile_delete", name)
    return jr({"ok": True})


@routes.get("/voice/profile-audio/{name}")
async def vp_audio(req):
    from .base import voices
    try:
        p = Path((await th(voices.get_profile, security.safe_name(req.match_info["name"])))["sample_path"])
    except RuntimeError:
        raise ApiError(404, "Profile not found", "not_found")
    if not p.exists() or not core.is_within(p, voices.ROOT):
        raise ApiError(404, "Sample missing", "not_found")
    return web.FileResponse(p)


@routes.get("/voice/settings")
async def vs_get(req):
    return jr(await th(settings.voice_settings))


@routes.put("/voice/settings")
async def vs_put(req):
    return jr(await th(settings.update_voice_settings, await body(req)))



# ------------------------------------------------------------------------------------------------ source video (video-only recap input)
@routes.get("/projects/{id}/video-source")
async def p_video_source(req):
    pid = pid_of(req)
    from . import video_recap
    meta = await th(video_recap.source_for_project, pid)
    if not meta:
        return jr({"ready": False, "durable_storage": object_storage.configured(), "message": "Upload a source video to begin."})
    path = Path(meta.get("path", ""))
    analysis = await th(store.read_json_file, pid, "video_analysis")
    source_file = store.get_file_by_kind(pid, "source_video_media")
    download_url = f"/api/files/{source_file['id']}/download" if source_file else None
    return jr({"ready": bool(path.is_file() and core.is_within(path, core.DATA_DIR)),
               "download_url": download_url, "license_url": meta.get("license_url"),
               "license_verified": meta.get("license_verified") is True,
               "license_metadata_verified": meta.get("license_metadata_verified") is True,
               "source_provider": meta.get("source_provider"), "source_url": meta.get("source_url"),
               "title": meta.get("title"), "filename": meta.get("filename"), "duration": meta.get("duration"),
               "width": meta.get("width"), "height": meta.get("height"), "size": meta.get("size"),
               "license": meta.get("license"), "durable_storage": object_storage.configured(), "analysis_ready": bool(analysis), "recap_style": (analysis or {}).get("recap_style"), "scene_count": len((analysis or {}).get("frames", []))})


@routes.post("/projects/{id}/video-source")
async def p_video_source_upload(req):
    limit(req, "video_upload", 3, 3600)
    pid = pid_of(req)
    lock = _video_upload_lock(pid)
    if not lock.acquire(blocking=False):
        raise ApiError(409, "Another source-video upload or project start is already in progress", "video_upload_busy")
    temp = None
    try:
        if db.one("SELECT 1 FROM jobs WHERE project_id=? AND status IN ('queued','running')", (pid,)):
            raise ApiError(409, "A project job is already queued or running; wait before replacing its source video", "project_busy")
        if not (req.content_type or "").startswith("multipart/"):
            raise ApiError(400, "multipart/form-data required", "invalid")
        reader = await req.multipart()
        fields, target, size, header, file_mime, ext_hint = {}, None, 0, b"", "", ""
        project_dir = await th(store.project_path, pid)
        await asyncio.to_thread(project_dir.mkdir, parents=True, exist_ok=True)
        temp = project_dir / f"source_video.{uuid.uuid4().hex}.uploading"
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "file":
                original_name = Path(part.filename or "source-video").name
                filename = security.safe_name(original_name)
                ext_hint = Path(original_name).suffix.lower()
                file_mime = part.headers.get("Content-Type", "").lower()
                out = await asyncio.to_thread(temp.open, "wb")
                try:
                    while True:
                        chunk = await part.read_chunk(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > video_recap.MAX_SOURCE_BYTES:
                            raise ApiError(413, f"Video exceeds the {video_recap.source_limit_mb()} MB upload limit (NEXORA_MAX_SOURCE_BYTES)", "too_large")
                        if len(header) < 32:
                            header += chunk[:32 - len(header)]
                        await asyncio.to_thread(out.write, chunk)
                finally:
                    await asyncio.to_thread(out.close)
                target = filename
            elif part.name:
                fields[part.name] = (await part.text())[:500]
        if not target or not size:
            raise ApiError(400, "No video file uploaded", "invalid")
        # Manual uploads are accepted without a per-upload checkbox. Their rights
        # status remains unverified; this does not relax automatic-download policy.
        kind = security.sniff_video(header)
        if not kind:
            raise ApiError(400, "Unsupported video container. Use MP4, MOV, WebM, AVI or MPEG.", "invalid_video")
        ext = {"mp4": ("mov" if ext_hint == ".mov" else "mp4"), "webm-mkv": ("webm" if file_mime == "video/webm" or ext_hint == ".webm" else "mkv"), "avi": "avi", "mpeg": "mpg"}[kind]
        if ext == "mkv":
            raise ApiError(415, "MKV is not accepted by the full-video AI analyser. Convert it to MP4 or WebM first.", "unsupported_video_format")
        final_path = project_dir / f"source_video.{ext}"
        try:
            meta = await th(video_recap.probe, temp)
        except video_recap.VideoSourceError as exc:
            raise ApiError(422, str(exc), "invalid_video")
        if db.one("SELECT 1 FROM jobs WHERE project_id=? AND status IN ('queued','running')", (pid,)):
            raise ApiError(409, "A project job started during the upload; retry after it finishes", "project_busy")
        # Remove old media rows before replacing the local path (otherwise cleanup could delete the new upload).
        await th(store.invalidate_kinds, pid, ["video_analysis", "source_video_media", "script", "script_txt", "audio_mp3", "audio_wav", "cues",
                                                "srt_en", "srt_my", "scenes", "editing_plan", "video", "render_provenance", "qc", "metadata", "credits"])
        if final_path.exists():
            final_path.unlink()
        temp.replace(final_path)
        record = {"path": str(final_path), "filename": target, "title": str(fields.get("title") or target)[:160],
                  "license": "User-provided source (not independently verified)",
                  "attribution": str(fields.get("attribution", ""))[:300], "source_url": str(fields.get("source_url", ""))[:500],
                  "attribution_required": bool(fields.get("attribution")), "rights_declaration": False,
                  "rights_basis": "user_provided", "rights_verified": False,
                  "license_metadata_verified": False, **meta}
        await th(store.write_json_file, pid, "source_video", "source_video.json", record)
        await th(store.save_file, pid, "source_video_media", final_path, meta["duration"])
        await th(db.audit, "admin", "source_video_upload", f"project={pid}; size={size}; filename={target}")
        return jr({"ok": True, "video": {"filename": target, "duration": meta["duration"], "width": meta["width"],
                                           "height": meta["height"], "size": size, "durable_storage": object_storage.configured(), "message": "Source video saved. Run the recap to start AI scene analysis."}}, 201)
    finally:
        if temp is not None:
            await asyncio.to_thread(temp.unlink, missing_ok=True)
        lock.release()

# ------------------------------------------------------------------------------------------------ assets
@routes.get("/assets/policy")
async def as_policy(req):
    return jr({"allowed_licenses": [],
               "rules": ["Recap footage is video-only. Still images, posters and generated graphics are not accepted as scene media.",
                         "Manual source-video uploads are accepted without a checkbox and are recorded as user-provided, not independently verified.",
                         "NEXORA does not automatically approve or reject source rights. The operator must review and confirm rights before publication.",
                         "CC BY and CC BY-SA sources require attribution in the rendered video and publication credits.",
                         "The operator is responsible for reviewing and confirming rights before publication. NEXORA does not apply automated license-metadata gates."]})


@routes.get("/assets/search")
async def as_search(req):
    raise ApiError(410, "Still-image asset search is disabled for recap projects. Upload an authorised source video instead.", "video_only")
    limit(req, "assets", 30)
    q = req.query.get("q", "").strip()
    if not (2 <= len(q) <= 120):
        raise ApiError(400, "Search text must be 2-120 characters", "invalid")
    src = req.query.get("source", "all")
    if src not in ("commons", "openverse", "all"):
        raise ApiError(400, "source must be commons, openverse or all", "invalid")
    try:
        return jr({"results": await th(assets_mod.search, q, src)})
    except Exception as e:
        raise ApiError(502, f"Asset search failed: {str(e)[:160]}", "upstream")


@routes.post("/projects/{id}/assets")
async def as_add(req):
    raise ApiError(410, "Still-image assets are disabled for recap projects. Upload an authorised source video instead.", "video_only")
    limit(req, "assets", 30)
    pid, d = pid_of(req), await body(req)
    try:
        a = await th(assets_mod.add_remote, pid, origin=str(d.get("origin", "")), file_url=str(d.get("file_url", "")), title=str(d.get("title", ""))[:200], page_url=str(d.get("page_url", "")),
                     license=str(d.get("license", "")), license_url=str(d.get("license_url", "")), attribution=str(d.get("attribution", ""))[:300])
    except assets_mod.LicenseRejected as e:
        raise ApiError(422, str(e), "license_rejected")
    store.invalidate_kinds(pid, ["scenes", "video", "qc"])
    return jr(a, 201)


@routes.post("/projects/{id}/assets/upload")
async def as_upload(req):
    limit(req, "upload", 20)
    pid = pid_of(req)
    _f, data = await _read_upload(req)
    if _f.get("declaration") != "yes":
        raise ApiError(400, "You must declare that you own or are licensed to use this image (declaration=yes)", "declaration_required")
    if not security.sniff_image(data[:16]):
        raise ApiError(400, "invalid image file", "invalid_file")
    raise ApiError(410, "Image uploads are disabled for recap projects. Upload an authorised source video instead.", "video_only")

@routes.delete("/assets/{id}")
async def as_del(req):
    need_confirm(req)
    if not await th(assets_mod.delete_asset, int(req.match_info["id"])):
        raise ApiError(404, "Asset not found", "not_found")
    return jr({"ok": True})


@routes.get("/assets/{id}/image")
async def as_image(req):
    a = assets_mod.get_asset(int(req.match_info["id"])) if req.match_info["id"].isdigit() else None
    if not a or not a["local_path"] or not core.is_within(Path(a["local_path"]), core.DATA_DIR) or not Path(a["local_path"]).exists():
        raise ApiError(404, "Image not found", "not_found")
    return web.FileResponse(a["local_path"])


# ------------------------------------------------------------------------------------------------ automation / telegram / ai
@routes.get("/automation")
async def au_get(req):
    return jr(await th(automation_view))


@routes.post("/automation/{action}")
async def au_action(req):
    action = req.match_info["action"]
    if action in ("start", "pause", "resume", "stop"):
        cur = settings.automation()["state"]
        target = {"start": "running", "resume": "running", "pause": "paused", "stop": "stopped"}[action]
        if (action == "start" and cur != "stopped") or (action == "resume" and cur != "paused") or (action == "pause" and cur != "running") or (action == "stop" and cur == "stopped"):
            raise ApiError(409, f"Cannot {action} while automation is {cur}", "invalid_state")
        await th(worker.set_automation_state, target)
        return jr(await th(automation_view))
    if action == "run-now":
        job, existed = await th(worker.run_now)
        return jr({"ok": True, "job": store.job_to_api(job), "already_ran_today": existed})
    raise ApiError(404, "Not found", "not_found")


@routes.put("/automation/settings")
async def au_settings(req):
    await th(settings.update_automation, await body(req))
    return jr(await th(automation_view))


@routes.get("/automation/logs")
async def au_logs(req):
    n = max(1, min(int(req.query.get("limit", 100)) if req.query.get("limit", "100").isdigit() else 100, 500))
    rows = await th(db.query, "SELECT ts,level,msg FROM syslog ORDER BY id DESC LIMIT ?", (n,))
    return jr({"logs": list(reversed(rows))})


@routes.get("/telegram")
async def tg_get(req):
    return jr(await th(notifier.info, req.query.get("refresh") == "1"))


@routes.post("/telegram/test")
async def tg_test(req):
    d = await body(req) if req.can_read_body else {}
    limit(req, "tg", 6)
    await th(notifier.test_message, d.get("text"))
    return jr({"ok": True, "sent": True})


@routes.post("/telegram/action")
async def tg_action(req):
    a = (await body(req)).get("action")
    if a not in ("daily_report", "status"):
        raise ApiError(400, "Unknown action", "invalid")
    limit(req, "tg", 6)
    if not (notifier.token() and notifier.chat_id()):
        raise LookupError("not_configured")
    ok = await th(notifier.send, notifier.daily_report() if a == "daily_report" else notifier.status_text())
    if not ok:
        raise ApiError(502, "Telegram did not accept the message", "upstream")
    return jr({"ok": True})


@routes.get("/ai")
async def ai_get(req):
    return jr(await th(providers.overview))


@routes.put("/ai")
async def ai_put(req):
    await th(settings.update_ai, await body(req))
    await th(db.audit, "admin", "ai_settings")
    return jr(await th(providers.overview))


@routes.post("/ai/test")
async def ai_test(req):
    limit(req, "aitest", 10)
    prov = (await body(req)).get("provider")
    r = await th(providers.test, prov)
    if not r.get("configured", True):
        raise ApiError(409, f"{prov} is not configured on the server", "not_configured")
    return jr({"ok": r["ok"], "latency_ms": r["latency_ms"], "error": r["error"]})


# ------------------------------------------------------------------------------------------------ settings / storage / analytics
@routes.get("/settings")
async def st_get(req):
    def work():
        return {"audit": db.query("SELECT ts,actor,action,detail FROM audit ORDER BY id DESC LIMIT 50"), "env": core.system_info()["env"], "limits": {"max_upload_mb": security.MAX_UPLOAD_BYTES // 1024 // 1024}, "version": core.VERSION}
    return jr(await th(work))


@routes.get("/storage")
async def storage(req):
    def work():
        per = [{"id": p["id"], "title": p["title"], "platform": p["platform"], "date": p["date"], "size": core.dir_size(core.PROJECTS_DIR / p["platform"] / p["date"] / str(p["id"]))}
               for p in db.query("SELECT id,title,platform,date FROM projects ORDER BY id DESC LIMIT 200")]
        pe = core.persistence()
        return {"persistent": pe["persistent"], "note": pe["note"], "media_storage": assets_mod.object_storage.status(),
                "data_dir_gb": round(core.dir_size(core.DATA_DIR) / 1e9, 3), "free_gb": core.disk()["free_gb"],
                "projects": per, "temp_gb": round(core.dir_size(core.WORK_ROOT) / 1e9, 3)}
    return jr(await th(work))


@routes.post("/storage/test")
async def storage_test(req):
    if not assets_mod.object_storage.configured():
        return jr({"ok": False, "error": "Media object storage is not configured"}, 409)
    try:
        result = await th(assets_mod.object_storage.test_connection)
    except Exception as exc:
        await th(db.audit, "admin", "storage_test_failed", type(exc).__name__)
        name = type(exc).__name__
        detail = str(exc)
        if "InvalidAccessKeyId" in detail or "SignatureDoesNotMatch" in detail:
            hint = "Storage rejected the key. Check the Backblaze Application Key ID, Application Key secret, and bucket permissions."
        elif "BadStatusLine" in detail or "WRONG_VERSION_NUMBER" in detail or "SSL" in detail:
            hint = "Storage endpoint protocol looks incorrect. Use the HTTPS S3 API endpoint for your bucket region, not the Backblaze web-console URL."
        elif "NoSuchBucket" in detail:
            hint = "The configured bucket was not found. Check the exact bucket name and key access."
        else:
            hint = f"Storage connection failed ({name}). Check the S3 endpoint, region, credentials and bucket permissions."
        return jr({"ok": False, "error": hint, "reason": name}, 502)
    await th(db.audit, "admin", "storage_test_ok", f"region={result['region']}")
    return jr(result)


@routes.post("/storage/cleanup")
async def cleanup(req):
    r = await th(worker.cleanup_temp, 0)
    await th(db.audit, "admin", "storage_cleanup", str(r))
    return jr({"ok": True, **r})


@routes.get("/analytics")
async def analytics(req):
    days = max(1, min(int(req.query["days"]) if req.query.get("days", "").isdigit() else 30, 365))

    def work():
        cutoff = time.time() - days * 86400
        dd = {}
        for r in db.query("SELECT date, status, COUNT(*) n FROM projects WHERE created>=? GROUP BY date,status", (cutoff,)):
            d = dd.setdefault(r["date"], {"date": r["date"], "completed": 0, "failed": 0})
            if r["status"] in ("completed", "ready_to_publish", "published"):
                d["completed"] += r["n"]
            elif r["status"] == "failed":
                d["failed"] += r["n"]
        by_p = {}
        for p in core.PLATFORMS:
            ok = db.one("SELECT COUNT(*) n FROM projects WHERE platform=? AND status IN ('completed','ready_to_publish','published') AND created>=?", (p, cutoff))["n"]
            bad = db.one("SELECT COUNT(*) n FROM projects WHERE platform=? AND status='failed' AND created>=?", (p, cutoff))["n"]
            avg = db.one("SELECT AVG(f.duration) a FROM project_files f JOIN projects p ON p.id=f.project_id WHERE f.kind='video' AND p.platform=?", (p,))["a"]
            by_p[p] = {"completed": ok, "failed": bad, "avg_minutes": round((avg or 0) / 60, 1)}
        by_c = {r["category"]: r["n"] for r in db.query("SELECT category, COUNT(*) n FROM projects WHERE category<>'' AND created>=? GROUP BY category", (cutoff,))}
        rt = db.one("SELECT AVG(finished-started) a FROM jobs WHERE stage='render' AND status='done'")["a"]
        tt = db.one("SELECT AVG(finished-started) a FROM jobs WHERE status='done' AND started IS NOT NULL")["a"]
        fr = [{"reason": r["reason"], "count": r["n"]} for r in db.query("SELECT substr(error,1,80) reason, COUNT(*) n FROM jobs WHERE status='failed' AND error<>'' GROUP BY reason ORDER BY n DESC LIMIT 8")]
        vids = db.one("SELECT COUNT(*) n, COALESCE(SUM(duration),0) d, COALESCE(SUM(size),0) s FROM project_files WHERE kind='video'")
        return {"days": sorted(dd.values(), key=lambda x: x["date"]), "by_platform": by_p, "by_category": by_c, "durations": {"avg_render_s": round(rt or 0, 1), "avg_total_s": round(tt or 0, 1)},
                "failure_reasons": fr, "totals": {"projects": db.one("SELECT COUNT(*) n FROM projects")["n"], "videos": vids["n"], "minutes_produced": round(vids["d"] / 60, 1), "storage_mb": round(vids["s"] / 1e6, 1)}}
    return jr(await th(work))


# ------------------------------------------------------------------------------------------------ static SPA + mounting
async def spa_index(req):
    return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


SPA_ROUTES = frozenset({"dashboard", "recap-studio", "research", "script", "voice", "subtitles", "renderer", "projects", "platforms",
                        "automation", "analytics", "settings"})  # keep in sync with ROUTES in static/js/app.js
_SPA_SAFE = re.compile(r"^[a-z0-9][a-z0-9/_-]{0,120}$")


def spa_redirect_target(rel: str) -> str | None:
    """Deep link such as /studio/projects/12 -> /studio/#/projects?project=12 (the client uses hash routing and relative asset URLs, so a
    redirect keeps every asset path valid). Unknown route-like paths go to /studio/. Anything with a file extension is a real 404."""
    rel = rel.strip("/")
    if "." in rel.rsplit("/", 1)[-1]:
        return None
    parts = rel.split("/")
    if _SPA_SAFE.match(rel) and parts[0] in SPA_ROUTES:
        if parts[0] == "projects" and len(parts) > 1 and parts[1].isdigit():
            return f"/studio/#/projects?project={int(parts[1])}"  # the client's own deep-link format
        return f"/studio/#/{parts[0]}"  # the client has no nested routes: extra segments are dropped, never a wrong page
    return "/studio/"


async def spa_file(req):
    rel = req.match_info["path"]
    p = (STATIC / rel).resolve()
    if not core.is_within(p, STATIC.resolve()) or not p.is_file():
        target = spa_redirect_target(rel)
        if target and ".." not in rel and "\\" not in rel:
            raise web.HTTPFound(target)
        raise web.HTTPNotFound()
    return web.FileResponse(p, headers={"Cache-Control": "no-cache"})


async def root_redirect(req):
    raise web.HTTPFound("/studio/")


def build_api_app() -> web.Application:
    app = web.Application(middlewares=[headers_mw, guard], client_max_size=security.MAX_UPLOAD_BYTES + 1024 * 1024)
    app.add_routes(routes)
    return app


def mount(app: web.Application, start_engine=True):
    """Attach the studio to an existing aiohttp app (the Telegram bot's web server)."""
    core.configure()
    # Restore a remote snapshot before migrate() creates a new, empty SQLite DB.
    from studio import backup
    backup.restore_if_missing()
    db.migrate()
    core.setup_logging()
    app.add_subapp("/api", build_api_app())
    static = web.Application(middlewares=[headers_mw])
    static.router.add_get("/", spa_index)
    static.router.add_get("/{path:.+}", spa_file)
    app.add_subapp("/studio", static)
    app.router.add_get("/", root_redirect)
    if start_engine:
        async def _start(_):
            await asyncio.to_thread(worker.engine.start)

        async def _stop(_):
            await asyncio.to_thread(worker.engine.stop)
        app.on_startup.append(_start)
        app.on_cleanup.append(_stop)
    return app
