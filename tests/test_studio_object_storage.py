import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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


class ObjectStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {
            "NEXORA_MEDIA_S3_ENDPOINT": "https://account.r2.cloudflarestorage.com",
            "NEXORA_MEDIA_S3_BUCKET": "nexora-media",
            "NEXORA_MEDIA_S3_ACCESS_KEY_ID": "test-access",
            "NEXORA_MEDIA_S3_SECRET_ACCESS_KEY": "test-secret",
        })
        self.env.start()
        self.fake = FakeS3(self.root / "objects")
        self.client_patch = patch.object(object_storage, "_client", lambda: self.fake)
        self.client_patch.start()

    def tearDown(self):
        self.client_patch.stop()
        self.env.stop()
        object_storage.reset_client_for_tests()
        self.temp.cleanup()

    def test_storage_is_opt_in(self):
        with patch.dict(os.environ, {
            "NEXORA_MEDIA_S3_ENDPOINT": "",
            "NEXORA_MEDIA_S3_BUCKET": "",
            "NEXORA_MEDIA_S3_ACCESS_KEY_ID": "",
            "NEXORA_MEDIA_S3_SECRET_ACCESS_KEY": "",
        }):
            self.assertFalse(object_storage.configured())
            self.assertFalse(object_storage.status()["configured"])
            self.assertFalse(object_storage.upload_file("projects/1/video/a.mp4", "/missing"))

    def test_private_media_upload_download_delete(self):
        src = self.root / "final.mp4"
        src.write_bytes(b"video-bytes")
        self.assertTrue(object_storage.upload_file("projects/7/video/final.mp4", src))
        restored = self.root / "cache" / "final.mp4"
        self.assertTrue(object_storage.download_file("projects/7/video/final.mp4", restored))
        self.assertEqual(restored.read_bytes(), b"video-bytes")
        self.assertTrue(object_storage.delete_object("projects/7/video/final.mp4"))
        self.assertEqual(self.fake.deleted, [("nexora-media", "nexora/projects/7/video/final.mp4")])

    def test_missing_remote_object_returns_false(self):
        self.assertFalse(object_storage.download_file("projects/99/video/missing.mp4", self.root / "missing.mp4"))

    def test_backblaze_region_is_inferred_from_endpoint(self):
        self.assertEqual(object_storage.region_for_endpoint("https://s3.us-east-005.backblazeb2.com"), "us-east-005")
        self.assertEqual(object_storage.region_for_endpoint("https://s3.us-east-005.backblazeb2.com", "custom-region"), "custom-region")
        self.assertEqual(object_storage.region_for_endpoint("https://account.r2.cloudflarestorage.com"), "auto")

    def test_private_storage_connection_test_uploads_downloads_and_deletes(self):
        result = object_storage.test_connection()
        self.assertTrue(result["ok"], result)
        self.assertIn("passed", result["message"])
        self.assertEqual(len(self.fake.deleted), 1)

    def test_rejects_path_traversal(self):
        with self.assertRaises(ValueError):
            object_storage._key("projects/../secrets.txt")


if __name__ == "__main__":
    unittest.main()
