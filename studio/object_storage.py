"""Optional private S3-compatible object storage for durable Studio media.

Configure all four NEXORA_MEDIA_S3_* variables to enable it. The bucket is kept
private; this module never creates public ACLs or returns object URLs.
"""
import mimetypes
import os
from pathlib import Path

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
        "provider": "S3-compatible (Cloudflare R2 supported)" if configured() else None,
        "bucket_configured": bool(os.getenv("NEXORA_MEDIA_S3_BUCKET", "").strip()),
        "note": "Private object storage is enabled." if configured()
                else "Media storage is local/ephemeral. Configure NEXORA_MEDIA_S3_ENDPOINT, BUCKET, ACCESS_KEY_ID and SECRET_ACCESS_KEY.",
    }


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
            region_name=os.getenv("NEXORA_MEDIA_S3_REGION", "auto").strip() or "auto",
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}, retries={"max_attempts": 3, "mode": "standard"}),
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
    _client().upload_file(str(p), os.environ["NEXORA_MEDIA_S3_BUCKET"].strip(), _key(key),
                          ExtraArgs={"ContentType": content_type})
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
    _client().delete_object(Bucket=os.environ["NEXORA_MEDIA_S3_BUCKET"].strip(), Key=_key(key))
    return True


def reset_client_for_tests():
    global _client_instance
    _client_instance = None
