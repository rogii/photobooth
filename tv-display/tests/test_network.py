import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, call, patch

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

    def test_hotspot_uses_channel_six_and_wpa2_ccmp(self):
        with tempfile.TemporaryDirectory() as directory, patch("network.PROFILE_DIR", Path(directory)):
            hotspot = network.write_profile(network.HOTSPOT_ID, "TV Setup", "secret123", hotspot=True).read_text()
            client = network.write_profile("client", "Venue", "secret123").read_text()

        self.assertIn("mode=ap\nband=bg\nchannel=6\n", hotspot)
        self.assertIn("key-mgmt=wpa-psk\n", hotspot)
        self.assertIn("proto=rsn\npmf=1\npairwise=ccmp;\ngroup=ccmp;\n", hotspot)
        self.assertNotIn("channel=", client)
        self.assertNotIn("pmf=", client)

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

    def test_hotspot_retries_after_sixty_seconds(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("network.time.monotonic", return_value=100) as clock,
            patch("network.write_profile", return_value=Path("/tmp/profile")),
            patch("network.nmcli"),
            patch("network.connection_type", return_value="hotspot"),
        ):
            controller = self.make_network(directory)
            controller.start_hotspot()
            self.assertEqual(controller.hotspot_retry_at, 160)
            with patch.object(controller, "retry_from_hotspot") as retry:
                clock.return_value = 159
                controller.tick()
                retry.assert_not_called()
                clock.return_value = 160
                controller.tick()
                retry.assert_called_once_with()

    def test_saved_profiles_prefer_priority_and_exclude_other_adapters_and_hotspots(self):
        with patch("network.nmcli", side_effect=[
            Mock(stdout=f"lower:wifi:yes:0\n{network.HOTSPOT_ID}:wifi:no:0\n"
                        "wired:ethernet:yes:10\nhigh:wifi:yes:20\nother:wifi:yes:30\nap:wifi:yes:40\n"),
            Mock(stdout="\n\nno\nLower\n"),
            Mock(stdout="infrastructure\nwlan0\nyes\nHigher: hidden\n"),
            Mock(stdout="infrastructure\nwlan1\nno\nOther\n"),
            Mock(stdout="ap\nwlan0\nno\nThird-party hotspot\n"),
        ]):
            self.assertEqual(network.saved_wifi_profiles(), [
                (20, "high", "Higher: hidden", True),
                (0, "lower", "Lower", False),
            ])

    def test_failed_retry_restores_hotspot_and_tries_the_next_profile_on_schedule(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("network.time.monotonic", return_value=100) as clock,
            patch("network.saved_wifi_profiles", return_value=[(20, "first", "First", False), (0, "next", "Next", False)]),
            patch("network.connection_type", return_value="connecting"),
            patch("network.nmcli", side_effect=[
                Mock(stdout="First\nNext\n"), subprocess.CalledProcessError(1, ["nmcli"]),
                Mock(stdout="First\nNext\n"), Mock(),
            ]) as nmcli,
        ):
            controller = self.make_network(directory)
            controller.mode = "hotspot"
            with patch.object(controller, "start_hotspot", side_effect=lambda: setattr(controller, "mode", "hotspot")) as start:
                controller.retry_from_hotspot()
                start.assert_called_once_with()
                self.assertEqual(controller.hotspot_retry_at, 160)
                self.assertEqual(controller.mode, "hotspot")
                clock.return_value = 160
                controller.retry_from_hotspot()
                self.assertEqual(controller.mode, "connected")
                self.assertEqual(controller.retry_at, 200)
                self.assertFalse(controller.attempted_profiles)
            self.assertIn(call("connection", "up", "uuid", "first", "ifname", "wlan0", wait=15), nmcli.call_args_list)
            self.assertIn(call("connection", "up", "uuid", "next", "ifname", "wlan0", wait=15), nmcli.call_args_list)

    def test_retry_uses_saved_profile_when_hotspot_cannot_scan(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("network.saved_wifi_profiles", return_value=[(0, "saved", "Venue", False)]),
            patch("network.nmcli", side_effect=[subprocess.TimeoutExpired("nmcli", 8), Mock()]) as nmcli,
        ):
            controller = self.make_network(directory)
            controller.mode = "hotspot"
            controller.retry_from_hotspot()
            self.assertEqual(controller.mode, "connected")
            nmcli.assert_called_with("connection", "up", "uuid", "saved", "ifname", "wlan0", wait=15)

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
