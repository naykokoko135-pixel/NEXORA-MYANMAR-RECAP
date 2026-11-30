"""Optional private S3-compatible object storage for durable Studio media.

Configure all four NEXORA_MEDIA_S3_* variables to enable it. The bucket is kept
private; this module never creates public ACLs or returns object URLs.
"""
import mimetypes
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

_client_instance = None
_last_error = None
_last_success = None


def configured() -> bool:
    return all(os.getenv(k, "").strip() for k in (
        "NEXORA_MEDIA_S3_ENDPOINT",
        "NEXORA_MEDIA_S3_BUCKET",
        "NEXORA_MEDIA_S3_ACCESS_KEY_ID",
        "NEXORA_MEDIA_S3_SECRET_ACCESS_KEY",
    ))


def region_for_endpoint(endpoint: str, configured_region: str = "") -> str:
    if configured_region.strip() and configured_region.strip().lower() != "auto":
        return configured_region.strip()
    host = (urlparse(endpoint).hostname or "").lower()
    match = re.fullmatch(r"s3\.([a-z0-9-]+)\.backblazeb2\.com", host)
    return match.group(1) if match else "auto"


def status() -> dict:
    endpoint = os.getenv("NEXORA_MEDIA_S3_ENDPOINT", "").strip()
    provider = "Backblaze B2" if "backblazeb2.com" in endpoint else "S3-compatible"
    return {
        "configured": configured(),
        "provider": provider if configured() else None,
        "bucket_configured": bool(os.getenv("NEXORA_MEDIA_S3_BUCKET", "").strip()),
        "last_error": _last_error,
        "last_success": _last_success,
        "note": ("Private object storage is configured; run the connection test to verify uploads."
                 if configured() else
                 "Media storage is local/ephemeral. Configure NEXORA_MEDIA_S3_ENDPOINT, BUCKET, ACCESS_KEY_ID and SECRET_ACCESS_KEY."),
    }


def _client():
    global _client_instance
    if not configured():
        raise RuntimeError("Media object storage is not configured")
    if _client_instance is None:
        import boto3
        from botocore.config import Config
        endpoint = os.environ["NEXORA_MEDIA_S3_ENDPOINT"].strip().rstrip("/")
        region = region_for_endpoint(endpoint, os.getenv("NEXORA_MEDIA_S3_REGION", ""))
        _client_instance = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=os.environ["NEXORA_MEDIA_S3_ACCESS_KEY_ID"].strip(),
            aws_secret_access_key=os.environ["NEXORA_MEDIA_S3_SECRET_ACCESS_KEY"].strip(),
            region_name=region,
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}, retries={"max_attempts": 3, "mode": "standard"},
                          connect_timeout=10, read_timeout=60, tcp_keepalive=True),
        )
    return _client_instance


def _key(key: str) -> str:
    value = str(key or "").strip().lstrip("/")
    if not value or ".." in Path(value).parts or value.startswith("."):
        raise ValueError("Invalid media object key")
    return "nexora/" + value


def upload_file(key: str, path) -> bool:
    """Upload a completed local file to the private bucket; raise on failure."""
    if not configured():
        return False
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(str(p))
    content_type = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    global _last_error, _last_success
    try:
        _client().upload_file(str(p), os.environ["NEXORA_MEDIA_S3_BUCKET"].strip(), _key(key),
                              ExtraArgs={"ContentType": content_type})
        _last_error, _last_success = None, time.time()
        return True
    except Exception as exc:
        _last_error = f"{type(exc).__name__}: {str(exc)[:180]}"
        raise


def download_file(key: str, path) -> bool:
    """Restore a private object to a local cache. False means object absent."""
    if not configured():
        return False
    from botocore.exceptions import ClientError
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".r2tmp")
    try:
        _client().download_file(os.environ["NEXORA_MEDIA_S3_BUCKET"].strip(), _key(key), str(tmp))
        os.replace(tmp, p)
        return True
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in ("404", "NoSuchKey", "NotFound"):
            return False
        raise
    finally:
        tmp.unlink(missing_ok=True)


def delete_object(key: str) -> bool:
    if not configured():
        return False
    global _last_error
    try:
        _client().delete_object(Bucket=os.environ["NEXORA_MEDIA_S3_BUCKET"].strip(), Key=_key(key))
        return True
    except Exception as exc:
        _last_error = f"{type(exc).__name__}: {str(exc)[:180]}"
        raise


def test_connection() -> dict:
    """Upload, download, compare and delete a tiny private object without exposing credentials."""
    if not configured():
        return {"ok": False, "error": "Private media storage is not configured."}
    key = f"healthchecks/{uuid.uuid4().hex}.txt"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            src, restored = Path(tmp) / "probe.txt", Path(tmp) / "restored.txt"
            src.write_text("NEXORA private storage connection test", "utf-8")
            upload_file(key, src)
            if not download_file(key, restored) or restored.read_bytes() != src.read_bytes():
                raise RuntimeError("Uploaded object could not be downloaded and verified.")
            delete_object(key)
        return {"ok": True, "provider": status()["provider"], "message": "Private upload/download/delete test passed."}
    except Exception as exc:
        try:
            delete_object(key)
        except Exception:
            pass
        return {"ok": False, "provider": status()["provider"], "error": f"{type(exc).__name__}: {str(exc)[:180]}"}


def reset_client_for_tests():
    global _client_instance, _last_error, _last_success
    _client_instance = None
    _last_error, _last_success = None, None
