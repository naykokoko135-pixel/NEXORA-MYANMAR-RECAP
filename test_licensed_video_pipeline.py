from licensed_video_pipeline import choose_matching_source, retry_delay_seconds
from clip_source_finder import LICENSE_PATTERN


def test_choose_requires_strong_title_match():
    sources = [
        {"title": "File:Unrelated animation.webm"},
        {"title": "File:Frieren Beyond Journey End trailer.webm", "license": "CC BY-SA"},
    ]
    selected = choose_matching_source("Frieren Beyond Journey's End", sources)
    assert selected is sources[1]


def test_no_weak_title_match():
    assert choose_matching_source("Frieren Beyond Journey's End", [
        {"title": "File:Anime compilation.webm"}
    ]) is None


def test_license_filter_accepts_only_reusable_license_families():
    assert LICENSE_PATTERN.match("CC0 1.0")
    assert LICENSE_PATTERN.match("CC BY 4.0")
    assert LICENSE_PATTERN.match("CC BY-SA 4.0")
    assert LICENSE_PATTERN.match("Public domain")
    assert not LICENSE_PATTERN.match("CC BY-NC 4.0")
    assert not LICENSE_PATTERN.match("CC BY-ND 4.0")
    assert not LICENSE_PATTERN.match("CC BY-NC-SA 4.0")


def test_narrated_renderer_rejects_non_reusable_license_before_network():
    import pytest
    from licensed_narrated_clip import render_licensed_narrated_preview
    from licensed_video_pipeline import LicensedClipError

    with pytest.raises(LicensedClipError):
        render_licensed_narrated_preview(
            {"license": "CC BY-NC 4.0", "license_url": "https://creativecommons.org/licenses/by-nc/4.0/", "license_verified": False, "download_enabled": False, "url": "https://upload.wikimedia.org/example.webm"},
            b"fake-mp3",
            "1\\n00:00:00,000 --> 00:00:01,000\\nမင်္ဂလာပါ\\n",
            "unused.mp4",
        )


def test_narrated_renderer_rejects_invalid_srt_before_network():
    import pytest
    from licensed_narrated_clip import render_licensed_narrated_preview
    from licensed_video_pipeline import LicensedClipError

    with pytest.raises(LicensedClipError):
        render_licensed_narrated_preview(
            {"license": "CC BY 4.0", "license_url": "https://creativecommons.org/licenses/by/4.0/", "license_verified": True, "download_enabled": True, "url": "https://upload.wikimedia.org/example.webm"},
            b"fake-mp3",
            "caption without timestamps",
            "unused.mp4",
        )



def test_verified_alternate_title_can_match_commons_filename():
    sources = [{"title": "File:Sousou no Frieren promotional video.webm"}]
    assert choose_matching_source(
        "Frieren: Beyond Journey's End",
        sources,
        alternate_titles=["Sousou no Frieren"],
    ) is sources[0]


def test_short_or_unrelated_alias_does_not_weaken_matching():
    sources = [{"title": "File:Frieren unrelated compilation.webm"}]
    assert choose_matching_source(
        "Frieren: Beyond Journey's End",
        sources,
        alternate_titles=["Frieren"],
    ) is None



def test_retry_backoff_grows_exponentially_and_caps_at_ten_minutes():
    assert [retry_delay_seconds(i) for i in range(7)] == [
        15.0, 30.0, 60.0, 120.0, 240.0, 480.0, 600.0
    ]


def test_retry_after_header_can_extend_backoff_but_is_capped():
    assert retry_delay_seconds(0, "120") == 120.0
    assert retry_delay_seconds(2, "1200") == 600.0
    assert retry_delay_seconds(3, "invalid") == 120.0


def test_download_accepts_cc0_license_with_mocked_video_response(monkeypatch, tmp_path):
    import urllib.request
    from licensed_video_pipeline import download_licensed_source

    class Response:
        status = 200
        headers = {"Content-Type": "video/webm", "Content-Length": "8"}
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def getcode(self):
            return 200
        def read(self, size=-1):
            if not hasattr(self, "sent"):
                self.sent = True
                return b"webmdata"
            return b""

    class Opener:
        def open(self, request, timeout=0):
            assert request.full_url == "https://upload.wikimedia.org/example.webm"
            return Response()

    monkeypatch.setattr(urllib.request, "build_opener", lambda *args: Opener())
    target = tmp_path / "cc0.webm"
    result = download_licensed_source(
        {"license": "CC0 1.0", "license_url": "https://creativecommons.org/publicdomain/zero/1.0/",
         "license_verified": True, "download_enabled": True,
         "url": "https://upload.wikimedia.org/example.webm"},
        target,
        max_bytes=1024,
    )
    assert result.read_bytes() == b"webmdata"



def test_direct_commons_downloader_rejects_unverified_license_before_network(monkeypatch, tmp_path):
    import urllib.request
    import pytest
    from licensed_video_pipeline import LicensedClipError, download_licensed_source

    def unexpected_network(*args, **kwargs):
        raise AssertionError("network must not be reached for an unverified license")

    monkeypatch.setattr(urllib.request, "build_opener", unexpected_network)
    with pytest.raises(LicensedClipError, match="License URL"):
        download_licensed_source(
            {"license": "CC BY 4.0", "url": "https://upload.wikimedia.org/example.webm"},
            tmp_path / "blocked.webm",
            max_bytes=1024,
        )



def test_commons_preview_rejects_unverified_license_before_network(monkeypatch, tmp_path):
    import urllib.request
    import pytest
    from licensed_video_pipeline import LicensedClipError, render_licensed_preview

    def unexpected_network(*args, **kwargs):
        raise AssertionError("network must not be reached for an unverified license")

    monkeypatch.setattr(urllib.request, "build_opener", unexpected_network)
    with pytest.raises(LicensedClipError, match="License URL"):
        render_licensed_preview(
            {"license": "CC BY 4.0", "url": "https://upload.wikimedia.org/example.webm"},
            tmp_path / "blocked.mp4",
        )
