from pathlib import Path
from unittest.mock import patch

from licensed_source_router import (
    LicensedSourceRouterError,
    discover_and_download_licensed_source,
)


def test_commons_is_preferred_when_exact_title_source_downloads(tmp_path):
    source = {"title": "File:Exact Film.mp4", "mime": "video/mp4", "license_verified": True, "download_enabled": True}
    expected = tmp_path / "licensed_source.mp4"
    with (
        patch("clip_source_finder.search_licensed_video", return_value=[source]),
        patch("licensed_video_pipeline.download_licensed_source", return_value=expected),
    ):
        path, selected, provider = discover_and_download_licensed_source("Exact Film", tmp_path)
    assert path == expected
    assert selected is source
    assert provider == "Wikimedia Commons"


def test_archive_fallback_only_uses_download_enabled_cc0_or_public_domain(tmp_path):
    cc_by = {"title": "Exact Film", "license": "CC BY 4.0", "download_enabled": False}
    pd = {
        "title": "Exact Film",
        "license": "Public Domain Mark",
        "license_uri": "https://creativecommons.org/publicdomain/mark/1.0/",
        "download_enabled": True,
        "license_verified": True,
    }
    expected = tmp_path / "archive_movie.mp4"
    with (
        patch("clip_source_finder.search_licensed_video", return_value=[]),
        patch("internet_archive_video_finder.search_internet_archive_licensed_video", return_value=[cc_by, pd]),
        patch("internet_archive_pipeline.download_internet_archive_source", return_value=expected),
    ):
        path, selected, provider = discover_and_download_licensed_source("Exact Film", tmp_path)
    assert path == expected
    assert selected is pd
    assert provider == "Internet Archive (CC0/Public Domain Mark)"


def test_no_archive_auto_download_for_cc_by_only_records(tmp_path):
    cc_by = {"title": "Exact Film", "license": "CC BY 4.0", "download_enabled": False}
    with (
        patch("clip_source_finder.search_licensed_video", return_value=[]),
        patch("internet_archive_video_finder.search_internet_archive_licensed_video", return_value=[cc_by]),
        patch("internet_archive_pipeline.download_internet_archive_source") as download,
    ):
        try:
            discover_and_download_licensed_source("Exact Film", tmp_path)
        except LicensedSourceRouterError as exc:
            assert "CC0/Public Domain Mark" in str(exc)
        else:
            raise AssertionError("Expected safe source router to reject CC BY auto-download")
    download.assert_not_called()


def test_commons_download_failure_falls_back_to_archive(tmp_path):
    source = {"title": "File:Exact Film.mp4", "mime": "video/mp4", "license_verified": True, "download_enabled": True}
    pd = {
        "title": "Exact Film",
        "license": "CC0",
        "license_uri": "https://creativecommons.org/publicdomain/zero/1.0/",
        "download_enabled": True,
        "license_verified": True,
    }
    expected = tmp_path / "archive_movie.mp4"
    with (
        patch("clip_source_finder.search_licensed_video", return_value=[source]),
        patch("licensed_video_pipeline.download_licensed_source", side_effect=RuntimeError("CDN blocked")),
        patch("internet_archive_video_finder.search_internet_archive_licensed_video", return_value=[pd]),
        patch("internet_archive_pipeline.download_internet_archive_source", return_value=expected),
    ):
        path, selected, provider = discover_and_download_licensed_source("Exact Film", tmp_path)
    assert path == expected
    assert selected is pd
    assert provider.startswith("Internet Archive")


def test_no_provider_match_returns_diagnostics(tmp_path):
    with (
        patch("clip_source_finder.search_licensed_video", return_value=[]),
        patch("internet_archive_video_finder.search_internet_archive_licensed_video", return_value=[]),
    ):
        try:
            discover_and_download_licensed_source("Missing Film", tmp_path)
        except LicensedSourceRouterError as exc:
            assert "Commons" in str(exc)
            assert "Internet Archive" in str(exc)
        else:
            raise AssertionError("Expected no-match error")



def test_no_licensed_match_preserves_google_discovery_leads(tmp_path):
    lead = {
        "title": "Official trailer",
        "url": "https://example.org/watch",
        "snippet": "Metadata only",
        "source": "Google News RSS",
        "download_authorized": False,
    }
    with (
        patch("google_search_discovery.search_google", return_value={"status": "ok", "provider": "Google News RSS", "results": [lead]}),
        patch("clip_source_finder.search_licensed_video", return_value=[]),
        patch("internet_archive_video_finder.search_internet_archive_licensed_video", return_value=[]),
    ):
        try:
            discover_and_download_licensed_source("Missing Film", tmp_path)
        except LicensedSourceRouterError as exc:
            assert len(exc.discovery_results) == 1
            assert exc.discovery_results[0]["title"] == "Official trailer"
            assert exc.discovery_results[0]["url"] == "https://example.org/watch"
            assert exc.discovery_results[0]["download_authorized"] is False
            assert exc.discovery_results[0]["download_enabled"] is False
        else:
            raise AssertionError("Expected no-match error")


def test_google_results_do_not_starve_later_video_providers(tmp_path):
    def leads(prefix, count):
        return [
            {"title": f"{prefix} candidate {i}", "url": f"https://{prefix.lower().replace(' ', '-')}.example/{i}", "source": prefix}
            for i in range(count)
        ]

    with (
        patch("google_search_discovery.search_google", return_value={"status": "ok", "provider": "Google CSE", "results": leads("Google", 10)}),
        patch("clip_source_finder.search_licensed_video", return_value=leads("Commons", 10)),
        patch("licensed_video_pipeline.choose_matching_source", return_value=None),
        patch("internet_archive_video_finder.search_internet_archive_licensed_video", return_value=leads("Archive", 10)),
        patch("europeana_video_finder.search_europeana_licensed_video", return_value=leads("Europeana", 10)),
        patch("youtube_cc_finder.search_youtube_cc_videos", return_value=leads("YouTube", 10)),
    ):
        try:
            discover_and_download_licensed_source("Missing Film", tmp_path)
        except LicensedSourceRouterError as exc:
            sources = {item["source"] for item in exc.discovery_results}
            assert "Google" in sources
            assert "Commons" in sources
            assert "Archive" in sources
            assert "Europeana" in sources
            assert "YouTube" in sources
            assert len(exc.discovery_results) == 26
        else:
            raise AssertionError("Expected no licensed full-video match")



def test_commons_unverified_license_never_downloads(tmp_path):
    source = {"title": "File:Exact Film.mp4", "mime": "video/mp4",
              "license": "All rights reserved", "license_verified": False,
              "download_enabled": False}
    with (
        patch("clip_source_finder.search_licensed_video", return_value=[source]),
        patch("licensed_video_pipeline.download_licensed_source") as download,
        patch("internet_archive_video_finder.search_internet_archive_licensed_video", return_value=[]),
    ):
        try:
            discover_and_download_licensed_source("Exact Film", tmp_path)
        except LicensedSourceRouterError:
            pass
        else:
            raise AssertionError("Expected unverified Commons license to be rejected")
    download.assert_not_called()


