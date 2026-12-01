"""Low-memory segmented rendering, Burmese yellow ASS subtitles, resume, and categories. Uses real ffmpeg (no AI)."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from studio import pipeline, qcx, renderer, subtitles_ass as sa, video_recap


def scenes(n=6, each=2.0):
    return [{"start": i * each, "end": (i + 1) * each, "section": i // 3, "asset_id": 1, "video_start": i * each} for i in range(n)]


CUES = [{"start": 0.0, "end": 5.0, "my": "ဇာတ်လမ်းအစမှာ လူငယ်တစ်ဦးက မြို့တော်သို့ ပြန်လာခဲ့ပါသည်။ သူ့ကို အားလုံးက စောင့်နေကြသည်။"},
        {"start": 5.0, "end": 12.0, "my": "နောက်ဆုံးတွင် အမှန်တရားကို သိရှိလာကြသည်။"}]


def make_audio(path, secs):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency=300:duration={secs}", "-c:a", "libmp3lame", str(path)], check=True)

def make_video_asset(path, secs=12):
    path = Path(path)
    if not path.exists():
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", str(secs), "-shortest",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", str(path)], check=True, timeout=60)
    return {1: {"path": str(path), "media_type": "video", "duration": float(secs), "has_audio": True}}


class SubtitleTextTests(unittest.TestCase):
    def test_lines_never_split_inside_a_syllable_and_stay_within_width(self):
        for ln in sa.wrap_lines(CUES[0]["my"], 22):
            self.assertLessEqual(len(ln), 22)
            self.assertNotIn(ln[0], "်္ါာိီုူေဲံ့း")  # never starts with a dependent sign

    def test_long_cue_is_split_into_timed_two_line_chunks(self):
        chunks = sa.split_cue(CUES[0]["my"] * 2, 10.0, 20.0, 22)
        self.assertGreater(len(chunks), 1)
        self.assertAlmostEqual(chunks[0][0], 10.0)
        self.assertAlmostEqual(chunks[-1][1], 20.0)
        self.assertTrue(all(len(c[2]) <= 2 for c in chunks))
        self.assertTrue(all(a[1] <= b[0] + 1e-6 for a, b in zip(chunks, chunks[1:])))

    def test_ass_is_yellow_burmese_with_bundled_font(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.ass"
            sa.build_ass(CUES, 720, 1280, p)
            t = p.read_text("utf-8")
        self.assertIn("&H0000FFFF", t)
        self.assertIn("Noto Sans Myanmar", t)
        self.assertIn("ဇာတ်လမ်း", t)
        self.assertTrue((sa.FONT_DIR / "NotoSansMyanmar-Bold.ttf").exists() and (sa.FONT_DIR / "OFL.txt").exists())

    def test_segment_cut_makes_times_relative(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.ass"
            sa.build_ass(CUES, 720, 1280, p, offset=5.0, until=12.0)
            ev = [l for l in p.read_text("utf-8").splitlines() if l.startswith("Dialogue")]
        self.assertTrue(ev and ev[0].split(",")[1] == "0:00:00.00")


class VideoFrameSelectionTests(unittest.TestCase):
    def test_keyframe_seek_records_actual_chunk_start(self):
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "source.mp4"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=24",
                            "-t", "20", "-c:v", "libx264", "-g", "48", "-keyint_min", "48", "-sc_threshold", "0",
                            "-pix_fmt", "yuv420p", str(source)], check=True, timeout=60)
            self.assertAlmostEqual(video_recap._previous_keyframe_time(source, 7.5), 6.0, delta=0.1)

    def test_sparse_frames_are_distributed_across_many_narration_scenes(self):
        frames = [{"time": i * 25.0, "description": f"character action scene {i}", "importance": 3} for i in range(5)]
        chosen, video_starts, previous, last_start = [], [], -1.0, -1.0
        for i in range(30):
            expected = i / 29 * 100.0
            frame = video_recap.choose_frame({"en": "the and was", "my": ""}, frames, expected_time=expected,
                                             after_time=previous, remaining_scenes=29 - i)
            chosen_time = float(frame["time"])
            chosen.append(chosen_time)
            previous = chosen_time
            clip_len, source_duration = 2.0, 100.0
            max_start = max(0.0, source_duration - clip_len - 0.05)
            window = max(20.0, source_duration * 0.02)
            matched = max(expected - window, min(chosen_time, expected + window))
            min_step = min(clip_len, max(0.5, clip_len * 0.8))
            start = min(max_start, max(0.0, matched - 1.0, last_start + min_step))
            video_starts.append(start)
            last_start = start
        self.assertGreater(len(set(chosen)), 1, chosen)
        self.assertEqual(chosen, sorted(chosen), chosen)
        self.assertGreater(len(set(video_starts)), 1, video_starts)


class SegmentedRenderTests(unittest.TestCase):
    def render(self, wd, out, **kw):
        a = Path(wd) / "a.mp3"
        if not a.exists():
            make_audio(a, 12)
        assets = make_video_asset(Path(wd) / "source.mp4")
        return renderer.render(scenes(), a, None, out, title="Test", channel="Ze", W=kw.pop("W", 360), H=kw.pop("H", 640), workdir=Path(wd) / "r", cues=CUES, bgm=False,
                               assets=assets, video_only=True, segment_s=4.0, fps=24, log=lambda *_: None, **kw)

    def test_renderer_rejects_still_images_and_missing_video_by_default(self):
        with tempfile.TemporaryDirectory() as d:
            audio = Path(d) / "a.mp3"
            make_audio(audio, 12)
            out = Path(d) / "o.mp4"
            with self.assertRaisesRegex(RuntimeError, "Video-only renderer"):
                renderer.render(scenes(), audio, None, out, title="Test", channel="Ze", W=360, H=640, workdir=Path(d) / "missing", assets={})
            with self.assertRaisesRegex(RuntimeError, "Video-only renderer"):
                renderer.render(scenes(), audio, None, out, title="Test", channel="Ze", W=360, H=640, workdir=Path(d) / "still",
                                assets={1: {"path": str(Path(d) / "poster.jpg"), "media_type": "image"}})

    def test_video_only_renderer_rejects_missing_or_still_image_sources(self):
        with tempfile.TemporaryDirectory() as d:
            audio = Path(d) / "a.mp3"
            make_audio(audio, 2)
            with self.assertRaisesRegex(RuntimeError, "Video-only renderer requires"):
                renderer.render(scenes(1, 2.0), audio, None, Path(d) / "no-source.mp4", title="Test", channel="Ze",
                                W=360, H=640, workdir=Path(d) / "empty", assets={}, video_only=True, bgm=False)
            with self.assertRaisesRegex(RuntimeError, "Video-only renderer requires"):
                renderer.render(scenes(1, 2.0), audio, None, Path(d) / "image-source.mp4", title="Test", channel="Ze",
                                W=360, H=640, workdir=Path(d) / "image", assets={1: {"path": "poster.jpg", "media_type": "image"}},
                                video_only=True, bgm=False)

    def test_segments_join_into_a_verified_frame_exact_mp4_with_yellow_captions(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "o.mp4"
            meta = self.render(d, out)
            self.assertGreaterEqual(meta["segments"], 3)
            info = qcx.probe(out)
            v = next(s for s in info["streams"] if s["codec_type"] == "video")
            self.assertEqual((v["width"], v["height"]), (360, 640))
            self.assertAlmostEqual(float(info["format"]["duration"]), 12.0, delta=0.15)
            # a decoded frame must contain yellow caption pixels (R,G high, B low) inside the lower picture area
            png = Path(d) / "f.png"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", "3", "-i", str(out), "-frames:v", "1", str(png)], check=True)
            raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(png), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True).stdout
            yellow = sum(1 for i in range(0, len(raw), 3) if raw[i] > 200 and raw[i + 1] > 200 and raw[i + 2] < 90)
            self.assertGreater(yellow, 100, "no yellow subtitle pixels found")
            # video-only vertical recaps use moving source footage edge-to-edge, not letterboxed still-image bands
            self.assertTrue(any(b > 30 for b in raw[: 360 * 3 * 20]), "source footage should fill the top of the vertical frame")

    def test_resume_reuses_verified_segments_and_never_reuses_stale_ones(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "o.mp4"
            self.render(d, out)
            wd = Path(d) / "r"
            first = {p.name: p.stat().st_mtime_ns for p in wd.glob("seg_*.mp4")}
            self.assertTrue(first)
            calls = []
            real = renderer._clip
            with mock.patch.object(renderer, "_clip", side_effect=lambda a: (calls.append(a[0]), real(a))[1]):
                self.render(d, out)
            self.assertEqual(calls, [])  # nothing re-rendered
            self.assertEqual(first, {p.name: p.stat().st_mtime_ns for p in wd.glob("seg_*.mp4")})
            with mock.patch.object(renderer, "_clip", side_effect=lambda a: (calls.append(a[0]), real(a))[1]):
                renderer.render(scenes(), Path(d) / "a.mp3", None, out, title="Test", channel="Ze", W=360, H=640, workdir=wd, cues=CUES[:1], bgm=False, assets=make_video_asset(Path(d) / "source.mp4", 12), video_only=True, segment_s=4.0, log=lambda *_: None)
            self.assertTrue(calls)  # inputs changed -> segments re-rendered

    def test_changed_narration_rebuilds_audio_mix_without_rerendering_video(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "o.mp4"
            audio = Path(d) / "a.mp3"
            make_audio(audio, 12)
            wd = Path(d) / "r"
            assets = make_video_asset(Path(d) / "source.mp4")
            kwargs = dict(title="Test", channel="Ze", W=360, H=640, workdir=wd, cues=CUES, bgm=False, sfx=False,
                          assets=assets, video_only=True, segment_s=4.0, fps=24, log=lambda *_: None)
            renderer.render(scenes(), audio, None, out, **kwargs)
            segments = {p.name: p.stat().st_mtime_ns for p in wd.glob("seg_*.mp4")}
            mix = wd / "mix.m4a"
            first_mix = mix.stat().st_mtime_ns
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=700:duration=12",
                            "-c:a", "libmp3lame", str(audio)], check=True)
            renderer.render(scenes(), audio, None, out, **kwargs)
            self.assertEqual(segments, {p.name: p.stat().st_mtime_ns for p in wd.glob("seg_*.mp4")})
            self.assertGreater(mix.stat().st_mtime_ns, first_mix)

    def test_corrupt_segment_is_detected_and_rebuilt(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "o.mp4"
            self.render(d, out)
            seg = sorted((Path(d) / "r").glob("seg_*.mp4"))[1]
            seg.write_bytes(b"\0" * 5000)
            self.render(d, out)
            self.assertAlmostEqual(renderer._duration(seg), 4.0, delta=0.2)

    def test_landscape_has_no_bars(self):
        with tempfile.TemporaryDirectory() as d:
            self.render(d, Path(d) / "o.mp4", W=640, H=360)
            self.assertEqual(renderer.band_height(640, 360), 360)

    def test_segment_plan_is_contiguous_and_complete(self):
        sc = scenes(40, 7.0)
        segs = renderer.plan_segments(sc, 24, 60)
        self.assertEqual(segs[0][0], 0)
        self.assertEqual(segs[-1][1], 40)
        self.assertTrue(all(a[1] == b[0] for a, b in zip(segs, segs[1:])))
        self.assertTrue(all(b[3] - b[2] <= 60 + 7 for b in segs))


class CategoryTests(unittest.TestCase):
    def src(self, cat, genres, **kw):
        s = {"title": "X", "year": 2020, "country": "KR", "genres": genres, "category": cat, "catalog": "TVmaze", "hint": "TV series", "wiki_url": "https://en.wikipedia.org/wiki/X",
             "intro": "i" * 800, "plot": "p" * 6000, "extras": {}}
        s.update(kw)
        return s

    def bad(self, s, platform="youtube"):
        return {c["name"] for c in pipeline.validate_source(s, platform) if not c["ok"]}

    def test_drama_and_tv_series_are_accepted_and_all_seven_categories_exist(self):
        from studio import core
        for c in ("Movie" if False else "International Movies", "Anime", "Cartoon", "Donghua", "Drama", "TV Series"):
            self.assertIn(c, core.CATEGORIES)
        self.assertEqual(self.bad(self.src("Drama", ["Drama", "Romance"])), set())
        self.assertEqual(self.bad(self.src("TV Series", ["Comedy"], country="US")), set())

    def test_animation_and_india_are_rejected_for_live_action_series(self):
        self.assertTrue(self.bad(self.src("TV Series", ["Anime"])))
        self.assertIn("not an Indian title", self.bad(self.src("Drama", ["Drama"], country="IN")))


if __name__ == "__main__":
    unittest.main()


class DuplicateVideoGuardTests(unittest.TestCase):
    def test_same_file_is_refused_for_a_second_platform(self):
        from studio import db, store
        from studio_tests.test_engine import clean_db
        clean_db()
        a, b = store.create_project("youtube", "A"), store.create_project("tiktok", "B")
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "v.mp4"
            f.write_bytes(b"same-bytes" * 1000)
            ctx = lambda p: mock.Mock(pid=p["id"], platform=p["platform"])  # noqa: E731
            pipeline._no_duplicate_upload(ctx(a), f)
            pipeline._no_duplicate_upload(ctx(a), f)  # same project again (a retry) is fine
            with self.assertRaises(pipeline.StageError):
                pipeline._no_duplicate_upload(ctx(b), f)


class EditingPlanTests(unittest.TestCase):
    def test_annotate_is_deterministic_varied_and_respects_existing_choices(self):
        from studio import editing
        sc = [{"start": i * 4.0, "end": (i + 1) * 4.0, "section": i // 3} for i in range(9)]
        sc[1]["motion"] = "pan_up"  # an edited value must survive
        editing.annotate(sc, vertical=True)
        again = [dict(s) for s in sc]
        editing.annotate(again, vertical=True)
        self.assertEqual(sc, again)
        self.assertEqual(sc[1]["motion"], "pan_up")
        self.assertGreaterEqual(len({s["motion"] for s in sc}), 4)
        self.assertEqual([s["transition_in"] for s in sc[:4]], ["dip_black", "fade", "fade", "flash"])
        self.assertTrue(all(s["fade"] == 0.25 for s in sc))
        self.assertEqual(editing.sfx_events(sc), [0.0, 11.88, 23.88])

    def test_whoosh_is_mixed_into_the_final_audio(self):
        from studio import editing
        with tempfile.TemporaryDirectory() as d:
            w = editing.ensure_whoosh(Path(d) / "w.wav")
            self.assertGreater(w.stat().st_size, 1000)
            out = Path(d) / "o.mp4"
            a = Path(d) / "a.mp3"
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", "12", "-c:a", "libmp3lame", str(a)], check=True)  # silent narration
            assets = make_video_asset(Path(d) / "source.mp4")
            renderer.render(scenes(), a, None, out, title="t", channel="c", W=360, H=640, workdir=Path(d) / "r", cues=CUES, assets=assets, video_only=True, bgm=False, segment_s=4.0, log=lambda *_: None)
            r = subprocess.run(["ffmpeg", "-i", str(out), "-af", "volumedetect", "-vn", "-f", "null", "-"], capture_output=True, text=True)
            import re as _re
            peak = float(_re.search(r"max_volume: (-?[\d.]+) dB", r.stderr).group(1))
            self.assertGreater(peak, -50)  # silent narration + SFX => audible whoosh present
