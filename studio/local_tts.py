"""Optional local Burmese/bilingual TTS adapters for Studio.

Neither engine calls a hosted inference API. Both are opt-in because their model
weights and runtime memory are unsuitable for the default 512 MB Render Free
service. Model downloads are cached under DATA_DIR.
"""
import os
import subprocess
import sys
import threading
from pathlib import Path

from .base import config

_LOCK = threading.Lock()
_NARA_REPO = "YeeNyunn/nara-mini-v1"
_NARA_DIR = config.DATA_DIR / "models" / "nara-mini-v1"
_NARA_VOICES = {
    "story_female": "shoon",
    "young_female": "thazin",
    "comic": "thazin",
    "story_male": "ko-banyar",
    "young_male": "htet-myat",
    "elder_male": "ko-banyar",
    "villain": "htet-myat",
    "mystery": "ko-banyar",
}


def _nara_script() -> Path:
    try:
        from huggingface_hub import snapshot_download
    except ImportError as exc:
        raise RuntimeError("Nara Mini dependencies မရှိပါ။ requirements-local-nara.txt ကို install လုပ်ပါ။") from exc
    script = _NARA_DIR / "synthesize.py"
    if not script.is_file():
        _NARA_DIR.parent.mkdir(parents=True, exist_ok=True)
        # The complete repository is about 2.8 GB. This download is deliberately
        # lazy and only happens after NEXORA_NARA_TTS_ENABLED=1 is set.
        snapshot_download(repo_id=_NARA_REPO, local_dir=str(_NARA_DIR))
    if not script.is_file():
        raise RuntimeError("Nara Mini model download ပြီးသော်လည်း synthesize.py မတွေ့ပါ။")
    return script


def _synthesize_nara(text: str, voice_key: str, out_wav: Path) -> None:
    with _LOCK:
        script = _nara_script()
        voice = os.getenv("NEXORA_NARA_VOICE", "").strip() or _NARA_VOICES.get(voice_key, "shoon")
        result = subprocess.run(
            [sys.executable, str(script), "--voice", voice, "--text", text, "--output", str(out_wav)],
            capture_output=True, text=True, timeout=300,
        )
        if result.returncode or not out_wav.is_file() or out_wav.stat().st_size < 1000:
            detail = (result.stderr or result.stdout or "empty audio").strip()[-240:]
            raise RuntimeError("Nara Mini synthesis failed: " + detail)


def _synthesize_myanmar(text: str, out_wav: Path) -> None:
    import asyncio
    from local_myanmar_tts import synthesize_local_burmese_speech

    audio = asyncio.run(synthesize_local_burmese_speech(text))
    out_wav.write_bytes(audio)


def synthesize(engine: str, text: str, voice_key: str, out_wav: str | Path) -> None:
    """Write a mono WAV for one sentence; caller normalizes it to Studio format."""
    out = Path(out_wav)
    out.parent.mkdir(parents=True, exist_ok=True)
    if engine == "myanmar":
        _synthesize_myanmar(text, out)
    elif engine == "nara":
        _synthesize_nara(text, voice_key, out)
    else:
        raise ValueError("Unknown local TTS engine")
