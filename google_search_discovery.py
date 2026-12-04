"""Google-powered discovery metadata for NEXORA.

Search results are leads only. They never authorize downloading or recording a
video; only the existing license-verifying source providers may supply media.
Uses Programmable Search when configured, otherwise Google's public News RSS.
"""
from __future__ import annotations

import json
import html
import re
import os
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET



def _plain_text(value, limit=500):
    """Strip RSS/HTML markup and decode entities before exposing search snippets."""
    text = html.unescape(str(value or ""))
    text = re.sub(r"<[^>]*>", " ", text)
    text = re.sub(r"\\s+", " ", text).strip()
    return text[:limit]


def search_google(query: str, limit: int = 8) -> dict:
    query = " ".join(str(query or "").split())[:240]
    if not query:
        return {"status": "skipped", "provider": "Google", "results": [], "reason": "empty query"}

    api_key = os.getenv("GOOGLE_CSE_API_KEY", "").strip()
    engine_id = os.getenv("GOOGLE_CSE_ID", "").strip()
    if api_key and engine_id:
        params = urllib.parse.urlencode({
            "key": api_key, "cx": engine_id, "q": query,
            "num": max(1, min(int(limit), 10)),
        })
        url = "https://www.googleapis.com/customsearch/v1?" + params
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "NEXORA-Recap/1.0"})
            with urllib.request.urlopen(req, timeout=12) as response:
                payload = json.loads(response.read().decode("utf-8"))
            results = [{
                "title": _plain_text(item.get("title", ""), 240),
                "url": str(item.get("link", ""))[:1000],
                "snippet": _plain_text(item.get("snippet", ""), 500),
                "source": "Google Programmable Search",
                "download_authorized": False,
            } for item in payload.get("items", [])[:limit]]
            return {"status": "ok" if results else "empty", "provider": "Google Programmable Search",
                    "results": results, "reason": None if results else "no results"}
        except Exception as exc:
            api_error = type(exc).__name__
    else:
        api_error = "API key/CSE ID not configured"

    # Google News RSS is a no-key fallback. It is search/discovery metadata only.
    rss_url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({
        "q": query, "hl": "en", "gl": "US", "ceid": "US:en",
    })
    try:
        req = urllib.request.Request(rss_url, headers={"User-Agent": "Mozilla/5.0 NEXORA-Recap/1.0"})
        with urllib.request.urlopen(req, timeout=12) as response:
            root = ET.fromstring(response.read())
        results = []
        for item in root.findall("./channel/item")[:limit]:
            results.append({
                "title": _plain_text(item.findtext("title"), 240),
                "url": (item.findtext("link") or "")[:1000],
                "snippet": _plain_text(item.findtext("description"), 500),
                "source": "Google News RSS",
                "download_authorized": False,
            })
        return {"status": "ok" if results else "empty", "provider": "Google News RSS",
                "results": results, "reason": None if results else "no results",
                "programmable_search_note": api_error}
    except Exception as exc:
        return {"status": "unavailable", "provider": "Google",
                "results": [], "reason": f"Google Search unavailable ({type(exc).__name__}); {api_error}"}
