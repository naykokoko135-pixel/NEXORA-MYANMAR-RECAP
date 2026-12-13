# NEXORA on Google Cloud Run (experimental deployment branch)

This branch adds a container definition for the existing Python application. It does
not change the Render production service, the database schema, the worker engine,
or the video pipeline.

## Important constraints

- Google AI Studio Build Mode is not the target for this Python/FFmpeg application.
- Cloud Run requires a Google Cloud project with billing enabled. Free-tier
  allowances may reduce charges, but do not guarantee a $0 bill or no-card use.
- The application starts FastAPI, an internal aiohttp Studio server, Telegram
  webhook handling, and Studio worker threads in one process.
- The current Studio database is SQLite in WAL mode with an in-process lock.
  Start with **one Cloud Run instance only**. Do not scale horizontally.
- Cloud Run's writable container filesystem is ephemeral. `DATA_DIR` is set to
  `/tmp/nexora_data` in the image. SQLite and local media can be lost when an
  instance is replaced. Configure and verify the existing remote backup before
  using this for real projects. The existing `NEXORA_BACKUP_*` integration is
  a disaster-recovery snapshot, not a live shared database; it can lose changes
  since the last successful backup.
- Keep large source and rendered media in a supported persistent object store.
  Do not use Cloud Storage FUSE as a live SQLite WAL filesystem.
- The Studio worker, scheduler, and Telegram webhook lifecycle are coupled to
  the web process. Request-based CPU throttling can pause background work.
  Instance-based billing / CPU always allocated and a minimum instance of 1
  may be needed for continuously running workers and Telegram webhook service.
  This can create ongoing charges. A min-instance 0 setup is not equivalent:
  workers and scheduled tasks are not guaranteed to run while scaled to zero.
- Long video jobs may exceed practical Cloud Run resource/time limits. A
  dedicated worker service or job queue is a later architectural improvement,
  not part of this initial container-only change.

## Build locally

```bash
docker build -t nexora-studio .
docker run --rm -p 8080:8080 \
  -e PORT=8080 \
  -e TELEGRAM_BOT_TOKEN=... \
  -e TELEGRAM_WEBHOOK_SECRET=... \
  -e RENDER_EXTERNAL_URL=http://localhost:8080 \
  -e NEXORA_ADMIN_PASSWORD=... \
  nexora-studio
```

The existing application refuses to start unless Telegram token, webhook secret,
and `RENDER_EXTERNAL_URL` are configured. Use test-only credentials locally.

## Before a Cloud Run deployment

1. Create/select a Google Cloud project and enable billing. Do not proceed if a
   billing account is not approved.
2. Enable Cloud Run, Cloud Build, Artifact Registry, and Secret Manager APIs.
3. Create secrets in Secret Manager for the credentials actually used by the
   deployment. Never put real secrets in this repository, Docker build args,
   client-side JavaScript, or chat messages.
4. Configure at minimum the existing required variables:
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_WEBHOOK_SECRET`
   - `NEXORA_ADMIN_PASSWORD`
   - `RENDER_EXTERNAL_URL` (set to the final Cloud Run service URL)
   - `GEMINI_API_KEY` (if Gemini features are required)
5. Configure the existing private backup integration if SQLite data must be
   recoverable: `NEXORA_BACKUP_URL`, `NEXORA_BACKUP_SERVICE_KEY`, and
   `NEXORA_BACKUP_BUCKET` (plus `NEXORA_BACKUP_STORAGE_JWT` if required by
   the configured Supabase Storage key type). Verify restore and backup using
   a disposable test database before real user data.
6. Configure persistent object storage for uploaded and rendered media. Confirm
   the code path actually uses that storage for every media artifact; a database
   snapshot alone does not preserve video files.
7. Deploy initially with one instance, sufficient memory/CPU for the chosen
   workload, an appropriate request timeout, and no horizontal autoscaling.
   Do not assume a 512 MiB instance can render long 720p videos reliably.
8. After deployment, obtain the service URL and set `RENDER_EXTERNAL_URL` to
   that exact URL, then redeploy so Telegram registers the correct webhook.
9. Run the smoke tests below before routing users to this service.

## Acceptance checks

- `GET /health` returns HTTP 200.
- `GET /studio/` serves the Studio login screen and its JavaScript/CSS assets.
- Admin login succeeds; session cookie and CSRF protection work.
- `GET /api/dashboard` returns the dashboard payload after authentication.
- A real authorized short source video uploads and is rendered by FFmpeg.
- The resulting MP4 is playable and its file remains available from the
  configured object store after a service restart.
- A real Gemini request succeeds using a Secret Manager-injected key.
- Telegram webhook receives a test update with the configured secret.
- A restart test restores the SQLite snapshot and proves project/job records
  are intact. Verify media separately; database restore does not restore MP4s.

## Status

This is deployment scaffolding only. No Cloud Run service has been created,
no billing account has been linked, and no cloud build, deployment, or live
functional test is claimed by this change.
