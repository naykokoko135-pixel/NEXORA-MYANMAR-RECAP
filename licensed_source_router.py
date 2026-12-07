"""Route title-matched video downloads only when an explicitly allowed license is verified.

DRM, paywalls, login walls and access-control bypass are never used.
Internet Archive auto-download is restricted to CC0/PDM; Commons permits
CC0, Public Domain, CC BY and CC BY-SA. Other records remain discovery-only.
"""
from __future__ import annotations

from pathlib import Path


class LicensedSourceRouterError(ValueError):
    """Raised when no safe, exact-title source can be downloaded."""

    def __init__(self, message: str, discovery_results: list[dict] | None = None):
        super().__init__(message)
        self.discovery_results = discovery_results or []


def _normalise_lead(item: dict, provider: str) -> dict | None:
    """Return a safe, UI-friendly source lead; rights are reviewed by the operator."""
    if not isinstance(item, dict):
        return None
    title = " ".join(str(item.get("title") or "").split())[:240]
    url = str(item.get("source_page") or item.get("url") or "").strip()
    if not title or not url.startswith("https://"):
        return None
    lead = dict(item)
    lead["title"] = title
    lead["url"] = url
    lead["source"] = str(item.get("source") or provider)[:100]
    lead["download_authorized"] = False
    lead["download_enabled"] = False
    lead["reuse_permission_verified"] = False
    return lead


def _add_leads(target: list[dict], seen: set[str], items, provider: str, limit: int = 6):
    """Append up to limit new leads from this provider call.

    The limit is per provider call, not an absolute target-list length; using
    the global list length here starved later providers after Google filled it.
    """
    added = 0
    for item in items or []:
        if added >= limit:
            break
        lead = _normalise_lead(item, provider)
        if not lead:
            continue
        key = lead["url"].casefold()
        if key in seen:
            continue
        seen.add(key)
        target.append(lead)
        added += 1


def discover_and_download_public_source(query: str, output_dir: str | Path, alternate_titles: list[str] | None = None) -> tuple[Path, dict, str]:
    """Search public catalogues; download only exact-title sources with an allowed verified license."""
    from clip_source_finder import ClipSourceError, search_licensed_video
    from licensed_video_pipeline import LicensedClipError, choose_matching_source, download_licensed_source

    clean_query = " ".join(str(query or "").split()).strip()
    if not clean_query or len(clean_query) > 160:
        raise LicensedSourceRouterError("ရှာဖွေရန် ခေါင်းစဉ်ကို မှန်ကန်စွာ ထည့်ပါ။")
    aliases = []
    for raw in alternate_titles or []:
        value = " ".join(str(raw or "").split())
        if len(value) >= 4 and value.casefold() != clean_query.casefold() and value.casefold() not in {x.casefold() for x in aliases}:
            aliases.append(value[:180])
    aliases = aliases[:3]
    target_dir = Path(output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    discovery_results: list[dict] = []
    seen_urls: set[str] = set()

    # General web discovery: useful for finding official source pages, never a download grant.
    try:
        from google_search_discovery import search_google
        google_providers = []
        for search_term in [clean_query, *aliases[:2]]:
            found = search_google(search_term + " video", 5)
            google_providers.append(found.get("provider", "Google"))
            _add_leads(discovery_results, seen_urls, found.get("results", []), "Google Search", limit=2)
        failures.append(f"Google Search: {sum(1 for x in discovery_results if 'Google' in x.get('source', ''))} ခုတွေ့ရှိ (Link သာ၊ Download ခွင့်မရှိ)")
    except Exception as exc:
        failures.append("Google Search: " + type(exc).__name__)

    # Internet Archive / Prelinger: download accessible direct media regardless of license metadata.
    try:
        from internet_archive_video_finder import search_internet_archive_licensed_video
        from internet_archive_pipeline import download_internet_archive_source

        archive_sources = search_internet_archive_licensed_video(clean_query, 8, alternate_titles=aliases)
        _add_leads(discovery_results, seen_urls, archive_sources, "Internet Archive")
        source = next((
            item for item in archive_sources
            if item.get("files") and item.get("download_enabled") is True
            and item.get("license_verified") is True
        ), None)
        if source:
            path = download_internet_archive_source(source, target_dir)
            source["discovery_results"] = discovery_results
            return path, source, "Internet Archive (CC0/Public Domain Mark metadata)"
        failures.append("Internet Archive: CC0/Public Domain Mark လိုင်စင်အတည်ပြုထားသော Video မတွေ့ပါ။")
    except Exception as exc:
        failures.append("Internet Archive: " + type(exc).__name__)

    # Commons: retain exact-title matching and strict upload-host validation; do not filter by license metadata.
    try:
        sources = search_licensed_video(clean_query, 10, alternate_queries=aliases)
        _add_leads(discovery_results, seen_urls, sources, "Wikimedia Commons")
        eligible_sources = [
            item for item in sources
            if item.get("download_enabled") is True and item.get("license_verified") is True
        ]
        source = choose_matching_source(clean_query, eligible_sources, alternate_titles=aliases)
        if source:
            suffix = ".webm" if str(source.get("mime", "")).lower() == "video/webm" else ".mp4"
            target = target_dir / ("licensed_source" + suffix)
            path = download_licensed_source(source, target)
            source["discovery_results"] = discovery_results
            return path, source, "Wikimedia Commons"
        failures.append("Commons: ခေါင်းစဉ်ကိုက်ညီပြီး CC0/Public Domain/CC BY/CC BY-SA လိုင်စင်အတည်ပြုထားသော Video မတွေ့ပါ။")
    except (ClipSourceError, LicensedClipError) as exc:
        failures.append("Commons: " + str(exc))
    except Exception as exc:
        failures.append("Commons: " + type(exc).__name__)

    # Europeana records are useful open-collection leads, but partner media URLs
    # are not downloaded because the provider's own terms/host are not verified.
    try:
        from europeana_video_finder import search_europeana_licensed_video
        europeana = search_europeana_licensed_video(clean_query, 8, alternate_queries=aliases)
        _add_leads(discovery_results, seen_urls, europeana, "Europeana")
        failures.append(f"Europeana: {len(europeana)} open-rights metadata lead(s); provider download permission still needs review.")
    except Exception as exc:
        failures.append("Europeana: " + type(exc).__name__)

    # YouTube API CC results are discovery-only: the CC label does not prove that
    # the uploader owns every included element, and NEXORA never extracts streams.
    try:
        from youtube_cc_finder import search_youtube_cc_videos
        youtube_cc = search_youtube_cc_videos(clean_query, 6)
        _add_leads(discovery_results, seen_urls, youtube_cc, "YouTube Creative Commons")
        failures.append(f"YouTube CC: {len(youtube_cc)} candidate(s); uploader rights must be reviewed, no automatic download.")
    except Exception as exc:
        failures.append("YouTube CC: " + str(exc)[:180])

    # Return useful leads even when no reusable full video can be safely acquired.
    raise LicensedSourceRouterError(
        "\n".join(failures) or "ခွင့်ပြုထားသော Video ရင်းမြစ် မတွေ့ပါ။",
        discovery_results[:30],
    )


# Backward-compatible import name for existing callers and tests.
discover_and_download_licensed_source = discover_and_download_public_source
