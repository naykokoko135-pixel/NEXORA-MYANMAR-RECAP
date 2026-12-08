"""Create a short narrated preview from a reusable Wikimedia Commons video.

The narration is creator-supplied and generated with the project's Burmese TTS.
The source video's original audio is deliberately discarded.
"""
from __future__ import annotations

import re
from html import unescape
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from licensed_video_pipeline import ALLOWED_HOST, ALLOWED_COMMONS_LICENSE_URLS, MAX_SOURCE_BYTES, LicensedClipError


def _clean_attribution_value(value: object) -> str:
    """Remove markup from Commons extmetadata before writing a plain-text credit note."""
    text = unescape(str(value or ""))
    text = re.sub(r"<[^>]*>", " ", text)
    return " ".join(text.split())


def build_licensed_attribution_note(source: dict, work_title: str, metadata_source: str = "") -> str:
    """Create a reusable plain-text attribution/checklist for the selected Commons file."""
    if not isinstance(source, dict):
        raise LicensedClipError("Footage attribution metadata မမှန်ကန်ပါ။")
    fields = [
        ("Project title", work_title),
        ("Commons file", _clean_attribution_value(source.get("title"))),
        ("Creator / Artist", _clean_attribution_value(source.get("artist")) or "Not supplied — verify on source page"),
        ("Attribution text", _clean_attribution_value(source.get("attribution")) or "Not supplied — create attribution from the source page"),
        ("License", _clean_attribution_value(source.get("license")) or "Not supplied — do not publish until verified"),
        ("Usage terms", _clean_attribution_value(source.get("usage_terms")) or "Check the source page for full terms"),
        ("Commons source page", str(source.get("source_page") or "")),
        ("Wikidata metadata source", str(metadata_source or "")),
    ]
    lines = [
        "NEXORA — FOOTAGE ATTRIBUTION NOTE",
        "Use this as a credit checklist, not as legal advice.",
        "",
    ]
    lines.extend(f"{label}: {value}" for label, value in fields)
    lines.extend([
        "",
        "Before publishing:",
        "- Confirm the downloaded file is the same work shown on the Commons source page.",
        "- Verify the exact license version and follow attribution requirements.",
        "- For CC BY-SA, check Share-Alike requirements for adaptations.",
        "- Keep the creator name, source link, license, and any required changes/credit text.",
        "- Manually inspect the clip; file-title matching does not prove scene accuracy.",
    ])
    return "\n".join(lines) + "\n"


def _subtitle_duration_seconds(subtitles_srt: str) -> float:
    """Read the final SRT cue end time; reject malformed timing rather than truncate narration."""
    end_times = re.findall(r"-->\s*(\d{2}):(\d{2}):(\d{2}),(\d{3})", subtitles_srt)
    if not end_times:
        raise LicensedClipError("SRT အဆုံးအချိန်ကို မဖတ်နိုင်ပါ။")
    last = end_times[-1]
    return int(last[0]) * 3600 + int(last[1]) * 60 + int(last[2]) + int(last[3]) / 1000


def render_licensed_narrated_preview(
    source: dict,
    narration_mp3: bytes,
    subtitles_srt: str,
    output_path: str | Path,
    platform: str = "youtube",
    max_duration_seconds: int = 90,
) -> Path:
    """Render licensed footage with Burmese narration and SRT up to the validated duration cap."""
    from urllib.request import Request, HTTPRedirectHandler, build_opener
    import imageio_ffmpeg

    license_url = str(source.get("license_url") or "").strip()
    if (
        license_url not in ALLOWED_COMMONS_LICENSE_URLS
        or source.get("license_verified") is not True
        or source.get("download_enabled") is not True
    ):
        raise LicensedClipError("လိုင်စင် URL နှင့် reuse metadata ကို အတည်မပြုနိုင်ပါ။")
    url = str(source.get("url", ""))
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != ALLOWED_HOST or parsed.username or parsed.password:
        raise LicensedClipError("ခွင့်ပြုထားသော Wikimedia upload ရင်းမြစ်မဟုတ်ပါ။")
    if not narration_mp3 or len(narration_mp3) > 45 * 1024 * 1024:
        raise LicensedClipError("Narration MP3 သည် ဗလာဖြစ်နေခြင်း သို့မဟုတ် 45 MB ထက်ကြီးနေပါတယ်။")
    if not isinstance(subtitles_srt, str) or not subtitles_srt.strip() or "-->" not in subtitles_srt:
        raise LicensedClipError("မြန်မာ SRT စာတန်းပုံစံ မမှန်ပါ။")
    if not isinstance(max_duration_seconds, int) or isinstance(max_duration_seconds, bool) or not 1 <= max_duration_seconds <= 1200:
        raise LicensedClipError("Recap ကြာချိန်သည် 1 မှ 1,200 စက္ကန့်အတွင်း ဖြစ်ရပါမယ်။")
    subtitle_duration = _subtitle_duration_seconds(subtitles_srt)
    if subtitle_duration > max_duration_seconds:
        raise LicensedClipError(f"အသံ/SRT ကြာချိန် {max_duration_seconds} စက္ကန့်ထက် ကျော်နေပါတယ်။ Script ကို အပိုင်းခွဲပါ။")
    srt_data = subtitles_srt.encode("utf-8")
    if len(srt_data) > 1024 * 1024:
        raise LicensedClipError("SRT ဖိုင်သည် 1 MB ထက်ကြီးနေပါတယ်။")

    dimensions = {"youtube": (1280, 720), "facebook": (864, 1080), "tiktok": (720, 1280)}
    if platform not in dimensions:
        raise LicensedClipError("Platform သည် youtube/facebook/tiktok ဖြစ်ရပါမယ်။")
    width, height = dimensions[platform]

    class CommonsRedirectHandler(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            redirected = urlparse(newurl)
            if redirected.scheme != "https" or redirected.hostname != ALLOWED_HOST:
                raise LicensedClipError("ခွင့်မပြုထားသော Redirect ကို ပိတ်လိုက်ပါတယ်။")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    try:
        request = Request(url, headers={"User-Agent": "NEXORA-Myanmar-Recap/1.0"})
        opener = build_opener(CommonsRedirectHandler)
        with opener.open(request, timeout=25) as response:
            source_data = response.read(MAX_SOURCE_BYTES + 1)
    except LicensedClipError:
        raise
    except Exception as exc:
        raise LicensedClipError("Commons Video ကို ဒေါင်းလုဒ်မလုပ်နိုင်ပါ။") from exc
    if not source_data or len(source_data) > MAX_SOURCE_BYTES:
        raise LicensedClipError("Video ဖိုင်သည် ဗလာဖြစ်နေခြင်း သို့မဟုတ် 80 MB ထက်ကြီးနေပါတယ်။")

    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    suffix = ".webm" if str(source.get("mime", "")).lower() == "video/webm" else ".mp4"
    with tempfile.TemporaryDirectory(prefix="nexora_narrated_") as temp:
        work = Path(temp)
        video_path = work / ("source" + suffix)
        audio_path = work / "narration.mp3"
        srt_path = work / "captions.srt"
        video_path.write_bytes(source_data)
        audio_path.write_bytes(narration_mp3)
        srt_path.write_bytes(srt_data)
        # Require real moving-video footage to cover the narration. Never freeze/loop a still or short clip.
        probe = subprocess.run(
            [ffmpeg, "-hide_banner", "-i", str(video_path)],
            capture_output=True, text=True, timeout=30, check=False,
        )
        probe_text = probe.stderr or probe.stdout
        duration_match = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", probe_text)
        if "Video:" not in probe_text or not duration_match:
            raise LicensedClipError("ရင်းမြစ်သည် ဖတ်ရှုနိုင်သော Video Footage မဟုတ်ပါ။ Still Image ကို MP4 အဖြစ် မပြောင်းပါ။")
        source_duration = (
            int(duration_match.group(1)) * 3600
            + int(duration_match.group(2)) * 60
            + float(duration_match.group(3))
        )
        if source_duration + 0.5 < subtitle_duration:
            raise LicensedClipError(
                f"မူရင်း Video ကြာချိန် ({source_duration:.1f}s) သည် Narration/SRT ({subtitle_duration:.1f}s) ထက်တိုနေပါတယ်။ "
                "Footage ကို loop မလုပ်ဘဲ MP4 ထုတ်မှု ရပ်ထားပါတယ်။ ပိုရှည်သော Video လိုအပ်ပါတယ်။"
            )
        command = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(video_path),
            "-i", str(audio_path), "-i", str(srt_path),
            "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0",
            "-vf",
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p",
            "-r", "25", "-c:v", "libx264", "-preset", "veryfast", "-crf", "25",
            "-c:a", "aac", "-b:a", "128k", "-c:s", "mov_text",
            "-metadata:s:s:0", "language=bur", "-t", str(max_duration_seconds), "-shortest",
            "-movflags", "+faststart", str(target),
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=900, check=False)
        except subprocess.TimeoutExpired as exc:
            raise LicensedClipError("Video ပြင်ဆင်ချိန် ၁၅ မိနစ်ကျော်သွားပါတယ်။") from exc
        if result.returncode or not target.exists() or not target.stat().st_size:
            raise LicensedClipError("Narration ပါသော MP4 ကို မထုတ်နိုင်ပါ။")
    return target
