"""Optional remote SQLite snapshot/restore for ephemeral hosts.

Uses a private Supabase Storage bucket as a disaster-recovery copy, not as a
live database. Local SQLite remains the active store. Configure the three
NEXORA_BACKUP_* variables to enable it. Backups are consistent SQLite snapshots.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import quote

import requests

from . import db

log = logging.getLogger("nexora.studio.backup")
INTERVAL = max(60, int(os.getenv("NEXORA_BACKUP_INTERVAL_SECONDS", "300")))
TIMEOUT = (10, 90)
MAX_BACKUP_BYTES = 45 * 1024 * 1024  # stay below the Supabase Free standard-upload limit


def _config():
    base = os.getenv("NEXORA_BACKUP_URL", "").strip().rstrip("/")
    key = os.getenv("NEXORA_BACKUP_SERVICE_KEY", "").strip()
    bucket = os.getenv("NEXORA_BACKUP_BUCKET", "nexora-backups").strip()
    storage_jwt = os.getenv("NEXORA_BACKUP_STORAGE_JWT", "").strip()
    if not (base and key):
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", bucket):
        raise ValueError("NEXORA_BACKUP_BUCKET must be a simple bucket name")
    return base, key, bucket, storage_jwt


def enabled() -> bool:
    try:
        return _config() is not None
    except ValueError:
        return False


def _object_url(cfg):
    base, _, bucket = cfg[:3]
    return f"{base}/storage/v1/object/{quote(bucket, safe='')}/nexora/studio.sqlite3"


def _storage_headers(cfg, **extra):
    """Build headers for new opaque secret keys and legacy JWT service_role keys."""
    key = cfg[1]
    headers = {"apikey": key, **extra}
    # Supabase Storage evaluates storage.objects RLS from the Authorization
    # JWT. Keep the opaque secret API key in apikey, and optionally supply the
    # legacy service_role JWT separately for Storage elevated authorization.
    storage_jwt = cfg[3] if len(cfg) > 3 else ""
    if storage_jwt:
        headers["Authorization"] = f"Bearer {storage_jwt}"
    elif not key.startswith("sb_secret_"):
        headers["Authorization"] = f"Bearer {key}"
    return headers


def _missing_object(response) -> bool:
    """Supabase Storage may wrap a missing object (NoSuchKey) in HTTP 400."""
    if getattr(response, "status_code", 0) == 404:
        return True
    try:
        body = response.json()
    except (ValueError, TypeError, AttributeError):
        return False
    if not isinstance(body, dict):
        return False
    return str(body.get("statusCode", "")) == "404" or body.get("code") == "NoSuchKey"


def _failure_detail(exc, cfg) -> str:
    """Expose a short upstream diagnostic without ever logging the service key."""
    response = getattr(exc, "response", None)
    if response is None:
        return type(exc).__name__
    body = (getattr(response, "text", "") or "").replace(cfg[1], "***")
    return f"HTTP {response.status_code}: {body[:240]}".rstrip()


def restore_if_missing() -> bool:
    """Restore the last snapshot only before first DB creation; never overwrite a live DB."""
    cfg = _config()
    if not cfg:
        return False
    path = Path(db.DB_PATH)
    if path.exists() and path.stat().st_size > 0:
        return False
    tmp_path = None
    try:
        response = requests.get(_object_url(cfg), headers=_storage_headers(cfg), timeout=TIMEOUT)
        if _missing_object(response):
            log.info("No remote Studio backup exists yet; starting with a new database")
            return False
        response.raise_for_status()
        if len(response.content) > MAX_BACKUP_BYTES:
            raise RuntimeError("remote snapshot exceeds the configured upload size limit")
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix="nexora-restore-", suffix=".sqlite3", dir=str(path.parent), delete=False) as f:
            tmp_path = Path(f.name)
            f.write(response.content)
            f.flush()
            os.fsync(f.fileno())
        check = sqlite3.connect(str(tmp_path))
        try:
            result = check.execute("PRAGMA integrity_check").fetchone()
            if not result or result[0] != "ok":
                raise RuntimeError("remote SQLite backup failed integrity_check")
            # Reject unrelated or malformed SQLite files.
            tables = {r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "schema_version" not in tables:
                raise RuntimeError("remote backup is not a NEXORA Studio database")
        finally:
            check.close()
        os.replace(tmp_path, path)
        tmp_path = None
        log.info("Restored NEXORA Studio database from private remote backup")
        return True
    except Exception as exc:
        detail = _failure_detail(exc, cfg)
        log.error("Remote Studio restore failed; refusing to initialize a fresh database: %s", detail)
        # Fail closed: otherwise migrate() could create an empty DB and the next
        # scheduled upload would overwrite the only valid remote snapshot.
        raise RuntimeError(
            "Remote Studio restore failed; startup was stopped to protect the existing backup"
        ) from exc
    finally:
        if tmp_path:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def backup_now() -> bool:
    cfg = _config()
    if not cfg:
        return False
    source = Path(db.DB_PATH)
    if not source.exists() or source.stat().st_size == 0:
        return False
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(prefix="nexora-backup-", suffix=".sqlite3", delete=False) as f:
            tmp_path = Path(f.name)
        src = sqlite3.connect(str(source), timeout=30)
        dst = sqlite3.connect(str(tmp_path), timeout=30)
        try:
            src.backup(dst)
            check = dst.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0] != "ok":
                raise RuntimeError("SQLite backup snapshot failed integrity_check")
        finally:
            dst.close()
            src.close()
        if tmp_path.stat().st_size > MAX_BACKUP_BYTES:
            log.warning("Remote Studio backup skipped: snapshot exceeds 45 MiB; use managed PostgreSQL for larger databases")
            return False
        headers = _storage_headers(
            cfg,
            **{
                "Content-Type": "application/vnd.sqlite3",
                "x-upsert": "true",
            },
        )
        with tmp_path.open("rb") as stream:
            response = requests.post(_object_url(cfg), headers=headers, data=stream, timeout=TIMEOUT)
        response.raise_for_status()
        log.info("NEXORA Studio database snapshot uploaded")
        return True
    except Exception as exc:
        log.warning("Remote Studio backup failed: %s", _failure_detail(exc, cfg))
        return False
    finally:
        if tmp_path:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


async def periodic_backup():
    """Best-effort snapshots; a crash can lose changes since the last successful upload."""
    if not enabled():
        log.info("Remote Studio backups disabled; configure NEXORA_BACKUP_* to enable")
        return
    while True:
        await asyncio.sleep(INTERVAL)
        await asyncio.to_thread(backup_now)
