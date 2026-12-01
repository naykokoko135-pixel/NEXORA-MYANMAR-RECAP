"""Video-first recap source analysis.

Only user-owned, licensed, public-domain or otherwise authorised source videos may be uploaded.
The module probes the real video stream, submits the complete video (including audio) for multimodal
analysis, and maps narration scenes to source timestamps. It never creates still-image substitutes.
"""
import base64
import json
import mimetypes
import os
import time
import re
import subprocess
from pathlib import Path

import requests

from .base import config
from . import store


MAX_SOURCE_BYTES = 500 * 1024 * 1024
MAX_ANALYSIS_FRAMES = 24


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
            "size": p.stat().st_size, "fps": v.get("avg_frame_rate", "")}


def _extract_frames(path, duration, workdir):
    count = min(MAX_ANALYSIS_FRAMES, max(6, int(duration // 12) + 1))
    times = sorted({round(min(duration - 0.5, max(0.2, duration * i / count)), 2) for i in range(count)})
    frames = []
    for i, stamp in enumerate(times):
        out = Path(workdir) / f"analysis_{i:02d}.jpg"
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", str(stamp), "-i", str(path), "-frames:v", "1",
             "-vf", "scale=640:-2", "-q:v", "6", str(out)],
            capture_output=True, text=True, timeout=30,
        )
        if r.returncode == 0 and out.is_file() and out.stat().st_size:
            frames.append({"time": stamp, "path": out})
    if len(frames) < 3:
        raise VideoSourceError("Could not extract enough frames to analyse the video")
    return frames


def _gemini_batch(frames, title):
    key = os.getenv("GEMINI_API_KEY", "") or config.GEMINI_KEY
    if not key:
        raise VideoSourceError("Video analysis needs GEMINI_API_KEY; add it in Render environment settings")
    model = os.getenv("NEXORA_VISION_MODEL", "gemini-2.5-flash")
    parts = [{
        "text": (
            f"Analyse these sampled frames from the authorised source video '{title}'. "
            "The timestamp before each image is the exact source-video time in seconds. "
            "Describe only visible evidence; do not guess names or events not visible. "
            "Identify recurring visible characters by appearance/role, physical actions, setting, mood, "
            "and whether the moment is story-important. Return strict JSON only: "
            '{"frames":[{"time":0,"description":"...","characters":["..."],"actions":["..."],'
            '"setting":"...","mood":"...","importance":1}],"overall_summary":"..."} '
            "Keep frame times exactly as supplied. importance is an integer 1-5."
        )
    }]
    for frame in frames:
        parts.append({"text": f"Source timestamp: {frame['time']} seconds"})
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(frame["path"].read_bytes()).decode("ascii")}})
    try:
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            params={"key": key},
            json={"contents": [{"role": "user", "parts": parts}],
                  "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json", "maxOutputTokens": 4096}},
            timeout=180,
        )
    except requests.RequestException as exc:
        raise VideoSourceError(f"Video vision request failed: {str(exc)[:160]}") from exc
    if r.status_code != 200:
        raise VideoSourceError(f"Video vision provider returned HTTP {r.status_code}: {r.text[:180]}")
    try:
        raw = "".join(x.get("text", "") for x in r.json()["candidates"][0]["content"]["parts"])
        data = json.loads(raw)
        rows = data.get("frames", [])
        if not isinstance(rows, list) or not rows:
            raise ValueError("empty frame analysis")
        return rows, str(data.get("overall_summary", ""))
    except Exception as exc:
        raise VideoSourceError("Vision model returned invalid scene-analysis JSON") from exc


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
                                  params={"key": key}, timeout=30)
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
Do not rely on posters, external plot summaries, assumptions or invented events. Identify recurring characters by visible identity/role;
when names are not spoken or verifiable, use consistent visual descriptions instead of guessing names.
Describe what each important character does, why the visible action matters, the emotional tone, setting, key dialogue (brief paraphrase, not long quotes),
story turning points, and transitions between scenes. Distinguish clearly between directly visible/audible facts and uncertain interpretation.
Return strict JSON only with this schema:
{{"overall_summary":"chronological summary of the actual video","characters":[{{"label":"stable visible identity","evidence":"how identified"}}],
"scenes":[{{"start":0.0,"end":20.0,"description":"what happens in this exact interval","characters":["..."],
"actions":["..."],"dialogue":"brief paraphrase of audible dialogue or empty","setting":"...","mood":"...",
"importance":1,"certainty":"high|medium|low"}}],
"story_sequence":["ordered event 1","ordered event 2"],
"recap_style":"best-fit style such as action, mystery, romance, drama, horror, comedy, adventure, mixed",
"audio_notes":"music, effects, spoken language and notable audio cues"}}
Use source timestamps in seconds. Include as many meaningful scenes as possible (target 20-40 for this analysis segment), merge only repetitive shots, and cover the full beginning, middle and ending. importance must be integer 1-5."""
        response = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            params={"key": key},
            json={"contents": [{"role": "user", "parts": [
                {"text": prompt},
                {"file_data": {"mime_type": mime, "file_uri": file_uri}},
            ]}], "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json", "maxOutputTokens": 8192}},
            timeout=600,
        )
        if response.status_code != 200:
            raise VideoSourceError(f"Full-video understanding failed (HTTP {response.status_code}): {response.text[:180]}")
        raw = "".join(x.get("text", "") for x in response.json()["candidates"][0]["content"]["parts"])
        data = json.loads(raw)
        scenes = data.get("scenes", [])
        if not isinstance(scenes, list) or len(scenes) < 5:
            raise VideoSourceError("AI did not return enough chronological scene observations from the full video")
        return data, file_name
    except requests.RequestException as exc:
        raise VideoSourceError(f"Full-video analysis request failed: {str(exc)[:160]}") from exc
    finally:
        if file_name:
            try:
                requests.delete(f"https://generativelanguage.googleapis.com/v1beta/{file_name}", params={"key": key}, timeout=20)
            except requests.RequestException:
                pass


def _list(value):
    return value if isinstance(value, list) else []


def analyse(path, title, workdir):
    meta = probe(path)
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    # Split feature-length uploads into 40-minute pieces, analyse every piece, then restore global timestamps.
    chunk_seconds = 50 * 60
    chunks = []
    if meta["duration"] <= chunk_seconds:
        chunks = [(Path(path), 0.0, meta)]
    else:
        offset, part = 0.0, 0
        suffix = Path(path).suffix.lower() or ".mp4"
        while offset < meta["duration"]:
            remaining = meta["duration"] - offset
            length = min(chunk_seconds, remaining)
            if remaining > chunk_seconds and remaining - chunk_seconds < 5 * 60:
                length = remaining  # merge a short tail so every AI segment has enough story context
            chunk = workdir / f"video_part_{part:02d}{suffix}"
            cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{offset:.3f}", "-i", str(path), "-t", f"{length:.3f}",
                   "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-avoid_negative_ts", "make_zero", str(chunk)]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
            if result.returncode != 0 or not chunk.is_file() or chunk.stat().st_size < 16:
                raise VideoSourceError(f"Could not split full-length video at {offset:.0f}s for complete analysis")
            chunk_meta = probe(chunk)
            chunks.append((chunk, offset, chunk_meta))
            offset += length
            part += 1
    all_scenes, all_summaries, all_characters, all_story, all_audio, all_styles = [], [], [], [], [], []
    for index, (chunk_path, offset, chunk_meta) in enumerate(chunks):
        try:
            data, _remote_name = _analyse_entire_video(chunk_path, f"{title} (video segment {index + 1}/{len(chunks)})", chunk_meta)
        finally:
            if chunk_path != Path(path):
                chunk_path.unlink(missing_ok=True)
        for row in _list(data.get("scenes")):
            if isinstance(row, dict):
                row = dict(row)
                try:
                    row["start"] = float(row.get("start")) + offset
                    row["end"] = float(row.get("end")) + offset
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
    data = {"scenes": all_scenes, "overall_summary": " ".join(all_summaries),
            "characters": all_characters, "story_sequence": all_story, "audio_notes": " ".join(all_audio),
            "recap_style": all_styles[0] if all_styles and len(set(all_styles)) == 1 else "mixed"}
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
    narrative = "\n".join(
        f"[{x['time']:.1f}-{x['end']:.1f}s] {x['description']} Characters: {', '.join(x['characters'])}. "
        f"Actions: {', '.join(x['actions'])}. Dialogue: {x['dialogue']}. Setting: {x['setting']}. "
        f"Mood: {x['mood']}. Certainty: {x['certainty']}."
        for x in clean
    )
    characters = data.get("characters", [])
    char_notes = "\n".join(f"{x.get('label', 'Character')}: {x.get('evidence', '')}" for x in _list(characters) if isinstance(x, dict))
    story_notes = (f"WHOLE-VIDEO CHRONOLOGICAL OBSERVATIONS:\n{narrative}\n\nCHARACTER IDENTIFICATION:\n{char_notes}\n"
                   f"\nORDERED STORY EVENTS:\n" + "\n".join(str(x) for x in _list(data.get("story_sequence"))[:100]))
    return {"video": meta, "title": title, "frames": clean, "overall_summary": str(data.get("overall_summary", ""))[:5000],
            "story_notes": story_notes[:24000], "recap_style": str(data.get("recap_style", "mixed"))[:80],
            "audio_notes": str(data.get("audio_notes", ""))[:1200], "remote_file_deleted": True,
            "analysis_segments": len(chunks), "analysis_method": "Gemini full-video multimodal visual and audio analysis"}


def choose_frame(scene, frames, expected_time=None, after_time=-1.0):
    """Match a narration scene to a relevant source moment while preserving chronological flow."""
    text = (str(scene.get("en", "")) + " " + str(scene.get("my", ""))).lower()
    words = {w for w in re.findall(r"[a-z0-9]{3,}", text)}
    if not frames:
        raise VideoSourceError("No analysed source-video scenes are available")
    pool = [f for f in frames if float(f.get("time", 0)) >= after_time]
    if not pool:
        pool = frames
    ranked = []
    for i, frame in enumerate(pool):
        desc = " ".join([frame.get("description", ""), *_list(frame.get("characters")), *_list(frame.get("actions")),
                         frame.get("dialogue", ""), frame.get("setting", "")]).lower()
        tokens = set(re.findall(r"[a-z0-9]{3,}", desc))
        lexical = len(words & tokens)
        distance = abs(float(frame.get("time", 0)) - expected_time) if expected_time is not None else 0.0
        # Strong semantic match first; chronological proximity breaks ties when narration is in Burmese.
        score = lexical * 5.0 + float(frame.get("importance", 1)) * 0.15 - distance * 0.002
        ranked.append((score, -distance, -i, frame))
    return max(ranked, key=lambda x: (x[0], x[1], x[2]))[3]
