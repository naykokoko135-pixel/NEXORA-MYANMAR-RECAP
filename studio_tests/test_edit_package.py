import json
import zipfile
import unittest

from studio import edit_package, store
from studio_tests.test_engine import clean_db


class EditPackageTests(unittest.TestCase):
    def setUp(self):
        clean_db()

    def test_portable_package_contains_timeline_audio_subtitles_and_manifest(self):
        project = store.create_project("youtube", "NEXORA Package Test", category="Anime")
        pid = project["id"]
        store.write_json_file(pid, "source", "source.json", {"title": "NEXORA Package Test", "sources": []})
        store.write_json_file(pid, "script", "script.json", {"sections": [{"title": "Opening", "items": []}]})
        timeline = {"scenes": [{"i": 0, "start": 0.0, "end": 3.0, "section": 0, "label": "Opening",
                                "asset_id": None, "motion": "zoom_in", "transition_in": "dip_black",
                                "transition_out": "dip_black", "fade": 0.4, "title_anim": "slide_up"}],
                    "total": 3.0, "has_scenes": True}
        plan = {"platform": "youtube", "total_s": 3.0, "scenes": timeline["scenes"], "sfx": []}
        store.write_json_file(pid, "scenes", "scenes.json", timeline)
        store.write_json_file(pid, "editing_plan", "editing_plan.json", plan)
        root = store.project_path(pid)
        (root / "narration.mp3").write_bytes(b"fake-mp3")
        store.save_file(pid, "audio_mp3", root / "narration.mp3", 3.0)
        (root / "burmese.srt").write_text("1\\n00:00:00,000 --> 00:00:03,000\\nမင်္ဂလာပါ\\n", "utf-8")
        store.save_file(pid, "srt_my", root / "burmese.srt")
        (root / "english.srt").write_text("1\\n00:00:00,000 --> 00:00:03,000\\nHello\\n", "utf-8")
        store.save_file(pid, "srt_en", root / "english.srt")

        archive = edit_package.build(pid)
        self.assertTrue(archive.is_file() and archive.stat().st_size > 100)
        with zipfile.ZipFile(archive) as zf:
            names = set(zf.namelist())
            self.assertTrue({"README.md", "project_manifest.json", "timeline/scenes.json",
                             "timeline/editing_plan.json", "audio/narration.mp3",
                             "subtitles/burmese.srt", "subtitles/english.srt",
                             "licenses/asset_licenses.json"} <= names)
            manifest = json.loads(zf.read("project_manifest.json"))
            self.assertEqual(manifest["format"], "nexora-edit-package-v1")
            self.assertEqual(manifest["tracks"]["video"][0]["motion"], "zoom_in")
            self.assertIn("not a native CapCut project", zf.read("README.md").decode("utf-8"))
        self.assertIsNotNone(store.get_file_by_kind(pid, "edit_package"))


if __name__ == "__main__":
    unittest.main()
