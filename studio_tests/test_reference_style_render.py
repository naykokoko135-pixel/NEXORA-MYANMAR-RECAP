"""Regression tests for the reference-style renderer repairs (real ffmpeg, no AI, no network)."""
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from studio import editing, renderer, voice
from studio_tests.test_render_segments import make_audio, make_video_asset, scenes


class EditingStyleTests(unittest.TestCase):
    def test_default_transitions_are_hard_cuts_except_open_and_close(self):
        sc = editing.annotate([{"start": i * 6.0, "end": (i + 1) * 6.0, "section": i // 2} for i in range(5)])
        self.assertEqual([s["transition_in"] for s in sc], ["dip_black", "cut", "cut", "cut", "cut"])
        self.assertEqual([s["transition_out"] for s in sc], ["cut", "cut", "cut", "cut", "dip_black"])

    def test_cut_scene_has_no_fade_filter_so_no_black_dip(self):
        self.assertEqual(renderer._transition_filters({"transition_in": "cut", "transition_out": "cut", "fade": 0.4}, 6.0), [])
        f = renderer._transition_filters({"transition_in": "dip_black", "transition_out": "cut", "fade": 0.4}, 6.0)
        self.assertEqual(len(f), 1)
        self.assertTrue(f[0].startswith("fade=t=in"))

    def test_chapter_label_font_fits_the_frame(self):
        label = "Character profiles, relationships, part 1/3, in chronological order"
        size = renderer.fit_font(label, 80, 720)
        self.assertLessEqual(size * 0.6 * len(label), 720 * 0.9 + 1)
        self.assertEqual(renderer.fit_font("Hi", 40, 720), 40)  # short labels keep their size


class OriginalAudioBedTests(unittest.TestCase):
    def test_bed_is_built_one_short_call_per_scene_without_n_way_asplit(self):
        with tempfile.TemporaryDirectory() as d:
            src = make_video_asset(Path(d) / "src.mp4", 12)[1]
            sc = scenes(6, 2.0)
            calls = []

            def run(cmd, cwd=None, line_cb=None):
                calls.append(cmd)
                p = subprocess.run(cmd, capture_output=True, text=True)
                return p.returncode, p.stderr

            bed = renderer._original_audio_bed(sc, src, Path(d), run, lambda: None)
            self.assertTrue(bed.exists())
            extraction = [c for c in calls if "-ss" in c]
            self.assertEqual(len(extraction), 6)
            self.assertFalse(any("asplit" in " ".join(c) for c in calls))
            dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(bed)], capture_output=True, text=True).stdout)
            self.assertAlmostEqual(dur, 12.0, delta=0.3)

    def test_source_without_audio_gives_no_bed(self):
        self.assertIsNone(renderer._original_audio_bed(scenes(2), {"path": "x.mp4", "has_audio": False}, ".", None, lambda: None))


class FullRenderTests(unittest.TestCase):
    def test_video_only_render_has_no_top_darkening_and_decodes_with_audio(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            assets = make_video_asset(d / "src.mp4", 12)
            audio = d / "n.mp3"
            make_audio(audio, 12)
            out = d / "o.mp4"
            sc = scenes(6, 2.0)
            renderer.render(sc, str(audio), None, out, title="T", channel="C", W=640, H=360, workdir=d / "wd", assets=assets, video_only=True, bgm=False, sfx=False, log=lambda *_: None)
            probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name,width,height", "-of", "csv=p=0", str(out)], capture_output=True, text=True).stdout
            self.assertIn("h264,video,640,360", probe)
            self.assertIn("aac", probe)
            self.assertEqual(subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(out), "-f", "null", "-"], capture_output=True).returncode, 0)
            # mid-scene frame luminance at the top edge must equal the untouched source (no 50% black box)
            top = subprocess.run(["ffmpeg", "-v", "error", "-ss", "3", "-i", str(out), "-frames:v", "1", "-vf", "crop=640:30:0:0,signalstats,metadata=print:file=-", "-f", "null", "-"],
                                 capture_output=True, text=True).stdout
            self.assertIn("YAVG", top)
            yavg = float(next(l for l in top.splitlines() if "YAVG" in l).split("=")[1])
            self.assertGreater(yavg, 40.0)


class MockTtsTests(unittest.TestCase):
    def test_mock_engine_only_with_flag_and_never_on_render(self):
        with mock.patch.dict(os.environ, {"NEXORA_AI_MOCK": "1"}, clear=False):
            os.environ.pop("RENDER", None)
            self.assertEqual(voice.ladder("story_female", None), ["mock"])
        with mock.patch.dict(os.environ, {"NEXORA_AI_MOCK": "1", "RENDER": "true"}, clear=False):
            self.assertNotIn("mock", voice.ladder("story_female", None))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NEXORA_AI_MOCK", None)
            self.assertNotIn("mock", voice.ladder("story_female", None))

    def test_mock_narration_duration_follows_text_length(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"NEXORA_AI_MOCK": "1"}):
            os.environ.pop("RENDER", None)
            a, b = Path(d) / "a.wav", Path(d) / "b.wav"
            voice._mock_one("စမ်းသပ်ရန် " * 3, a)
            voice._mock_one("စမ်းသပ်ရန် " * 30, b)
            self.assertGreater(voice.wav_duration(b), voice.wav_duration(a))


class EditPackageZipTests(unittest.TestCase):
    def test_zip_has_no_duplicate_entry_names(self):
        from studio import edit_package
        src = Path(edit_package.__file__).read_text()
        names = [l.split('"')[1] for l in src.splitlines() if l.strip().startswith('("') and l.strip().endswith('),') and "/" in l]
        inline = ["timeline/editing_plan.json", "timeline/scenes.json"]
        self.assertFalse(set(names) & set(inline), "list entries must not repeat names written inline")


if __name__ == "__main__":
    unittest.main()


class QcDurationTests(unittest.TestCase):
    def _mp4(self, d, secs):
        out = Path(d) / f"v{secs}.mp4"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24", "-f", "lavfi", "-i", "sine=frequency=300:sample_rate=44100",
                        "-t", str(secs), "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(out)], check=True)
        return out

    def test_short_source_youtube_accepts_honest_duration_only_when_source_limited(self):
        from studio import qcx
        with tempfile.TemporaryDirectory() as d:
            v = self._mp4(d, 40)
            strict = qcx.check_video(v, "youtube", 1280, 720)
            self.assertTrue(any("usable" in i for i in strict["issues"]))
            limited = qcx.check_video(v, "youtube", 1280, 720, source_limited=True)
            self.assertFalse([i for i in limited["issues"] if "usable" in i], limited["issues"])

    def test_target_is_approximate_not_exactly_25_minutes(self):
        from studio.base import config
        P = config.PLATFORMS["youtube"]
        self.assertLess(P["min"] * 0.8, 25 < P["max"] * 1.2 and 25)
        self.assertTrue(P["min"] * 0.8 <= 26 * 1.0 <= P["max"] * 1.2)
