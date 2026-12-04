"""Multi-provider web discovery for NEXORA.

Search results are metadata leads only. They never authorize downloading or
recording a video; media must still pass the existing license verification.
Provider order: Tavily (no-card free tier), Exa (no-card free credits),
Google Custom Search (if configured), then Google News RSS.
"""
from __future__ import annotations

import html
import json
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


USER_AGENT = "NEXORA-Recap/2.0"


def _plain_text(value, limit=500):
    """Strip HTML markup and decode entities before exposing search snippets."""
    text = html.unescape(str(value or ""))
    text = re.sub(r"<[^>]*>", " ", text)
    text = re.sub(r"\\s+", " ", text).strip()
    return text[:limit]


def _json_request(url, payload, headers=None, timeout=14):
    request_headers = {"User-Agent": USER_AGENT, "Accept": "application/json",
                       "Content-Type": "application/json"}
    request_headers.update(headers or {})
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers=request_headers, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _normalize_results(items, provider, limit):
    results = []
    for item in items[:limit]:
        url = str(item.get("url") or item.get("link") or "").strip()
        if not url.startswith(("https://", "http://")):
            continue
        results.append({
            "title": _plain_text(item.get("title") or item.get("name"), 240),
            "url": url[:1000],
            "snippet": _plain_text(
                item.get("content") or item.get("text") or item.get("snippet") or item.get("description"), 500
            ),
            "source": provider,
            "download_authorized": False,
        })
    return results


def _search_tavily(query, limit):
    key = os.getenv("TAVILY_API_KEY", "").strip()
    if not key:
        return None
    payload = _json_request(
        "https://api.tavily.com/search",
        {"api_key": key, "query": query, "search_depth": "basic",
         "max_results": max(1, min(int(limit), 10)),
         "include_answer": False, "include_raw_content": False},
    )
    results = _normalize_results(payload.get("results") or [], "Tavily Search", limit)
    return {"status": "ok" if results else "empty", "provider": "Tavily Search",
            "results": results, "reason": None if results else "no results"}


def _search_exa(query, limit):
    key = os.getenv("EXA_API_KEY", "").strip()
    if not key:
        return None
    payload = _json_request(
        "https://api.exa.ai/search",
        {"query": query, "type": "auto", "numResults": max(1, min(int(limit), 10)),
         "contents": {"text": {"maxCharacters": 500}}},
        headers={"x-api-key": key},
    )
    results = _normalize_results(payload.get("results") or [], "Exa Search", limit)
    return {"status": "ok" if results else "empty", "provider": "Exa Search",
            "results": results, "reason": None if results else "no results"}


def _search_google_cse(query, limit):
    api_key = os.getenv("GOOGLE_CSE_API_KEY", "").strip()
    engine_id = os.getenv("GOOGLE_CSE_ID", "").strip()
    if not (api_key and engine_id):
        return None
    params = urllib.parse.urlencode({
        "key": api_key, "cx": engine_id, "q": query,
        "num": max(1, min(int(limit), 10)),
    })
    url = "https://www.googleapis.com/customsearch/v1?" + params
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=12) as response:
        payload = json.loads(response.read().decode("utf-8"))
    results = _normalize_results(payload.get("items") or [], "Google Programmable Search", limit)
    return {"status": "ok" if results else "empty",
            "provider": "Google Programmable Search", "results": results,
            "reason": None if results else "no results"}


def _search_google_news(query, limit):
    rss_url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({
        "q": query, "hl": "en", "gl": "US", "ceid": "US:en",
    })
    req = urllib.request.Request(rss_url, headers={"User-Agent": "Mozilla/5.0 " + USER_AGENT})
    with urllib.request.urlopen(req, timeout=12) as response:
        root = ET.fromstring(response.read())
    items = []
    for item in root.findall("./channel/item")[:limit]:
        items.append({"title": item.findtext("title"), "url": item.findtext("link"),
                      "snippet": item.findtext("description")})
    results = _normalize_results(items, "Google News RSS", limit)
    return {"status": "ok" if results else "empty", "provider": "Google News RSS",
            "results": results, "reason": None if results else "no results"}


def search_google(query: str, limit: int = 8) -> dict:
    """Backward-compatible entry point; chooses the first configured working provider."""
    query = " ".join(str(query or "").split())[:240]
    if not query:
        return {"status": "skipped", "provider": "Web Search", "results": [],
                "reason": "empty query"}

    errors = []
    providers = (
        ("Tavily Search", _search_tavily),
        ("Exa Search", _search_exa),
        ("Google Programmable Search", _search_google_cse),
        ("Google News RSS", _search_google_news),
    )
    for name, search in providers:
        try:
            result = search(query, limit)
            if result is None:
                continue
            # An empty answer from a configured provider should allow a later
            # provider to contribute results instead of stopping discovery.
            if result.get("results"):
                result["fallback_errors"] = errors[:]
                return result
            errors.append(name + ": no results")
        except Exception as exc:
            errors.append(name + ": " + type(exc).__name__)

    return {"status": "unavailable" if errors else "unavailable",
            "provider": "Multi-provider Web Search", "results": [],
            "reason": "; ".join(errors[-4:]) or "No search provider configured"}
