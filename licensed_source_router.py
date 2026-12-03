"""Route title-matched video downloads through reusable-license source providers.

Wikimedia Commons accepts CC0, CC BY, CC BY-SA and Public Domain metadata.
Internet Archive downloads are narrower: only CC0/Public Domain Mark records
are automatically downloadable because Archive rights metadata is uploader-supplied.
"""
from __future__ import annotations

from pathlib import Path


class LicensedSourceRouterError(ValueError):
    """Raised when no safe, exact-title source can be downloaded."""

    def __init__(self, message: str, discovery_results: list[dict] | None = None):
        super().__init__(message)
        self.discovery_results = discovery_results or []


def discover_and_download_licensed_source(query: str, output_dir: str | Path, alternate_titles: list[str] | None = None) -> tuple[Path, dict, str]:
    """Try title and verified catalog aliases on Commons and Internet Archive."""
    from clip_source_finder import ClipSourceError, search_licensed_video
    from licensed_video_pipeline import (
        LicensedClipError,
        choose_matching_source,
        download_licensed_source,
    )

    aliases = []
    for raw in alternate_titles or []:
        value = " ".join(str(raw or "").split())
        if len(value) >= 4 and value.casefold() != query.casefold() and value.casefold() not in {x.casefold() for x in aliases}:
            aliases.append(value[:180])
    aliases = aliases[:3]
    target_dir = Path(output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    google_discovery = None
    try:
        from google_search_discovery import search_google
        google_results = []
        google_providers = []
        for search_term in [query, *aliases[:2]]:
            found = search_google(search_term + " video", 5)
            google_providers.append(found.get("provider", "Google"))
            google_results.extend(found.get("results", []))
        deduped = {item.get("url"): item for item in google_results if item.get("url")}
        google_discovery = {"status": "ok" if deduped else "empty", "provider": " + ".join(dict.fromkeys(google_providers)),
                            "results": list(deduped.values())[:12], "download_authorized": False}
        if google_discovery.get("status") == "unavailable":
            failures.append("Google Search: " + str(google_discovery.get("reason", "unavailable")))
        elif not google_discovery.get("results"):
            failures.append("Google Search: ရှာဖွေမှုရလဒ် မတွေ့ပါ။")
        else:
            failures.append(
                f"Google Search: {len(google_discovery['results'])} ခုတွေ့ရှိ (ရှာဖွေမှုအချက်အလက်သာ၊ Download ခွင့်အတည်မပြု)"
            )
    except Exception as exc:
        failures.append("Google Search: " + type(exc).__name__)

    try:
        sources = search_licensed_video(query, 8, alternate_queries=aliases)
        source = choose_matching_source(query, sources, alternate_titles=aliases)
        if source:
            suffix = ".webm" if str(source.get("mime", "")).lower() == "video/webm" else ".mp4"
            target = target_dir / ("licensed_source" + suffix)
            path = download_licensed_source(source, target)
            source["google_discovery"] = google_discovery or {"status": "unavailable", "results": []}
            return path, source, "Wikimedia Commons"
        failures.append("Commons: ခေါင်းစဉ်တိတိကျကျ ကိုက်ညီသော ခွင့်ပြုထားသည့် Video မတွေ့ပါ။")
    except (ClipSourceError, LicensedClipError) as exc:
        failures.append("Commons: " + str(exc))
    except Exception as exc:
        failures.append("Commons: " + type(exc).__name__)

    try:
        from internet_archive_video_finder import search_internet_archive_licensed_video
        from internet_archive_pipeline import (
            InternetArchiveRenderError,
            download_internet_archive_source,
        )

        archive_sources = search_internet_archive_licensed_video(query, 8, alternate_titles=aliases)
        # The finder may discover CC BY/CC BY-SA records, but auto-download is
        # intentionally limited to CC0 and Public Domain Mark only.
        source = next((item for item in archive_sources if item.get("download_enabled")), None)
        if source:
            path = download_internet_archive_source(source, target_dir)
            source["google_discovery"] = google_discovery or {"status": "unavailable", "results": []}
            return path, source, "Internet Archive (CC0/Public Domain Mark)"
        failures.append(
            "Internet Archive: CC0/Public Domain Mark အလိုအလျောက် Download လုပ်ခွင့်ရှိသော "
            "ခေါင်းစဉ်တူ Original Video မတွေ့ပါ။"
        )
    except Exception as exc:
        failures.append("Internet Archive: " + str(exc))

    raise LicensedSourceRouterError("\n".join(failures) or "ခွင့်ပြုထားသော ရင်းမြစ် မတွေ့ပါ။", (google_discovery or {}).get("results", []))
