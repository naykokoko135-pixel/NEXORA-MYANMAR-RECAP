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
        patch("studio.video_recap.providers._classify", return_value="server"),
        patch("studio.video_recap.providers._redact", return_value="temporary server overload"),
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
    from unittest.mock import call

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
