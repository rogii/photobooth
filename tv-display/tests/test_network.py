import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import network
import portal


class NetworkTests(unittest.TestCase):
    def make_network(self, directory):
        with patch("network.SECRET_FILE", Path(directory) / "secret"):
            return network.Network()

    def test_only_activated_networks_prevent_hotspot(self):
        hotspot = f"{network.HOTSPOT_ID}:802-11-wireless:wlan0:activated"
        connecting = "other:802-11-wireless:wlan0:activating"
        ethernet = "wired:802-3-ethernet:eth0:activated"
        self.assertEqual(network.classify_connections(connecting), "connecting")
        self.assertEqual(network.classify_connections(hotspot), "hotspot")
        self.assertEqual(network.classify_connections(f"{hotspot}\n{ethernet}"), "connected")

    def test_wifi_profile_contains_encoded_ssid_and_derived_key(self):
        with tempfile.TemporaryDirectory() as directory, patch("network.PROFILE_DIR", Path(directory)):
            profile = network.write_profile("identifier", "Café", "secret123")
            self.assertIn("ssid=67;97;102;195;169;", profile.read_text())
            self.assertNotIn("secret123", profile.read_text())
            self.assertEqual(os.stat(profile).st_mode & 0o777, 0o600)

    def test_no_hotspot_until_saved_wifi_has_had_time_to_connect(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = self.make_network(directory)
            with (
                patch("network.connection_type", return_value="connecting"),
                patch("network.time.monotonic") as clock,
                patch.object(controller, "start_hotspot") as start,
            ):
                clock.return_value = controller.retry_at - 1
                controller.tick()
                start.assert_not_called()
                clock.return_value = controller.retry_at
                controller.tick()
                start.assert_called_once_with()

    def test_failed_join_restores_hotspot(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = self.make_network(directory)
            controller.mode = "hotspot"
            with (
                patch("network.time.monotonic", side_effect=[0, 3, 3]),
                patch.object(controller, "join", side_effect=subprocess.CalledProcessError(1, ["nmcli"])),
                patch.object(controller, "start_hotspot") as start,
            ):
                update = controller.request({"action": "join", "ssid": "Venue", "password": "secret123"})
                self.assertEqual(update["mode"], "connecting")
                controller.tick()
                start.assert_called_once()
                self.assertIn("Could not join", controller.error)

    def test_portal_shows_hotspot_password_on_the_tv_only(self):
        status = {"mode": "hotspot", "ssid": "<setup>", "password": "test-secret"}
        screen = portal.render(status, on_tv=True).decode()
        phone = portal.render(status, on_tv=False).decode()
        self.assertIn("&lt;setup&gt;", screen)
        self.assertIn("test-secret", screen)
        self.assertNotIn("test-secret", phone)
        self.assertIn("Retry saved Wi-Fi", phone)


if __name__ == "__main__":
    unittest.main()
