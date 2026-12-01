"""Kaggle notebook (script kernel) entry point: renders the requested video segments from a private input dataset.

Runs INSIDE Kaggle (or locally in tests with NEXORA_INPUT / NEXORA_WORKING). No network is needed or used, no secret is present in the
bundle. It writes ``seg_XXX.mp4`` files plus ``result.json`` (job id, input signature, sha256 of every segment) to the working directory,
which the NEXORA control plane downloads and verifies before using anything.
"""
import hashlib
import json
import os
import shutil
import sys
import traceback
import zipfile
from pathlib import Path

IN = Path(os.getenv("NEXORA_INPUT", "/kaggle/input"))
OUT = Path(os.getenv("NEXORA_WORKING", "/kaggle/working"))


def find_job() -> Path:
    for p in sorted(IN.rglob("job.json"))[:5]:
        return p
    raise FileNotFoundError(f"job.json not found under {IN}")


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    res = {"status": "error", "job_id": None, "segments": [], "error": ""}
    try:
        jp = find_job()
        root = jp.parent
        job = json.loads(jp.read_text("utf-8"))
        res["job_id"] = job["job_id"]
        code = OUT / "_code"
        shutil.rmtree(code, ignore_errors=True)
        with zipfile.ZipFile(root / "code.zip") as z:
            z.extractall(code)
        assets = {}
        if (root / "assets.zip").exists():
            adir = OUT / "_assets"
            shutil.rmtree(adir, ignore_errors=True)
            with zipfile.ZipFile(root / "assets.zip") as z:
                z.extractall(adir)
            assets = {int(k): dict(v, path=str(adir / v["file"])) for k, v in job.get("assets", {}).items()}
        sys.path.insert(0, str(code))
        from studio import renderer  # noqa: E402  (shipped in code.zip)
        scenes = json.loads((root / "scenes.json").read_text("utf-8"))["scenes"]
        cues = json.loads((root / "cues.json").read_text("utf-8"))["cues"] if (root / "cues.json").exists() else None
        wd = OUT / "_render"
        out = renderer.render(scenes, None, None, OUT / "unused.mp4", title=job["title"], channel=job["channel"], W=job["W"], H=job["H"], workdir=wd,
                              burn_subs=job["burn_subs"], assets=assets, video_only=True, fps=job["fps"], crf=job["crf"], cues=cues, end_card=job.get("end_card"), segment_s=job["segment_s"],
                              workers=1, bgm=False, only=set(job["only"]), segments_only=True, log=print)
        res["sig"] = out["sig"]
        for s in out["segments"]:
            p = wd / s["name"]
            if not s["ok"] or not p.exists():
                raise RuntimeError(f"segment {s['i']} did not verify on the worker")
            shutil.move(str(p), OUT / s["name"])
            res["segments"].append({"i": s["i"], "name": s["name"], "size": (OUT / s["name"]).stat().st_size, "sha256": sha256(OUT / s["name"]), "expect_s": s["expect_s"]})
        shutil.rmtree(wd, ignore_errors=True)
        shutil.rmtree(code, ignore_errors=True)
        shutil.rmtree(OUT / "_assets", ignore_errors=True)
        res["status"] = "complete"
    except BaseException:
        res["error"] = traceback.format_exc()[-1500:]
    (OUT / "result.json").write_text(json.dumps(res), "utf-8")
    return 0 if res["status"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main())
