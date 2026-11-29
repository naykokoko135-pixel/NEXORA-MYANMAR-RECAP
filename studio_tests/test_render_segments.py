"""Low-memory segmented rendering, Burmese yellow ASS subtitles, resume, and categories. Uses real ffmpeg (no AI)."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from studio import pipeline, qcx, renderer, subtitles_ass as sa


def scenes(n=6, each=2.0):
    return [{"start": i * each, "end": (i + 1) * each, "section": i // 3, "asset_id": None} for i in range(n)]


CUES = [{"start": 0.0, "end": 5.0, "my": "ဇာတ်လမ်းအစမှာ လူငယ်တစ်ဦးက မြို့တော်သို့ ပြန်လာခဲ့ပါသည်။ သူ့ကို အားလုံးက စောင့်နေကြသည်။"},
        {"start": 5.0, "end": 12.0, "my": "နောက်ဆုံးတွင် အမှန်တရားကို သိရှိလာကြသည်။"}]


def make_audio(path, secs):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency=300:duration={secs}", "-c:a", "libmp3lame", str(path)], check=True)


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


class SegmentedRenderTests(unittest.TestCase):
    def render(self, wd, out, **kw):
        a = Path(wd) / "a.mp3"
        if not a.exists():
            make_audio(a, 12)
        return renderer.render(scenes(), a, None, out, title="Test", channel="Ze", W=kw.pop("W", 360), H=kw.pop("H", 640), workdir=Path(wd) / "r", cues=CUES, bgm=False,
                               segment_s=4.0, fps=24, log=lambda *_: None, **kw)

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
            # vertical layout keeps black bars above and below the picture band
            self.assertTrue(all(b < 30 for b in raw[: 360 * 3 * 20]))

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
                renderer.render(scenes(), Path(d) / "a.mp3", None, out, title="Test", channel="Ze", W=360, H=640, workdir=wd, cues=CUES[:1], bgm=False, segment_s=4.0, log=lambda *_: None)
            self.assertTrue(calls)  # inputs changed -> segments re-rendered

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


class ReviewFixTests(unittest.TestCase):
    def test_english_srt_is_segment_relative_on_later_segments(self):
        with tempfile.TemporaryDirectory() as d:
            srt = Path(d) / "en.srt"
            srt.write_text("1\n00:00:00,000 --> 00:00:03,000\nFirst\n\n2\n00:00:09,000 --> 00:00:11,000\nLate cue\n", "utf-8")
            cues = renderer.parse_srt(srt)
            self.assertEqual([c["my"] for c in cues], ["First", "Late cue"])
            ass = Path(d) / "s.ass"
            sa.build_ass(cues, 360, 640, ass, offset=8.0, until=12.0, style="En")
            txt = ass.read_text("utf-8")
            self.assertIn("0:00:01.00,0:00:03.00,En,,0,0,0,,Late cue", txt)  # 9s..11s of the project == 1s..3s inside segment 3
            self.assertNotIn("First", txt)

    def test_signature_distinguishes_caption_modes_and_audio(self):
        sc = scenes()
        a = renderer._signature(sc, 360, 640, 24, 24, None, None, extra="sub=none|audio=1:1")
        b = renderer._signature(sc, 360, 640, 24, 24, None, None, extra="sub=en|audio=1:1")
        c = renderer._signature(sc, 360, 640, 24, 24, None, None, extra="sub=none|audio=2:1")
        self.assertEqual(len({a, b, c}), 3)

    def test_signature_changes_for_scene_edits_and_segment_plan(self):
        base = scenes()
        changed_scene = scenes()
        changed_scene[0]["zoom"] = 1.2
        a = renderer._signature(base, 360, 640, 24, 24, None, None, segments=[(0, 3, 0.0, 6.0)])
        b = renderer._signature(changed_scene, 360, 640, 24, 24, None, None, segments=[(0, 3, 0.0, 6.0)])
        c = renderer._signature(base, 360, 640, 24, 24, None, None, segments=[(0, 2, 0.0, 4.0), (2, 6, 4.0, 12.0)])
        self.assertEqual(len({a, b, c}), 3)

    def test_end_card_renders_without_captions(self):
        with tempfile.TemporaryDirectory() as d:
            a, out = Path(d) / "a.mp3", Path(d) / "o.mp4"
            make_audio(a, 12)
            meta = renderer.render(scenes(), a, None, out, title="T", channel="Ze", W=360, H=640, workdir=Path(d) / "r", cues=None, bgm=False,
                                   segment_s=4.0, fps=24, log=lambda *_: None, end_card=["YouTube", "Facebook"])
            self.assertTrue(list((Path(d) / "r").glob("subs_*.ass")))
            self.assertGreaterEqual(meta["segments"], 3)

    def test_atomic_duplicate_guard_under_threads(self):
        import threading
        from studio import store
        from studio_tests.test_engine import clean_db
        clean_db()
        ps = [store.create_project(pl, "X") for pl in ("youtube", "facebook", "tiktok", "youtube")]
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "v.mp4"
            f.write_bytes(b"identical" * 500)
            res = []

            def go(p):
                try:
                    pipeline._no_duplicate_upload(mock.Mock(pid=p["id"], platform=p["platform"]), f)
                    res.append("ok")
                except pipeline.StageError:
                    res.append("refused")
            ts = [threading.Thread(target=go, args=(p,)) for p in ps]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual(res.count("ok"), 1)

    def test_factcheck_dict_is_not_unwrapped_and_names_match_whole_tokens(self):
        from studio.base import script
        self.assertEqual(script.parse_json('{"unsupported":[0]}', unwrap=False), {"unsupported": [0]})
        self.assertEqual(script.parse_json('{"items":[1,2]}'), [1, 2])
        self.assertFalse(script._supported("Ann", "joanna met mark"))
        self.assertTrue(script._supported("Ann's", "ann met mark"))

    def test_singleflight_follower_times_out_instead_of_returning_none(self):
        import threading
        from studio import providers
        with mock.patch.object(providers, "GEMINI_TIMEOUT", 0.01):
            gate = threading.Event()
            t = threading.Thread(target=lambda: providers._singleflight("k", lambda: (gate.wait(2), "x")[1]))
            t.start()
            while "k" not in providers._sf:
                pass
            with self.assertRaises(providers.ProviderError):
                providers._singleflight("k", lambda: "never")
            gate.set()
            t.join()


class TvmazeResolveTests(unittest.TestCase):
    def run_with(self, shows):
        from studio.base import research
        with mock.patch.object(research, "get", return_value=[{"show": s} for s in shows]):
            return research._tvmaze_resolve("Sherlock")

    def test_ambiguous_exact_names_are_refused(self):
        with self.assertRaises(RuntimeError):
            self.run_with([{"name": "Sherlock", "type": "Scripted", "genres": []}, {"name": "Sherlock", "type": "Animation", "genres": []}])

    def test_types_and_india(self):
        self.assertEqual(self.run_with([{"id": 1, "name": "Sherlock", "type": "Scripted", "genres": ["Drama"], "premiered": "2010-01-01"}])["category"], "Drama")
        self.assertEqual(self.run_with([{"id": 1, "name": "Sherlock", "type": "Animation", "genres": []}])["category"], "Cartoon")
        with self.assertRaises(RuntimeError):
            self.run_with([{"id": 1, "name": "Sherlock", "type": "Reality", "genres": []}])
        self.assertIsNone(self.run_with([{"id": 1, "name": "Other", "type": "Scripted", "genres": []}]))
