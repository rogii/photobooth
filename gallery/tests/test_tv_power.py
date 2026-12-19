# Copyright (C) 2026 Jonas Brehmer

import os
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from werkzeug.security import generate_password_hash


@unittest.skipUnless(os.getenv("GALLERY_TEST_DATABASE_URL"), "Requires a PostgreSQL test database")
class TVPowerTests(unittest.TestCase):
    def test_paired_pi_can_report_and_receive_power_without_a_player(self):
        from app import create_app
        from owner_auth import session_digest

        schema = "tv_power_test_" + uuid4().hex
        test_url = os.environ["GALLERY_TEST_DATABASE_URL"]
        server = psycopg.connect(test_url, autocommit=True)
        self.addCleanup(server.close)
        server.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        self.addCleanup(server.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        gallery_url = make_conninfo(test_url, options=f"-c search_path={schema}")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        with patch.dict(os.environ, {
            "GALLERY_DATABASE_URL": gallery_url,
            "GALLERY_MEDIA_ROOT": temporary.name,
            "GALLERY_SECRET_KEY": "temporary-tv-power-test-key",
            "GALLERY_SECURE_COOKIES": "0",
        }):
            app = create_app()
        app.testing = True
        migration = app.test_cli_runner().invoke(args=["init-db"])
        self.assertEqual(migration.exit_code, 0, migration.exception)
        connection = psycopg.connect(gallery_url, autocommit=True)
        self.addCleanup(connection.close)
        password = generate_password_hash("test-admin-password", method="pbkdf2:sha256:1")
        connection.execute(
            "INSERT INTO gallery_accounts (id, username, password_hash, role) VALUES (%s, 'testadmin', %s, 'admin')",
            (uuid4(), password),
        )
        display_id = uuid4()
        device_cookie = "b" * 43
        token = "c" * 43
        connection.execute(
            "INSERT INTO tv_displays (id, name, credential_hash) VALUES (%s, 'Headless TV', %s)",
            (display_id, session_digest(device_cookie)),
        )

        tv = app.test_client()
        claim = {"device": session_digest(token).hex()}
        self.assertEqual(tv.post("/tv/device-link", json=claim).status_code, 401)
        tv.set_cookie("photobooth_tv_device", device_cookie, path="/tv", secure=True)
        self.assertEqual(tv.post("/tv/device-link", json=claim, base_url="https://localhost").status_code, 204)
        headers = {"Authorization": f"Bearer {token}"}
        report = {"power_controls": True, "display_connected": False, "hostname": "test-pi"}
        self.assertEqual(tv.post("/tv/report", json=report, headers=headers).status_code, 204)

        admin = app.test_client()
        with admin.session_transaction() as browser_session:
            browser_session["csrf"] = "test-csrf"
        self.assertEqual(admin.post("/admin", data={
            "csrf": "test-csrf", "username": "testadmin", "password": "test-admin-password",
        }).status_code, 302)
        with admin.session_transaction() as browser_session:
            csrf = browser_session.setdefault("csrf", "test-csrf")
        status = admin.get("/admin/tvs/status").json[str(display_id)]
        self.assertEqual(status["state"], "Offline")
        self.assertEqual(status["device_state"], "Online")
        self.assertTrue(status["power"]["enabled"])
        self.assertEqual(status["stats"]["ram"], "—")
        power_path = f"/admin/tvs/{display_id}/power"
        power_form = {
            "csrf": csrf, "action": "restart", "confirmed": "1",
        }
        connection.execute("UPDATE tv_device_reports SET snapshot = '{\"power_controls\": true, \"display_connected\": true}'")
        self.assertEqual(admin.post(power_path, data=power_form).status_code, 409)
        connection.execute("UPDATE tv_device_reports SET last_seen = now() - interval '8 seconds'")
        report.update(ram_total_bytes=2**29, ram_used_bytes=2**28)
        self.assertEqual(tv.post("/tv/report", json=report, headers=headers).status_code, 204)
        ram = "0.25 GiB of 0.50 GiB (50%)"
        self.assertEqual(admin.get("/admin/tvs/status").json[str(display_id)]["stats"]["ram"], ram)
        self.assertIn(f'data-stat="ram">{ram}</dd>', admin.get("/admin/tvs").get_data(as_text=True))
        self.assertEqual(admin.post(power_path, data=power_form).status_code, 303)

        def poll(connected):
            return tv.post("/tv/power", json={"display_connected": connected}, headers=headers).json["command"]

        self.assertIsNone(poll(False))
        connection.execute("UPDATE tv_power_requests SET offered_at = now() - interval '6 seconds'")
        self.assertIsNone(poll(True))
        self.assertEqual(poll(False)["action"], "restart")
        self.assertIsNone(poll(False))
        connection.execute("UPDATE tv_displays SET revoked_at = now() WHERE id = %s", (display_id,))
        self.assertEqual(tv.post("/tv/report", json=report, headers=headers).status_code, 401)
