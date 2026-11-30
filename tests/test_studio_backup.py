import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from studio import backup, db


class _Response:
    def __init__(self, status=200, content=b""):
        self.status_code = status
        self.content = content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class RemoteBackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = db.DB_PATH
        db.DB_PATH = Path(self.tmp.name) / "studio.sqlite3"
        self.env = patch.dict(os.environ, {
            "NEXORA_BACKUP_URL": "https://example.supabase.co",
            "NEXORA_BACKUP_SERVICE_KEY": "test-secret",
            "NEXORA_BACKUP_BUCKET": "private-backups",
        })
        self.env.start()

    def tearDown(self):
        db.DB_PATH = self.old_path
        self.env.stop()
        self.tmp.cleanup()

    def _make_db(self):
        c = sqlite3.connect(str(db.DB_PATH))
        c.execute("CREATE TABLE schema_version(v INTEGER NOT NULL)")
        c.execute("INSERT INTO schema_version VALUES(6)")
        c.execute("CREATE TABLE projects(id INTEGER PRIMARY KEY, title TEXT)")
        c.execute("INSERT INTO projects(title) VALUES('test recap')")
        c.commit()
        c.close()

    def test_backup_uploads_consistent_sqlite_snapshot(self):
        self._make_db()
        captured = {}

        def post(url, headers, data, timeout):
            captured["url"] = url
            captured["body"] = data.read()
            captured["headers"] = headers
            return _Response()

        with patch("studio.backup.requests.post", side_effect=post):
            self.assertTrue(backup.backup_now())

        self.assertIn("/storage/v1/object/private-backups/nexora/studio.sqlite3", captured["url"])
        restored = Path(self.tmp.name) / "uploaded.sqlite3"
        restored.write_bytes(captured["body"])
        c = sqlite3.connect(str(restored))
        self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(c.execute("SELECT title FROM projects").fetchone()[0], "test recap")
        c.close()

    def test_restore_only_when_local_database_is_missing(self):
        self._make_db()
        snapshot = Path(self.tmp.name) / "snapshot.sqlite3"
        src = sqlite3.connect(str(db.DB_PATH))
        dst = sqlite3.connect(str(snapshot))
        src.backup(dst)
        dst.close()
        src.close()
        payload = snapshot.read_bytes()
        db.DB_PATH.unlink()

        with patch("studio.backup.requests.get", return_value=_Response(content=payload)):
            self.assertTrue(backup.restore_if_missing())

        c = sqlite3.connect(str(db.DB_PATH))
        self.assertEqual(c.execute("SELECT title FROM projects").fetchone()[0], "test recap")
        c.close()

    def test_restore_never_overwrites_existing_database(self):
        self._make_db()
        with patch("studio.backup.requests.get") as get:
            self.assertFalse(backup.restore_if_missing())
            get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
