"""Optional private S3-compatible object storage for durable Studio media.

Configure all four NEXORA_MEDIA_S3_* variables to enable it. The bucket is kept
private; this module never creates public ACLs or returns object URLs.
"""
import mimetypes
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlparse

_client_instance = None


def configured() -> bool:
    return all(os.getenv(k, "").strip() for k in (
        "NEXORA_MEDIA_S3_ENDPOINT",
        "NEXORA_MEDIA_S3_BUCKET",
        "NEXORA_MEDIA_S3_ACCESS_KEY_ID",
        "NEXORA_MEDIA_S3_SECRET_ACCESS_KEY",
    ))


def status() -> dict:
    return {
        "configured": configured(),
        "provider": "Backblaze B2 / S3-compatible" if configured() else None,
        "region": _region() if configured() else None,
        "bucket_configured": bool(os.getenv("NEXORA_MEDIA_S3_BUCKET", "").strip()),
        # Safe diagnostics only: never expose access-key IDs or secret values.
        "endpoint_host": (urlparse(os.getenv("NEXORA_MEDIA_S3_ENDPOINT", "").strip()).hostname or None),
        "endpoint_https": (urlparse(os.getenv("NEXORA_MEDIA_S3_ENDPOINT", "").strip()).scheme == "https"),
        "addressing_style": "path",
        "access_key_configured": bool(os.getenv("NEXORA_MEDIA_S3_ACCESS_KEY_ID", "").strip()),
        "secret_key_configured": bool(os.getenv("NEXORA_MEDIA_S3_SECRET_ACCESS_KEY", "").strip()),
        "note": "Private object storage is enabled." if configured()
                else "Media storage is local/ephemeral. Configure NEXORA_MEDIA_S3_ENDPOINT, BUCKET, ACCESS_KEY_ID and SECRET_ACCESS_KEY.",
    }


def _region() -> str:
    """Use an explicit region, or infer Backblaze region from its endpoint."""
    configured_region = os.getenv("NEXORA_MEDIA_S3_REGION", "").strip()
    if configured_region and configured_region.lower() != "auto":
        return configured_region
    host = (urlparse(os.getenv("NEXORA_MEDIA_S3_ENDPOINT", "").strip()).hostname or "").lower()
    match = re.search(r"\.(us-[a-z]+-\d+)\.backblazeb2\.com$", host)
    return match.group(1) if match else (configured_region or "auto")


def _client():
    global _client_instance
    if not configured():
        raise RuntimeError("Media object storage is not configured")
    if _client_instance is None:
        import boto3
        from botocore.config import Config
        _client_instance = boto3.client(
            "s3",
            endpoint_url=os.environ["NEXORA_MEDIA_S3_ENDPOINT"].strip().rstrip("/"),
            aws_access_key_id=os.environ["NEXORA_MEDIA_S3_ACCESS_KEY_ID"].strip(),
            aws_secret_access_key=os.environ["NEXORA_MEDIA_S3_SECRET_ACCESS_KEY"].strip(),
            region_name=_region(),
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                retries={"max_attempts": 12, "mode": "standard"},
                connect_timeout=20, read_timeout=180, max_pool_connections=10, tcp_keepalive=True,
            ),
        )
    return _client_instance


def _key(key: str) -> str:
    value = str(key or "").strip().lstrip("/")
    if not value or ".." in Path(value).parts or value.startswith("."):
        raise ValueError("Invalid media object key")
    return "nexora/" + value



def _retry_network_transfer(operation):
    """Retry transient dropped S3 connections with a fresh client and serial transfers."""
    from botocore.exceptions import ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError, SSLError
    transient = (ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError, SSLError, TimeoutError, OSError)
    global _client_instance
    for attempt in range(5):
        try:
            return operation()
        except transient:
            _client_instance = None
            if attempt >= 4:
                raise
            time.sleep(min(8.0, 0.75 * (2 ** attempt)))


def upload_file(key: str, path) -> bool:
    """Upload a completed local file to the private bucket; raise on failure."""
    if not configured():
        return False
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(str(p))
    content_type = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    from boto3.s3.transfer import TransferConfig
    transfer = TransferConfig(multipart_threshold=64 * 1024 * 1024, multipart_chunksize=16 * 1024 * 1024,
                              max_concurrency=1, use_threads=False)
    _retry_network_transfer(lambda: _client().upload_file(
        str(p), os.environ["NEXORA_MEDIA_S3_BUCKET"].strip(), _key(key),
        ExtraArgs={"ContentType": content_type}, Config=transfer))
    return True


def download_file(key: str, path) -> bool:
    """Restore a private object to a local cache. False means object absent."""
    if not configured():
        return False
    from botocore.exceptions import ClientError
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".r2tmp")
    try:
        # Use GetObject directly instead of boto3's download_file transfer manager.
        # The transfer manager performs HeadObject first; some narrowly scoped
        # Backblaze B2 application keys allow readFiles but deny that HEAD request.
        def _get_and_stream():
            response = _client().get_object(
                Bucket=os.environ["NEXORA_MEDIA_S3_BUCKET"].strip(), Key=_key(key))
            body = response.get("Body")
            if body is None:
                raise RuntimeError("Object storage returned no response body")
            try:
                with tmp.open("wb") as out:
                    import shutil
                    shutil.copyfileobj(body, out, length=1024 * 1024)
                    out.flush()
                    os.fsync(out.fileno())
            finally:
                close = getattr(body, "close", None)
                if callable(close):
                    close()
            return True
        _retry_network_transfer(_get_and_stream)
        os.replace(tmp, p)
        return True
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        status = str(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", ""))
        if code in ("404", "NoSuchKey", "NotFound") or status == "404":
            return False
        raise
    finally:
        tmp.unlink(missing_ok=True)


def delete_object(key: str) -> bool:
    if not configured():
        return False
    _client().delete_object(Bucket=os.environ["NEXORA_MEDIA_S3_BUCKET"].strip(), Key=_key(key))
    return True


def reset_client_for_tests():
    global _client_instance
    _client_instance = None


def test_connection() -> dict:
    """Verify private bucket write/read/delete using a short-lived probe object."""
    if not configured():
        raise RuntimeError("Media object storage is not configured")
    import tempfile
    key = f"healthcheck/{secrets.token_hex(12)}.txt"
    payload = b"NEXORA Studio private storage connection test"
    with tempfile.TemporaryDirectory(prefix="nexora-b2-check-") as temp_dir:
        source = Path(temp_dir) / "probe.txt"
        restored = Path(temp_dir) / "restored.txt"
        source.write_bytes(payload)
        try:
            # Exercise the same managed upload/download path used for real media,
            # rather than only testing put_object/get_object.
            upload_file(key, source)
            if not download_file(key, restored):
                raise RuntimeError("Storage read-back object was not found")
            if restored.read_bytes() != payload:
                raise RuntimeError("Storage read-back verification did not match")
        finally:
            # Remove the private probe even when read-back fails.
            delete_object(key)
    return {"ok": True, "provider": status()["provider"], "region": _region()}
