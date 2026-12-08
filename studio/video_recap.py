"""Video-first recap source analysis.

Uploaders are responsible for having the right to use their video; no ownership/license metadata check is performed.
The module probes the real video stream, submits the complete video (including audio) for multimodal
analysis, and maps narration scenes to source timestamps. It never creates still-image substitutes.
"""
import hashlib
import json
import mimetypes
import os
import time
import re
import subprocess
import threading
from pathlib import Path

import requests

from .base import config
from . import resilience, store


# Feature-length source uploads are streamed to disk; keep a configurable safety ceiling.
# 2 GiB supports long 1080p animation while avoiding unbounded disk exhaustion on Render.
MAX_SOURCE_BYTES = max(16 * 1024 * 1024, int(os.getenv("NEXORA_MAX_SOURCE_BYTES", str(2 * 1024 * 1024 * 1024))))

def source_limit_mb() -> int:
    return MAX_SOURCE_BYTES // (1024 * 1024)


_UPLOAD_LOCKS = {}
_UPLOAD_LOCKS_GUARD = threading.Lock()


def project_upload_lock(project_id: int):
    with _UPLOAD_LOCKS_GUARD:
        return _UPLOAD_LOCKS.setdefault(int(project_id), threading.Lock())


def upload_in_progress(project_id: int) -> bool:
    return project_upload_lock(project_id).locked()


class VideoSourceError(RuntimeError):
    pass


class SourceMissing(VideoSourceError):
    """The project has no usable source video; ``code`` says why so the UI/log can give the right instruction."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


SOURCE_EXTS = ("mp4", "mov", "webm", "avi", "mpg")


def source_for_project(project_id):
    """Return source metadata and restore the original video from private object storage when configured.

    The stored absolute path can be stale (data directory moved, project renamed); the canonical ``source_video.<ext>`` inside the
    project folder is used when the recorded path no longer exists.
    """
    meta = store.read_json_file(project_id, "source_video")
    if not meta:
        return None
    media = store.file_path(project_id, "source_video_media")
    if media and media.is_file():
        meta["path"] = str(media)
    elif not Path(meta.get("path", "")).is_file():
        try:
            pdir = store.project_path(project_id)
        except KeyError:
            pdir = None
        for ext in SOURCE_EXTS if pdir else ():
            cand = pdir / f"source_video.{ext}"
            if cand.is_file():
                meta["path"] = str(cand)
                break
    return meta


def require_source(project_id, data_dir):
    """(meta, Path) of the attached source video, or raise ``SourceMissing`` with the precise cause."""
    meta = source_for_project(project_id)
    if not meta:
        raise SourceMissing("not_attached", "No moving-video source is attached; automatic title-based source discovery must run before analysis. Still images and generated graphics are not accepted.")
    path = Path(meta.get("path", ""))
    if not path.is_file():
        raise SourceMissing("file_missing", "The previously discovered moving-video source is no longer available on the server; automatic title-based source discovery must run again.")
    from . import core
    if not core.is_within(path, Path(data_dir)):
        raise SourceMissing("outside_data_dir", "The recorded source video path is outside the server data directory (DATA_DIR changed?). Upload the video again.")
    return meta, path


def probe(path):
    p = Path(path)
    if not p.is_file() or p.stat().st_size < 16 or p.stat().st_size > MAX_SOURCE_BYTES:
        raise VideoSourceError(f"Video source is missing, empty, or exceeds the {source_limit_mb()} MB limit")
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(p)],
            capture_output=True, text=True, timeout=45, check=True,
        )
        data = json.loads(r.stdout)
    except Exception as exc:
        raise VideoSourceError("ffprobe could not read this video file") from exc
    streams = [s for s in data.get("streams", []) if s.get("codec_type") == "video"]
    if not streams:
        raise VideoSourceError("Uploaded file has no video stream")
    v = streams[0]
    try:
        duration = float(data.get("format", {}).get("duration") or v.get("duration") or 0)
        width, height = int(v["width"]), int(v["height"])
    except (TypeError, ValueError, KeyError):
        raise VideoSourceError("Video metadata is incomplete")
    if duration < 5 or width < 160 or height < 120:
        raise VideoSourceError("Video must be at least 5 seconds and 160x120 pixels")
    return {"duration": duration, "width": width, "height": height, "codec": v.get("codec_name", ""),
            "size": p.stat().st_size, "fps": v.get("avg_frame_rate", ""), "has_audio": any(s.get("codec_type") == "audio" for s in data.get("streams", []))}


GEMINI_FILES = "https://generativelanguage.googleapis.com"
MAX_HTTP_ATTEMPTS = 5
# Upload/status calls do not run any model, so they have their own breaker scope: an overloaded model must never block them.
FILES_SCOPE = "files-api"


def vision_model() -> str:
    """Primary video model id. Retired ids are mapped before any request."""
    model = (os.getenv("NEXORA_VISION_MODEL") or config.GEMINI_DEFAULT_MODEL).strip()
    return config.GEMINI_RETIRED.get(model, model)


def vision_models() -> list[str]:
    """Primary + known video-capable Gemini fallbacks for transient model overloads.

    A 503 from one model is not evidence that every Gemini video model is unavailable.
    Keep the configured model first, then try current Flash video-understanding models.
    """
    configured = os.getenv("NEXORA_VISION_MODELS") or os.getenv("NEXORA_VISION_MODEL") or ""
    requested = [x.strip() for x in configured.split(",") if x.strip()] if configured else [vision_model()]
    candidates = requested + [config.GEMINI_DEFAULT_MODEL, *config.GEMINI_FALLBACK_MODELS]
    out = []
    for name in candidates:
        model = config.GEMINI_RETIRED.get(name, name)
        if model and model not in out:
            out.append(model)
    return out


def _gemini_key() -> str:
    from . import providers
    return providers.key_for("gemini")


# Failures that another model or another key may not share.
FAILOVER_MARKERS = ("http 401", "http 403", "http 404", "http 500", "http 502", "http 503", "http 504", "timed out", "timeout",
                    "request failed (", "gemini is suspended", "check gemini_api_key")


# The subset that clears by itself soon, so the job's normal retry is better than waiting for a quota reset.
TRANSIENT_MARKERS = ("http 500", "http 502", "http 503", "http 504", "timed out", "timeout", "request failed (", "(server:", "(network:")
# One segment may not walk the keys x models x retries grid for longer than this.
SEGMENT_BUDGET_S = max(300, int(os.getenv("NEXORA_SEGMENT_BUDGET_S", "1500")))


def _is_transient(error) -> bool:
    detail = str(error).lower()
    return any(marker in detail for marker in TRANSIENT_MARKERS)


def _check_budget(deadline):
    if deadline is not None and time.monotonic() > deadline:
        raise VideoSourceError(f"Gemini video analysis timed out: no key or model answered within {SEGMENT_BUDGET_S}s for this segment")


def _fails_over(error) -> bool:
    detail = str(error).lower()
    return any(marker in detail for marker in FAILOVER_MARKERS)


def _quota_pause(fp: str, model: str) -> dict | None:
    from . import quota
    return quota.pair_pause(fp, model)


def _log():
    from . import core
    return core.log


def _gemini_request(method, url, key, model, *, what, ignore_quota_pause=False, attempts=None, retry_timeouts=True, **kw):
    """One Gemini HTTP call with the same rules as the text router: breaker check, bounded jittered retries, quota pause, no secrets in errors."""
    from . import providers, quota
    fp = resilience.fingerprint(key)
    c = resilience.state("gemini", fp, model)
    if c:
        raise VideoSourceError(f"Gemini is suspended ({c['kind']}: {c.get('reason', '')[:120]}); no request was sent. "
                               + ("Replace the rejected GEMINI_API_KEY." if c["kind"] == "auth" else "Check NEXORA_VISION_MODEL." if c["kind"] == "model_missing" else "Retry later."))
    p = _quota_pause(fp, model) or (None if ignore_quota_pause else quota.get_pause("gemini"))
    if p:
        raise providers.QuotaPause(p["until"], "Video analysis; no request was sent.")
    last = None
    attempts = attempts or MAX_HTTP_ATTEMPTS
    for attempt in range(attempts):
        started = time.monotonic()
        if attempt and hasattr(kw.get("data"), "seek"):
            kw["data"].seek(0)  # the failed attempt consumed the stream; without this the retry uploads 0 bytes
        try:
            r = requests.request(method, url, **kw)
        except requests.exceptions.InvalidHeader:  # also a RequestException, so it must be caught before the network case
            kind, status, retry_after, detail = "auth", 0, None, f"{what}: GEMINI_API_KEY is malformed (illegal characters)"
        except requests.Timeout:
            kind, status, retry_after, detail = "timeout", 0, None, f"{what}: request timed out"
        except requests.RequestException as exc:
            kind, status, retry_after, detail = "network", 0, None, f"{what}: request failed ({type(exc).__name__})"
        except ValueError:
            raise VideoSourceError(f"{what}: GEMINI_API_KEY is malformed (illegal characters)")
        else:
            if r.status_code in (200, 201, 204):
                resilience.record_success("gemini", model, fp)
                return r
            text = providers._redact(r.text, "gemini")
            kind = providers._classify(r.status_code, r.text)
            status, detail = r.status_code, f"{what} failed (HTTP {r.status_code}): {text[:160]}"
            try:
                retry_after = float(r.headers.get("Retry-After"))
            except (TypeError, ValueError, AttributeError):
                retry_after = None
            if kind == "quota":
                _log().warning("%s: %s key %s quota (HTTP %s)", what, model, fp[:4], r.status_code)
                paused = quota.pause_pair(fp, model, text, retry_after, models=vision_models(), key_wide=model == FILES_SCOPE,
                                          fps=[resilience.fingerprint(k) for k in providers._provider_keys("gemini")])
                quota_id = re.search(r'"quotaId"\s*:\s*"([\w-]{1,100})"', r.text)
                raise providers.QuotaPause(paused["until"], f"{detail[:120]} [{model}; {quota_id.group(1) if quota_id else 'quota id not reported'}]")
        last = VideoSourceError(detail)
        _log().warning("%s: %s key %s %s (HTTP %s) after %.0fs, attempt %d/%d", what, model, fp[:4], kind, status or "-",
                       time.monotonic() - started, attempt + 1, attempts)
        resilience.record_failure("gemini", kind, status=status, key_fp=fp, model=model, detail=detail, per_key=True,
                                  trip=kind == "timeout" and not retry_timeouts)
        if kind not in resilience.TRANSIENT_KINDS or attempt == attempts - 1 or (kind == "timeout" and not retry_timeouts):
            hint = {"auth": " Check GEMINI_API_KEY (invalid, expired or lacks permission).", "model_missing": " Check NEXORA_VISION_MODEL / the configured Gemini model id."}.get(kind, "")
            raise VideoSourceError(detail + hint)
        resilience.sleep(resilience.backoff_delay(attempt, retry_after))
    raise last


def _mock_analysis(meta, title):
    """Deterministic offline stand-in for the multimodal analysis (NEXORA_AI_MOCK=1 only; never active on Render).

    Scenes are evenly spaced over the REAL probed duration with plainly labelled placeholder descriptions: timestamps and coverage are
    genuine, the story content is NOT AI-verified."""
    dur = float(meta["duration"])
    n = max(5, min(60, int(dur // 6)))
    step = dur / n
    scenes = [{"start": round(i * step, 2), "end": round((i + 1) * step, 2),
               "description": f"[MOCK] placeholder description of source segment {i + 1} of {n} of '{title}' covering {i * step:.0f}-{(i + 1) * step:.0f}s; not AI-verified.",
               "characters": ["Lead"], "actions": ["moves through the scene"], "dialogue": "", "setting": "unknown", "mood": "neutral", "importance": 3 if i in (0, n - 1) else 2, "certainty": "low"}
              for i in range(n)]
    return {"title_match": "uncertain", "title_evidence": "mock analysis", "overall_summary": f"[MOCK] {n} evenly spaced placeholder scenes over {dur:.0f}s. " * 8,
            "characters": [{"label": "Lead", "role": "placeholder", "motivation": "unknown", "evidence": "mock"}], "scenes": scenes,
            "story_sequence": [f"[MOCK ONLY — NOT REAL VIDEO UNDERSTANDING] event {i + 1}: " + ("placeholder observation only; real scene actions, character behaviour, dialogue and story causality require live multimodal AI analysis. " * 4) for i in range(n)], "story_notes": ("[MOCK ONLY — NOT REAL VIDEO UNDERSTANDING] " + " ".join((f"Segment {i + 1} at {i * step:.1f}s: placeholder scene observation; the real visual action, character behaviour, setting, transitions and story meaning must be supplied by live multimodal AI. " * 4) for i in range(n)))[:12000], "audio_transcript": [], "audio_speech_status": "uncertain", "recap_style": "action", "visual_medium": "live_action", "audio_notes": "MOCK ONLY: original speech was not analysed."}


def _analyse_entire_video(path, title, meta):
    """Try configured Gemini video keys in order; a quota-limited key must not block the next configured key."""
    if os.getenv("NEXORA_AI_MOCK") == "1" and not os.getenv("RENDER"):
        return _mock_analysis(meta, title), "mock"
    from . import providers

    keys = providers._provider_keys("gemini")
    if not keys:
        raise VideoSourceError("Full-video analysis needs GEMINI_API_KEY; add it in Render environment settings")
    failure, outage, pauses = None, None, []
    deadline = time.monotonic() + SEGMENT_BUDGET_S
    for index, key in enumerate(keys):
        _check_budget(deadline)
        try:
            return _analyse_entire_video_with_key(
                path, title, meta, key, ignore_quota_pause=(index > 0), deadline=deadline
            )
        except providers.QuotaPause as exc:
            pauses.append(exc)
        except VideoSourceError as exc:
            if not _fails_over(exc):
                raise
            failure = exc
            if _is_transient(exc):
                outage = exc
    if outage:  # an outage clears sooner than a quota: let the job's normal retry run
        raise outage
    if pauses:  # a rejected key or missing model elsewhere must not turn a quota wait into a failed job
        raise min(pauses, key=lambda x: x.until)  # resume as soon as the first key is usable again
    raise failure



def _parse_gemini_video_analysis(payload):
    """Parse Gemini's structured video response and reject incomplete scene reports."""
    if not isinstance(payload, dict):
        raise ValueError("Gemini response is not an object")
    candidates = payload.get("candidates") or []
    if not candidates or not isinstance(candidates[0], dict):
        raise ValueError("Gemini returned no candidate")
    candidate = candidates[0]
    parts = (candidate.get("content") or {}).get("parts") or []
    raw = "".join(part.get("text", "") for part in parts if isinstance(part, dict)).strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1] if "\n" in raw else raw[3:]
        if raw.endswith("```"):
            raw = raw[:-3]
        raw = raw.strip()
    data = json.loads(raw)
    scenes = data.get("scenes", []) if isinstance(data, dict) else []
    if not isinstance(data, dict) or not isinstance(scenes, list) or len(scenes) < 5:
        raise ValueError("Gemini returned fewer than five chronological scenes")
    return data


def _request_analysis_with_model_fallback(models, request_analysis, parse_analysis, prompt, compact_prompt, deadline=None):
    """Retry one already-uploaded Gemini file across compatible models on overload/invalid output."""
    from . import providers
    errors, pauses = [], []
    for candidate_model in models:
        _check_budget(deadline)
        try:
            try:
                return parse_analysis(request_analysis(prompt, 8192, candidate_model)), candidate_model
            except VideoSourceError as first_error:
                if _fails_over(first_error):
                    errors.append(f"{candidate_model}: {str(first_error)[:180]}")
                    continue
                try:
                    return parse_analysis(request_analysis(compact_prompt, 16384, candidate_model)), candidate_model
                except VideoSourceError as compact_error:
                    errors.append(f"{candidate_model}: {str(compact_error)[:180]}")
        except providers.QuotaPause as pause:
            pauses.append(pause)
    if pauses and not any(_is_transient(e) for e in errors):
        raise min(pauses, key=lambda x: x.until)
    errors += [f"quota: {str(p)[-120:]}" for p in pauses[:1]]
    raise VideoSourceError(
        "Gemini full-video analysis failed on all fallback models: "
        + " | ".join(errors)
    )


def _analyse_entire_video_with_key(path, title, meta, key, *, ignore_quota_pause=False, deadline=None):
    """Upload, analyse and clean up the complete source video using one consistent Gemini key."""
    configured_models = vision_models()
    fp = resilience.fingerprint(key)
    models = [m for m in configured_models if resilience.allow("gemini", fp, m)]
    if not models:  # nothing could analyse the file, so do not spend an upload on it
        c = resilience.state("gemini", fp, configured_models[0])
        raise VideoSourceError(f"Gemini is suspended for every video model ({c['kind']}: {c.get('reason', '')[:120]}); nothing was uploaded. "
                               + ("Replace the rejected GEMINI_API_KEY." if c["kind"] == "auth" else "Retry later."))
    from . import providers, quota
    waits = [_quota_pause(fp, m) or (None if ignore_quota_pause else quota.get_pause("gemini")) for m in models]
    if all(waits):
        raise providers.QuotaPause(min(w["until"] for w in waits), "Video analysis; nothing was uploaded.")
    models = [m for m, w in zip(models, waits) if not w]
    model = models[0]
    p = Path(path)
    file_name, data = None, None
    mime = {".mp4": "video/mp4", ".mov": "video/mov", ".webm": "video/webm", ".avi": "video/avi", ".mpg": "video/mpeg", ".mpeg": "video/mpeg"}.get(p.suffix.lower(), mimetypes.guess_type(p.name)[0] or "video/mp4")
    if mime == "video/x-matroska":
        raise VideoSourceError("For full-video AI analysis, upload MP4 or WebM (MKV is not supported by the video-analysis provider).")
    size = p.stat().st_size
    headers = {
        "x-goog-api-key": key,
        "X-Goog-Upload-Protocol": "resumable",
        "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(size),
        "X-Goog-Upload-Header-Content-Type": mime,
        "Content-Type": "application/json",
    }
    try:
        for attempt in range(MAX_HTTP_ATTEMPTS):
            _check_budget(deadline)
            start = _gemini_request("POST", f"{GEMINI_FILES}/upload/v1beta/files", key, FILES_SCOPE, what="Gemini video upload initialisation", ignore_quota_pause=ignore_quota_pause,
                                    headers=headers, json={"file": {"display_name": f"NEXORA-{title[:60]}"}}, timeout=60)
            upload_url = start.headers.get("X-Goog-Upload-URL")
            if not upload_url:
                raise VideoSourceError("Gemini did not return a resumable upload URL")
            try:
                with p.open("rb") as stream:
                    uploaded = _gemini_request("POST", upload_url, key, FILES_SCOPE, what="Gemini video upload", ignore_quota_pause=ignore_quota_pause, attempts=1,
                                               headers={"X-Goog-Upload-Offset": "0", "X-Goog-Upload-Command": "upload, finalize"}, data=stream, timeout=(30, 1200))
                break
            except VideoSourceError as exc:
                # a failed finalize leaves the session at an unknown offset: start a new one instead of replaying into it
                if attempt == MAX_HTTP_ATTEMPTS - 1 or not _fails_over(exc):
                    raise
                resilience.sleep(resilience.backoff_delay(attempt))
        try:
            payload_u = uploaded.json()
            file_obj = payload_u.get("file", payload_u)
        except ValueError:
            raise VideoSourceError("Gemini video upload returned malformed JSON")
        file_name, file_uri = file_obj.get("name"), file_obj.get("uri")
        if not file_name or not file_uri:
            raise VideoSourceError("Gemini video upload returned incomplete file metadata")
        # Gemini processes uploaded video asynchronously before it can be used as model input.
        active = False
        for _ in range(180):
            status = _gemini_request("GET", f"{GEMINI_FILES}/v1beta/{file_name}", key, FILES_SCOPE, what="Gemini video processing status", ignore_quota_pause=ignore_quota_pause,
                                     headers={"x-goog-api-key": key}, timeout=30)
            try:
                state = status.json().get("state", "")
            except ValueError:
                state = ""
            if state == "ACTIVE":
                active = True
                break
            if state == "FAILED":
                raise VideoSourceError("Gemini could not process this source video")
            resilience.sleep(5)
        if not active:
            raise VideoSourceError("Gemini video processing timed out after 15 minutes")
        prompt = f"""You are the video editor and story analyst for a Burmese recap of: {title}.
Inspect the COMPLETE uploaded source video, including its visual scenes and audible dialogue/audio, in chronological order.
Do not rely on posters, external plot summaries, assumptions or invented events. Compare the actual video with the requested title: use visible title cards, credits, distinctive characters and story evidence; return no only for a clear mismatch and uncertain when the title cannot be independently confirmed. Identify recurring characters by visible identity/role;
when names are not spoken or verifiable, use consistent visual descriptions instead of guessing names.
Describe what each important character does, why the visible action matters, the emotional tone, setting, key dialogue (brief paraphrase, not long quotes),
story turning points, and transitions between scenes. Distinguish clearly between directly visible/audible facts and uncertain interpretation.
AUDIO IS A REQUIRED FIRST-CLASS SOURCE: actively listen to the original soundtrack, identify spoken language(s), transcribe every intelligible spoken line in chronological order with source timestamps, and distinguish character dialogue from narration, background music and sound effects. Identify speakers by name only when actually spoken or verified; otherwise use a stable voice/character description. Do not invent unclear words: mark [inaudible] and lower confidence. Preserve short dialogue meaning faithfully.
For each scene, record audible dialogue and whether speech is present. If there is genuinely no intelligible speech, say so explicitly in audio_notes and return an empty transcript.
Return strict JSON only with this schema:
{{"title_match":"yes|no|uncertain","title_evidence":"brief evidence",
"overall_summary":"chronological summary","characters":[{{"label":"stable visible identity","role":"supported role","motivation":"supported or unknown","evidence":"how identified"}}],
"scenes":[{{"start":0.0,"end":20.0,"description":"what happens","characters":["..."],"actions":["..."],"dialogue":"brief paraphrase of audible dialogue or empty","setting":"...","mood":"...","importance":1,"certainty":"high|medium|low"}}],
"audio_transcript":[{{"start":1.2,"end":3.8,"speaker":"stable voice/character label or unknown","language":"language name or unknown","text":"exact intelligible short utterance; [inaudible] if unclear","kind":"character_dialogue|narration|background_voice","confidence":"high|medium|low"}}],
"story_sequence":["ordered event 1","ordered event 2"],
"recap_style":"action|mystery|romance|drama|horror|comedy|adventure|mixed",
"visual_medium":"live_action|anime|2d_cartoon|3d_animation|mixed|unknown",
"audio_notes":"music, effects, spoken language, dialogue audibility and notable audio cues",
"audio_speech_status":"speech_present|no_intelligible_speech|uncertain"}}
Use source timestamps in seconds. Include as many meaningful scenes as possible (target 20-40 for this analysis segment), merge only repetitive shots, and cover the full beginning, middle and ending. importance must be integer 1-5."""
        def request_analysis(text_prompt, max_tokens, request_model=None):
            active_model = request_model or model
            return _gemini_request(
                "POST", f"{GEMINI_FILES}/v1beta/models/{active_model}:generateContent", key, active_model,
                what="Full-video understanding", ignore_quota_pause=ignore_quota_pause,
                retry_timeouts=False,  # a 10-minute timeout is not worth repeating on the same model
                headers={"x-goog-api-key": key},
                json={"contents": [{"role": "user", "parts": [
                    {"text": text_prompt},
                    {"file_data": {"mime_type": mime, "file_uri": file_uri}},
                ]}], "generationConfig": {
                    "temperature": 0.2, "responseMimeType": "application/json",
                    "maxOutputTokens": max_tokens,
                }},
                timeout=600,
            )

        def parse_analysis(response):
            payload = None
            try:
                payload = response.json()
                return _parse_gemini_video_analysis(payload)
            except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
                finish = ""
                try:
                    finish = str((payload.get("candidates") or [{}])[0].get("finishReason") or "")
                except Exception:
                    pass
                raise VideoSourceError(
                    f"Gemini scene JSON was empty, truncated or invalid (finish={finish or 'unknown'}); "
                    "the compact full-video retry is required."
                ) from exc

        compact_prompt = f"""Re-analyse the COMPLETE uploaded video for a factual Burmese recap of: {title}.
Use only visible and audible evidence from this video. Cover beginning, middle and ending in chronological order.
Identify recurring characters by consistent visible descriptions; never guess names or events.
Listen to original audio. Include intelligible dialogue with timestamps; mark unclear words [inaudible].
Return valid JSON only, with exactly these keys:
{{"title_match":"yes|no|uncertain","title_evidence":"short evidence",
"overall_summary":"concise chronological summary",
"characters":[{{"label":"visible identity","role":"supported role","evidence":"visual/audio evidence"}}],
"scenes":[{{"start":0.0,"end":20.0,"description":"one concise factual sentence","characters":["..."],"actions":["..."],"dialogue":"short paraphrase or empty","setting":"...","mood":"...","importance":1,"certainty":"high|medium|low"}}],
"audio_transcript":[{{"start":1.2,"end":3.8,"speaker":"known label or unknown","language":"language or unknown","text":"short exact intelligible utterance","kind":"character_dialogue|narration|background_voice","confidence":"high|medium|low"}}],
"story_sequence":["event 1","event 2"],"recap_style":"action|mystery|romance|drama|horror|comedy|adventure|mixed",
"visual_medium":"live_action|anime|2d_cartoon|3d_animation|mixed|unknown",
"audio_notes":"brief notes on speech, music and effects",
"audio_speech_status":"speech_present|no_intelligible_speech|uncertain"}}
Provide 12-18 meaningful scenes distributed across the full source, with short descriptions. Do not write long paragraphs.
Return up to 20 important dialogue utterances only; if no intelligible speech exists, use an empty transcript and explicitly state that in audio_notes.
All timestamps are source seconds. Never invent missing facts."""
        data, selected_model = _request_analysis_with_model_fallback(
            models, request_analysis, parse_analysis, prompt, compact_prompt, deadline
        )
        model = selected_model
        data["analysis_model"] = model
        return data, file_name
    finally:
        if file_name:
            # Best-effort cleanup that must never mask the real failure; the outcome is reported honestly in the analysis record.
            try:
                d = requests.delete(f"{GEMINI_FILES}/v1beta/{file_name}", headers={"x-goog-api-key": key}, timeout=20)
                deleted = d.status_code in (200, 204, 404)
            except requests.RequestException:
                deleted = False
            if data is not None:
                data["remote_file_deleted"] = deleted


def _list(value):
    return value if isinstance(value, list) else []


def _normalise_medium(value):
    v = re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")
    if "mixed" in v:
        return "mixed"
    if "live" in v and "action" in v:
        return "live_action"
    if "3d" in v or "three_dimensional" in v:
        return "3d_animation"
    if "anime" in v or "donghua" in v:
        return "anime"
    if "cartoon" in v or "2d" in v:
        return "2d_cartoon"
    return "unknown"


def _previous_keyframe_time(path, offset):
    """Return the source timestamp of the keyframe ffmpeg will use for a stream-copy seek."""
    if float(offset) <= 0:
        return 0.0
    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", f"{float(offset):.3f}%+1",
           "-show_packets", "-show_entries", "packet=pts_time,flags", "-of", "json", str(path)]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        packets = json.loads(result.stdout or "{}").get("packets", [])
        for packet in packets:
            if "K" in str(packet.get("flags", "")):
                return float(packet.get("pts_time") or packet.get("dts_time") or 0.0)
    except (subprocess.SubprocessError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise VideoSourceError(f"Could not determine the source keyframe timestamp ({type(exc).__name__})") from exc
    raise VideoSourceError(f"No seek keyframe was found near source timestamp {offset:.1f}s")


def _valid_audio_time_range(row, duration):
    """Return whether an utterance has finite, ordered timestamps inside the source video."""
    if not isinstance(row, dict):
        return False
    try:
        start = float(row.get("start"))
        end = float(row.get("end"))
    except (TypeError, ValueError, OverflowError):
        return False
    return (
        start >= 0
        and end > start
        and start < float(duration)
        and end <= float(duration) + 1.0
        and start == start
        and end == end
        and abs(start) != float("inf")
        and abs(end) != float("inf")
    )


def _verified_audio_utterances(meta, transcript, audio_notes, speech_status, mock=False):
    """Require timestamped source dialogue or an explicit no-speech finding before recap."""
    rows = transcript if isinstance(transcript, list) else []
    valid = [
        row for row in rows
        if isinstance(row, dict)
        and str(row.get("text", "") or "").strip()
        and _valid_audio_time_range(row, meta["duration"])
    ]
    notes = str(audio_notes or "").lower()
    no_speech_markers = (
        "no intelligible speech", "no spoken dialogue", "no dialogue is present",
        "no speech detected", "no audible speech", "no spoken words",
        "speech is absent", "only instrumental music", "only music and sound effects",
        "music and sound effects only",
    )
    explicitly_no_speech = (
        str(speech_status or "").strip().lower() == "no_intelligible_speech"
        or (not str(speech_status or "").strip() and any(marker in notes for marker in no_speech_markers))
    )
    if meta.get("has_audio") and not valid and not explicitly_no_speech and not mock:
        raise VideoSourceError(
            "Original audio verification incomplete: the AI returned no timestamped spoken-dialogue transcript "
            "and did not explicitly confirm that the source contains no intelligible speech. "
            "Recap generation was stopped to avoid inventing dialogue. Retry source-audio analysis."
        )
    return valid


def _analysis_chunk_ranges(duration, chunk_seconds=4 * 60, min_tail_seconds=120):
    """Partition the entire source into bounded analysis windows, merging only a tiny final tail."""
    duration = float(duration)
    chunk_seconds = max(30, int(chunk_seconds))
    min_tail_seconds = max(0, int(min_tail_seconds))
    if duration <= 0:
        raise ValueError("Video duration must be positive")
    ranges = []
    start = 0.0
    while start < duration:
        end = min(duration, start + chunk_seconds)
        ranges.append((round(start, 3), round(end - start, 3)))
        start = end
    if len(ranges) > 1 and ranges[-1][1] < min_tail_seconds:
        prev_start, prev_length = ranges[-2]
        tail_length = ranges[-1][1]
        ranges[-2:] = [(prev_start, round(prev_length + tail_length, 3))]
    return ranges


CHECKPOINT_VERSION = 1


def _file_sha256(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _load_checkpoint(file: Path, identity: str):
    try:
        saved = json.loads(file.read_text("utf-8"))
        if saved["identity"] == identity and isinstance(saved["data"], dict):
            return saved["data"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _save_checkpoint(file: Path, identity: str, data: dict):
    partial = file.with_suffix(".part")
    partial.write_text(json.dumps({"identity": identity, "data": data}, ensure_ascii=False), "utf-8")
    os.replace(partial, file)


def analyse(path, title, workdir):
    meta = probe(path)
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    # Analyse feature-length videos in short overlapping-context windows. A single
    # 28-minute Gemini request is prone to timing out; 4-minute segments keep each
    # multimodal request bounded while preserving full source coverage and timestamps.
    chunks = []
    ranges = _analysis_chunk_ranges(meta["duration"], chunk_seconds=8 * 60, min_tail_seconds=120)
    offset, part = 0.0, 0
    suffix = ".webm" if Path(path).suffix.lower() == ".webm" else ".mp4"
    for offset, length in ranges:
        actual_start = _previous_keyframe_time(path, offset)
        if actual_start > offset + 0.05:
            raise VideoSourceError(f"The seek keyframe starts after the requested timestamp {offset:.1f}s; refusing to shift scene times")
        preroll = max(0.0, offset - actual_start)
        chunk = workdir / f"video_part_{part:02d}{suffix}"
        # Stream-copy chunks to avoid CPU-heavy full-length re-encoding on small Render instances.
        # The measured keyframe start is used below to restore exact global timestamps.
        cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{offset:.3f}", "-i", str(path),
               "-t", f"{length + preroll + 2.0:.3f}", "-map", "0:v:0", "-map", "0:a?",
               "-c", "copy", "-avoid_negative_ts", "make_zero", str(chunk)]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0 or not chunk.is_file() or chunk.stat().st_size < 16:
            chunk.unlink(missing_ok=True)
            # Some AVI/MPEG/WebM codecs cannot be copied into the chosen container; transcode only that chunk.
            chunk = workdir / f"video_part_{part:02d}_transcoded.mp4"
            analysis_scale = "scale=w='if(gte(iw,ih),min(1280,iw),-2)':h='if(gte(iw,ih),-2,min(1280,ih))'"
            fallback = ["ffmpeg", "-y", "-v", "error", "-ss", f"{offset:.3f}", "-i", str(path),
                        "-t", f"{length + 2.0:.3f}", "-map", "0:v:0", "-map", "0:a?", "-vf", analysis_scale,
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
                        "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(chunk)]
            result = subprocess.run(fallback, capture_output=True, text=True, timeout=900)
            actual_start = offset  # re-encoding performs accurate seeking at the requested timestamp
        if result.returncode != 0 or not chunk.is_file() or chunk.stat().st_size < 16:
            chunk.unlink(missing_ok=True)
            raise VideoSourceError(f"Could not split full-length video at {offset:.0f}s for complete analysis")
        chunk_meta = probe(chunk)
        chunks.append((chunk, offset, actual_start, offset + length, chunk_meta))
        part += 1
    all_scenes, all_summaries, all_characters, all_story, all_audio, all_transcripts, all_styles, all_media, all_title_matches, all_title_evidence, all_audio_speech_status = [], [], [], [], [], [], [], [], [], [], []
    used_mock_analysis = False
    all_analysis_models = []
    remote_deleted = True
    segment_media = []
    source_sha = _file_sha256(path)
    checkpoints = []
    for index, (chunk_path, nominal_start, actual_start, nominal_end, chunk_meta) in enumerate(chunks):
        checkpoint = workdir / f"checkpoint_{index:02d}.json"
        checkpoints.append(checkpoint)
        identity = f"{CHECKPOINT_VERSION}|{source_sha}|{title}|{nominal_start}|{nominal_end}|{len(chunks)}"
        try:
            data = _load_checkpoint(checkpoint, identity)  # finished before a pause or crash: do not spend quota on it again
            if data is None:
                data, _remote_name = _analyse_entire_video(chunk_path, f"{title} (video segment {index + 1}/{len(chunks)})", chunk_meta)
                if _remote_name == "mock":
                    used_mock_analysis = True
                else:
                    _save_checkpoint(checkpoint, identity, data)
            remote_deleted = remote_deleted and data.get("remote_file_deleted", True) is not False
            segment_media.append(_normalise_medium(data.get("visual_medium")))
            _log().info("video segment %d/%d analysed by %s: medium=%s", index + 1, len(chunks), data.get("analysis_model", "?"), segment_media[-1])
            if data.get("analysis_model"):
                all_analysis_models.append(str(data["analysis_model"]))
        finally:
            if chunk_path != Path(path):
                chunk_path.unlink(missing_ok=True)
        for row in _list(data.get("scenes")):
            if isinstance(row, dict):
                row = dict(row)
                try:
                    row_start = float(row.get("start")) + actual_start
                    row_end = float(row.get("end")) + actual_start
                    if row_end <= nominal_start or row_start >= nominal_end:
                        continue
                    row["start"] = max(row_start, nominal_start)
                    row["end"] = min(row_end, nominal_end)
                except (TypeError, ValueError):
                    continue
                all_scenes.append(row)
        all_summaries.append(str(data.get("overall_summary", "")))
        all_characters.extend(_list(data.get("characters")))
        all_story.extend(_list(data.get("story_sequence")))
        if data.get("audio_notes"):
            all_audio.append(str(data["audio_notes"]))
        status_value = str(data.get("audio_speech_status", "") or "").strip().lower()
        if status_value in ("speech_present", "no_intelligible_speech", "uncertain"):
            all_audio_speech_status.append(status_value)
        for utterance in _list(data.get("audio_transcript")):
            if not isinstance(utterance, dict):
                continue
            try:
                utterance_start = float(utterance.get("start"))
                utterance_end = float(utterance.get("end"))
            except (TypeError, ValueError):
                continue
            if utterance_end <= utterance_start or utterance_start < 0:
                continue
            all_transcripts.append({
                "start": round(utterance_start + actual_start, 2),
                "end": round(utterance_end + actual_start, 2),
                "speaker": str(utterance.get("speaker", "unknown"))[:100],
                "language": str(utterance.get("language", "unknown"))[:40],
                "text": str(utterance.get("text", ""))[:500],
                "kind": str(utterance.get("kind", "character_dialogue"))[:40],
                "confidence": str(utterance.get("confidence", "low"))[:12],
            })
        if data.get("recap_style"):
            all_styles.append(str(data["recap_style"]))
        if data.get("visual_medium"):
            all_media.append(_normalise_medium(data["visual_medium"]))
        match = str(data.get("title_match", "uncertain")).strip().lower()
        all_title_matches.append(match if match in ("yes", "no", "uncertain") else "uncertain")
        if data.get("title_evidence"):
            all_title_evidence.append(str(data["title_evidence"])[:500])
    # Every segment is in. The merged result is validated below; a rejected one must be re-analysed, not replayed from checkpoints.
    for checkpoint in checkpoints:
        checkpoint.unlink(missing_ok=True)
    known_media = {x for x in all_media if x != "unknown"}
    merged_media = "unknown" if not known_media else (next(iter(known_media)) if len(known_media) == 1 else "mixed")
    data = {"scenes": all_scenes, "overall_summary": " ".join(all_summaries),
            "characters": all_characters, "story_sequence": all_story, "audio_notes": " ".join(all_audio), "audio_transcript": sorted(all_transcripts, key=lambda x: x["start"]),
            "audio_speech_status": ("speech_present" if "speech_present" in all_audio_speech_status else "no_intelligible_speech" if len(all_audio_speech_status) == len(chunks) and all(x == "no_intelligible_speech" for x in all_audio_speech_status) else "uncertain"),
            "recap_style": all_styles[0] if all_styles and len(set(all_styles)) == 1 else "mixed",
            "visual_medium": merged_media,
            "title_match": "no" if "no" in all_title_matches else ("yes" if all_title_matches and all(x == "yes" for x in all_title_matches) else "uncertain"),
            "title_evidence": " | ".join(all_title_evidence)[:2000]}
    data["audio_transcript"] = _verified_audio_utterances(
        meta, data.get("audio_transcript", []), data.get("audio_notes", ""),
        data.get("audio_speech_status", ""), mock=used_mock_analysis,
    )
    clean = []
    for row in data.get("scenes", []):
        try:
            start_s = float(row.get("start"))
            end_s = float(row.get("end"))
        except (TypeError, ValueError):
            continue
        if start_s < 0 or end_s <= start_s or start_s >= meta["duration"]:
            continue
        clean.append({
            "time": min(meta["duration"] - 0.1, start_s),
            "end": min(meta["duration"], end_s),
            "description": str(row.get("description", ""))[:900],
            "characters": [str(x)[:100] for x in _list(row.get("characters"))[:10]],
            "actions": [str(x)[:140] for x in _list(row.get("actions"))[:10]],
            "dialogue": str(row.get("dialogue", ""))[:400],
            "setting": str(row.get("setting", ""))[:180],
            "mood": str(row.get("mood", ""))[:120],
            "importance": max(1, min(5, int(row.get("importance", 1) or 1))) if str(row.get("importance", 1)).lstrip("-").isdigit() else 1,
            "certainty": str(row.get("certainty", "medium"))[:12],
        })
    clean.sort(key=lambda x: x["time"])
    if len(clean) < 5:
        raise VideoSourceError("Full-video AI analysis returned fewer than five valid timestamped scenes")
    duration = float(meta["duration"])
    if duration < 180:
        edge_tolerance, gap_limit = max(1.0, duration * 0.15), max(3.0, duration * 0.45)
    else:
        edge_tolerance, gap_limit = min(90.0, duration * 0.05), min(360.0, duration * 0.12)
    if clean[0]["time"] > edge_tolerance or clean[-1]["end"] < duration - edge_tolerance:
        raise VideoSourceError("AI scene analysis did not cover the beginning and ending of the complete video; refusing a partial recap")
    largest_gap = max((clean[i + 1]["time"] - clean[i]["end"] for i in range(len(clean) - 1)), default=0.0)
    if largest_gap > gap_limit:
        raise VideoSourceError(f"AI scene analysis left a {largest_gap:.0f}s gap in the video; retry for complete chronological coverage")
    narrative = "\n".join(
        f"[{x['time']:.1f}-{x['end']:.1f}s] {x['description']} Characters: {', '.join(x['characters'])}. "
        f"Actions: {', '.join(x['actions'])}. Dialogue: {x['dialogue']}. Setting: {x['setting']}. "
        f"Mood: {x['mood']}. Certainty: {x['certainty']}."
        for x in clean
    )
    characters = [
        {"label": str(x.get("label", "Character"))[:120], "role": str(x.get("role", "unknown"))[:300], "motivation": str(x.get("motivation", "unknown"))[:300], "evidence": str(x.get("evidence", ""))[:500]}
        for x in _list(data.get("characters")) if isinstance(x, dict)
    ][:40]
    story_sequence = [str(x)[:700] for x in _list(data.get("story_sequence"))[:100] if str(x).strip()]
    char_notes = "\\n".join(f"{x['label']}: {x['evidence']}" for x in characters)
    story_notes = (f"WHOLE-VIDEO CHRONOLOGICAL OBSERVATIONS:\\n{narrative}\\n\\nCHARACTER IDENTIFICATION:\\n{char_notes}\\n"
                   f"\\nORDERED STORY EVENTS:\\n" + "\\n".join(story_sequence))
    return {"video": meta, "title": title, "frames": clean, "overall_summary": str(data.get("overall_summary", ""))[:5000],
            "characters": characters, "story_sequence": story_sequence,
            "story_notes": story_notes[:24000], "recap_style": str(data.get("recap_style", "mixed"))[:80],
            "visual_medium": _normalise_medium(data.get("visual_medium", "unknown")),
            "title_match": str(data.get("title_match", "uncertain"))[:20],
            "title_evidence": str(data.get("title_evidence", ""))[:2000],
            "audio_notes": str(data.get("audio_notes", ""))[:2400], "audio_transcript": data.get("audio_transcript", [])[:500], "remote_file_deleted": remote_deleted,
            "analysis_segments": len(chunks), "segment_media": segment_media,
            "analysis_model": ", ".join(dict.fromkeys(all_analysis_models)) if all_analysis_models else ("mock" if used_mock_analysis else "unknown"),
            "analysis_method": "mock (not AI-verified)" if used_mock_analysis else "Gemini full-video multimodal visual and audio analysis"}


def choose_frame(scene, frames, expected_time=None, after_time=-1.0, remaining_scenes=1):
    """Choose a scene near its expected source time, reserving later timestamps when possible."""
    if not frames:
        raise VideoSourceError("No analysed source-video scenes are available")
    ordered = sorted(frames, key=lambda f: float(f.get("time", 0.0)))
    first_t, last_t = float(ordered[0].get("time", 0.0)), float(ordered[-1].get("time", 0.0))
    expected = (first_t + last_t) / 2 if expected_time is None else float(expected_time)
    spacing = (last_t - first_t) / max(1, len(ordered) - 1)
    window = max(2.0, spacing * 1.6)
    nearby = [f for f in ordered if abs(float(f.get("time", 0.0)) - expected) <= window]
    if not nearby:
        nearby = [min(ordered, key=lambda f: abs(float(f.get("time", 0.0)) - expected))]
    later = [f for f in ordered if float(f.get("time", 0.0)) > float(after_time) + 0.01]
    # When enough later frames exist for the remaining scenes, do not consume an earlier frame again.
    if len(later) > max(0, int(remaining_scenes)):
        forward_nearby = [f for f in nearby if float(f.get("time", 0.0)) > float(after_time) + 0.01]
        if forward_nearby:
            nearby = forward_nearby
        else:
            nearby = [min(later, key=lambda f: abs(float(f.get("time", 0.0)) - expected))]
    # Narration translation + nearby original dialogue form the semantic query. Frame dialogue,
    # actions, characters and setting are compared together before selecting the moving clip.
    text = (str(scene.get("en", "")) + " " + str(scene.get("my", "")) + " " +
            str(scene.get("source_dialogue", ""))).lower()
    stop = {"the", "and", "for", "with", "that", "this", "from", "then", "when", "while", "after",
            "before", "they", "them", "their", "there", "here", "his", "her", "she", "him", "you",
            "are", "was", "were", "has", "have", "had", "into", "onto", "over", "under", "about",
            "what", "who", "why", "how", "but", "not", "all", "one", "two", "now", "just", "very"}
    words = {w for w in re.findall(r"[a-z0-9]{3,}", text) if w not in stop}
    ranked = []
    for i, frame in enumerate(nearby):
        desc = " ".join([frame.get("description", ""), *_list(frame.get("characters")),
                         *_list(frame.get("actions")), frame.get("dialogue", ""), frame.get("setting", "")]).lower()
        tokens = {w for w in re.findall(r"[a-z0-9]{3,}", desc) if w not in stop}
        overlap = len(words & tokens) / max(1, len(words | tokens))
        distance = abs(float(frame.get("time", 0.0)) - expected)
        score = overlap * 1.5 + float(frame.get("importance", 1)) * 0.08 - distance / max(window, 1.0)
        ranked.append((score, -distance, -i, frame))
    return max(ranked, key=lambda x: (x[0], x[1], x[2]))[3]
