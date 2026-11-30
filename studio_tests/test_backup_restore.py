import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web

from studio import api, backup, core, db


class MissingSnapshotResponse:
    status_code = 400
    text = '{"statusCode":"404","error":"not_found","message":"Object not found","code":"NoSuchKey"}'

    def json(self):
        return {"statusCode": "404", "error": "not_found", "message": "Object not found", "code": "NoSuchKey"}

    def raise_for_status(self):
        raise AssertionError("missing object should be treated as an empty first-run restore")


class BackupRestoreTests(unittest.TestCase):
    def test_mount_restores_snapshot_before_migration(self):
        calls = []
        with mock.patch.object(core, "configure", side_effect=lambda: calls.append("configure")), \
             mock.patch.object(backup, "restore_if_missing", side_effect=lambda: calls.append("restore")), \
             mock.patch.object(db, "migrate", side_effect=lambda: calls.append("migrate")), \
             mock.patch.object(core, "setup_logging", side_effect=lambda: calls.append("logging")):
            api.mount(web.Application(), start_engine=False)
        self.assertEqual(calls[:3], ["configure", "restore", "migrate"])

    def test_supabase_wrapped_no_such_key_is_a_normal_first_run(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "studio.sqlite3"
            with mock.patch.object(backup.db, "DB_PATH", db_path):
                with mock.patch.object(backup, "_config", return_value=("https://example.supabase.co", "secret", "nexora-backups")):
                    with mock.patch.object(backup.requests, "get", return_value=MissingSnapshotResponse()):
                        self.assertFalse(backup.restore_if_missing())
            self.assertFalse(db_path.exists())

    def test_remote_restore_failure_stops_startup_before_migration(self):
        calls = []
        error = RuntimeError("Remote Studio restore failed; startup was stopped to protect the existing backup")
        with (
            mock.patch.object(core, "configure", side_effect=lambda: calls.append("configure")),
            mock.patch.object(backup, "restore_if_missing", side_effect=error),
            mock.patch.object(db, "migrate", side_effect=lambda: calls.append("migrate")),
            mock.patch.object(core, "setup_logging", side_effect=lambda: calls.append("logging")),
        ):
            with self.assertRaisesRegex(RuntimeError, "protect the existing backup"):
                api.mount(web.Application(), start_engine=False)
        self.assertEqual(calls, ["configure"])

    def test_restore_http_failure_does_not_allow_empty_database_fallback(self):
        response = mock.Mock(status_code=401, text="unauthorized")
        response.json.return_value = {"statusCode": "401", "code": "Unauthorized"}
        response.raise_for_status.side_effect = __import__("requests").HTTPError("401")
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "studio.sqlite3"
            with (
                mock.patch.object(backup.db, "DB_PATH", db_path),
                mock.patch.object(backup, "_config", return_value=("https://example.supabase.co", "secret", "nexora-backups")),
                mock.patch.object(backup.requests, "get", return_value=response),
            ):
                with self.assertRaisesRegex(RuntimeError, "protect the existing backup"):
                    backup.restore_if_missing()
            self.assertFalse(db_path.exists())

    def test_new_secret_key_is_sent_as_apikey_not_bearer(self):
        headers = backup._storage_headers(("https://example.supabase.co", "sb_secret_test", "nexora-backups"))
        self.assertEqual(headers["apikey"], "sb_secret_test")
        self.assertNotIn("Authorization", headers)

    def test_legacy_service_role_jwt_keeps_bearer_compatibility(self):
        key = "eyJlegacy-service-role"
        headers = backup._storage_headers(("https://example.supabase.co", key, "nexora-backups", ""))
        self.assertEqual(headers["apikey"], key)
        self.assertEqual(headers["Authorization"], f"Bearer {key}")

    def test_secret_key_can_pair_with_legacy_storage_service_role_jwt(self):
        cfg = ("https://example.supabase.co", "sb_secret_test", "nexora-backups", "eyJlegacy-service-role")
        headers = backup._storage_headers(cfg)
        self.assertEqual(headers["apikey"], "sb_secret_test")
        self.assertEqual(headers["Authorization"], "Bearer eyJlegacy-service-role")

    def test_plain_http_404_is_a_missing_snapshot(self):
        response = mock.Mock(status_code=404)
        self.assertTrue(backup._missing_object(response))

    def test_other_http_errors_are_not_misclassified_as_missing(self):
        response = mock.Mock(status_code=400)
        response.json.return_value = {"statusCode": "400", "code": "InvalidRequest"}
        self.assertFalse(backup._missing_object(response))


if __name__ == "__main__":
    unittest.main()
