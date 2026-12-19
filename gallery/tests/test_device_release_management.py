# Copyright (C) 2026 Jonas Brehmer

from datetime import datetime, timezone
import hashlib
import os
import re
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
from device_updates import release_usage, store_release, token_hash


@unittest.skipUnless(os.getenv("GALLERY_TEST_DATABASE_URL"), "Requires a PostgreSQL test database")
class DeviceReleaseManagementTests(unittest.TestCase):
    def setUp(self):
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
        admin = app.test_client()
        admin.get("/admin")
        with admin.session_transaction() as browser_session:
            csrf = browser_session["csrf"]
        self.assertEqual(admin.post("/admin", data={
            "csrf": csrf, "username": "testadmin", "password": "test-admin-password",
        }).status_code, 302)
        admin.get("/admin")
        with admin.session_transaction() as browser_session:
            self.csrf = browser_session["csrf"]
        self.app, self.admin, self.connection = app, admin, connection

    def test_delete_keeps_history_and_prevents_reimport(self):
        app, admin, connection, csrf = self.app, self.admin, self.connection, self.csrf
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
        page = admin.get(base).get_data(as_text=True)
        self.assertIn("Released", page)
        self.assertIn(f'href="{release_url}" aria-label="GitHub release for Booth 3"', page)
        self.assertIn("<time datetime=", page)
        self.assertIn("Not recorded", page)
        self.assertIn("aria-label=\"Delete Booth 3\"", page)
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


    def test_normal_enrollment_queues_updates_from_device_settings(self):
        app, admin, connection, csrf = self.app, self.admin, self.connection, self.csrf
        name = "Test booth"
        response = admin.post("/admin/booths", data={"action": "add", "name": name, "csrf": csrf})
        self.assertEqual(response.status_code, 200)
        booth_token = re.search(rb"<code>([A-Za-z0-9_-]{43})</code>", response.data)[1].decode()
        booth_id = connection.execute("SELECT id FROM booths WHERE name = %s", (name,)).fetchone()["id"]

        player = app.test_client()
        pairing = player.post("/tv/pair", json={})
        self.assertEqual(pairing.status_code, 201)
        self.assertEqual(admin.post("/admin/tvs", data={
            "code": pairing.json["code"], "name": "Test TV", "csrf": csrf,
        }).status_code, 303)
        self.assertEqual(player.post("/tv/pair", json={}).json["state"], "paired")
        tv_id = connection.execute("SELECT id FROM tv_displays").fetchone()["id"]
        reporter_token = "r" * 43
        kinds = {"booth": booth_token, "tv": reporter_token}
        updater = app.test_client()

        def headers(kind, token=None):
            return {"Authorization": f"Bearer {token or kinds[kind]}", "X-Photobooth-Device": kind}

        def poll(kind, version=0, result=None, token=None):
            return updater.post("/api/device-updates", headers=headers(kind, token),
                                json={"installed": version, "highest": version, "result": result})

        self.assertEqual(poll("tv").status_code, 401)
        self.assertEqual(poll("booth", token="wrong").status_code, 401)
        self.assertEqual(poll("tv", token=booth_token).status_code, 401)
        claim = {"device": hashlib.sha256(reporter_token.encode()).hexdigest()}
        self.assertEqual(player.post("/tv/device-link", json=claim, base_url="https://localhost").status_code, 204)
        for kind in kinds:
            store_release(connection, {"kind": kind, "version": 1, "revision": "b" * 40}, b"zip", b"sig")
            for _ in range(2):
                response = poll(kind)
                self.assertEqual(response.status_code, 200)
                self.assertIsNone(response.json["job"])

        def request_latest(kind, version=0, token=None):
            return updater.post("/api/device-updates", headers=headers(kind, token),
                                json={"installed": version, "highest": version, "request_latest": True})

        self.assertEqual(request_latest("tv").status_code, 403)
        self.assertEqual(request_latest("booth", token="wrong").status_code, 401)

        agents = {
            row["kind"]: row for row in connection.execute("SELECT id, kind, token_hash FROM device_update_agents")
        }
        self.assertEqual(len(agents), 2)
        self.assertTrue(all(agent["token_hash"] is None for agent in agents.values()))
        self.assertIn(b"Queue update", admin.get(f"/admin/booths/{booth_id}").data)
        self.assertIn(b"Queue update", admin.get("/admin/tvs").data)
        inventory = admin.get("/admin/device-updates").data
        self.assertIn(b"Clients running", inventory)
        self.assertNotIn(b"Queue update", inventory)
        self.assertNotIn(b"Issue update credential", inventory)

        for kind, other_kind in (("booth", "tv"), ("tv", "booth")):
            response = admin.post(f"/admin/device-updates/{agents[kind]['id']}", data={"version": 1, "csrf": csrf})
            self.assertEqual(response.status_code, 303)
            target = f"/admin/booths/{booth_id}#software-updates" if kind == "booth" else f"/admin/tvs#tv-{tv_id}"
            self.assertEqual(response.location, target)
            job = poll(kind).json["job"]
            bundle_path = f"/api/device-updates/{job['id']}/bundle"
            self.assertEqual(updater.get(bundle_path, headers=headers(other_kind)).status_code, 404)
            self.assertEqual(updater.get(bundle_path, headers=headers(kind)).data, b"zip")
            outcome = {"id": job["id"], "state": "installed", "detail": "Healthy"}
            self.assertEqual(poll(kind, 1, outcome).status_code, 200)
        self.assertEqual(release_usage(connection), {("booth", 1): 1, ("tv", 1): 1})

        legacy_token = "l" * 43
        connection.execute("UPDATE device_update_agents SET token_hash = %s WHERE booth_id = %s",
                           (token_hash(legacy_token), booth_id))
        self.assertEqual(updater.post("/api/device-updates", headers={"Authorization": f"Bearer {legacy_token}"},
                                      json={"installed": 1, "highest": 1}).status_code, 200)
        self.assertEqual(poll("booth", 1).status_code, 200)
        self.assertEqual(release_usage(connection), {("booth", 1): 1, ("tv", 1): 1})
        rotated = admin.post("/admin/booths", data={"action": "rotate", "name": name, "csrf": csrf})
        replacement = re.search(rb"<code>([A-Za-z0-9_-]{43})</code>", rotated.data)[1].decode()
        self.assertEqual(poll("booth", 1).status_code, 401)
        self.assertEqual(poll("booth", 1, token=replacement).status_code, 200)
        store_release(connection, {"kind": "tv", "version": 2, "revision": "c" * 40,
                                   "semver": "1.1.0"}, b"zip", b"sig")
        status = player.post("/tv/state", base_url="https://localhost", json={"release_status": True})
        expected = {"installed": "1", "available": {"sequence": 2, "label": "1.1.0"}}
        self.assertEqual(status.json["release"], expected)
        local = updater.post("/tv/local-status", headers=headers("tv"), json={"release_status": True})
        self.assertEqual(local.json["release"], expected)
        self.assertIsNone(poll("tv", 1).json["job"])
        connection.execute("UPDATE tv_displays SET revoked_at = now() WHERE id = %s", (tv_id,))
        self.assertEqual(poll("tv", 1).status_code, 401)
        self.assertEqual(release_usage(connection), {("booth", 1): 1})
        self.assertEqual(request_latest("booth", 1, replacement).json, {"job": None, "up_to_date": True})
        for version in (2, 3):
            store_release(connection, {"kind": "booth", "version": version, "revision": "c" * 40,
                                       "semver": f"1.{version}.0"}, b"zip", b"sig")
        self.assertFalse(store_release(connection, {"kind": "booth", "version": 4, "revision": "c" * 40,
                                                    "semver": "1.3.0"}, b"zip", b"sig"))
        self.assertIn(b"Booth 1.3.0", admin.get("/admin/device-updates").data)
        swedish = {"Accept-Language": "sv"}
        inventory = admin.get("/admin/device-updates", headers=swedish).get_data(as_text=True)
        self.assertIn("Enhetsuppdateringar", inventory)
        self.assertIn("Fotobås 1.3.0", inventory)
        confirmation = admin.get("/admin/device-updates/releases/booth/3/delete", headers=swedish).get_data(as_text=True)
        self.assertIn("Radera version permanent", confirmation)
        booth_settings = admin.get(f"/admin/booths/{booth_id}").data
        self.assertIn(b'value="3">1.3.0', booth_settings)
        snapshot = {"revision": "a" * 64, "settings": {}, "choices": {}, "limits": {}, "system": {}}
        checkin = updater.put("/api/booth/admin", headers=headers("booth", replacement),
                              json={"snapshot": snapshot, "check_for_update": True})
        self.assertEqual(checkin.json, {"command": None, "available_update": {"sequence": 3, "label": "1.3.0"}})
        self.assertIsNone(poll("booth", 1, token=replacement).json["job"])
        requested = request_latest("booth", 1, replacement).json["job"]
        self.assertEqual(requested["version"], 3)
        self.assertEqual(request_latest("booth", 1, replacement).json["job"], requested)
        outcome = {"id": requested["id"], "state": "installed", "detail": "Healthy"}
        self.assertEqual(poll("booth", 3, outcome, token=replacement).status_code, 200)
        self.assertIn(b"Installed release 1.3.0", admin.get(f"/admin/booths/{booth_id}").data)
        installed = admin.get(f"/admin/booths/{booth_id}", headers=swedish).get_data(as_text=True)
        self.assertIn("Installerad version 1.3.0", installed)
        checkin = updater.put("/api/booth/admin", headers=headers("booth", replacement),
                              json={"snapshot": snapshot, "check_for_update": True})
        self.assertEqual(checkin.json, {"command": None, "available_update": None})
