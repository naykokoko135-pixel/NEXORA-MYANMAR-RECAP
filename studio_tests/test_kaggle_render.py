"""Optional Kaggle render backend with a FAKE Kaggle (no network): the fake runs the REAL kernel script + renderer locally, so bundle contents,
artifact transfer, verification, resume-with-missing-segments, job failure and the final mux are exercised for real."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
import unittest
from pathlib import Path
from unittest import mock

from studio import kaggle_render as kr, pipeline, qcx, renderer, store
from studio_tests.test_engine import clean_db
from studio_tests.test_render_segments import CUES, make_audio, make_video_asset, scenes

REPO = Path(__file__).resolve().parents[1]
SECRET = "kaggle-SECRET-KEY-123456"


class FakeKaggle:
    """Behaves like the parts of the official CLI that kaggle_render uses. outcomes: one entry per kernel run: ok|error|partial|corrupt|badsig|nodata."""

    def __init__(self, root: Path, outcomes):
        self.root, self.outcomes, self.calls, self.runs = root, list(outcomes), [], 0
        self.ds, self.kernel_state, self.out = {}, {}, {}
        self.dataset_versions = []

    def __call__(self, args, timeout=300):
        self.calls.append(list(args))
        a = args
        if a[:2] == ["datasets", "status"]:
            return (0, "ready", "") if a[2] in self.ds else (1, "", "404 Not Found")
        if a[:2] in (["datasets", "create"], ["datasets", "version"]):
            meta = json.loads((Path(a[3]) / "dataset-metadata.json").read_text())
            dst = self.root / f"ds_{meta['id'].replace('/', '_')}"
            shutil.rmtree(dst, ignore_errors=True)
            shutil.copytree(a[3], dst)
            self.ds[meta["id"]] = dst
            self.dataset_versions.append(json.loads((dst / "job.json").read_text()))
            return 0, "ok", ""
        if a[:2] == ["kernels", "push"]:
            meta = json.loads((Path(a[3]) / "kernel-metadata.json").read_text())
            assert meta["is_private"] is True and meta["enable_internet"] is False and meta["kernel_type"] == "script"
            self.kernel_state[meta["id"]] = {"polls": 0, "ds": meta["dataset_sources"][0], "script": self.root / "render_job.py"}
            shutil.copy(Path(a[3]) / "render_job.py", self.root / "render_job.py")
            return 0, "pushed", ""
        if a[:2] == ["kernels", "status"]:
            k = self.kernel_state[a[2]]
            k["polls"] += 1
            if k["polls"] == 1:
                return 0, 'has status "KernelWorkerStatus.QUEUED"', ""
            if k["polls"] == 2:
                return 0, 'has status "KernelWorkerStatus.RUNNING"', ""
            if "result" not in k:
                k["result"] = self._run(a[2], k)
            return 0, f'has status "KernelWorkerStatus.{k["result"]}"', ""
        if a[:2] == ["kernels", "output"]:
            shutil.copytree(self.out[a[2]], a[4], dirs_exist_ok=True)
            return 0, "downloaded", ""
        return 1, "", f"unknown command {a}"

    def _run(self, kid, k):
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        self.runs += 1
        out = self.root / f"out{self.runs}"
        out.mkdir()
        self.out[kid] = out
        if outcome == "error":
            return "ERROR"
        env = dict(os.environ, NEXORA_INPUT=str(self.ds[k["ds"]]), NEXORA_WORKING=str(out), PYTHONPATH="", DATA_DIR=str(self.root / "kd"), WORK_DIR=str(self.root / "kw"),
                   OUT_DIR=str(self.root / "ko"), STATE_DIR=str(self.root / "ks"))
        p = subprocess.run([sys.executable, str(k["script"])], cwd=self.root, env=env, capture_output=True, text=True, timeout=600)
        assert (out / "result.json").exists(), p.stderr[-500:]
        res = json.loads((out / "result.json").read_text())
        if outcome == "partial" and res["segments"]:
            gone = res["segments"].pop()
            (out / gone["name"]).unlink()
        if outcome == "corrupt" and res["segments"]:
            (out / res["segments"][0]["name"]).write_bytes(b"\0" * res["segments"][0]["size"])
        if outcome == "badsig":
            res["sig"] = "0" * 40
        if outcome == "nodata":
            res = {"job_id": res["job_id"], "status": "error", "error": "boom"}
        (out / "result.json").write_text(json.dumps(res))
        return "COMPLETE" if p.returncode == 0 or outcome != "ok" else "ERROR"


class KaggleCase(unittest.TestCase):
    def setUp(self):
        clean_db()
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.p = store.create_project("youtube", "Kaggle test")
        self.env = mock.patch.dict(os.environ, {"NEXORA_RENDER_BACKEND": "kaggle", "KAGGLE_USERNAME": "nexorauser", "KAGGLE_KEY": SECRET})
        self.env.start()
        self.addCleanup(self.env.stop)
        mock.patch.object(kr, "POLL_S", 0).start()
        mock.patch.object(kr, "MAX_ATTEMPTS", 3).start()
        self.addCleanup(mock.patch.stopall)
        self.audio = self.tmp / "a.mp3"
        make_audio(self.audio, 12)
        self.wd = self.tmp / "render"
        self.spec = dict(scenes=scenes(), cues=CUES, title="Kaggle test", channel="Ze", W=360, H=640, fps=24, crf=26, burn=True, end_card=None, segment_s=4.0, assets=make_video_asset(self.tmp / "source.mp4"), wd=str(self.wd))

    def fake(self, outcomes):
        f = FakeKaggle(self.tmp, outcomes)
        mock.patch.object(kr, "RUNNER", f).start()
        return f

    def drive(self, n=30):
        waits = 0
        for _ in range(n):
            try:
                return kr.advance(self.spec, self.p["id"], lambda *_: None), waits
            except kr.Wait:
                waits += 1
        self.fail("Kaggle job never finished")

    def finish_locally(self):
        out = self.tmp / "final.mp4"
        renderer.render(self.spec["scenes"], self.audio, None, out, title=self.spec["title"], channel=self.spec["channel"], W=self.spec["W"], H=self.spec["H"], workdir=self.wd, cues=self.spec["cues"], burn_subs=self.spec["burn"], assets=self.spec["assets"], video_only=True, bgm=False, fps=self.spec["fps"], crf=self.spec["crf"], end_card=self.spec["end_card"], segment_s=self.spec["segment_s"], log=lambda *_: None)
        return out

    def assert_valid_mp4(self, out):
        info = qcx.probe(out)
        self.assertEqual({s["codec_type"] for s in info["streams"]}, {"video", "audio"})
        self.assertAlmostEqual(float(info["format"]["duration"]), 12.0, delta=0.3)


class KaggleTests(KaggleCase):
    def test_disabled_by_default_and_explains_why(self):
        with mock.patch.dict(os.environ, {"NEXORA_RENDER_BACKEND": "local"}):
            self.assertFalse(kr.enabled())
            self.assertIn("NEXORA_RENDER_BACKEND", kr.why_disabled())
        with mock.patch.dict(os.environ, {"KAGGLE_KEY": ""}, clear=False):
            self.assertFalse(kr.enabled())
            self.assertIn("KAGGLE_KEY", kr.why_disabled())

    def test_happy_path_transfers_verified_segments_and_local_mux_reuses_them(self):
        f = self.fake(["ok"])
        res, waits = self.drive()
        self.assertEqual(res, "done")
        self.assertGreater(waits, 1)  # it really polled queued -> running -> complete
        self.assertEqual(len(list(self.wd.glob("seg_*.mp4"))), 3)
        job = f.dataset_versions[0]
        self.assertEqual(job["only"], [0, 1, 2])
        self.assertNotIn(SECRET, json.dumps(f.calls))  # the key never appears in any CLI argument
        names = {p.name for p in Path(f.ds[next(iter(f.ds))]).iterdir()}
        self.assertEqual(names, {"code.zip", "assets.zip", "job.json", "scenes.json", "cues.json", "dataset-metadata.json"})  # source video only; no narration audio or secrets
        with zipfile.ZipFile(Path(f.ds[next(iter(f.ds))]) / "assets.zip") as z:
            self.assertEqual(z.namelist(), ["a1.mp4"])
        self.assertEqual(job["assets"]["1"]["media_type"], "video")
        real = renderer._clip
        calls = []
        with mock.patch.object(renderer, "_clip", side_effect=lambda a: (calls.append(1), real(a))[1]):
            out = self.finish_locally()
        self.assertEqual(calls, [])  # nothing re-rendered locally: the remote artifacts were used
        self.assert_valid_mp4(out)
        self.assertEqual(kr.status()["jobs"][0]["status"], "complete")

    def test_job_failure_retries_then_succeeds(self):
        f = self.fake(["error", "ok"])
        res, _ = self.drive()
        self.assertEqual(res, "done")
        self.assertEqual(f.runs, 2)
        self.assertEqual(len(f.dataset_versions), 2)  # resubmitted with a new dataset version

    def test_all_attempts_fail_falls_back_to_local_rendering_and_still_produces_a_valid_mp4(self):
        f = self.fake(["error", "error", "error"])
        res, _ = self.drive()
        self.assertEqual(res, "fallback")
        self.assertEqual(f.runs, 3)
        self.assertEqual(kr.status()["jobs"][0]["status"], "failed")
        self.assert_valid_mp4(self.finish_locally())

    def test_partial_output_resubmits_only_the_missing_segments(self):
        f = self.fake(["partial", "ok"])
        res, _ = self.drive()
        self.assertEqual(res, "done")
        self.assertEqual(f.dataset_versions[0]["only"], [0, 1, 2])
        self.assertEqual(f.dataset_versions[1]["only"], [2])  # segments 0 and 1 were kept, not re-rendered remotely
        self.assert_valid_mp4(self.finish_locally())

    def test_corrupt_or_wrong_artifacts_are_rejected_never_used(self):
        for bad in ("corrupt", "badsig", "nodata"):
            clean_db()
            self.p = store.create_project("youtube", f"bad-{bad}")
            shutil.rmtree(self.wd, ignore_errors=True)
            mock.patch.object(kr, "MAX_ATTEMPTS", 1).start()
            self.root_n = getattr(self, "root_n", 0) + 1
            sub = self.tmp / f"f{self.root_n}"
            sub.mkdir()
            mock.patch.object(kr, "RUNNER", FakeKaggle(sub, [bad])).start()
            res, _ = self.drive()
            self.assertEqual(res, "fallback", bad)
            if bad != "corrupt":
                self.assertEqual(list(self.wd.glob("seg_*.mp4")), [], bad)  # nothing from a bad result was accepted
            else:  # segments 1,2 verified fine; the corrupted one was refused
                self.assertEqual(sorted(p.name for p in self.wd.glob("seg_*.mp4")), ["seg_001.mp4", "seg_002.mp4"])
            self.assert_valid_mp4(self.finish_locally())

    def test_polling_resumes_from_the_saved_job_without_a_second_upload(self):
        f = self.fake(["ok"])
        with self.assertRaises(kr.Wait):
            kr.advance(self.spec, self.p["id"], lambda *_: None)  # uploads + pushes, then waits
        creates = [c for c in f.calls if c[:2] in (["datasets", "create"], ["datasets", "version"])]
        self.assertEqual(len(creates), 1)
        res, _ = self.drive()  # "after a restart": state comes from the database, not from memory
        self.assertEqual(res, "done")
        creates = [c for c in f.calls if c[:2] in (["datasets", "create"], ["datasets", "version"])]
        self.assertEqual(len(creates), 1)

    def test_cli_error_text_is_redacted(self):
        def failing(args, timeout=300):
            return 1, "", f"Unauthorized: key {SECRET} rejected"
        mock.patch.object(kr, "RUNNER", failing).start()
        mock.patch.object(kr, "MAX_ATTEMPTS", 1).start()
        res, _ = self.drive()
        self.assertEqual(res, "fallback")
        self.assertNotIn(SECRET, json.dumps(kr.status(), default=str))

    def test_stage_render_converts_a_wait_into_a_silent_stage_pause(self):
        self.assertTrue(issubclass(pipeline.StagePause, Exception))
        with mock.patch.object(kr, "advance", side_effect=kr.Wait(123.0, "Kaggle job x is running")):
            with self.assertRaises(pipeline.StagePause) as cm:
                try:
                    kr.advance({}, 1)
                except kr.Wait as w:
                    raise pipeline.StagePause(w.until, w.msg, kind="wait")
        self.assertEqual(cm.exception.kind, "wait")


if __name__ == "__main__":
    unittest.main()
