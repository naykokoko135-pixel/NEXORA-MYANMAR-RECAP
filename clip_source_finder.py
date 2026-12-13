"""Find moving-video files on Wikimedia Commons with an explicit reuse-license gate."""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
import re

API = "https://commons.wikimedia.org/w/api.php"
LICENSE_PATTERN = re.compile(r"^(?:CC0(?:\s|$)|CC BY(?:-SA)?(?:\s|$)|Public domain$)", re.IGNORECASE)

ALLOWED_LICENSE_URLS = {
    "https://creativecommons.org/publicdomain/zero/1.0/",
    "http://creativecommons.org/publicdomain/zero/1.0/",
    "https://creativecommons.org/publicdomain/mark/1.0/",
    "http://creativecommons.org/publicdomain/mark/1.0/",
}
for _family in ("by", "by-sa"):
    for _version in ("1.0", "2.0", "2.5", "3.0", "4.0"):
        ALLOWED_LICENSE_URLS.add(f"https://creativecommons.org/licenses/{_family}/{_version}/")
        ALLOWED_LICENSE_URLS.add(f"http://creativecommons.org/licenses/{_family}/{_version}/")


def _license_is_allowed(short_name: str, license_url: str) -> bool:
    """Require an exact allowlisted license URI and a matching Commons label."""
    short = " ".join(str(short_name or "").split()).casefold()
    url = str(license_url or "").strip().rstrip("/") + ("/" if license_url else "")
    if url not in ALLOWED_LICENSE_URLS:
        return False
    if "/publicdomain/zero/" in url:
        return short in {"cc0", "cc0 1.0"}
    if "/publicdomain/mark/" in url:
        return short == "public domain"
    parts = url.rstrip("/").split("/")
    family, version = parts[-2:]
    expected = f"cc by{'-sa' if family == 'by-sa' else ''} {version}"
    return short == expected


class ClipSourceError(ValueError):
    """Raised when licensed clip discovery fails."""


def search_licensed_video(query: str, limit: int = 8, alternate_queries: list[str] | None = None) -> list[dict]:
    """Search Commons and mark only explicitly permitted licenses download-enabled."""
    queries = []
    for raw in [query, *(alternate_queries or [])]:
        clean = " ".join(str(raw or "").split())
        if clean and len(clean) <= 180 and clean.casefold() not in {x.casefold() for x in queries}:
            queries.append(clean)
    if not queries:
        raise ClipSourceError("ရှာဖွေရန် ဇာတ်ကားအမည် သို့မဟုတ် Scene စကားလုံး ထည့်ပါ။")
    limit = max(1, min(int(limit), 10))
    results_by_title = {}
    failures = 0
    for search_query in queries[:4]:
        params = {
            "action": "query",
            "format": "json",
            "generator": "search",
            "gsrsearch": f'filetype:video "{search_query}"',
            "gsrnamespace": 6,
            "gsrlimit": limit * 3,
            "prop": "imageinfo",
            "iiprop": "url|mime|size|extmetadata",
        }
        url = API + "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(
            url,
            headers={"User-Agent": "NEXORA-Myanmar-Recap/1.0 (licensed media discovery)"},
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                payload = json.loads(response.read(2_000_000).decode("utf-8"))
        except Exception:
            failures += 1
            continue

        pages = payload.get("query", {}).get("pages", {})
        for page in pages.values():
            title = str(page.get("title", ""))
            if title in results_by_title:
                continue
            info_list = page.get("imageinfo") or []
            if not info_list:
                continue
            info = info_list[0]
            if not str(info.get("mime", "")).startswith("video/"):
                continue
            meta = info.get("extmetadata") or {}
            license_name = str((meta.get("LicenseShortName") or {}).get("value", "")).strip()
            usage_terms = str((meta.get("UsageTerms") or {}).get("value", "")).strip()
            license_url = str((meta.get("LicenseUrl") or {}).get("value", "")).strip()
            license_verified = _license_is_allowed(license_name, license_url)
            results_by_title[title] = {
                "title": title,
                "url": info.get("url", ""),
                "source_page": page.get("canonicalurl") or (
                    "https://commons.wikimedia.org/wiki/" +
                    urllib.parse.quote(title.replace(" ", "_"))
                ),
                "license": license_name,
                "license_url": license_url,
                "license_verified": license_verified,
                "download_enabled": license_verified,
                "usage_terms": usage_terms,
                "artist": str((meta.get("Artist") or {}).get("value", "Unknown")).strip(),
                "attribution": str((meta.get("Attribution") or {}).get("value", "")).strip(),
                "mime": info.get("mime", ""),
                "size": int(info.get("size", 0) or 0),
                "rights_review_required": True,
            }
            if len(results_by_title) >= limit:
                break
        if len(results_by_title) >= limit:
            break
    if failures == min(len(queries), 4):
        raise ClipSourceError("Wikimedia Commons ရင်းမြစ်ကို ယခုချိန်တွင် ရှာမရပါ။")
    return list(results_by_title.values())
