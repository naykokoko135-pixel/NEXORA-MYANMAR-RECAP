"""Free CPU/online TTS smoke tests. Produces measured WAV, MP3 and SRT artifacts."""
from __future__ import annotations

import argparse
import array
import asyncio
import math
import os
import subprocess
import sys
import wave
from pathlib import Path

TEXT = "မင်္ဂလာပါ။ ဒီနေ့ NEXORA မြန်မာအသံ စမ်းသပ်မှုကို ပြုလုပ်နေပါတယ်။"
OUT = Path("tts-smoke-output")


def write_wav(samples, sample_rate: int, path: Path) -> float:
    import numpy as np

    array = np.asarray(samples, dtype=np.float32).reshape(-1)
    if array.size < int(sample_rate * 0.15) or not np.isfinite(array).all():
        raise RuntimeError(f"Invalid/empty audio: {path}")
    peak = float(np.max(np.abs(array)))
    if peak < 1e-5:
        raise RuntimeError(f"Silent audio: {path}")
    pcm = (np.clip(array, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as wav:
        wav.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm.tobytes())
    return array.size / sample_rate


def convert_and_caption(wav_path: Path, label: str) -> None:
    mp3_path = wav_path.with_suffix(".mp3")
    srt_path = wav_path.with_suffix(".srt")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(wav_path), "-c:a", "libmp3lame", "-b:a", "128k", str(mp3_path)],
        check=True,
    )
    with wave.open(str(wav_path), "rb") as wav:
        duration = wav.getnframes() / wav.getframerate()
        pcm = array.array("h")
        pcm.frombytes(wav.readframes(wav.getnframes()))
    if not pcm or max(abs(sample) for sample in pcm) < 32:
        raise RuntimeError(f"Silent WAV output: {label}")
    if not math.isfinite(duration) or duration <= 0 or mp3_path.stat().st_size < 1000:
        raise RuntimeError(f"Invalid MP3/WAV output: {label}")
    end_ms = int(duration * 1000)
    hh, rem = divmod(end_ms, 3_600_000)
    mm, rem = divmod(rem, 60_000)
    ss, ms = divmod(rem, 1000)
    stamp = f"{hh:02}:{mm:02}:{ss:02},{ms:03}"
    srt_path.write_text(f"1\n00:00:00,000 --> {stamp}\n{TEXT}\n", encoding="utf-8")
    print(f"PASS {label}: {duration:.2f}s WAV, {mp3_path.stat().st_size} bytes MP3, measured SRT")


def run_edge() -> None:
    import edge_tts

    OUT.mkdir(exist_ok=True)
    async def one(voice: str) -> None:
        mp3 = OUT / f"edge-{voice}.mp3"
        await edge_tts.Communicate(TEXT, voice).save(str(mp3))
        if not mp3.exists() or mp3.stat().st_size < 1000:
            raise RuntimeError(f"Edge TTS returned empty audio for {voice}")
        wav = mp3.with_suffix(".wav")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(mp3), "-ar", "24000", "-ac", "1", str(wav)], check=True)
        convert_and_caption(wav, f"Edge {voice}")
    async def main() -> None:
        for voice in ("my-MM-NilarNeural", "my-MM-ThihaNeural"):
            await one(voice)
    asyncio.run(main())


def run_gtts() -> None:
    from gtts import gTTS

    OUT.mkdir(exist_ok=True)
    mp3 = OUT / "gtts-my.mp3"
    gTTS(TEXT, lang="my").save(str(mp3))
    if not mp3.exists() or mp3.stat().st_size < 1000:
        raise RuntimeError("gTTS Burmese returned empty audio")
    wav = OUT / "gtts-my.wav"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(mp3), "-ar", "24000", "-ac", "1", str(wav)], check=True)
    convert_and_caption(wav, "gTTS Burmese")


def run_myanmar() -> None:
    sys.path.insert(0, str(Path.cwd()))
    os.environ["NEXORA_LOCAL_TTS_ENABLED"] = "1"
    os.environ.setdefault("NEXORA_LOCAL_TTS_DEVICE", "cpu")
    from local_myanmar_tts import synthesize_local_burmese_speech

    OUT.mkdir(exist_ok=True)
    data = asyncio.run(synthesize_local_burmese_speech(TEXT))
    wav = OUT / "myanmartts-local.wav"
    wav.write_bytes(data)
    with wave.open(str(wav), "rb") as f:
        if f.getnchannels() != 1 or f.getsampwidth() != 2 or f.getframerate() != 44100:
            raise RuntimeError("MyanmarTTS adapter returned unexpected WAV format")
        if f.getnframes() < int(f.getframerate() * 0.15):
            raise RuntimeError("MyanmarTTS adapter returned too little audio")
    convert_and_caption(wav, "MyanmarTTS local CPU")


def run_nara(voice: str, model_dir: Path) -> None:
    OUT.mkdir(exist_ok=True)
    repo_dir = model_dir.parent.parent
    wav = OUT / f"nara-{voice}.wav"
    command = [
        sys.executable,
        str(repo_dir / "synthesize.py"),
        "--voice", voice,
        "--text", TEXT,
        "--output", str(wav.resolve()),
        "--threads", "2",
    ]
    subprocess.run(command, cwd=str(repo_dir), check=True, timeout=600)
    if not wav.is_file() or wav.stat().st_size < 1000:
        raise RuntimeError(f"Nara Mini {voice} did not create a WAV file")
    with wave.open(str(wav), "rb") as f:
        if f.getnchannels() != 1 or f.getsampwidth() != 2 or f.getframerate() != 24000:
            raise RuntimeError(f"Nara Mini {voice} returned an unexpected WAV format")
    convert_and_caption(wav, f"Nara Mini {voice}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("backend", choices=["edge", "gtts", "myanmar", "nara"])
    parser.add_argument("--voice", default="shoon")
    parser.add_argument("--model-dir", type=Path, default=Path("nara-mini-v1/onnx"))
    args = parser.parse_args()
    if args.backend == "edge":
        run_edge()
    elif args.backend == "gtts":
        run_gtts()
    elif args.backend == "myanmar":
        run_myanmar()
    else:
        run_nara(args.voice, args.model_dir)


if __name__ == "__main__":
    main()
