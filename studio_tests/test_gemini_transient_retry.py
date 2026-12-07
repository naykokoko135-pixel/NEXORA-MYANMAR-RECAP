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
        patch("studio.video_recap.quota.get_pause", return_value=None),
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
