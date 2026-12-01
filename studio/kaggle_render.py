"""Optional Kaggle Notebook render backend (OFF by default; Render stays the control plane).

Kaggle offers no permanent server and no guaranteed remote execution. The only official, supported way to run code there is its public API/CLI:
upload a PRIVATE dataset, push a (private, internet-disabled) script kernel that reads it, poll the kernel status, download the kernel output.
That is exactly what this module does; Studio polls (no inbound calls, no secrets in the bundle) and treats every answer as untrusted: each
segment is verified (sha256, ffprobe length, input signature) before use. If Kaggle is missing, slow, fails or returns bad data, the control plane
renders the remaining segments itself with the same segmented renderer. Nothing here has been run against a live Kaggle account by its tests.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

from . import core, db, renderer

POLL_S = int(os.getenv("NEXORA_KAGGLE_POLL_S", "120"))
MAX_ATTEMPTS = int(os.getenv("NEXORA_KAGGLE_MAX_ATTEMPTS", "3"))
KERNEL_TIMEOUT_S = int(os.getenv("NEXORA_KAGGLE_TIMEOUT_S", str(3 * 3600)))
CODE_FILES = ["__init__.py", "renderer.py", "editing.py", "subtitles_ass.py", "base/__init__.py", "base/config.py", "base/render.py"]
ACTIVE = ("new", "uploaded", "submitted", "retry")


class KaggleError(RuntimeError):
    pass


def default_runner(args, timeout=300):
    """Run the official `kaggle` CLI. Credentials come from the server environment only and never appear in arguments or logs."""
    env = {k: v for k, v in os.environ.items() if k.startswith("KAGGLE_") or k in ("PATH", "HOME", "LANG")}
    try:
        p = subprocess.run(["kaggle", *args], capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, "", str(e)[:200]
    return p.returncode, p.stdout or "", p.stderr or ""


RUNNER = default_runner  # tests replace this with a fake that never touches the network


def username() -> str:
    return os.getenv("KAGGLE_USERNAME", "")


def have_credentials() -> bool:
    return bool(username() and (os.getenv("KAGGLE_KEY") or os.getenv("KAGGLE_API_TOKEN")))


def cli_available() -> bool:
    return RUNNER is not default_runner or shutil.which("kaggle") is not None


def backend() -> str:
    return "kaggle" if os.getenv("NEXORA_RENDER_BACKEND", "local").lower() == "kaggle" else "local"


def enabled() -> bool:
    return backend() == "kaggle" and have_credentials() and cli_available()


def why_disabled() -> str:
    if backend() != "kaggle":
        return "NEXORA_RENDER_BACKEND is not 'kaggle'"
    if not have_credentials():
        return "KAGGLE_USERNAME / KAGGLE_KEY are not set on the server"
    if not cli_available():
        return "the official `kaggle` CLI is not installed (pip install kaggle)"
    return ""


def redact(text: str) -> str:
    for k in ("KAGGLE_KEY", "KAGGLE_API_TOKEN"):
        v = os.getenv(k, "")
        if len(v) >= 6:
            text = text.replace(v, "***")
    return text


# ------------------------------------------------------------------------------------------------ job ledger
def _now():
    return time.time()


def active_job(pid):
    return db.one("SELECT * FROM render_jobs WHERE project_id=? AND status IN ('new','uploaded','submitted','retry') ORDER BY created DESC LIMIT 1", (pid,))


def _new_job(pid, only):
    jid = uuid.uuid4().hex
    with db.tx() as c:
        c.execute("INSERT INTO render_jobs(job_id,project_id,backend,status,attempt,segments_json,created,updated) VALUES(?,?,?,?,?,?,?,?)", (jid, pid, "kaggle", "new", 1, json.dumps(only), _now(), _now()))
    return db.one("SELECT * FROM render_jobs WHERE job_id=?", (jid,))


def _set(jid, **kw):
    kw["updated"] = _now()
    cols = ", ".join(f"{k}=?" for k in kw)
    with db.tx() as c:
        c.execute(f"UPDATE render_jobs SET {cols} WHERE job_id=?", (*kw.values(), jid))
    return db.one("SELECT * FROM render_jobs WHERE job_id=?", (jid,))


def status() -> dict:
    jobs = db.query("SELECT job_id,project_id,status,attempt,error,updated FROM render_jobs ORDER BY created DESC LIMIT 5")
    return {"backend": backend(), "configured": have_credentials() and cli_available(), "enabled": enabled(), "reason": why_disabled(), "jobs": jobs}


def slugs(pid):
    u = username().lower()
    return f"{u}/nexora-job-p{pid}", f"{u}/nexora-render-p{pid}"


# ------------------------------------------------------------------------------------------------ bundle
def build_bundle(spec, job, dest: Path) -> Path:
    """Private dataset contents: renderer code, authorised source-video assets and scene/cue JSON. No secrets or narration audio."""
    dest.mkdir(parents=True, exist_ok=True)
    studio = Path(__file__).resolve().parent
    with zipfile.ZipFile(dest / "code.zip", "w", zipfile.ZIP_DEFLATED) as z:
        for rel in CODE_FILES:
            z.write(studio / rel, f"studio/{rel}")
        for f in (studio / "fonts").glob("*"):
            z.write(f, f"studio/fonts/{f.name}")
    amap = {}
    used = {s.get("asset_id") for s in spec["scenes"] if s.get("asset_id")}
    selected = used & set(spec["assets"])
    if not selected or any(spec["assets"][aid].get("media_type") != "video" for aid in selected):
        raise KaggleError("Video-only remote rendering requires authorised moving-video sources for every scene; still images and graphics are forbidden")
    if selected:
        with zipfile.ZipFile(dest / "assets.zip", "w", zipfile.ZIP_STORED) as z:
            for aid in sorted(used & set(spec["assets"])):
                a = spec["assets"][aid]
                name = f"a{aid}{Path(a['path']).suffix or '.jpg'}"
                z.write(a["path"], name)
                amap[str(aid)] = {k: a.get(k) for k in ("title", "attribution", "license", "attribution_required", "media_type", "duration", "has_audio")} | {"file": name}
    (dest / "scenes.json").write_text(json.dumps({"scenes": spec["scenes"]}), "utf-8")
    if spec.get("cues"):
        (dest / "cues.json").write_text(json.dumps({"cues": spec["cues"]}, ensure_ascii=False), "utf-8")
    (dest / "job.json").write_text(json.dumps({
        "job_id": job["job_id"], "title": spec["title"], "channel": spec["channel"], "W": spec["W"], "H": spec["H"], "fps": spec["fps"], "crf": spec["crf"],
        "burn_subs": bool(spec["burn"]), "end_card": spec.get("end_card"), "segment_s": spec["segment_s"], "only": json.loads(job["segments_json"]),
        "assets": {str(k): v for k, v in amap.items()}}), "utf-8")
    return dest


def _meta(dest: Path, name, body):
    (dest / name).write_text(json.dumps(body), "utf-8")


# ------------------------------------------------------------------------------------------------ remote steps
def upload_dataset(spec, job, log):
    ds, _ = slugs(job["project_id"])
    with tempfile.TemporaryDirectory(prefix="nx-ds-") as t:
        d = build_bundle(spec, job, Path(t))
        _meta(d, "dataset-metadata.json", {"title": f"nexora job p{job['project_id']}", "id": ds, "licenses": [{"name": "other"}]})  # datasets are private unless --public is passed
        rc, out, err = RUNNER(["datasets", "status", ds])
        if rc == 0:
            rc, out, err = RUNNER(["datasets", "version", "-p", str(d), "-m", f"job {job['job_id'][:8]} attempt {job['attempt']}"], 600)
        else:
            rc, out, err = RUNNER(["datasets", "create", "-p", str(d)], 600)
    if rc != 0:
        raise KaggleError("dataset upload failed: " + redact((err or out)[-300:]))
    log(f"[kaggle] job {job['job_id'][:8]}: private dataset uploaded ({ds})")


def dataset_ready(job) -> bool:
    rc, out, err = RUNNER(["datasets", "status", slugs(job["project_id"])[0]])
    return rc == 0 and "ready" in (out + err).lower()


def push_kernel(job, log):
    ds, kern = slugs(job["project_id"])
    with tempfile.TemporaryDirectory(prefix="nx-k-") as t:
        d = Path(t)
        shutil.copy(Path(__file__).with_name("kaggle_worker") / "render_job.py", d / "render_job.py")
        _meta(d, "kernel-metadata.json", {"id": kern, "title": f"nexora render p{job['project_id']}", "code_file": "render_job.py", "language": "python", "kernel_type": "script",
                                           "is_private": True, "enable_gpu": False, "enable_internet": False, "dataset_sources": [ds], "competition_sources": [], "kernel_sources": []})
        rc, out, err = RUNNER(["kernels", "push", "-p", str(d)], 300)
    if rc != 0:
        raise KaggleError("kernel push failed: " + redact((err or out)[-300:]))
    log(f"[kaggle] job {job['job_id'][:8]}: kernel pushed ({kern})")


def kernel_status(job) -> str:
    """queued | running | complete | error | cancelled | unknown  (parsed tolerantly from `kaggle kernels status`)."""
    rc, out, err = RUNNER(["kernels", "status", slugs(job["project_id"])[1]])
    t = (out + " " + err).lower()
    if rc != 0:
        return "unknown"
    for key, val in (("complete", "complete"), ("error", "error"), ("cancel", "cancelled"), ("running", "running"), ("queued", "queued")):
        if key in t:
            return val
    return "unknown"


def fetch_output(job, dest: Path):
    rc, out, err = RUNNER(["kernels", "output", slugs(job["project_id"])[1], "-p", str(dest)], 900)
    if rc != 0:
        raise KaggleError("kernel output download failed: " + redact((err or out)[-300:]))


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def accept_output(dest: Path, spec, job, segs_plan) -> tuple[list, list]:
    """Verify downloaded artifacts. Returns (accepted indices, problems). Nothing is trusted: result.json, hashes, lengths and the input signature are all re-checked."""
    try:
        res = json.loads((dest / "result.json").read_text("utf-8"))
    except (OSError, ValueError):
        return [], ["result.json missing or unreadable"]
    if res.get("job_id") != job["job_id"]:
        return [], ["result.json belongs to a different job"]
    if res.get("status") != "complete":
        return [], ["worker reported an error: " + str(res.get("error", ""))[-200:]]
    want = renderer.signature_of(spec["scenes"], spec["W"], spec["H"], spec["fps"], spec["crf"], spec.get("cues"), spec.get("end_card"), spec["burn"], title=spec["title"], channel=spec["channel"], assets=spec.get("assets"), segment_s=spec["segment_s"])
    if res.get("sig") != want:
        return [], ["input signature mismatch (worker rendered different inputs)"]
    ok, problems = [], []
    wd = Path(spec["wd"])
    wd.mkdir(parents=True, exist_ok=True)
    for s in res.get("segments", []):
        k = int(s["i"])
        p = dest / Path(s["name"]).name  # never follow a path from the worker
        if not (0 <= k < len(segs_plan)):
            problems.append(f"segment index {k} out of range")
        elif not p.exists() or p.stat().st_size != s.get("size"):
            problems.append(f"segment {k}: file missing or wrong size")
        elif _sha(p) != s.get("sha256"):
            problems.append(f"segment {k}: checksum mismatch")
        else:
            a, b, s0, s1 = segs_plan[k]
            expect = (round(s1 * spec["fps"]) - round(s0 * spec["fps"])) / spec["fps"]
            if not renderer._segment_ok(p, expect):
                problems.append(f"segment {k}: bad video length")
            else:
                shutil.copy(p, wd / f"seg_{k:03d}.mp4")
                ok.append(k)
    return ok, problems


def _mark_done(spec, ks, sig):
    mf = Path(spec["wd"]) / "manifest.json"
    try:
        cur = json.loads(mf.read_text())
        done = cur.get("done", {}) if cur.get("sig") == sig else {}
    except (OSError, ValueError):
        done = {}
    for k in ks:
        done[str(k)] = True
    mf.write_text(json.dumps({"sig": sig, "done": done}))


def _missing(spec, segs_plan, sig):
    mf = Path(spec["wd"]) / "manifest.json"
    try:
        cur = json.loads(mf.read_text())
        done = cur.get("done", {}) if cur.get("sig") == sig else {}
    except (OSError, ValueError):
        done = {}
    out = []
    for k, (a, b, s0, s1) in enumerate(segs_plan):
        expect = (round(s1 * spec["fps"]) - round(s0 * spec["fps"])) / spec["fps"]
        if not (done.get(str(k)) and renderer._segment_ok(Path(spec["wd"]) / f"seg_{k:03d}.mp4", expect)):
            out.append(k)
    return out


# ------------------------------------------------------------------------------------------------ state machine
class Wait(Exception):
    """Not finished yet: the caller re-queues the stage for ``until`` (no attempt is consumed)."""

    def __init__(self, until, msg):
        super().__init__(msg)
        self.until, self.msg = until, msg


def advance(spec, pid, log=print) -> str:
    """Drive one step of the remote render. Returns 'done' (all segments verified locally) or 'fallback' (give up on Kaggle, render locally);
    raises Wait while the remote job is running."""
    segs_plan = renderer.plan_segments(spec["scenes"], spec["fps"], spec["segment_s"])
    sig = renderer.signature_of(spec["scenes"], spec["W"], spec["H"], spec["fps"], spec["crf"], spec.get("cues"), spec.get("end_card"), spec["burn"], title=spec["title"], channel=spec["channel"], assets=spec.get("assets"), segment_s=spec["segment_s"])
    missing = _missing(spec, segs_plan, sig)
    job = active_job(pid)
    if not missing:
        if job:
            _set(job["job_id"], status="complete")
        return "done"
    if job and json.loads(job["segments_json"]) != missing and job["status"] in ("new", "retry"):
        job = _set(job["job_id"], segments_json=json.dumps(missing))
    if not job:
        job = _new_job(pid, missing)
    jid = job["job_id"]
    try:
        if job["status"] in ("new", "retry"):
            job = _set(jid, segments_json=json.dumps(missing))
            upload_dataset(spec, job, log)
            job = _set(jid, status="uploaded")
        if job["status"] == "uploaded":
            if not dataset_ready(job):
                raise Wait(_now() + 30, "Kaggle is still processing the private dataset")
            push_kernel(job, log)
            job = _set(jid, status="submitted", remote_ref=slugs(pid)[1], error="")
            raise Wait(_now() + POLL_S, f"Kaggle job {jid[:8]} submitted")
        st = kernel_status(job)
        if st != "unknown":
            db.kv_set(f"kaggle_unknown_{jid}", 0)
        if st in ("queued", "running"):
            if _now() - job["updated"] > KERNEL_TIMEOUT_S:  # `updated` = moment of submission (polling does not touch the row)
                raise KaggleError(f"Kaggle kernel did not finish within {KERNEL_TIMEOUT_S // 60} min")
            raise Wait(_now() + POLL_S, f"Kaggle job {jid[:8]} is {st}")
        if st == "unknown":
            n = int(db.kv_get(f"kaggle_unknown_{jid}", 0) or 0) + 1
            db.kv_set(f"kaggle_unknown_{jid}", n)
            if n < 5:
                raise Wait(_now() + POLL_S, f"Kaggle status unavailable (check {n}/5)")
            raise KaggleError("Kaggle status stayed unavailable")
        if st in ("error", "cancelled"):
            raise KaggleError(f"Kaggle kernel ended with status '{st}'")
        # complete: download + verify
        with tempfile.TemporaryDirectory(prefix="nx-out-") as t:
            fetch_output(job, Path(t))
            ok, problems = accept_output(Path(t), spec, job, segs_plan)
        if ok:
            _mark_done(spec, ok, sig)
        log(f"[kaggle] job {jid[:8]}: {len(ok)} segment(s) downloaded and verified" + (f"; problems: {'; '.join(problems)[:200]}" if problems else ""))
        left = _missing(spec, segs_plan, sig)
        if not left:
            _set(jid, status="complete", error="")
            return "done"
        raise KaggleError("; ".join(problems) or f"{len(left)} segment(s) still missing")
    except Wait:
        raise
    except Exception as e:
        why = redact(str(e))[:300]
        job = db.one("SELECT * FROM render_jobs WHERE job_id=?", (jid,))
        if job["attempt"] < MAX_ATTEMPTS:
            _set(jid, status="retry", attempt=job["attempt"] + 1, error=why)
            log(f"[kaggle] job {jid[:8]} attempt {job['attempt']} failed ({why}); will resubmit only the missing segments")
            raise Wait(_now() + 30, f"Kaggle attempt {job['attempt']} failed; retrying")
        _set(jid, status="failed", error=why)
        log(f"[kaggle] job {jid[:8]} failed after {MAX_ATTEMPTS} attempts ({why}); the control plane renders the remaining segments itself")
        return "fallback"
