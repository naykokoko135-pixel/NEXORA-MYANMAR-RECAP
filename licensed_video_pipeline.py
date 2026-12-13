"""Download and make a short preview from an explicitly reusable Commons video."""
from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlparse

MAX_SOURCE_BYTES = 1024 * 1024 * 1024
MAX_PREVIEW_SOURCE_BYTES = 80 * 1024 * 1024
MAX_PREVIEW_SECONDS = 45
ALLOWED_HOST = "upload.wikimedia.org"
ALLOWED_PREVIEW_HOSTS = {ALLOWED_HOST, "raw.githubusercontent.com"}

MAX_DOWNLOAD_ATTEMPTS = 8
MAX_RETRY_WAIT_SECONDS = 600

# Mirrors the exact Commons license URI allowlist used by clip_source_finder.
ALLOWED_COMMONS_LICENSE_URLS = {
    f"{scheme}://creativecommons.org/publicdomain/{family}/1.0/"
    for scheme in ("http", "https")
    for family in ("zero", "mark")
}
for _scheme in ("http", "https"):
    for _family in ("by", "by-sa"):
        for _version in ("1.0", "2.0", "2.5", "3.0", "4.0"):
            ALLOWED_COMMONS_LICENSE_URLS.add(
                f"{_scheme}://creativecommons.org/licenses/{_family}/{_version}/"
            )


def retry_delay_seconds(attempt: int, retry_after: str | None = None) -> float:
    """Exponential retry delay, honoring numeric or HTTP-date Retry-After values."""
    from datetime import datetime, timezone
    from email.utils import parsedate_to_datetime

    base = min(MAX_RETRY_WAIT_SECONDS, 15.0 * (2 ** max(0, int(attempt))))
    if not retry_after:
        return base
    try:
        server_wait = float(retry_after)
    except (TypeError, ValueError):
        try:
            server_wait = (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return base
    return max(base, min(MAX_RETRY_WAIT_SECONDS, max(0.0, server_wait)))


class LicensedClipError(ValueError):
    """Raised when a reusable video cannot safely be processed."""


def choose_matching_source(query: str, sources: list[dict], alternate_titles: list[str] | None = None) -> dict | None:
    """Choose only a strong match to the requested title or a verified title alias."""
    title_queries = [query, *(alternate_titles or [])]
    query_terms = []
    for value in title_queries:
        terms = {x for x in re.findall(r"[a-z0-9]+", str(value).lower()) if len(x) > 2}
        # Ignore short/ambiguous aliases rather than letting them admit unrelated files.
        if len(terms) >= 2 and terms not in query_terms:
            query_terms.append(terms)
    if not query_terms:
        return None
    ranked = []
    for source in sources:
        title = str(source.get("title", "")).lower().replace("_", " ")
        title_terms = set(re.findall(r"[a-z0-9]+", title))
        score = max(len(terms & title_terms) / len(terms) for terms in query_terms)
        if score >= 0.75:
            ranked.append((score, source))
    return max(ranked, key=lambda item: item[0])[1] if ranked else None


def render_licensed_preview(source: dict, output_path: str | Path, platform: str = "youtube") -> Path:
    """Fetch only Commons upload-host media with an explicitly verified reuse license."""
    from urllib.request import Request, HTTPRedirectHandler, build_opener
    import imageio_ffmpeg

    license_url = str(source.get("license_url") or "").strip()
    if (
        license_url not in ALLOWED_COMMONS_LICENSE_URLS
        or source.get("license_verified") is not True
        or source.get("download_enabled") is not True
    ):
        raise LicensedClipError(
            "Commons Preview ကို ခွင့်ပြုထားသော License URL နှင့် အတည်ပြုထားသော metadata ပါမှသာ ခွင့်ပြုပါတယ်။"
        )
    url = str(source.get("url", ""))
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_PREVIEW_HOSTS or parsed.username or parsed.password:
        raise LicensedClipError("ခွင့်ပြုထားသော Wikimedia upload ရင်းမြစ်မဟုတ်ပါ။")
    class CommonsRedirectHandler(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            redirected = urlparse(newurl)
            if redirected.scheme != "https" or redirected.hostname not in ALLOWED_PREVIEW_HOSTS:
                raise LicensedClipError("ခွင့်မပြုထားသော Redirect ကို ပိတ်လိုက်ပါတယ်။")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    try:
        request = Request(url, headers={"User-Agent": "NEXORA-Myanmar-Recap/1.0"})
        opener = build_opener(CommonsRedirectHandler)
        with opener.open(request, timeout=25) as response:
            data = response.read(MAX_PREVIEW_SOURCE_BYTES + 1)
    except LicensedClipError:
        raise
    except Exception as exc:
        raise LicensedClipError("Commons Video ကို ဒေါင်းလုဒ်မလုပ်နိုင်ပါ။") from exc
    if not data or len(data) > MAX_PREVIEW_SOURCE_BYTES:
        raise LicensedClipError("Video ဖိုင်သည် ဗလာဖြစ်နေခြင်း သို့မဟုတ် 80 MB ထက်ကြီးနေပါတယ်။")

    dimensions = {"youtube": (1280, 720), "facebook": (864, 1080), "tiktok": (720, 1280)}
    if platform not in dimensions:
        raise LicensedClipError("Platform သည် youtube/facebook/tiktok ဖြစ်ရပါမယ်။")
    width, height = dimensions[platform]
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    suffix = ".webm" if str(source.get("mime", "")).lower() == "video/webm" else ".mp4"
    with tempfile.TemporaryDirectory(prefix="nexora_licensed_") as temp:
        input_path = Path(temp) / ("source" + suffix)
        input_path.write_bytes(data)
        command = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(input_path), "-t", str(MAX_PREVIEW_SECONDS),
            "-map", "0:v:0", "-map", "0:a?", "-vf",
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p",
            "-r", "25", "-c:v", "libx264", "-preset", "veryfast", "-crf", "25",
            "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(target),
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=180, check=False)
        except subprocess.TimeoutExpired as exc:
            raise LicensedClipError("Video ပြင်ဆင်ချိန် ၃ မိနစ်ကျော်သွားပါတယ်။") from exc
        if result.returncode or not target.exists() or not target.stat().st_size:
            raise LicensedClipError("Commons Video ကို MP4 ပြောင်းမရပါ။")
    return target


def download_licensed_source(source: dict, output_path: str | Path, max_bytes: int = MAX_SOURCE_BYTES) -> Path:
    """Reliably fetch an explicitly reusable Commons video with safe resume/retry.

    This handles ordinary transport failures only. It does not bypass DRM, authentication,
    paywalls, robots/access controls, or provider restrictions.
    """
    from urllib.error import HTTPError
    from urllib.request import Request, HTTPRedirectHandler, build_opener
    import time

    license_url = str(source.get("license_url") or "").strip()
    if (
        license_url not in ALLOWED_COMMONS_LICENSE_URLS
        or source.get("license_verified") is not True
        or source.get("download_enabled") is not True
    ):
        raise LicensedClipError(
            "Commons Auto-download ကို ခွင့်ပြုထားသော License URL နှင့် အတည်ပြုထားသော metadata ပါမှသာ ခွင့်ပြုပါတယ်။"
        )
    parsed = urlparse(str(source.get("url", "")))
    if parsed.scheme != "https" or parsed.hostname != ALLOWED_HOST or parsed.username or parsed.password:
        raise LicensedClipError("Wikimedia Commons တရားဝင် upload host မဟုတ်ပါ။")
    if not isinstance(max_bytes, int) or max_bytes < 1 or max_bytes > MAX_SOURCE_BYTES:
        raise LicensedClipError("Download အရွယ်အစားကန့်သတ်ချက် မမှန်ပါ။")
    declared_size = int(source.get("size", 0) or 0)
    if declared_size > max_bytes:
        raise LicensedClipError("Commons Video သည် Server Download ကန့်သတ်ချက်ထက် ကြီးနေပါတယ်။")

    class SafeRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            target = urlparse(newurl)
            if target.scheme != "https" or target.hostname != ALLOWED_HOST or target.username or target.password:
                raise LicensedClipError("ခွင့်မပြုထားသော Download Redirect ကို ပိတ်ထားပါတယ်။")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = build_opener(SafeRedirect)
    target_path = Path(output_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = target_path.with_suffix(target_path.suffix + ".part")
    user_agent = "NEXORA-Myanmar-Recap/1.0 (licensed download)"
    last_error = None

    for attempt in range(MAX_DOWNLOAD_ATTEMPTS):
        offset = temporary_path.stat().st_size if temporary_path.exists() else 0
        if offset > max_bytes:
            temporary_path.unlink(missing_ok=True)
            raise LicensedClipError("Partial download သည် အရွယ်အစားကန့်သတ်ချက်ထက် ကျော်နေပါတယ်။")
        headers = {"User-Agent": user_agent, "Accept": "video/*,application/octet-stream;q=0.9,*/*;q=0.1"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        request = Request(str(source["url"]), headers=headers)
        try:
            with opener.open(request, timeout=45) as response:
                status = getattr(response, "status", response.getcode())
                content_type = str(response.headers.get("Content-Type", "")).lower().split(";", 1)[0].strip()
                if not (content_type.startswith("video/") or content_type in {"application/octet-stream", "binary/octet-stream"}):
                    raise LicensedClipError("Server က Video Content-Type မပေးပါ။")

                # A server may ignore Range and return the whole file (200). Restart safely.
                if offset and status != 206:
                    offset = 0
                content_range = str(response.headers.get("Content-Range") or "")
                if status == 206 and offset and not content_range.lower().startswith(f"bytes {offset}-"):
                    raise LicensedClipError("Server ၏ Range response သည် မကိုက်ညီပါ။")
                content_length = response.headers.get("Content-Length")
                if content_length and int(content_length) + offset > max_bytes:
                    raise LicensedClipError("Video သည် Server Download ကန့်သတ်ချက်ထက် ကြီးနေပါတယ်။")

                mode = "ab" if offset and status == 206 else "wb"
                with temporary_path.open(mode) as output:
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        if output.tell() + len(chunk) > max_bytes:
                            raise LicensedClipError("Video သည် Server Download ကန့်သတ်ချက်ထက် ကြီးနေပါတယ်။")
                        output.write(chunk)
                    output.flush()

            total = temporary_path.stat().st_size if temporary_path.exists() else 0
            if total <= 0:
                raise LicensedClipError("Download Video ဖိုင်သည် ဗလာဖြစ်နေပါတယ်။")
            if declared_size and total != declared_size:
                raise OSError(f"Incomplete download: expected {declared_size} bytes, got {total}")
            temporary_path.replace(target_path)
            return target_path
        except LicensedClipError:
            temporary_path.unlink(missing_ok=True)
            raise
        except HTTPError as exc:
            last_error = exc
            # Access denied/not found is not a transient transport failure.
            if exc.code in {401, 403, 404, 410}:
                temporary_path.unlink(missing_ok=True)
                raise LicensedClipError(f"ခွင့်ပြုထားသော Media Endpoint က HTTP {exc.code} ပြန်ပေးပါတယ်။") from exc
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            server_wait = retry_delay_seconds(attempt, retry_after)
        except Exception as exc:
            last_error = exc
            server_wait = retry_delay_seconds(attempt)
        if attempt < MAX_DOWNLOAD_ATTEMPTS - 1:
            # Exponential backoff: 15s, 30s, 60s, 2m, 4m, 8m, then 10m.
            # Respect Retry-After when it asks us to wait longer.
            time.sleep(server_wait)

    raise LicensedClipError("ခွင့်ပြုထားသော Commons Video ကို Retry/Resume ၈ ကြိမ်ပြီးသော်လည်း Download မအောင်မြင်ပါ။") from last_error
