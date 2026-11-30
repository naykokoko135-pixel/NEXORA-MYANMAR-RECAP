# NEXORA Studio storage and remote backup

## Why this is needed

Render Free web services have an ephemeral filesystem. The local SQLite database
is still the active database; it can disappear on a restart, redeploy, or spin-down.
Render documents persistent disks as a paid-service feature. This change adds an
optional recovery copy in a **private Supabase Storage bucket** without requiring
a database migration.

This is a backup/restore safety net, **not** a live shared database or a guarantee
of zero data loss. The app uploads a consistent SQLite snapshot every five minutes
(default), and attempts one final snapshot during graceful shutdown. A crash can
still lose changes since the last successful upload.

## Supabase setup (user action required)

1. Create a Supabase project: https://supabase.com/dashboard
2. Open **Storage** and create a bucket named `nexora-backups`.
3. Keep the bucket **Private**. Do not enable public access.
4. In Project Settings → API, copy the Project URL and the service-role key.
5. In Render → NEXORA service → Environment, add:

| Variable | Value |
|---|---|
| `NEXORA_BACKUP_URL` | Supabase Project URL, e.g. `https://YOUR_PROJECT_REF.supabase.co` |
| `NEXORA_BACKUP_SERVICE_KEY` | Supabase service-role key (secret; never share in chat) |
| `NEXORA_BACKUP_BUCKET` | `nexora-backups` |
| `NEXORA_BACKUP_INTERVAL_SECONDS` | Optional; default `300` |

The app writes one object at `nexora/studio.sqlite3`, replacing the previous
snapshot. This keeps storage usage bounded. The service-role key is used only
server-side and must never be exposed in Studio HTML, API responses, or logs.

## Restore behavior

At Studio startup, before database migrations, the app attempts a restore only if
the local SQLite database does not exist or is empty. It validates SQLite
integrity and the NEXORA `schema_version` table before atomically replacing the
local file. It never overwrites a non-empty local database.

If the bucket/object does not exist yet, the app starts with a fresh database.
If remote storage is unavailable, the app logs a warning and continues with
local SQLite; it does not block the Telegram bot.

## Limits and operational notes

- Supabase Free currently includes 1 GB Storage and 500 MB database; this feature
  uses Storage only. Check current plan limits before relying on it.
- Keep the backup bucket private. The service-role key bypasses RLS and is highly
  privileged.
- This snapshot protects the Studio SQLite database only. It does not back up
  rendered videos, project media, voice samples, or arbitrary files in DATA_DIR.
- For stronger durability, the next stage is moving transactional state to a
  managed PostgreSQL service with automated backups and using object storage for
  large media. That is a separate migration and is not silently enabled here.
- Render Free still has no persistent disk. Setting `DATA_DIR=/var/data` alone
  does not make data persistent; only use that path after attaching a Render
  persistent disk to an eligible paid service.

## Status

Studio's Environment Status page shows whether the three required
`NEXORA_BACKUP_*` values are configured. It never displays their values.
