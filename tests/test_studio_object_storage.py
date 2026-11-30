import os
import shutil
from pathlib import Path

import pytest

from studio import object_storage


class FakeS3:
    def __init__(self, root):
        self.root = Path(root)
        self.deleted = []

    def upload_file(self, filename, bucket, key, ExtraArgs=None):
        dest = self.root / bucket / key
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(filename, dest)

    def download_file(self, bucket, key, filename):
        src = self.root / bucket / key
        if not src.exists():
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "404", "Message": "missing"}}, "GetObject")
        Path(filename).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, filename)

    def delete_object(self, Bucket, Key):
        self.deleted.append((Bucket, Key))
        (self.root / Bucket / Key).unlink(missing_ok=True)


@pytest.fixture
def media_env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEXORA_MEDIA_S3_ENDPOINT", "https://account.r2.cloudflarestorage.com")
    monkeypatch.setenv("NEXORA_MEDIA_S3_BUCKET", "nexora-media")
    monkeypatch.setenv("NEXORA_MEDIA_S3_ACCESS_KEY_ID", "test-access")
    monkeypatch.setenv("NEXORA_MEDIA_S3_SECRET_ACCESS_KEY", "test-secret")
    fake = FakeS3(tmp_path / "objects")
    monkeypatch.setattr(object_storage, "_client", lambda: fake)
    yield fake
    object_storage.reset_client_for_tests()


def test_storage_is_opt_in(monkeypatch):
    for name in ("NEXORA_MEDIA_S3_ENDPOINT", "NEXORA_MEDIA_S3_BUCKET",
                 "NEXORA_MEDIA_S3_ACCESS_KEY_ID", "NEXORA_MEDIA_S3_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert not object_storage.configured()
    assert object_storage.status()["configured"] is False
    assert object_storage.upload_file("projects/1/video/a.mp4", "/missing") is False


def test_private_media_upload_download_delete(media_env, tmp_path):
    src = tmp_path / "final.mp4"
    src.write_bytes(b"video-bytes")
    assert object_storage.upload_file("projects/7/video/final.mp4", src)
    restored = tmp_path / "cache" / "final.mp4"
    assert object_storage.download_file("projects/7/video/final.mp4", restored)
    assert restored.read_bytes() == b"video-bytes"
    assert object_storage.delete_object("projects/7/video/final.mp4")
    assert media_env.deleted == [("nexora-media", "nexora/projects/7/video/final.mp4")]


def test_missing_remote_object_returns_false(media_env, tmp_path):
    assert object_storage.download_file("projects/99/video/missing.mp4", tmp_path / "missing.mp4") is False


def test_rejects_path_traversal():
    with pytest.raises(ValueError):
        object_storage._key("projects/../secrets.txt")
