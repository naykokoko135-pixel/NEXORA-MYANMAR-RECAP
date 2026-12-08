"""Transient Gemini 503 errors must use the full bounded retry budget."""
from unittest.mock import patch

import pytest

from studio.video_recap import VideoSourceError, _gemini_request


def test_gemini_503_retries_even_if_breaker_opens_mid_request():
    class Response:
        status_code = 503
        text = '{"error":{"message":"model is currently experiencing high demand"}}'
        headers = {}

    with (
        patch("studio.video_recap.resilience.state", return_value=None),
        patch("studio.video_recap.resilience.record_failure", return_value={"kind": "server"}),
        patch("studio.video_recap.resilience.sleep"),
        patch("studio.quota.get_pause", return_value=None),
        patch("studio.providers._classify", return_value="server"),
        patch("studio.providers._redact", return_value="temporary server overload"),
        patch("studio.video_recap.requests.request", return_value=Response()) as request,
    ):
        with pytest.raises(VideoSourceError, match="HTTP 503"):
            _gemini_request(
                "POST",
                "https://generativelanguage.googleapis.com/v1beta/models/test:generateContent",
                "test-key-not-real",
                "test-model",
                what="Gemini video analysis",
                headers={},
            )

    assert request.call_count == 5


def test_gemini_503_uses_next_configured_key():
    with (
        patch("studio.providers._provider_keys", return_value=["key-one", "key-two"]),
        patch(
            "studio.video_recap._analyse_entire_video_with_key",
            side_effect=[
                VideoSourceError("Full-video understanding failed (HTTP 503): temporary overload"),
                ({"scenes": [{"start": 0, "end": 1}] * 5}, "gemini"),
            ],
        ) as analyse,
    ):
        result = __import__("studio.video_recap", fromlist=["_analyse_entire_video"])._analyse_entire_video(
            "/tmp/source.mp4", "Test", {"duration": 60}
        )

    assert result[1] == "gemini"
    assert analyse.call_count == 2
    assert analyse.call_args_list[0].args[3] == "key-one"
    assert analyse.call_args_list[1].args[3] == "key-two"



def test_video_analysis_falls_back_to_next_model_after_503_without_reupload():
    from studio.video_recap import _request_analysis_with_model_fallback

    calls = []

    def request(prompt, max_tokens, model):
        calls.append((model, max_tokens))
        if model == "gemini-3.8-flash":
            raise VideoSourceError("Full-video understanding failed (HTTP 503): model currently experiencing high demand")
        return {"scenes": [{"start": 0, "end": 12}] * 5, "model": model}

    data, selected = _request_analysis_with_model_fallback(
        ["gemini-3.8-flash", "gemini-3.7-flash"],
        request,
        lambda response: response,
        "full prompt",
        "compact prompt",
    )

    assert selected == "gemini-3.7-flash"
    assert data["model"] == "gemini-3.7-flash"
    assert calls == [("gemini-3.8-flash", 8192), ("gemini-3.7-flash", 8192)]


def test_video_analysis_uses_compact_retry_before_switching_model():
    from studio.video_recap import _request_analysis_with_model_fallback

    calls = []

    def request(prompt, max_tokens, model):
        calls.append((prompt, max_tokens, model))
        if prompt == "full prompt":
            raise VideoSourceError("Gemini scene JSON was empty, truncated or invalid")
        return {"scenes": [{"start": 0, "end": 12}] * 5}

    data, selected = _request_analysis_with_model_fallback(
        ["gemini-3.8-flash", "gemini-3.7-flash"],
        request,
        lambda response: response,
        "full prompt",
        "compact prompt",
    )

    assert selected == "gemini-3.8-flash"
    assert len(data["scenes"]) == 5
    assert calls == [
        ("full prompt", 8192, "gemini-3.8-flash"),
        ("compact prompt", 16384, "gemini-3.8-flash"),
    ]
