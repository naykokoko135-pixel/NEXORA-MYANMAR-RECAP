# Render Free (512 MB) deployment test plan — auto-edit engine

Status: PLAN ONLY. Nothing here has been run on Render. Do not deploy to production without explicit owner approval.

## Measured numbers (sandbox, real runs of `studio.autoedit.acceptance`, 720p30 / 720x1280, x264 veryfast)
| Scenario | Output | Wall | ffmpeg CPU | CPU-s / video-min | Peak ffmpeg RSS | Pauses |
|---|---|---|---|---|---|---|
| YouTube 25 min | 1280x720, 1495.7 s | 1003 s | 1293 s | 51.9 | 244 MB | 2 |
| Facebook 25 min | 1280x720 | 902 s | 1223 s | 49.1 | 242 MB | 2 |
| TikTok highlight (from 25-min master) | 720x1280, 4–7 min | 247 s | 324 s | 61.5 | 249 MB | 0 |

Python (API+worker) peaked at ~80 MB, so the total is ~330 MB with ~180 MB headroom, with `NEXORA_RENDER_WORKERS=1`. These are sandbox CPUs, not Render's.
A first TikTok run peaked at 450 MB because the narration splice fanned one input into many `atrim` branches; fixed by seeking one input per span (regression-tested). Always check peak memory per ffmpeg command, not only the average.

Render Free has ~0.1 vCPU shared. ~20–22 CPU-min of work is therefore on the order of **3.5+ hours wall-clock** (if 0.1 vCPU is fully available), and free web services spin down after 15 min idle. Treat a 25-min render on Free as **unproven and likely impractical**; the test plan below determines whether it is viable. Shorter highlight cuts (TikTok 4–7 min) are ~5–10x cheaper.

## Limits to design around
- **CPU time / quota**: `NEXORA_RENDER_RUN_BUDGET_S` (per-run slice) and `NEXORA_RENDER_DAILY_BUDGET_MIN` (daily ledger). When exhausted the render raises `RenderPaused`, the worker requeues (no attempt consumed) and the project shows `paused`.
- **Memory**: one ffmpeg at a time; OOM kill (exit 137) must not corrupt finished segments (they are hashed in `manifest.json`; only the in-flight segment is redone).
- **Ephemeral disk**: Render Free has no persistent disk. Cache under `DATA_DIR` survives a pause but is **lost on restart/redeploy/spin-down that recycles the instance**. Resume then restarts from scratch. Use a paid persistent disk (`DATA_DIR` on the mount) for any real long render. Do not assume resume survives on Free.
- **Spin-down**: a sleeping service stops the worker; a keep-alive ping does not make a render reliable.

## Stages (stop at the first failure; each needs owner go-ahead)
0. **Local gate** (no Render): `python -m pytest studio_tests`; `python -m studio.autoedit.acceptance tiktok|youtube25|facebook25 --slice-seconds 300 --report out.json`.
1. **Preview service, throwaway**: deploy branch `feat/autoedit-engine` to a separate Render service (never the production one). Set `NEXORA_RENDER_WORKERS=1`, `NEXORA_RENDER_RUN_BUDGET_S=600`, `NEXORA_RENDER_DAILY_BUDGET_MIN=120`.
2. **Smoke**: 2-min project, TikTok. Record wall time, `RenderPaused` count, peak memory from Render Metrics.
3. **Memory**: 10-min project; watch Metrics for >450 MB; any OOM restart = fail, lower `crf`/resolution or keep workers=1.
4. **Pause/resume**: let the run budget trip mid-render; confirm status `paused`, then resumes and only unfinished segments re-render (check log "reused" counts).
5. **Restart test**: restart the service mid-render. Expected on Free: cache gone, render restarts. Record and document; with a persistent disk expected: resumes.
6. **25-min YouTube/Facebook**: only if stage 3–5 pass. Extrapolate time from stage 3 first; abort if projected > acceptable.
7. **Output check**: run `studio.autoedit.verify` (resolution, fps, duration vs narration, yellow-subtitle pixels), `packaging.verify_package` on the ZIP.

## Pass / fail criteria
- Peak memory < 450 MB; no OOM restart.
- Frame count == timeline frames; duration within 0.5 s of narration.
- Paused render resumes without re-rendering finished segments.
- Daily budget is honoured (no render after exhaustion).

## Rollback
Delete the throwaway service; production is untouched. Revert env vars to unset (or set per-platform config `auto_edit` to false to use the legacy simple renderer). No DB migration is required by this branch.

## Not verified
Real TTS output, real Render instance behaviour, and CapCut import on an authorized CapCut workflow.
