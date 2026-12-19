# Copyright (C) 2026 Jonas Brehmer

import threading
import unittest
from unittest.mock import Mock, call, patch

from wifi import HOTSPOT_UUID, Wifi, configure_hotspot


class HotspotProfileTests(unittest.TestCase):
    @patch("wifi.nmcli")
    def test_installer_updates_saved_hotspot_without_activating_it(self, nmcli):
        nmcli.return_value = f"office\n{HOTSPOT_UUID}"

        configure_hotspot()

        self.assertEqual(nmcli.call_args_list, [
            call("-g", "UUID", "connection", "show"),
            call(
                "connection", "modify", "uuid", HOTSPOT_UUID,
                "wifi.band", "bg", "wifi.channel", "6",
                "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.proto", "rsn",
                "wifi-sec.pmf", "disable", "wifi-sec.pairwise", "ccmp", "wifi-sec.group", "ccmp",
            ),
        ])

    @patch("wifi.nmcli", return_value="office")
    def test_installer_leaves_other_connections_alone(self, nmcli):
        configure_hotspot()

        nmcli.assert_called_once_with("-g", "UUID", "connection", "show")

    @patch("wifi.nmcli", return_value="office")
    def test_start_creates_compatible_hotspot_before_activating_it(self, nmcli):
        Wifi(threading.Event()).start_hotspot("wlan0")

        create = nmcli.call_args_list[1].args
        self.assertEqual(create[:6], ("connection", "add", "type", "wifi", "ifname", "wlan0"))
        settings = dict(zip(create[6::2], create[7::2]))
        self.assertEqual(settings["connection.uuid"], HOTSPOT_UUID)
        self.assertEqual(settings["wifi.channel"], "6")
        self.assertEqual(settings["wifi-sec.proto"], "rsn")
        self.assertEqual(settings["wifi-sec.pmf"], "disable")
        self.assertEqual(settings["wifi-sec.pairwise"], "ccmp")
        self.assertEqual(settings["wifi-sec.group"], "ccmp")
        nmcli.assert_called_with("connection", "up", "uuid", HOTSPOT_UUID, "ifname", "wlan0", wait=20)


class WifiRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.clock = patch("wifi.time.monotonic", return_value=0).start()
        self.probe = patch("wifi.internet_reachable", return_value=False).start()
        self.nmcli = patch("wifi.nmcli").start()
        self.addCleanup(patch.stopall)
        self.wifi = Wifi(threading.Event())
        self.wifi.read_device = Mock()
        self.wifi.scan_networks = Mock(return_value=[{"ssid": "Office"}])
        self.wifi.start_hotspot = Mock()
        self.wifi.next_profile = Mock(side_effect=["office", "backup", "office", "office"])

    def check(self, now, active="", state=30):
        self.clock.return_value = now
        self.wifi.check_recovery("wlan0", active, state)

    def test_hotspot_restored_until_a_saved_network_has_internet(self):
        self.nmcli.side_effect = [RuntimeError("out of range"), RuntimeError("out of range"), "", ""]
        self.check(0)
        self.check(19)
        self.nmcli.assert_not_called()
        self.check(20)
        self.wifi.start_hotspot.assert_not_called()
        self.check(24)
        self.wifi.start_hotspot.assert_called_once_with("wlan0")
        self.check(83, HOTSPOT_UUID, 100)
        self.assertEqual(self.nmcli.call_count, 2)
        self.check(84, HOTSPOT_UUID, 100)
        self.assertEqual(self.wifi.start_hotspot.call_count, 2)
        self.probe.return_value = True
        self.check(144, HOTSPOT_UUID, 100)
        self.assertEqual(self.wifi.start_hotspot.call_count, 2)
        self.assertEqual(self.wifi.next_profile.call_args, call("wlan0", {"Office"}))
        self.assertEqual(self.wifi.reconnect_failures, 0)

    def test_transient_internet_failure_does_not_restart_wifi(self):
        self.probe.side_effect = [False, True]
        self.check(0, "office", 100)
        self.check(4, "office", 100)
        self.check(12, "office", 100)
        self.assertEqual(self.probe.call_count, 2)
        self.wifi.next_profile.assert_not_called()
        self.nmcli.assert_not_called()

    def test_sustained_internet_failure_reactivates_the_current_profile(self):
        self.probe.side_effect = [False, False, True]
        self.check(0, "office", 100)
        self.check(12, "office", 100)
        self.assertEqual(self.nmcli.call_args_list, [
            call("connection", "down", "uuid", "office"),
            call("connection", "up", "uuid", "office", "ifname", "wlan0", wait=15),
        ])
        self.wifi.start_hotspot.assert_not_called()

    def test_hotspot_scan_failure_still_tries_a_saved_profile(self):
        self.wifi.scan_networks.side_effect = RuntimeError("Scanning unavailable in AP mode")
        self.check(60, HOTSPOT_UUID, 100)
        self.wifi.next_profile.assert_called_once_with("wlan0", None)
        self.wifi.start_hotspot.assert_called_once_with("wlan0")

    def test_saved_profiles_filter_and_rotate(self):
        self.nmcli.side_effect = [
            f"{HOTSPOT_UUID}:802-11-wireless:no:100\n"
            "office:802-11-wireless:yes:20\nhidden:802-11-wireless:yes:10\n"
            "disabled:802-11-wireless:no:50\nother:802-11-wireless:yes:40\n"
            "ap:802-11-wireless:yes:30\naway:802-11-wireless:yes:100\n",
            "infrastructure\n\nno\nOffice: Wi-Fi",
            "infrastructure\nwlan0\nyes\nPrivate",
            "infrastructure\nwlan1\nno\nOffice: Wi-Fi",
            "ap\n\nno\nOffice: Wi-Fi",
            "infrastructure\n\nno\nAway",
        ] * 2
        self.assertEqual(Wifi.next_profile(self.wifi, "wlan0", {"Office: Wi-Fi"}), "office")
        self.wifi.attempted_profiles.add("office")
        self.assertEqual(Wifi.next_profile(self.wifi, "wlan0", {"Office: Wi-Fi"}), "hidden")
