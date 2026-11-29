"""Regression tests for the mock-origin bug (review finding on PR #227): mock-written script text must stay draft-only,
whatever the global provider stats say, across resumption, extension, manual edits and legacy rows."""
import json
import sqlite3
import time
import types
from unittest import mock

from studio.base import config, script
from studio import acceptance_fixture as fx, db, mock_ai, pipeline, providers, publisher, qcx, settings, store
from studio_tests.test_engine import EngineBase

LIVE_JSON = json.dumps([{"my": "ဒါက တကယ့် AI က ရေးထားတဲ့ စာကြောင်းပါ။", "en": "A real line."}] * 3, ensure_ascii=False)


class Fx(EngineBase):
    def ctx(self, pid):
        row = store.get_row(pid)
        return types.SimpleNamespace(pid=pid, platform=row["platform"], row=row, cfg=settings.validate_platform_config(row["platform"], {}), log=lambda *a, **k: None,
                                     progress=lambda *a, **k: None, check_cancel=lambda: None)

    def writer(self, stop_after=None):
        calls = []

        def write(ctx, focus, facts, kind, per, prev, platform):
            calls.append(focus)
            if stop_after is not None and len(calls) > stop_after:
                raise providers.QuotaPause(time.time() + 3600, "test")
            return json.loads(providers.complete("SOURCE:\n" + facts[:200] + "\n\nWrite about 300 Burmese characters"))
        return write, calls

    def run_script(self, pid, stop_after=None):
        w, calls = self.writer(stop_after)
        with mock.patch.object(script, "write_section", w), mock.patch.object(script, "factcheck", lambda items, facts: items), \
                mock.patch.object(qcx, "check_script", lambda s, p: {"ok": True, "sentences": 1, "warnings": [], "issues": []}):
            pipeline.stage_script(self.ctx(pid))
        return calls

    def live(self):
        """Mock off, a live provider answering."""
        return mock.patch.multiple(providers, _call=lambda *a, **k: LIVE_JSON, configured=lambda p: p == "gemini"), mock.patch.dict(
            "os.environ", {"NEXORA_AI_MOCK": "0", "GEMINI_API_KEY": "k"})

    def mock_on(self):
        return mock.patch.dict("os.environ", {"NEXORA_AI_MOCK": "1"})


class MockOriginTests(Fx):
    def setUp(self):
        super().setUp()
        self.p = store.create_project("youtube", "Big Buck Bunny", research=dict(fx.SRC))
        self.pid = self.p["id"]

    def test_review_scenario_mock_sections_then_live_call_stays_mock_and_draft_only(self):
        with self.mock_on():
            with self.assertRaises(pipeline.StagePause):
                self.run_script(self.pid, stop_after=2)
        self.assertEqual(store.script_section_origins(self.pid), {"mock"})
        # mock is switched off and a live call succeeds BEFORE the script completes (this made the label "gemini" before the fix)
        pa, pb = self.live()
        with pa, pb:
            providers._record("gemini", True)  # newest global last_ok is a live provider
            self.run_script(self.pid)
        doc = pipeline.script_doc(self.pid)
        self.assertEqual(doc["provider"], "mock")
        self.assertTrue(doc["mock"])
        self.assertEqual(set(doc["origins"]), {"mock", "gemini"})
        self.assertTrue(pipeline.script_is_mock(doc))

    def test_all_live_script_is_not_mock(self):
        pa, pb = self.live()
        with pa, pb:
            self.run_script(self.pid)
        doc = pipeline.script_doc(self.pid)
        self.assertEqual((doc["provider"], doc["mock"], doc["origins"]), ("gemini", False, ["gemini"]))
        self.assertFalse(pipeline.script_is_mock(doc))

    def test_origin_survives_section_reuse(self):
        with self.mock_on():
            with self.assertRaises(pipeline.StagePause):
                self.run_script(self.pid, stop_after=2)
            before = {r["idx"]: r["origin"] for r in db.query("SELECT idx, origin FROM script_sections WHERE project_id=?", (self.pid,))}
            calls = self.run_script(self.pid)  # resumes: the first two are reused, no request, origin untouched
        after = {r["idx"]: r["origin"] for r in db.query("SELECT idx, origin FROM script_sections WHERE project_id=?", (self.pid,))} if store.script_sections_count(self.pid) else before
        self.assertTrue(all(v == "mock" for v in before.values()) and len(before) == 2)
        self.assertEqual(len(calls) + 2, len(script.plan(fx.SRC, "youtube")[1]) - 1)  # outro is fixed text, not requested
        self.assertTrue(all(v == "mock" for v in after.values()))

    def test_taint_is_sticky_through_manual_edit_and_extension(self):
        pipeline.save_script(self.pid, fx.sections()[:2], provider="gemini", origins={"mock"})
        pipeline.save_script(self.pid, fx.sections()[:2], provider="gemini", edited=True)  # manual edit via the API
        self.assertTrue(pipeline.script_doc(self.pid)["mock"])
        pipeline.save_script(self.pid, fx.sections()[:2], provider="gemini", edited=True, origins={"gemini"})  # live extension
        doc = pipeline.script_doc(self.pid)
        self.assertEqual((doc["provider"], set(doc["origins"])), ("mock", {"mock", "gemini"}))

    def test_regenerating_from_scratch_clears_the_taint(self):
        pipeline.save_script(self.pid, fx.sections()[:2], provider="mock")
        self.assertTrue(pipeline.script_doc(self.pid)["mock"])
        store.invalidate_kinds(self.pid, ["script", "script_txt"])  # what "regenerate" does before re-running the stage
        pipeline.save_script(self.pid, fx.sections()[:2], provider="gemini", origins={"gemini"})
        self.assertFalse(pipeline.script_doc(self.pid)["mock"])

    def test_text_marker_catches_documents_saved_before_origin_tracking(self):
        legacy = {"provider": "gemini", "sections": [{"title": "t", "items": [{"my": f"{mock_ai.PLACEHOLDER_MARKER} ၁၂၃ ကို ပြောပြပါမည်။", "en": "x"}]}]}
        self.assertTrue(pipeline.script_is_mock(legacy))
        self.assertFalse(pipeline.script_is_mock({"provider": "gemini", "sections": fx.sections()[:1]}))

    def test_publish_stage_is_forced_to_draft_for_mixed_origin_script(self):
        pipeline.save_script(self.pid, fx.sections()[:2], provider="gemini", origins={"mock", "gemini"})
        vid = store.project_path(self.pid) / "v.mp4"
        vid.write_bytes(b"x" * 100)
        store.save_file(self.pid, "video", vid, 10.0)
        seen = {}

        def fake_publish(project, v, meta, mode, log):
            seen["mode"] = mode
            return {"status": "draft_ready", "detail": "d"}
        cfg = {**settings.validate_platform_config("youtube", {}), "publish_mode": "auto"}
        ctx = self.ctx(self.pid)
        ctx.cfg = cfg
        with mock.patch.object(publisher, "publish", fake_publish), mock.patch.object(publisher, "build_metadata", lambda *a, **k: {}), \
                mock.patch.object(settings, "effective_publish_mode", lambda m: m):
            pipeline.stage_publish(ctx)
        self.assertEqual(seen["mode"], "draft")


class LegacyMigrationTests(Fx):
    def legacy_conn(self):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        c.execute("""CREATE TABLE script_sections(project_id INTEGER NOT NULL, idx INTEGER NOT NULL, key TEXT NOT NULL, title TEXT NOT NULL DEFAULT '',
                     kind TEXT NOT NULL DEFAULT 'story', items_json TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(project_id, idx))""")
        mock_items = json.dumps([{"my": f"{mock_ai.PLACEHOLDER_MARKER} ၁၂၃ ကို", "en": "x"}], ensure_ascii=False)
        live_items = json.dumps([{"my": "ဒါက အမှန်တကယ် စာသားပါ။", "en": "y"}], ensure_ascii=False)
        c.execute("INSERT INTO script_sections VALUES(1,0,'k','a','story',?,1)", (mock_items,))
        c.execute("INSERT INTO script_sections VALUES(1,1,'k','b','story',?,1)", (live_items,))
        return c

    def test_legacy_rows_get_origin_column_and_mock_rows_are_backfilled(self):
        c = self.legacy_conn()
        db._ensure_section_origin(c)
        rows = {r["idx"]: r["origin"] for r in c.execute("SELECT idx, origin FROM script_sections")}
        self.assertEqual(rows, {0: "mock", 1: ""})  # unknown legacy stays unknown (never guessed live-by-recency), marker text is mock

    def test_migration_is_idempotent_and_preserves_existing_origins(self):
        c = self.legacy_conn()
        db._ensure_section_origin(c)
        c.execute("UPDATE script_sections SET origin='gemini' WHERE idx=1")
        db._ensure_section_origin(c)
        self.assertEqual({r["idx"]: r["origin"] for r in c.execute("SELECT idx, origin FROM script_sections")}, {0: "mock", 1: "gemini"})

    def test_real_db_has_origin_column_after_migrate(self):
        db.migrate()
        db.migrate()
        with db.tx() as c:
            self.assertIn("origin", {r["name"] for r in c.execute("PRAGMA table_info(script_sections)")})
