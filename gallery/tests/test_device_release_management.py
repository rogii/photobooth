from datetime import datetime, timezone
import os
import tempfile
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from werkzeug.security import generate_password_hash

from device_release_sync import sync_device_releases
from device_updates import store_release


@unittest.skipUnless(os.getenv("GALLERY_TEST_DATABASE_URL"), "Requires a PostgreSQL test database")
class DeviceReleaseManagementTests(unittest.TestCase):
    def test_delete_keeps_history_and_prevents_reimport(self):
        from app import create_app

        schema_name = "device_release_test_" + uuid4().hex
        schema = sql.Identifier(schema_name)
        test_url = os.environ["GALLERY_TEST_DATABASE_URL"]
        server = psycopg.connect(test_url, autocommit=True)
        self.addCleanup(server.close)
        server.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        self.addCleanup(server.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
        url = make_conninfo(test_url, options=f"-c search_path={schema_name}")
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        with patch.dict(os.environ, {
            "GALLERY_DATABASE_URL": url, "GALLERY_MEDIA_ROOT": media.name,
            "GALLERY_SECRET_KEY": "test-key-for-device-release-management",
            "GALLERY_SECURE_COOKIES": "0",
        }):
            app = create_app()
        app.testing = True
        migration = app.test_cli_runner().invoke(args=["init-db"])
        self.assertEqual(migration.exit_code, 0, migration.exception)
        connection = psycopg.connect(url, autocommit=True, row_factory=dict_row)
        self.addCleanup(connection.close)
        connection.execute(
            "INSERT INTO gallery_accounts (id, username, password_hash, role) VALUES (%s, 'testadmin', %s, 'admin')",
            (uuid4(), generate_password_hash("test-admin-password", method="pbkdf2:sha256:1")),
        )
        booth_id, agent_id = uuid4(), uuid4()
        connection.execute("INSERT INTO booths (id, name, token_hash) VALUES (%s, 'Test booth', %s)", (booth_id, b"booth"))
        connection.execute(
            """INSERT INTO device_update_agents (id, kind, booth_id, token_hash, installed_version, highest_version)
               VALUES (%s, 'booth', %s, 'test-token-hash', 1, 1)""", (agent_id, booth_id),
        )
        for version in (1, 2, 3):
            store_release(connection, {"kind": "booth", "version": version, "revision": "a" * 40}, b"zip", b"sig")
        release_url = "https://github.com/owner/repo/releases/tag/device-dev-booth-3"
        connection.execute(
            "UPDATE device_releases SET released_at = %s, release_url = %s WHERE version = 3",
            (datetime(2026, 12, 19, 13, tzinfo=timezone.utc), release_url),
        )
        connection.execute(
            """INSERT INTO device_update_jobs (agent_id, kind, version, state)
               VALUES (%s, 'booth', 3, 'failed')""", (agent_id,),
        )
        base = "/admin/device-updates"
        release_path = f"{base}/releases/booth/3/delete"
        self.assertEqual(app.test_client().get(release_path).status_code, 403)
        admin = app.test_client()
        admin.get("/admin")
        with admin.session_transaction() as browser_session:
            csrf = browser_session["csrf"]
        self.assertEqual(admin.post("/admin", data={
            "csrf": csrf, "username": "testadmin", "password": "test-admin-password",
        }).status_code, 302)
        page = admin.get(base).get_data(as_text=True)
        self.assertIn("Released", page)
        self.assertIn(f'href="{release_url}" aria-label="GitHub release for Booth 3"', page)
        self.assertIn("<time datetime=", page)
        self.assertIn("Not recorded", page)
        self.assertIn("aria-label=\"Delete Booth 3\"", page)
        with admin.session_transaction() as browser_session:
            csrf = browser_session["csrf"]
        self.assertEqual(admin.post(f"{base}/{agent_id}", data={"version": 2, "csrf": csrf}).status_code, 303)
        for version in (1, 2):
            self.assertEqual(admin.post(f"{base}/releases/booth/{version}/delete", data={
                "csrf": csrf, "confirm": "1",
            }).status_code, 409)
        self.assertEqual(admin.get(release_path).status_code, 200)
        self.assertEqual(admin.post(release_path, data={"csrf": csrf}).status_code, 400)
        self.assertEqual(admin.post(release_path, data={"csrf": "bad", "confirm": "1"}).status_code, 400)
        self.assertEqual(admin.post(release_path, data={"csrf": csrf, "confirm": "1"}).status_code, 303)
        self.assertEqual(admin.get(release_path).status_code, 404)
        self.assertNotIn("Delete Booth 3", admin.get(base).get_data(as_text=True))
        self.assertEqual(admin.post(f"{base}/{agent_id}", data={"version": 3, "csrf": csrf}).status_code, 400)

        release = connection.execute(
            "SELECT added_at, deleted_at, bundle, signature FROM device_releases WHERE version = 3",
        ).fetchone()
        self.assertGreaterEqual(release["deleted_at"], release["added_at"])
        self.assertIsNone(release["bundle"])
        self.assertIsNone(release["signature"])
        self.assertEqual(connection.execute("SELECT state FROM device_update_jobs WHERE version = 3").fetchone()["state"],
                         "failed")
        self.assertEqual(connection.execute(
            "SELECT count(*) AS count FROM gallery_account_audit WHERE action = 'device_release_deleted'",
        ).fetchone()["count"], 1)

        # The version is still present in GitHub's list after its local deletion.
        source = Mock()
        source.releases.return_value = [{
            "tag_name": "device-dev-booth-3", "draft": False, "prerelease": True,
        }]
        self.assertEqual(sync_device_releases(connection, source, "dev", None, Mock()), (0, 0))
        source.download.assert_not_called()
        self.assertFalse(store_release(connection, {"kind": "booth", "version": 3, "revision": "a" * 40},
                                       b"zip", b"sig"))
