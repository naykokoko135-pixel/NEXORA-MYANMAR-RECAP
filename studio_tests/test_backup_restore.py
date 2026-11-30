import tempfile
import unittest
from pathlib import Path
from unittest import mock

from studio import backup


class MissingSnapshotResponse:
    status_code = 400
    text = '{"statusCode":"404","error":"not_found","message":"Object not found","code":"NoSuchKey"}'

    def json(self):
        return {"statusCode": "404", "error": "not_found", "message": "Object not found", "code": "NoSuchKey"}

    def raise_for_status(self):
        raise AssertionError("missing object should be treated as an empty first-run restore")


class BackupRestoreTests(unittest.TestCase):
    def test_supabase_wrapped_no_such_key_is_a_normal_first_run(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "studio.sqlite3"
            with mock.patch.object(backup.db, "DB_PATH", db_path):
                with mock.patch.object(backup, "_config", return_value=("https://example.supabase.co", "secret", "nexora-backups")):
                    with mock.patch.object(backup.requests, "get", return_value=MissingSnapshotResponse()):
                        self.assertFalse(backup.restore_if_missing())
            self.assertFalse(db_path.exists())

    def test_plain_http_404_is_a_missing_snapshot(self):
        response = mock.Mock(status_code=404)
        self.assertTrue(backup._missing_object(response))

    def test_other_http_errors_are_not_misclassified_as_missing(self):
        response = mock.Mock(status_code=400)
        response.json.return_value = {"statusCode": "400", "code": "InvalidRequest"}
        self.assertFalse(backup._missing_object(response))


if __name__ == "__main__":
    unittest.main()
