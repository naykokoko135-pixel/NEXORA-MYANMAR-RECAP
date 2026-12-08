"""Checks on real recap outputs, plus a real Burmese TTS -> SRT -> MP4 smoke test that needs no AI quota.

    python -m studio.output_checks live REPORT.json OUTPUT_DIR   # verify a live acceptance run
    python -m studio.output_checks tts OUTPUT_DIR                # fixed hand-written sentences; NOT a recap, no AI involved
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REAL_TTS = ("edge-tts", "gpu-reference-conditioned")
SAMPLE = [
    "မင်္ဂလာပါ။ ဒါက မြန်မာအသံ စမ်းသပ်မှု ဖြစ်ပါတယ်။",
    "သူသည်တောင်ပေါ်သို့တက်ပြီးရှေးဟောင်းမြို့ပျက်ကိုရှာဖွေတွေ့ရှိခဲ့ပါသည်။",
    "စာတန်းထိုးနဲ့ အသံ အချိန်ကိုက်မှုကို စစ်ဆေးထားပါတယ်။",
]


def _bare(text: str) -> str:
    return re.sub(r"\s+", "", text)


def srt_texts(path) -> list[str]:
    blocks = Path(path).read_text("utf-8").strip().split("\n\n")
    return ["".join(b.split("\n")[2:]) for b in blocks if b.strip()]


def check_srt(path, sentences, duration: float):
    from .base import subs
    result = subs.validate_srt(path)
    assert result["ok"], f"invalid SRT: {result['issues'][:3]}"
    texts = srt_texts(path)
    assert [_bare(t) for t in texts] == [_bare(s) for s in sentences], "SRT text differs from the narrated sentences"
    assert any("\u1000" <= ch <= "\u109f" for ch in "".join(texts)), "SRT has no Myanmar text"
    ends = re.findall(r"--> (\d+:\d\d:\d\d,\d{3})", Path(path).read_text("utf-8"))
    assert duration * 0.9 <= subs._sec(ends[-1]) <= duration + 1.0, "SRT does not cover the narration"


def check_mp4(path, duration: float | None = None):
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                                      capture_output=True, text=True, check=True).stdout)
    kinds = {s["codec_type"] for s in probe["streams"]}
    assert {"video", "audio"} <= kinds, f"MP4 streams: {kinds}"
    got = float(probe["format"]["duration"])
    assert duration is None or abs(got - duration) < 2.0, f"MP4 is {got:.1f}s, narration is {duration:.1f}s"
    decode = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"], capture_output=True, text=True)
    assert decode.returncode == 0 and not decode.stderr.strip(), f"MP4 does not decode cleanly: {decode.stderr[:200]}"
    peak = re.search(r"max_volume: (-?[\d.]+) dB", subprocess.run(["ffmpeg", "-i", str(path), "-af", "volumedetect", "-vn", "-f", "null", "-"],
                                                                 capture_output=True, text=True).stderr)
    assert peak and float(peak.group(1)) > -40, "MP4 audio is silent"
    return got


def check_live(report_path, out_dir) -> str:
    out = Path(out_dir)
    report = json.loads(Path(report_path).read_text("utf-8"))
    assert report.get("live_ai") is True, "acceptance report is not live-AI mode"
    engine = (report.get("voice") or {}).get("engine")
    assert engine in REAL_TTS, f"real Burmese neural TTS not proven (engine={engine!r})"
    analysis = json.loads((out / "video_analysis.json").read_text("utf-8"))
    assert str(analysis.get("analysis_method", "")).startswith("Gemini"), f"analysis is not real Gemini video analysis: {analysis.get('analysis_method')!r}"
    assert len(analysis.get("frames") or []) >= 5, "full-video scene analysis missing"
    script = json.loads((out / "script.json").read_text("utf-8"))
    rows = [row for section in script.get("sections", []) for row in section.get("items", [])]
    assert len(rows) >= 8 and any(row.get("my") for row in rows), "Burmese recap script missing"
    cues_doc = json.loads((out / "voice_cues.json").read_text("utf-8"))
    check_srt(out / "subtitles_my.srt", [c.get("my", "") for c in cues_doc["cues"]], float(cues_doc["duration"]))
    mp4 = out / f"{report['platform']}_recap_e2e.mp4"
    seconds = check_mp4(mp4)
    return (f"PASS: live AI ({analysis.get('analysis_model')}), TTS {engine}, {len(analysis['frames'])} scenes, {len(rows)} script rows, "
            f"{len(cues_doc['cues'])} Burmese cues, MP4 {seconds:.0f}s")


def tts_smoke(out_dir) -> str:
    out = Path(out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    os.environ.pop("NEXORA_AI_MOCK", None)
    os.environ["NEXORA_TTS_ENGINES"] = "edge"
    from . import core, db, subtitles_ass, voice
    from .base import subs
    core.configure(data_dir=out / "data", work_dir=out / "work")
    db.migrate()
    sections = [{"title": "TTS smoke test", "items": [{"my": s, "en": ""} for s in SAMPLE]}]
    result = voice.build_narration(sections, "story_female", None, out / "work" / "tts", out / "narration.mp3")
    assert result["engine"] == "edge-tts", result["engine"]
    subs.write_srt(result["timeline"], out / "subtitles_my.srt", "my")
    check_srt(out / "subtitles_my.srt", SAMPLE, result["duration"])
    subtitles_ass.build_ass(result["timeline"], 1280, 720, out / "burn.ass")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x202030:s=1280x720:r=24", "-i", "narration.mp3",
                    "-vf", f"ass=burn.ass:fontsdir={subtitles_ass.FONT_DIR}", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-t", f"{result['duration']:.3f}", "tts_smoke.mp4"], cwd=out, check=True)
    seconds = check_mp4(out / "tts_smoke.mp4", result["duration"])
    return f"PASS: real edge-tts Burmese speech, {len(SAMPLE)} SRT cues, MP4 {seconds:.1f}s (fixed sample sentences, not a recap)"


if __name__ == "__main__":
    if sys.argv[1] == "live":
        print(check_live(sys.argv[2], sys.argv[3]))
    else:
        print(tts_smoke(sys.argv[2]))
