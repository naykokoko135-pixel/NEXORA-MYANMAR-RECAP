"""Real pipeline run (espeak TTS -> NEXORA auto-edit -> QC) checking the new output files and per-platform variants."""
import os
import unittest
import zipfile

from studio.base import config
from studio import acceptance_fixture as fx, core, pipeline, store
from studio_tests.test_engine import EngineBase, HAVE_MEDIA, wait_for


@unittest.skipUnless(HAVE_MEDIA, "ffmpeg and espeak-ng are required")
class AutoEditPipelineTests(EngineBase):
    def test_outputs_package_and_variants(self):
        from studio.autoedit import runner, verify
        os.environ["NEXORA_TTS_ENGINES"] = "espeak"
        saved = {k: dict(v) for k, v in config.PLATFORMS.items()}
        try:
            config.PLATFORMS["tiktok"] = {**saved["tiktok"], "min": 0.3, "max": 7}
            config.PLATFORMS["youtube"] = {**saved["youtube"], "min": 0.3, "max": 7, "target": 1}
            config.PLATFORMS["facebook"] = {**saved["facebook"], "min": 9, "max": 12, "target": 10}  # source is far shorter: must be skipped, not padded
            p = self.project(research=dict(fx.SRC))
            pipeline.save_script(p["id"], fx.sections()[:2], provider="fixture")
            store.enqueue(p["id"], "tiktok", "research", trigger="manual")
            self.engine.start()
            wait_for(lambda: store.get_row(p["id"])["status"] in ("ready_to_publish", "published", "failed"), 300)
            row = store.get_row(p["id"])
            self.assertEqual(row["status"], "ready_to_publish", row["error"])
            kinds = {f["kind"] for f in store.list_files(p["id"], include_internal=True)}
            self.assertTrue({"video", "audio_mp3", "srt_my", "srt_en", "edit_timeline", "ass_my", "edit_csv", "capcut_package"} <= kinds, kinds)
            tl = store.read_json_file(p["id"], "edit_timeline")
            v = store.file_path(p["id"], "video")
            self.assertTrue(verify.check_lengths(v, tl)["ok"])
            self.assertTrue(verify.check_burned_subtitles(v, tl)["ok"])
            qc = store.read_json_file(p["id"], "qc")
            self.assertTrue(qc["edit"]["burned_captions"]["ok"], qc["edit"])
            with zipfile.ZipFile(store.file_path(p["id"], "capcut_package")) as z:
                self.assertIn("audio/narration.mp3", z.namelist())
                self.assertIn("subtitles/burmese.srt", z.namelist())
            # variants: youtube is in range (full 16:9 cut), facebook is skipped with a reason
            runner.start_variants(p["id"], ["youtube", "facebook"])
            wait_for(lambda: runner.variant_status(p["id"]).get("state") in ("done", "failed", "paused"), 300)
            st = runner.variant_status(p["id"])
            self.assertEqual(st["platforms"]["youtube"]["state"], "done", st)
            self.assertEqual(st["platforms"]["facebook"]["state"], "skipped", st)
            self.assertIn("will not be padded", st["platforms"]["facebook"]["detail"])
            yt = store.file_path(p["id"], "video_youtube")
            W, H = core.output_size("landscape_16_9", "720p")
            yv = verify.check_lengths(yt, {**tl, "width": W, "height": H})
            self.assertTrue(yv["ok"], yv)
        finally:
            for k, v in saved.items():
                config.PLATFORMS[k] = v


if __name__ == "__main__":
    unittest.main()
