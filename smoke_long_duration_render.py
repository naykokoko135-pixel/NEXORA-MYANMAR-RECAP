"""Long-duration renderer stress tests using a licensed moving-footage preview.

The source is loop-extended solely to stress the renderer for 4 and 25 minutes.
This is NOT a story-recap quality test and does not imply that repeating footage
is acceptable for a published recap. Silent synthetic narration tracks isolate
video encoding, audio muxing, source-coverage checks and burned-caption timing.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import imageio_ffmpeg
from source_video_renderer import render_user_source_video

ROOT = Path("licensed-movie-smoke-artifacts")
OUT = ROOT / "long-duration"
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
BURMESE_CAPTION = "NEXORA အရှည် Video စမ်းသပ်မှု — မူရင်း Footage နှင့် အဝါရောင်စာတန်း"


def run(command: list[str], timeout: int = 1800) -> None:
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(
            "FFmpeg command failed: " + (result.stderr or result.stdout)[-5000:]
        )


def make_srt(path: Path, duration: int) -> None:
    blocks = []
    index = 1
    for start in range(0, duration, 4):
        end = min(start + 3.8, duration)
        def stamp(value: float) -> str:
            total_ms = int(value * 1000)
            h, rem = divmod(total_ms, 3_600_000)
            m, rem = divmod(rem, 60_000)
            s, ms = divmod(rem, 1000)
            return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
        blocks.append(f"{index}\n{stamp(start)} --> {stamp(end)}\n{BURMESE_CAPTION}")
        index += 1
    path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8-sig")


def probe(path: Path) -> dict:
    result = subprocess.run(
        [FFMPEG.replace("ffmpeg", "ffprobe"), "-v", "error",
         "-show_entries", "stream=codec_type,width,height",
         "-show_entries", "format=duration,size", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    return json.loads(result.stdout)


def main() -> None:
    preview = ROOT / "licensed-source-preview.mp4"
    if not preview.is_file() or preview.stat().st_size == 0:
        raise RuntimeError("Licensed moving-footage preview is missing.")
    OUT.mkdir(parents=True, exist_ok=True)
    cases = [
        {"name": "tiktok-4min", "duration": 240, "platform": "tiktok", "width": 720, "height": 1280},
        {"name": "youtube-25min", "duration": 1500, "platform": "youtube", "width": 1280, "height": 720},
    ]
    report = []
    for case in cases:
        name, duration = case["name"], case["duration"]
        source = OUT / f"{name}-licensed-footage.mp4"
        audio = OUT / f"{name}-silent-narration-test.mp3"
        srt = OUT / f"{name}.srt"
        final = OUT / f"nexora-{name}.mp4"
        print(f"BUILD source footage: {name}, {duration}s", flush=True)
        run([
            FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
            "-stream_loop", "-1", "-i", str(preview), "-t", str(duration),
            "-an", "-vf",
            f"scale={case['width']}:{case['height']}:force_original_aspect_ratio=decrease,"
            f"pad={case['width']}:{case['height']}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=25,format=yuv420p",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
            "-movflags", "+faststart", str(source),
        ], timeout=1800)
        print(f"BUILD timed synthetic audio and SRT: {name}", flush=True)
        run([
            FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-t", str(duration), "-c:a", "libmp3lame", "-b:a", "32k", str(audio),
        ], timeout=300)
        make_srt(srt, duration)
        print(f"RENDER production source renderer: {name}", flush=True)
        render_user_source_video(
            source, (audio.name, audio.read_bytes()), (srt.name, srt.read_bytes()),
            final, case["platform"], 0.0, True, float(duration),
            "cinematic", "raw", "none", None, 0.18, True, None,
            "bottom-right", "yellow", True, 0.6, "720p",
        )
        info = probe(final)
        streams = info.get("streams", [])
        video = next((x for x in streams if x.get("codec_type") == "video"), None)
        audio_stream = next((x for x in streams if x.get("codec_type") == "audio"), None)
        actual = float(info.get("format", {}).get("duration", 0))
        if not video or not audio_stream:
            raise RuntimeError(f"{name}: final MP4 missing video or audio stream")
        if (video.get("width"), video.get("height")) != (case["width"], case["height"]):
            raise RuntimeError(f"{name}: wrong dimensions: {video}")
        if abs(actual - duration) > 1.5:
            raise RuntimeError(f"{name}: expected {duration}s, got {actual:.2f}s")
        report.append({
            "case": name, "duration_seconds": actual,
            "resolution": f"{video['width']}x{video['height']}",
            "video_codec": video.get("codec_name"),
            "audio_codec": audio_stream.get("codec_name"),
            "size_bytes": int(info.get("format", {}).get("size", 0)),
            "caption_cues": duration // 4,
            "note": "Repeated CC BY source footage and silent synthetic audio; renderer stress test only.",
        })
        print(f"PASS {name}: {actual:.2f}s {video['width']}x{video['height']}", flush=True)
    (OUT / "long-duration-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
