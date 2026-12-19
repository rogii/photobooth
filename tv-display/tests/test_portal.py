# Copyright (C) 2026 Jonas Brehmer

from base64 import b64decode
from contextlib import ExitStack
from http.client import HTTPConnection
from http.server import HTTPServer
from ipaddress import ip_network
from pathlib import Path
import re
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import portal
import settings


class GallerySetupTests(unittest.TestCase):
    def setUp(self):
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        directory = Path(self.resources.enter_context(tempfile.TemporaryDirectory()))
        self.saved = directory / "gallery-url"
        self.legacy = directory / "legacy-url"
        self.resources.enter_context(patch.multiple(settings, STATE_CONFIG=self.saved, LEGACY_CONFIG=self.legacy))

    def serve(self, *, on_tv, mode):
        server = self.resources.enter_context(HTTPServer(("127.0.0.1", 0), portal.Handler))
        port = server.server_port
        origin = f"http://127.0.0.1:{port}"
        self.resources.enter_context(patch.multiple(
            portal, PORT=port, LOOPBACK="127.0.0.1" if on_tv else "127.0.0.2",
            LOCAL_URL=origin + "/", SETUP_URL=origin + "/", SETUP_NETWORK=ip_network("127.0.0.0/8"),
        ))
        self.control = self.resources.enter_context(patch("portal.control", return_value={"mode": mode}))
        worker = Thread(target=server.serve_forever)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        self.connection = HTTPConnection("127.0.0.1", port, timeout=2)
        self.addCleanup(self.connection.close)
        self.path = "/setup" if on_tv else "/"
        self.origin = origin

    def request(self, method, *, form=None, origin=None):
        headers = {}
        if form is not None:
            headers = {"Content-Type": "application/x-www-form-urlencoded", "Origin": origin or self.origin}
        self.connection.request(method, self.path, urlencode(form) if form is not None else None, headers)
        response = self.connection.getresponse()
        return response.status, response.read().decode()

    def save(self, address, **kwargs):
        return self.request("POST", form={
            "token": portal.FORM_TOKEN, "action": "gallery", "gallery_url": address,
        }, **kwargs)

    def test_hotspot_saves_gallery_before_joining_wifi(self):
        self.serve(on_tv=False, mode="hotspot")
        status, page = self.request("GET")
        self.assertEqual(status, 200)
        self.assertIn("Save Gallery", page)
        self.assertIn("Venue Wi-Fi", page)
        self.assertNotIn("data:image/png", page)

        status, page = self.save("https://gallery.example")
        self.assertEqual(status, 200)
        self.assertIn("Gallery address saved.", page)
        self.assertIn("Venue Wi-Fi", page)
        self.assertEqual(settings.read_gallery_urls()[0], "https://gallery.example/tv")
        self.assertEqual(self.saved.stat().st_mode & 0o777, 0o600)
        self.assertTrue(all(call.args == ("status",) for call in self.control.call_args_list))

        self.control.return_value = {"mode": "connecting"}
        status, page = self.request("POST", form={
            "token": portal.FORM_TOKEN, "action": "join", "ssid": "Venue", "password": "test-password",
        })
        self.assertEqual(status, 200)
        self.assertIn("Connecting to Wi-Fi", page)
        self.control.assert_called_with("join", ssid="Venue", password="test-password")

        self.control.return_value = {"mode": "connected"}
        self.assertEqual(self.save("https://other.example")[0], 403)
        self.assertEqual(settings.read_gallery_urls()[0], "https://gallery.example/tv")

    def test_hotspot_popup_serves_a_png_only_while_active_on_the_tv(self):
        self.serve(on_tv=True, mode="hotspot")
        self.path = "/"
        self.control.return_value = {"mode": "hotspot", "ssid": "Photobooth-TV-071A", "password": "0123456789ab071a"}
        self.connection.request("GET", self.path)
        response = self.connection.getresponse()
        page = response.read().decode()
        self.assertEqual(response.status, 200)
        self.assertIn("img-src data:", response.getheader("Content-Security-Policy"))
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertIn("Connect to Wi-Fi", page)
        self.assertIn("Photobooth-TV-071A", page)
        self.assertIn("0123456789ab071a", page)
        png = re.search(r'data:image/png;base64,([^"]+)', page).group(1)
        self.assertTrue(b64decode(png).startswith(b"\x89PNG\r\n\x1a\n"))

        self.control.return_value = {"mode": "connected"}
        self.assertNotIn("data:image/png", self.request("GET")[1])

    def test_local_admin_can_override_legacy_url_with_a_valid_address(self):
        self.legacy.write_text("https://legacy.example/tv\n")
        self.serve(on_tv=True, mode="connected")
        self.assertIn("https://legacy.example/tv", self.request("GET")[1])
        self.assertEqual(self.save("https://other.example", origin="https://elsewhere.example")[0], 403)

        _, page = self.save("http://insecure.example/")
        self.assertIn("Enter an HTTPS Gallery address", page)
        self.assertFalse(self.saved.exists())

        self.assertEqual(self.save("https://replacement.example/tv/")[0], 200)
        self.assertEqual(settings.read_gallery_urls()[0], "https://replacement.example/tv")
        self.assertEqual(self.legacy.read_text(), "https://legacy.example/tv\n")
