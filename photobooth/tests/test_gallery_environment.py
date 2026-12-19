# Copyright (C) 2026 Jonas Brehmer

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import app


class GalleryEnvironmentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name) / "Photobooth"
        self.config_path = self.data.with_name("config.json")
        patcher = patch.multiple(app, DEVICE_DATA=self.data, CONFIG_PATH=self.config_path)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.booth = app.PhotoboothService.__new__(app.PhotoboothService)
        self.booth.config = {
            "language": "en", "admin_pin": "2468",
            "upload_url": "https://prod.example/api/uploads", "upload_token": "prod-key",
        }
        self.booth.gallery_environment = "production"
        self.booth.state_lock = threading.Lock()
        self.booth.stop_event = threading.Event()
        self.booth.busy = False

    def test_selecting_dev_does_not_change_live_production_target(self):
        self.assertTrue(self.booth.configure_gallery_environment("dev", "dev-key"))

        self.assertEqual(self.booth.gallery_target(), ("https://prod.example/api/uploads", "prod-key"))
        self.assertTrue(self.booth.stop_event.is_set())
        self.assertTrue(self.booth.gallery_restart_requested)
        saved = json.loads(self.config_path.read_text())
        self.assertEqual(saved["gallery_environment"], "dev")
        self.assertEqual(saved["upload_token"], "prod-key")
        self.assertEqual(saved["gallery_dev_token"], "dev-key")
        self.assertEqual(app.gallery_data_root("production"), self.data)
        self.assertEqual(app.gallery_data_root("dev"), self.data.with_name("Photobooth-dev").resolve())

    def test_dev_target_uses_only_its_credential_until_restart(self):
        self.booth.config.update(gallery_environment="dev", gallery_dev_token="dev-key")
        self.booth.gallery_environment = "dev"
        self.booth.active_dev_token = "dev-key"

        self.assertTrue(self.booth.configure_gallery_environment("production", "new-dev-key"))
        self.assertEqual(self.booth.gallery_target(), (app.GALLERY_DEV_UPLOAD_URL, "dev-key"))
        self.assertEqual(json.loads(self.config_path.read_text())["gallery_environment"], "production")

    def test_dev_requires_separate_credential_and_an_idle_booth(self):
        for token in ("", "prod-key"):
            with self.subTest(token=token), self.assertRaises(ValueError):
                self.booth.configure_gallery_environment("dev", token)
        self.booth.busy = True
        with self.assertRaises(RuntimeError):
            self.booth.configure_gallery_environment("dev", "dev-key")
        self.assertFalse(self.config_path.exists())
        self.assertFalse(self.booth.stop_event.is_set())

    def test_admin_switch_requires_pin_and_local_admin_unlock(self):
        web = app.create_app(self.booth)
        web.config["shutdown_server"] = lambda: None
        client = web.test_client()
        settings = {"environment": "dev", "dev_token": "dev-key"}
        remote = "/api/admin/gallery-environment"
        local = "/api/local-admin/gallery-environment"

        self.assertEqual(client.post(remote, json=settings, base_url="http://localhost:8080").status_code, 404)
        self.assertEqual(client.post(remote, json=settings, base_url="http://localhost:8081").status_code, 401)
        self.assertEqual(client.post(local, json=settings).status_code, 401)
        with patch("app.threading.Timer") as timer:
            response = client.post(remote, json={**settings, "pin": "2468"}, base_url="http://localhost:8081")
        self.assertTrue(response.get_json()["restarting"])
        timer.return_value.start.assert_called_once()

    def test_available_release_is_newer_current_and_for_the_active_gallery(self):
        admin = app.GalleryAdmin(self.booth, self.data, {}, "test")
        endpoint = self.booth.gallery_target()
        admin.update_hint = (endpoint, 100, 4, "1.1.0")
        with patch("gallery_admin.time.monotonic", return_value=101):
            self.assertEqual(admin.available_release(3), "1.1.0")
            self.assertIsNone(admin.available_release(4))
            self.booth.config["upload_token"] = "another-device"
            self.assertIsNone(admin.available_release(3))
        self.booth.config["upload_token"] = endpoint[1]
        with patch("gallery_admin.time.monotonic", return_value=121):
            self.assertIsNone(admin.available_release(3))
