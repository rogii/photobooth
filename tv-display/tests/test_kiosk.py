# Copyright (C) 2026 Jonas Brehmer

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import kiosk


class KioskTests(unittest.TestCase):
    def test_gallery_url_accepts_https_origin_or_player_route(self):
        self.assertEqual(
            kiosk.gallery_urls("https://gallery.example:8443/tv/"),
            ("https://gallery.example:8443/tv", "https://gallery.example:8443/healthz"),
        )
        self.assertEqual(
            kiosk.gallery_urls("https://gallery.example/"),
            ("https://gallery.example/tv", "https://gallery.example/healthz"),
        )
        for value in (
            "http://gallery.example/tv",
            "https://gallery.example/gallery/tv",
            "https://user:password@gallery.example/tv",
            "https://gallery.example:70000/tv",
            "https://gallery.example/tv?token=abc",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                kiosk.gallery_urls(value)

    def test_health_probe_checks_gallery_response(self):
        health = "https://gallery.example/healthz"
        with patch("kiosk.urlopen") as open_url:
            response = open_url.return_value.__enter__.return_value
            response.status = 200
            response.url = health
            response.read.return_value = b'{"status": "ok"}'
            self.assertTrue(kiosk.gallery_ready(health))
            response.url = "https://wifi.example/login"
            self.assertFalse(kiosk.gallery_ready(health))
            response.url = health
            response.read.return_value = b"<html>Network login</html>"
            self.assertFalse(kiosk.gallery_ready(health))

    def test_watch_reopens_after_a_sustained_gallery_outage(self):
        process = MagicMock()
        timeout = subprocess.TimeoutExpired("chromium", kiosk.PROBE_INTERVAL)
        process.wait.side_effect = [timeout] * 5
        urls = kiosk.gallery_urls("https://gallery.example/tv")
        with (
            patch("kiosk.read_gallery_urls", return_value=urls),
            patch("kiosk.gallery_ready", side_effect=[True, False, False, True]) as ready,
            patch("kiosk.fetch_json", return_value={"mode": "connected"}),
            patch("kiosk.time.monotonic", side_effect=[0, 5, 30, 60, 90]),
        ):
            kiosk.watch_browser(process, urls, local=False)
        self.assertEqual(ready.call_count, 4)
        process.terminate.assert_not_called()

    def test_watch_keeps_the_browser_open_across_brief_gallery_outages(self):
        process = MagicMock()
        timeout = subprocess.TimeoutExpired("chromium", kiosk.PROBE_INTERVAL)
        process.wait.side_effect = [timeout] * 4 + [0]
        urls = kiosk.gallery_urls("https://gallery.example/tv")
        with (
            patch("kiosk.read_gallery_urls", return_value=urls),
            patch("kiosk.gallery_ready", side_effect=[False, True, False, True]),
            patch("kiosk.fetch_json", return_value={"mode": "connected"}),
            patch("kiosk.time.monotonic", side_effect=[0, 30, 60, 90]),
        ):
            kiosk.watch_browser(process, urls, local=False)
        self.assertEqual(process.wait.call_count, 5)

    def test_watch_opens_local_setup_as_soon_as_the_hotspot_is_active(self):
        process = MagicMock()
        timeout = subprocess.TimeoutExpired("chromium", kiosk.PROBE_INTERVAL)
        process.wait.side_effect = [timeout]
        urls = kiosk.gallery_urls("https://gallery.example/tv")
        with (
            patch("kiosk.read_gallery_urls", return_value=urls),
            patch("kiosk.gallery_ready", return_value=False),
            patch("kiosk.fetch_json", return_value={"mode": "hotspot"}),
        ):
            kiosk.watch_browser(process, urls, local=False)
        process.wait.assert_called_once()

    def test_watch_returns_when_chromium_exits(self):
        process = MagicMock()
        process.wait.return_value = 1
        with patch("kiosk.gallery_ready") as ready:
            kiosk.watch_browser(process, kiosk.gallery_urls("https://gallery.example"), local=False)
        ready.assert_not_called()

    def test_watch_switches_between_playback_and_update_page(self):
        for updating in (False, True):
            with self.subTest(updating=updating):
                process = MagicMock()
                process.wait.side_effect = subprocess.TimeoutExpired("chromium", kiosk.PROBE_INTERVAL)
                progress = {} if updating else {"phase": "downloading"}
                with patch("kiosk.update_progress", return_value=progress):
                    self.assertTrue(kiosk.watch_browser(process, None, local=False, cached=True, updating=updating))

    def test_entering_progress_keeps_the_health_heartbeat(self):
        profile = Path("/tmp/photobooth-tv-test")
        with (
            patch("kiosk.read_gallery_urls", return_value=None),
            patch("kiosk.fetch_json", return_value={"mode": "connected"}),
            patch("kiosk.update_progress", side_effect=[{}, {"phase": "downloading"}]),
            patch("kiosk.subprocess.Popen") as launch,
            patch("kiosk.watch_browser", side_effect=[True, KeyboardInterrupt]),
            patch("kiosk.close_browser"),
            patch("kiosk.update_local_health") as health,
            self.assertRaises(KeyboardInterrupt),
        ):
            def open_browser(args):
                health.assert_not_called()
                return MagicMock()

            launch.side_effect = open_browser
            kiosk.run_kiosk("/usr/bin/chromium", profile)

        self.assertEqual(launch.call_args.args[0][-1], kiosk.LOCAL_URL + "software-update")

    def test_cold_boot_shows_setup_and_reuses_the_profile_in_gallery(self):
        player = "https://gallery.example/tv"
        profile = Path("/var/lib/photobooth-tv/.local/share/photobooth-tv/chromium")
        with (
            patch("kiosk.read_gallery_urls", side_effect=[None, kiosk.gallery_urls(player)]),
            patch("kiosk.gallery_ready", return_value=True) as ready,
            patch("kiosk.fetch_json", return_value={"mode": "hotspot"}),
            patch("kiosk.time.sleep") as sleep,
            patch("kiosk.subprocess.Popen") as launch,
            patch("kiosk.watch_browser", side_effect=[None, KeyboardInterrupt]),
            patch("kiosk.close_browser") as close,
            patch("kiosk.Reporter", return_value=MagicMock(digest="digest")) as report,
            patch("kiosk.LocalPlayer", return_value=MagicMock(ready=False)),
            self.assertRaises(KeyboardInterrupt),
        ):
            kiosk.run_kiosk("/usr/bin/chromium", profile)

        ready.assert_called_once_with("https://gallery.example/healthz")
        self.assertEqual(launch.call_count, 2)
        launch_args = launch.call_args.args[0]
        self.assertIn(f"--user-data-dir={profile}", launch_args)
        self.assertIn("--password-store=basic", launch_args)
        self.assertIn("--kiosk", launch_args)
        report.assert_called_once_with(player, cog_profile=None)
        report.return_value.close.assert_called_once()
        self.assertEqual(launch_args[-1], report.return_value.player_url)
        self.assertEqual(launch.call_args_list[0].args[0], [*launch_args[:-1], kiosk.LOCAL_URL])
        self.assertEqual(close.call_count, 2)
        sleep.assert_called_once_with(kiosk.RESTART_DELAY)

    def test_cog_launch_uses_wayland_and_persists_pairing_cookies(self):
        profile = Path("/var/lib/photobooth-tv/.local/share/photobooth-tv/cog")
        player = "https://gallery.example/tv"
        self.assertEqual(
            kiosk.browser_command("/usr/bin/cog", player, profile),
            [
                "/usr/bin/cog",
                "--platform=wl",
                "--webprocess-failure=exit",
                f"--cookie-jar=sqlite:{profile / 'cookies.sqlite'}",
                player,
            ],
        )

    def test_cog_waits_for_hdmi_before_loading_the_player(self):
        profile = Path("/unused")
        urls = kiosk.gallery_urls("https://gallery.example")
        with (
            patch("kiosk.hdmi_available", side_effect=[False, False, True]),
            patch("kiosk.time.sleep") as sleep,
            patch("kiosk.read_gallery_urls", side_effect=[urls, urls, KeyboardInterrupt]),
            patch("kiosk.Reporter", return_value=MagicMock(digest="digest")) as report,
            patch("kiosk.LocalPlayer"),
            patch("kiosk.subprocess.Popen") as launch,
            self.assertRaises(KeyboardInterrupt),
        ):
            kiosk.run_kiosk("/usr/bin/cog", profile)
        report.assert_called_once_with(urls[0], cog_profile=profile)
        report.return_value.close.assert_called_once()
        self.assertEqual(sleep.call_count, 2)
        launch.assert_not_called()

    def test_hdmi_status_allows_connected_or_unknown_outputs(self):
        with tempfile.TemporaryDirectory() as directory, patch("telemetry.DRM_DEVICES", Path(directory)):
            self.assertTrue(kiosk.hdmi_available())
            output = Path(directory) / "card0-HDMI-A-1"
            output.mkdir()
            status = output / "status"
            status.write_text("disconnected\n")
            self.assertFalse(kiosk.hdmi_available())
            status.write_text("connected\n")
            self.assertTrue(kiosk.hdmi_available())

    def test_watch_reopens_when_gallery_is_saved_from_setup(self):
        process = MagicMock()
        process.wait.side_effect = subprocess.TimeoutExpired("chromium", kiosk.PROBE_INTERVAL)
        with (
            patch("kiosk.read_gallery_urls", return_value=kiosk.gallery_urls("https://gallery.example")),
            patch("kiosk.gallery_ready") as ready,
        ):
            kiosk.watch_browser(process, None, local=True)
        process.wait.assert_called_once()
        ready.assert_not_called()

    def test_cached_playback_does_not_probe_gallery(self):
        process = MagicMock()
        timeout = subprocess.TimeoutExpired("chromium", kiosk.PROBE_INTERVAL)
        process.wait.side_effect = [timeout, 0]
        urls = kiosk.gallery_urls("https://gallery.example")
        with patch("kiosk.read_gallery_urls", return_value=urls), patch("kiosk.gallery_ready") as ready:
            kiosk.watch_browser(process, urls, local=False, player=MagicMock(ready=True), cached=True)
        ready.assert_not_called()
        self.assertEqual(process.wait.call_count, 2)

    def test_shutdown_allows_chromium_to_flush_its_profile(self):
        process = MagicMock()
        process.poll.return_value = None
        kiosk.close_browser(process)
        process.terminate.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=8)
        process.kill.assert_not_called()


if __name__ == "__main__":
    unittest.main()
