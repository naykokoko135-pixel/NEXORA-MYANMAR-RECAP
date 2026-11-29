"""Puts the repository root on sys.path and isolates all studio state in a temp dir."""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
_tmp = tempfile.mkdtemp(prefix="nexora-test-")
for k in ("DATA_DIR", "WORK_DIR", "OUT_DIR", "STATE_DIR"):
    os.environ[k] = str(Path(_tmp) / k.lower())
os.environ["VOICE_PROFILE_DB_PATH"] = str(Path(_tmp) / "voices")
os.environ["NEXORA_ADMIN_PASSWORD"] = "test-admin-password-123"
os.environ["NEXORA_VIEWER_PASSWORD"] = "test-viewer-password-123"
for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "OPENAI_API_KEY", "GEMINI_API_KEY", "TMDB_API_KEY", "TMDB_API_READ_ACCESS_TOKEN", "OPENAI_MODEL"):
    os.environ.pop(k, None)

# ---- CI must never spend real AI quota: any attempt to reach a paid/limited AI API fails the test loudly.
import pytest  # noqa: E402
import requests.adapters  # noqa: E402

_BLOCKED_HOSTS = ("generativelanguage.googleapis.com", "api.openai.com")
_real_send = requests.adapters.HTTPAdapter.send


def _guarded_send(self, request, *a, **kw):
    if any(h in (request.url or "") for h in _BLOCKED_HOSTS):
        raise AssertionError(f"test tried to call a real AI API: {request.url.split('?')[0]} (use NEXORA_AI_MOCK or mock requests.post)")
    return _real_send(self, request, *a, **kw)


requests.adapters.HTTPAdapter.send = _guarded_send


@pytest.fixture(autouse=True)
def _no_real_ai(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
