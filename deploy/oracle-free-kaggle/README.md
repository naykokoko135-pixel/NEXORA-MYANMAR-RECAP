# Oracle Always Free control plane + Kaggle batch renderer

This is an optional deployment path for the NEXORA Studio branch that contains `studio/kaggle_render.py`.
It is **not** a 64 GB free VPS and it does **not** make Kaggle a 24/7 server.

## Verified free-tier limits (check your OCI Console before provisioning)

- Oracle OCI Always Free Ampere A1 is currently capped at **2 OCPUs and 12 GB RAM total** for a free tenancy (not 4 OCPU / 24 GB). The allowance is 1,500 OCPU-hours and 9,000 GB-hours per month. Use an Always Free-eligible A1 shape in the tenancy's home region.
- Oracle may reclaim idle Always Free compute. Keep the instance genuinely in use and maintain backups; do not rely on it as the only copy of important files.
- Kaggle notebook sessions are temporary, not a persistent VM. The published notebook hardware specifications list CPU sessions at 4 CPU cores / 30 GB RAM and a 12-hour execution limit; TPU sessions have a separate 9-hour limit. **The NEXORA renderer uses FFmpeg/libx264, not TPU kernels**, so selecting TPU does not turn FFmpeg rendering into a 96-core/330-GB CPU render. Actual hardware availability and quotas can vary by account and session.

Official references:
- https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm
- https://www.oracle.com/cloud/free/
- https://www.kaggle.com/docs/notebooks

## Intended topology

- **Oracle A1 (always-on control plane):** Telegram bot, Studio API, SQLite job ledger, persistent files, scheduler.
- **Kaggle (temporary batch worker):** private dataset + private, internet-disabled script kernel; renders authorised visual segments; output is downloaded and verified by Studio.
- **Render:** keep the existing Render deployment as a rollback/reference until Oracle is verified. Do not run two bot instances with the same Telegram token simultaneously. Switch the Telegram webhook/polling owner only once, after acceptance checks pass.

Kaggle is optional. If it is unavailable, the current backend can fall back to local segmented rendering, but Oracle A1 has only 2 OCPUs / 12 GB RAM and long renders may be slow.

## 1. Create the Oracle instance

1. Create/sign in to one Oracle Cloud Free Tier account: https://cloud.oracle.com/
2. Select the tenancy's **home region**.
3. Create an Ubuntu ARM64 VM using **VM.Standard.A1.Flex**, within the Always Free quota: maximum 2 OCPUs and 12 GB memory total.
4. Allocate a persistent boot volume within the free block-volume allowance. Enable SSH access. Do not create paid GPU, load balancer, or paid block-volume resources.
5. If the console reports `OUT_OF_HOST_CAPACITY`, wait or try another availability domain in the same home region. Do not upgrade to Pay As You Go just to bypass capacity.

## 2. Install NEXORA on Oracle

Connect over SSH, then run:

```bash
sudo apt-get update
sudo apt-get install -y git python3 python3-venv python3-pip ffmpeg
sudo useradd --system --create-home --home-dir /opt/nexora --shell /usr/sbin/nologin nexora || true
sudo mkdir -p /opt/nexora/app /var/lib/nexora
sudo chown -R nexora:nexora /opt/nexora /var/lib/nexora
sudo -u nexora git clone https://github.com/naykokoko135-pixel/NEXORA-MYANMAR-RECAP.git /opt/nexora/app
sudo -u nexora python3 -m venv /opt/nexora/venv
sudo -u nexora /opt/nexora/venv/bin/pip install --upgrade pip
sudo -u nexora /opt/nexora/venv/bin/pip install -r /opt/nexora/app/requirements.txt
```

For this PR-based deployment, use the reviewed/merged branch containing the Oracle and Kaggle changes, not an unmerged feature branch in production.

Create the environment file locally on the VM (never commit it):

```bash
sudo install -m 600 -o root -g root /dev/null /etc/nexora.env
sudo nano /etc/nexora.env
```

Set the required existing NEXORA variables, including Telegram credentials and admin password. Add:

```dotenv
DATA_DIR=/var/lib/nexora
WORK_DIR=/var/lib/nexora/work
OUT_DIR=/var/lib/nexora/out
STATE_DIR=/var/lib/nexora/state
NEXORA_WORK_DIR=/var/lib/nexora/bot-work
NEXORA_RENDER_BACKEND=kaggle
KAGGLE_USERNAME=your_kaggle_username
KAGGLE_API_TOKEN=your_kaggle_api_token
NEXORA_KAGGLE_POLL_S=120
NEXORA_KAGGLE_MAX_ATTEMPTS=3
NEXORA_KAGGLE_TIMEOUT_S=10800
NEXORA_SEGMENT_S=300
NEXORA_FFMPEG_THREADS=2
```

Use Kaggle's account settings to create its API token. The current backend accepts either `KAGGLE_API_TOKEN` (new token) or `KAGGLE_KEY` (legacy token), and requires `KAGGLE_USERNAME` as well. Keep the token only in `/etc/nexora.env`; never paste it into ChatGPT, Telegram, source code, or GitHub. The Kaggle CLI must be installed in the same virtual environment (the merged Kaggle branch adds it to requirements):

```bash
sudo -u nexora /opt/nexora/venv/bin/pip install kaggle
```

## 3. Run as a systemd service

Copy `nexora.service` from this directory to `/etc/systemd/system/nexora.service`, then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now nexora
sudo systemctl status nexora --no-pager
sudo journalctl -u nexora -n 100 --no-pager
```

Configure HTTPS with a domain and reverse proxy before using Telegram webhooks or exposing Studio publicly. Do not expose port 8000 directly to the internet. Restrict SSH to your IP where possible.

## 4. Validate before switching Telegram traffic

1. Check `/health` and `/studio/` over HTTPS.
2. Check Studio's render-backend status: it must report Kaggle configured/enabled.
3. Run one short, draft-only test project (do not publish).
4. Verify the Kaggle dataset and kernel are private and internet-disabled.
5. Verify the downloaded segment hashes, durations, and final MP4 QC.
6. Restart Oracle and confirm SQLite jobs/voice profile data remain under `/var/lib/nexora`.
7. Only then move the Telegram webhook/bot process from Render to Oracle. Stop the old bot process first to avoid duplicate polling/webhook conflicts.

## Important limits

- This gives Oracle **12 GB**, not 64 GB. No verified $0 option here provides 64 GB RAM 24/7.
- Kaggle is best-effort batch compute, not a guaranteed SLA, always-on worker, or persistent disk. Session limits, quota, queueing, and availability apply.
- The current Kaggle renderer uses FFmpeg CPU rendering. TPU acceleration is not used by this code.
- Keep the existing Render service until the Oracle deployment passes end-to-end tests. Do not delete or suspend it prematurely.
- This guide does not create cloud accounts, accept terms, provision infrastructure, or set secrets. Those steps require the owner's Oracle and Kaggle account access.
