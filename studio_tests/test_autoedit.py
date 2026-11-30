"""Tests for the automatic editor. They render and inspect REAL media files with ffmpeg (skipped only if ffmpeg is absent)."""
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from studio.autoedit import assfx, engine, packaging, timeline as T, variants as V, verify  # noqa: E402
from studio.autoedit.quota import Budget, RenderPaused  # noqa: E402

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")
MY = ["မင်္ဂလာပါ၊ ဒီနေ့ ရုပ်ရှင်ဇာတ်လမ်းကို ပြောပြပေးမယ်။", "ဇာတ်လိုက်က ရွာလေးတစ်ရွာမှာ အေးအေးချမ်းချမ်း နေထိုင်ခဲ့တာပါ၊ ဒါပေမယ့် တစ်နေ့မှာတော့ ဘဝက ပြောင်းလဲသွားပါတယ်။"]


def make_cues(n=12, secs_per_section=4):
    cues, t = [], 0.0
    for i in range(n):
        d = 3.5 + (i % 2)
        cues.append({"start": round(t, 3), "end": round(t + d, 3), "my": MY[i % 2], "en": f"Line {i}", "sec": i // secs_per_section})
        t += d
    return cues


def make_scenes(cues):
    from studio.base import render as base
    sc = base.make_scenes([{"start": c["start"], "end": c["end"], "my": c["my"], "en": c["en"], "sec": c["sec"]} for c in cues])
    for i, s in enumerate(sc):
        s["section"] = s.pop("sec")
        s["label"] = f"အပိုင်း {s['section'] + 1}"
        s["asset_id"] = 1 if i % 2 == 0 else None
        s["i"] = i
    return sc


def narration(path, total):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=f=180:d={total + 0.2}", "-c:a", "libmp3lame", str(path)], check=True)


@pytest.fixture
def media(tmp_path):
    from PIL import Image
    img = tmp_path / "a.jpg"
    Image.new("RGB", (900, 600), (40, 90, 160)).save(img)
    cues = make_cues()
    mp3 = tmp_path / "n.mp3"
    narration(mp3, cues[-1]["end"])
    return {"img": str(img), "cues": cues, "mp3": str(mp3), "dir": tmp_path}


def build_tl(m, w=640, h=360, platform="youtube", seg=20.0, subtitles="my"):
    cues = m["cues"]
    return T.build_edit_timeline(make_scenes(cues), cues, title="Test ဇာတ်လမ်း", channel="Ze Recap", category="Anime", platform=platform, width=w, height=h, fps=24,
                                 assets={1: {"path": m["img"]}}, subtitles=subtitles, segment_seconds=seg)


def frames_of(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    return int(r.stdout.strip())


def test_timeline_is_valid_deterministic_and_complete(media):
    a, b = build_tl(media), build_tl(media)
    assert T.validate_timeline(a) == [] and a["fingerprint"] == b["fingerprint"]
    assert a["counts"]["transitions"] >= 1 and len(a["counts"]["motions"]) >= 3
    assert any(s["kind"] == "chime" for s in a["sfx"]) and "scene,start,end" in T.to_csv(a)
    assert sum(s["frames"] for s in a["scenes"]) == round(a["duration"] * 24)


def test_caption_chunks_never_tear_burmese_clusters():
    long = "ဇာတ်လိုက်က ရွာလေးတစ်ရွာမှာ အေးအေးချမ်းချမ်း နေထိုင်ခဲ့တာပါ၊ ဒါပေမယ့် တစ်နေ့မှာတော့ ဘဝက ပြောင်းလဲသွားပါတယ်။ " * 3
    chunks = assfx.chunk_text(long, 40)
    assert len(chunks) > 3 and all(assfx.clusters(c) <= 60 for c in chunks)
    assert "".join(chunks).replace(" ", "") == long.replace(" ", "")
    hard = assfx.chunk_text("မြန်မာနိုင်ငံသည်" * 12, 20)  # no spaces at all
    assert all(not c[0] in "ါ်္" for c in hard)


def test_events_slice_keeps_times_local(media):
    tl = build_tl(media)
    lay = assfx.Layout(640, 360)
    ev = assfx.build_events(tl, lay)
    seg = tl["segments"][1]
    part = assfx.slice_events(ev, seg["start"], seg["end"])
    assert part and all(0 <= e["start"] < e["end"] <= seg["end"] - seg["start"] + 1e-6 for e in part)


def test_full_render_output_is_real_synced_and_has_yellow_captions(media):
    tl = build_tl(media)
    out = media["dir"] / "o.mp4"
    meta = engine.render_edit(tl, media["mp3"], str(out), str(media["dir"] / "c"), keep_cache=False)
    assert out.exists() and meta["segments"] >= 2
    assert frames_of(out) == round(tl["duration"] * 24)  # picture locked to the timeline, no frames lost at segment joins
    assert verify.check_lengths(out, tl)["ok"]
    subs = verify.check_burned_subtitles(out, tl)
    assert subs["ok"] and subs["hits"] >= 1, subs
    assert not (media["dir"] / "c").exists()


def test_without_burned_captions_the_check_fails(media):
    tl = build_tl(media, subtitles="none")
    out = media["dir"] / "o.mp4"
    engine.render_edit(tl, media["mp3"], str(out), str(media["dir"] / "c"))
    tl_check = {**tl, "subtitles": "my"}
    assert not verify.check_burned_subtitles(out, tl_check)["ok"]  # detector is not fooled by an uncaptioned video


def test_vertical_variant_renders(media):
    tl = build_tl(media, 360, 640, "tiktok")
    out = media["dir"] / "v.mp4"
    engine.render_edit(tl, media["mp3"], str(out), str(media["dir"] / "c"))
    assert verify.check_lengths(out, tl)["ok"] and verify.check_burned_subtitles(out, tl)["ok"]


def test_resume_skips_finished_segments_and_rerenders_only_damaged_one(media):
    tl = build_tl(media)
    out, cache = media["dir"] / "o.mp4", str(media["dir"] / "c")
    first = engine.render_edit(tl, media["mp3"], str(out), cache, keep_cache=True)
    again = engine.render_edit(tl, media["mp3"], str(out), cache, keep_cache=True)
    assert first["segments_rendered"] == first["segments"] and again["segments_rendered"] == 0 and again["segments_resumed"] == first["segments"]
    (Path(cache) / "segments" / "seg_0001.mp4").write_bytes(b"corrupt")
    third = engine.render_edit(tl, media["mp3"], str(out), cache, keep_cache=True)
    assert third["segments_rendered"] == 1 and frames_of(out) == round(tl["duration"] * 24)


def test_time_slice_pause_keeps_finished_segments_then_resumes(media):
    tl = build_tl(media)
    out, cache = media["dir"] / "o.mp4", str(media["dir"] / "c")
    clock = iter([0, 0, 100, 100, 100, 100, 100, 100])  # second segment starts after the 50 s slice is gone
    b = Budget(max_run_s=50, clock=lambda: next(clock))
    with pytest.raises(RenderPaused) as e:
        engine.render_edit(tl, media["mp3"], str(out), cache, budget=b, keep_cache=True)
    assert e.value.kind == "slice" and not out.exists()
    assert len(list((Path(cache) / "segments").glob("seg_0000.mp4"))) == 1
    done = engine.render_edit(tl, media["mp3"], str(out), cache, keep_cache=True)
    assert done["segments_resumed"] >= 1 and out.exists()


def test_daily_quota_pause_waits_until_reset():
    used = {"v": 0.0}
    b = Budget(daily_s=60, used_today=lambda: used["v"], add_used=lambda s: used.__setitem__("v", used["v"] + s), until_reset=lambda: 5000)
    b.before_segment()
    b.after_segment(75)
    with pytest.raises(RenderPaused) as e:
        b.before_segment()
    assert e.value.kind == "quota" and e.value.resume_after_s == 5000


def test_memory_stays_under_render_free_limit(media):
    code = ("import sys,json,resource;sys.path.insert(0,%r);from studio.autoedit import engine;tl=json.load(open(sys.argv[1]));"
            "engine.render_edit(tl,sys.argv[2],sys.argv[3],sys.argv[4]);print(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss//1024)" % str(ROOT))
    tl = build_tl(media, 720, 1280, "tiktok")
    (media["dir"] / "tl.json").write_text(json.dumps(tl))
    r = subprocess.run([sys.executable, "-c", code, str(media["dir"] / "tl.json"), media["mp3"], str(media["dir"] / "m.mp4"), str(media["dir"] / "c")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-500:]
    assert int(r.stdout.strip().splitlines()[-1]) < 300  # biggest ffmpeg child, MB; leaves room for the app inside 512 MB


def test_variant_plan_never_pads_short_sources():
    lim = {"min": 46, "max": 60, "target": 49}
    assert V.plan(50 * 60, "youtube", lim)["mode"] == "full"
    assert V.plan(5 * 60, "youtube", lim)["mode"] == "skip"
    assert V.plan(75 * 60, "youtube", lim)["mode"] == "highlight"


def test_highlight_cut_is_in_range_and_splices_audio(tmp_path):
    cues, t = [], 0.0
    for i in range(240):
        cues.append({"start": t, "end": t + 5, "my": "က", "en": "x", "sec": i // 8})
        t += 5
    out, spans = V.select_cut(cues, 300, 240, 420)
    assert 240 <= out[-1]["end"] <= 420 and out[0]["start"] == 0 and spans[0][0] == 0 and spans[-1][1] == cues[-1]["end"]
    assert all(a["end"] <= b["start"] + 1e-6 for a, b in zip(out, out[1:]))
    src = tmp_path / "s.mp3"
    narration(src, 60)
    dst = tmp_path / "d.mp3"
    dur = V.splice_audio(src, [(0, 10), (30, 40)], dst, engine.default_run)
    assert abs(engine.probe_duration(dst) - dur) < 0.2


def _srts(media):
    from studio.base import subs
    rows = [{"start": c["start"], "end": c["end"], "en": c["en"], "my": c["my"]} for c in media["cues"]]
    subs.write_srt(rows, media["dir"] / "my.srt", "my")
    subs.write_srt(rows, media["dir"] / "en.srt", "en")
    return media["dir"] / "my.srt", media["dir"] / "en.srt"


def _package(media, tmp_path, **kw):
    tl = build_tl(media)
    my, en = _srts(media)
    sfx = {k: v for k, v in __import__("studio.autoedit.audiofx", fromlist=["x"]).ensure_sfx(tmp_path / "sfx", engine.default_run).items()}
    z = packaging.build_package(tmp_path / "p.zip", title="T", tl=tl, narration=media["mp3"], srt_my=my, srt_en=en, ass_text="x", sfx_files=sfx, **kw)["path"]
    return tl, z


def test_package_contents_verified_and_labelled_as_import_package(media, tmp_path):
    tl, z = _package(media, tmp_path)
    res = packaging.verify_package(z)
    assert res["ok"], res["issues"]
    assert res["burmese_cues"] == res["english_cues"] == len(media["cues"]) and res["scenes"] == len(tl["scenes"])
    with zipfile.ZipFile(z) as zf:
        names = set(zf.namelist())
        assert {"audio/narration.mp3", "subtitles/burmese.srt", "subtitles/english.srt", "timeline/timeline.json", "timeline/timeline.csv", "README_IMPORT.txt",
                "capcut_status.json", "images/a.jpg", "audio/sfx/whoosh.wav", "audio/sfx/chime.wav"} <= names
        st = json.loads(zf.read("capcut_status.json"))
        readme = zf.read("README_IMPORT.txt").decode()
    assert st["integration"] == "asset_package_only" and st["verified_on_authorized_capcut_workflow"] is False and st["official_automation_available"] is False
    assert "NOT a CapCut project" in readme and "NOT a CapCut integration" in readme


def test_package_verifier_catches_draft_files_wrong_labels_and_missing_parts(media, tmp_path):
    _, z = _package(media, tmp_path)
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(z) as src, zipfile.ZipFile(bad, "w") as dst:
        for n in src.namelist():
            if n in ("subtitles/english.srt", "audio/narration.mp3"):
                continue
            data = src.read(n)
            if n == "capcut_status.json":
                data = json.dumps({"integration": "native", "verified_on_authorized_capcut_workflow": True, "official_automation_available": True}).encode()
            dst.writestr(n, data)
        dst.writestr("draft_content.json", "{}")
    issues = " | ".join(packaging.verify_package(bad)["issues"])
    assert "forbidden CapCut project/draft file draft_content.json" in issues
    assert "missing subtitles/english.srt" in issues and "missing audio/narration.mp3" in issues
    assert "does not state asset_package_only" in issues


def test_fps_setting_default_30_and_validated():
    from studio import settings
    assert settings.validate_platform_config("youtube", {})["fps"] == 30
    with pytest.raises(ValueError):
        settings.validate_platform_config("youtube", {"fps": 60})


def test_settings_defaults_and_validation():
    from studio import settings
    c = settings.validate_platform_config("youtube", {})
    assert c["auto_edit"] is True and c["edit_subtitles"] == "my" and c["export_platforms"] == []
    with pytest.raises(ValueError):
        settings.validate_platform_config("youtube", {"edit_subtitles": "fr"})
    with pytest.raises(ValueError):
        settings.validate_platform_config("youtube", {"export_platforms": ["vimeo"]})
    assert settings.validate_platform_config("youtube", {"export_platforms": ["tiktok", "youtube"]})["export_platforms"] == ["tiktok"]


def test_splice_audio_seeks_one_input_per_span_to_bound_memory(tmp_path):
    """Fanning one input into many atrim branches buffers the whole narration (~450 MB at 25 min); each span must be its own seeked input."""
    from studio.autoedit import variants
    seen = []

    def fake(cmd, *a, **k):
        seen.append(cmd)
        return 0, ""
    variants.splice_audio("n.mp3", [(0.0, 10.0), (100.0, 110.0), (500.0, 520.0)], tmp_path / "o.mp3", fake)
    cmd = seen[0]
    assert cmd.count("-i") == 3 and cmd.count("-ss") == 3
    assert "atrim=start" not in " ".join(cmd)
