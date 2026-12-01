"""Video-first recap source analysis.

Only user-owned, licensed, public-domain or otherwise authorised source videos may be uploaded.
The module probes the real video stream, submits the complete video (including audio) for multimodal
analysis, and maps narration scenes to source timestamps. It never creates still-image substitutes.
"""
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
from . import store


MAX_SOURCE_BYTES = 500 * 1024 * 1024


_UPLOAD_LOCKS = {}
_UPLOAD_LOCKS_GUARD = threading.Lock()


def project_upload_lock(project_id: int):
    with _UPLOAD_LOCKS_GUARD:
        return _UPLOAD_LOCKS.setdefault(int(project_id), threading.Lock())


def upload_in_progress(project_id: int) -> bool:
    return project_upload_lock(project_id).locked()


class VideoSourceError(RuntimeError):
    pass


def source_for_project(project_id):
    """Return source metadata and restore the original video from private object storage when configured."""
    meta = store.read_json_file(project_id, "source_video")
    if not meta:
        return None
    media = store.file_path(project_id, "source_video_media")
    if media and media.is_file():
        meta["path"] = str(media)
    return meta


def probe(path):
    p = Path(path)
    if not p.is_file() or p.stat().st_size < 16 or p.stat().st_size > MAX_SOURCE_BYTES:
        raise VideoSourceError("Video source is missing, empty, or exceeds the 500 MB limit")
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


def _analyse_entire_video(path, title, meta):
    """Upload the complete source video to Gemini Files and ask a multimodal model to inspect its visuals and audio."""
    key = os.getenv("GEMINI_API_KEY", "") or config.GEMINI_KEY
    if not key:
        raise VideoSourceError("Full-video analysis needs GEMINI_API_KEY; add it in Render environment settings")
    model = os.getenv("NEXORA_VISION_MODEL", "gemini-2.5-flash")
    p = Path(path)
    file_name = None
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
        start = requests.post("https://generativelanguage.googleapis.com/upload/v1beta/files",
                              headers=headers, json={"file": {"display_name": f"NEXORA-{title[:60]}"}},
                              timeout=60)
        if start.status_code not in (200, 201):
            raise VideoSourceError(f"Gemini video upload initialisation failed (HTTP {start.status_code}): {start.text[:160]}")
        upload_url = start.headers.get("X-Goog-Upload-URL")
        if not upload_url:
            raise VideoSourceError("Gemini did not return a resumable upload URL")
        with p.open("rb") as stream:
            uploaded = requests.post(upload_url, headers={"X-Goog-Upload-Offset": "0",
                                     "X-Goog-Upload-Command": "upload, finalize"}, data=stream,
                                     timeout=(30, 1200))
        if uploaded.status_code not in (200, 201):
            raise VideoSourceError(f"Gemini video upload failed (HTTP {uploaded.status_code}): {uploaded.text[:160]}")
        file_obj = uploaded.json().get("file", uploaded.json())
        file_name, file_uri = file_obj.get("name"), file_obj.get("uri")
        if not file_name or not file_uri:
            raise VideoSourceError("Gemini video upload returned incomplete file metadata")
        # Gemini processes uploaded video asynchronously before it can be used as model input.
        active = False
        for _ in range(180):
            status = requests.get(f"https://generativelanguage.googleapis.com/v1beta/{file_name}",
                                  headers={"x-goog-api-key": key}, timeout=30)
            if status.status_code != 200:
                raise VideoSourceError(f"Gemini video processing status failed (HTTP {status.status_code})")
            state = status.json().get("state", "")
            if state == "ACTIVE":
                active = True
                break
            if state == "FAILED":
                raise VideoSourceError("Gemini could not process this source video")
            time.sleep(5)
        if not active:
            raise VideoSourceError("Gemini video processing timed out after 15 minutes")
        prompt = f"""You are the video editor and story analyst for a Burmese recap of: {title}.
Inspect the COMPLETE uploaded source video, including its visual scenes and audible dialogue/audio, in chronological order.
Do not rely on posters, external plot summaries, assumptions or invented events. Compare the actual video with the requested title: use visible title cards, credits, distinctive characters and story evidence; return no only for a clear mismatch and uncertain when the title cannot be independently confirmed. Identify recurring characters by visible identity/role;
when names are not spoken or verifiable, use consistent visual descriptions instead of guessing names.
Describe what each important character does, why the visible action matters, the emotional tone, setting, key dialogue (brief paraphrase, not long quotes),
story turning points, and transitions between scenes. Distinguish clearly between directly visible/audible facts and uncertain interpretation.
Return strict JSON only with this schema:
{{"title_match":"yes|no|uncertain","title_evidence":"brief evidence for whether the video matches the requested title",
"overall_summary":"chronological summary of the actual video","characters":[{{"label":"stable visible identity","role":"role supported by footage","motivation":"explicitly supported or cautious inference; otherwise unknown","evidence":"how identified"}}],
"scenes":[{{"start":0.0,"end":20.0,"description":"what happens in this exact interval","characters":["..."],
"actions":["..."],"dialogue":"brief paraphrase of audible dialogue or empty","setting":"...","mood":"...",
"importance":1,"certainty":"high|medium|low"}}],
"story_sequence":["ordered event 1","ordered event 2"],
"recap_style":"best-fit style such as action, mystery, romance, drama, horror, comedy, adventure, mixed",
"visual_medium":"live_action|anime|2d_cartoon|3d_animation|mixed|unknown",
"audio_notes":"music, effects, spoken language and notable audio cues"}}
Use source timestamps in seconds. Include as many meaningful scenes as possible (target 20-40 for this analysis segment), merge only repetitive shots, and cover the full beginning, middle and ending. importance must be integer 1-5."""
        response = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": key},
            json={"contents": [{"role": "user", "parts": [
                {"text": prompt},
                {"file_data": {"mime_type": mime, "file_uri": file_uri}},
            ]}], "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json", "maxOutputTokens": 8192}},
            timeout=600,
        )
        if response.status_code != 200:
            raise VideoSourceError(f"Full-video understanding failed (HTTP {response.status_code}): {response.text[:180]}")
        try:
            payload = response.json()
            candidates = payload.get("candidates") or []
            parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
            raw = "".join(x.get("text", "") for x in parts if isinstance(x, dict))
            data = json.loads(raw)
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise VideoSourceError("Gemini returned an empty, incomplete or invalid JSON scene analysis; retry the video analysis.") from exc
        scenes = data.get("scenes", []) if isinstance(data, dict) else []
        if not isinstance(scenes, list) or len(scenes) < 5:
            raise VideoSourceError("AI did not return enough chronological scene observations from the full video")
        return data, file_name
    except requests.RequestException as exc:
        raise VideoSourceError(f"Full-video analysis request failed ({type(exc).__name__})") from exc
    finally:
        if file_name:
            try:
                deleted = requests.delete(f"https://generativelanguage.googleapis.com/v1beta/{file_name}",
                                          headers={"x-goog-api-key": key}, timeout=20)
                if deleted.status_code not in (200, 204, 404):
                    raise VideoSourceError(f"Gemini temporary video cleanup failed (HTTP {deleted.status_code}); refusing to claim the source was deleted")
            except requests.RequestException as exc:
                raise VideoSourceError(f"Gemini temporary video cleanup failed ({type(exc).__name__}); refusing to claim the source was deleted") from exc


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


def analyse(path, title, workdir):
    meta = probe(path)
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    # Split feature-length uploads into 50-minute pieces, analyse every piece, then restore global timestamps.
    chunk_seconds = 50 * 60
    chunks = []
    if meta["duration"] <= chunk_seconds:
        chunks = [(Path(path), 0.0, 0.0, meta["duration"], meta)]
    else:
        offset, part = 0.0, 0
        suffix = ".webm" if Path(path).suffix.lower() == ".webm" else ".mp4"
        while offset < meta["duration"]:
            remaining = meta["duration"] - offset
            length = min(chunk_seconds, remaining)
            if remaining > chunk_seconds and remaining - chunk_seconds < 5 * 60:
                length = remaining  # merge a short tail so every AI segment has enough story context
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
            offset += length
            part += 1
    all_scenes, all_summaries, all_characters, all_story, all_audio, all_styles, all_media, all_title_matches, all_title_evidence = [], [], [], [], [], [], [], [], []
    for index, (chunk_path, nominal_start, actual_start, nominal_end, chunk_meta) in enumerate(chunks):
        try:
            data, _remote_name = _analyse_entire_video(chunk_path, f"{title} (video segment {index + 1}/{len(chunks)})", chunk_meta)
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
        if data.get("recap_style"):
            all_styles.append(str(data["recap_style"]))
        if data.get("visual_medium"):
            all_media.append(_normalise_medium(data["visual_medium"]))
        match = str(data.get("title_match", "uncertain")).strip().lower()
        all_title_matches.append(match if match in ("yes", "no", "uncertain") else "uncertain")
        if data.get("title_evidence"):
            all_title_evidence.append(str(data["title_evidence"])[:500])
    known_media = {x for x in all_media if x != "unknown"}
    merged_media = "unknown" if not known_media else (next(iter(known_media)) if len(known_media) == 1 else "mixed")
    data = {"scenes": all_scenes, "overall_summary": " ".join(all_summaries),
            "characters": all_characters, "story_sequence": all_story, "audio_notes": " ".join(all_audio),
            "recap_style": all_styles[0] if all_styles and len(set(all_styles)) == 1 else "mixed",
            "visual_medium": merged_media,
            "title_match": "no" if "no" in all_title_matches else ("yes" if all_title_matches and all(x == "yes" for x in all_title_matches) else "uncertain"),
            "title_evidence": " | ".join(all_title_evidence)[:2000]}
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
            "audio_notes": str(data.get("audio_notes", ""))[:1200], "remote_file_deleted": True,
            "analysis_segments": len(chunks), "analysis_method": "Gemini full-video multimodal visual and audio analysis"}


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
    text = (str(scene.get("en", "")) + " " + str(scene.get("my", ""))).lower()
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
