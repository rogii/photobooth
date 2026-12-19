# Copyright (C) 2026 Jonas Brehmer

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, call, patch
from urllib.parse import urlsplit

from telemetry import Reporter, SYSTEMCTL, persistent_token


class ReporterLinkTests(unittest.TestCase):
    def test_device_token_is_persistent_and_scoped_to_its_gallery(self):
        with tempfile.TemporaryDirectory() as directory, patch("telemetry.Path.home", return_value=Path(directory)):
            token = persistent_token("https://gallery.example/tv")
            self.assertEqual(persistent_token("https://gallery.example/tv"), token)
            self.assertNotEqual(persistent_token("https://other.example/tv"), token)

    def test_cog_links_only_with_a_valid_cookie_for_its_gallery(self):
        with tempfile.TemporaryDirectory() as directory:
            reporter = Reporter.__new__(Reporter)
            reporter.cog_profile = Path(directory)
            reporter.origin = urlsplit("https://gallery.example/tv")
            reporter.digest = "a" * 64
            reporter.stopped = Mock()
            reporter.stopped.is_set.return_value = False
            reporter.request = Mock()
            with closing(sqlite3.connect(reporter.cog_profile / "cookies.sqlite")) as db, db:
                db.execute("CREATE TABLE moz_cookies (name, value, host, path, isSecure, expiry)")
                db.executemany("INSERT INTO moz_cookies VALUES ('photobooth_tv_device', ?, ?, '/tv', ?, ?)", [
                    ("unrelated", "other.example", 1, 2000),
                    ("expired", "gallery.example", 1, 900),
                    ("insecure", "gallery.example", 0, 2000),
                    ("paired", "gallery.example", 1, 2000),
                ])
            with patch("telemetry.time.time", return_value=1000):
                reporter.link_cog()
            reporter.request.assert_called_once_with("/tv/device-link", {"device": reporter.digest}, cookie="paired")


class PowerTests(unittest.TestCase):
    def test_device_uses_the_two_narrow_sudo_permissions_and_runs_the_requested_action(self):
        reporter = Reporter.__new__(Reporter)
        reporter.stopped = Mock()
        reporter.stopped.is_set.return_value = False
        reporter.request = Mock(return_value={"command": {
            "action": "restart", "id": "09c76a7b-5943-4f2c-9df5-c3dd892fd663",
        }})
        with patch("telemetry.command", return_value="") as run:
            reporter.run_power()
        self.assertTrue(reporter.power_controls)
        self.assertEqual(run.call_args_list, [
            call("sudo", "-n", "-l", *SYSTEMCTL, "poweroff"),
            call("sudo", "-n", "-l", *SYSTEMCTL, "reboot"),
            call("sudo", "-n", *SYSTEMCTL, "reboot"),
        ])

    def test_device_does_not_poll_for_power_without_permission(self):
        reporter = Reporter.__new__(Reporter)
        reporter.request = Mock()
        with patch("telemetry.command", return_value=None):
            reporter.run_power()
        self.assertFalse(reporter.power_controls)
        reporter.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
