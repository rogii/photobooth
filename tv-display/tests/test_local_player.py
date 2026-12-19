# Copyright (C) 2026 Jonas Brehmer

from contextlib import contextmanager
from copy import deepcopy
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen

from local_player import LocalPlayer, asset_location


EVENT = {"id": "event", "date": "2026-12-01", "name": "Event", "live": False,
         "weight": 1, "live_seconds": 10, "logo": None, "qr": None}


def photo(number):
    return {"id": str(number), "event_id": "event", "position": number,
            "votes": 0, "image": f"/tv/photos/{number}?version=1&size=100", "tile": None}


def library(*photos):
    return {"display": "tv", "page": "<main>Local TV</main>", "events": [EVENT], "photos": list(photos),
            "settings": {"layout": "single", "grid_size": 1, "cycle_hours": 12, "favor_recent": False,
                         "slide_seconds": 5, "rotation_degrees": 0, "event_qr_corner": "off", "config_revision": 1}}


class LocalPlayerTests(unittest.TestCase):
    def setUp(self):
        reserve = patch("local_player.DISK_RESERVE", 0)
        reserve.start()
        self.addCleanup(reserve.stop)

    def test_sync_checks_gallery_twice_a_minute(self):
        with tempfile.TemporaryDirectory() as directory:
            player = self.player(Path(directory))
            player.gallery_connection = Mock()
            player.sync_once = Mock()
            player.stopped = Mock()
            player.stopped.is_set.side_effect = [False, True]
            with patch("local_player.time.monotonic", side_effect=[100, 103]):
                player.sync()
            player.sync_once.assert_called_once_with(player.gallery_connection.return_value, deadline=130)
            player.stopped.wait.assert_called_once_with(27)

    def test_playback_advances_without_gallery_and_sync_replaces_removed_media(self):
        manifest = library(photo(1), photo(2))
        denied = False

        @contextmanager
        def gallery(method, path, payload=None, *, connection=None):
            if denied:
                body, status, content_type = b"", 401, "application/json"
            elif path == "/tv/sync":
                body, status, content_type = json.dumps(manifest).encode(), 200, "application/json"
            else:
                body, status, content_type = b"jpeg-preview", 200, "image/jpeg"
            response = BytesIO(body)
            response.status = status
            response.headers = Message()
            response.headers["Content-Type"] = content_type
            yield response

        with tempfile.TemporaryDirectory() as directory:
            player = self.player(Path(directory))
            player.request = gallery
            self.assertFalse(player.ready)
            player.sync_once()
            first = player.state({})["photo_id"]
            player.online = False
            second = player.state({"current": first, "advance": True})
            self.assertNotEqual(first, second["photo_id"])
            self.assertIsNotNone(second["sync_delay_ms"])
            removed = photo(int(second["photo_id"]))["image"]
            manifest = library(photo(int(first)), photo(3))
            player.sync_once()
            self.assertFalse(player.file(asset_location(removed)).exists())
            self.assertFalse(player.state({"current": second["photo_id"]})["current_allowed"])
            self.assertEqual(player.state({"current": first, "advance": True})["photo_id"], "3")

            restored = self.player(Path(directory))
            self.assertTrue(restored.ready)
            self.assertIn(restored.state({})["photo_id"], {first, "3"})
            denied = True
            player.sync_once()
            self.assertFalse(player.ready)
            self.assertFalse((Path(directory) / "library.json").exists())

    def test_new_live_capture_interrupts_and_then_returns_to_regular_playback(self):
        manifest = deepcopy(library(photo(1), photo(2)))
        manifest["events"][0]["live"] = True
        with tempfile.TemporaryDirectory() as directory:
            player = self.player(Path(directory))
            self.load(player, manifest)
            regular = player.state({})
            self.assertFalse(regular["live"])
            manifest["photos"].insert(0, photo(3))
            self.load(player, manifest)
            live = player.state({"current": regular["photo_id"]})
            self.assertTrue(live["live"])
            self.assertEqual(live["photo_id"], "3")
            returned = player.state({"current": "3", "live": True, "advance": True})
            self.assertEqual(returned["photo_id"], regular["photo_id"])

    def test_cached_playback_keeps_its_version_when_gallery_is_unreachable(self):
        with tempfile.TemporaryDirectory() as directory, patch("local_player.RELEASE_LABEL", "1.0.1"):
            player = self.player(Path(directory))
            self.load(player, library(photo(1)))
            offer = {"sequence": 4, "label": "1.1.0"}
            player.update_offer = (offer, 100)
            player.online = True
            with patch("local_player.time.monotonic", return_value=101):
                self.assertEqual(player.state({})["release"], {"installed": "1.0.1", "available": offer})
                player.online = False
                self.assertEqual(player.state({})["release"], {"installed": "1.0.1", "available": None})
            player.online = True
            with patch("local_player.time.monotonic", return_value=121):
                self.assertIsNone(player.state({})["release"]["available"])

    def test_loopback_server_serves_the_cached_page_and_state(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(LocalPlayer, "sync"), patch.object(LocalPlayer, "report"):
            player = LocalPlayer(Mock(digest="digest"), Path(directory))
            try:
                self.load(player, library(photo(1)))
                with urlopen(player.url, timeout=3) as response:
                    self.assertIn(b"Local TV", response.read())
                request = Request(player.url + "tv/state", data=b"{}", headers={
                    "Origin": player.url.rstrip("/"), "Content-Type": "application/json",
                })
                with urlopen(request, timeout=3) as response:
                    state = json.load(response)
                self.assertEqual(state["photo_id"], "1")
                with urlopen(player.url.rstrip("/") + state["photo_url"], timeout=3) as response:
                    self.assertEqual(response.read(), b"preview")
                    self.assertEqual(response.headers["Cross-Origin-Resource-Policy"], "same-origin")
            finally:
                player.close()

    @staticmethod
    def player(directory):
        with patch("local_player.ThreadingHTTPServer", return_value=Mock(server_port=1)), patch("local_player.threading.Thread"):
            return LocalPlayer(Mock(digest="digest"), directory)

    @staticmethod
    def load(player, manifest):
        for item in manifest["photos"]:
            player.file(asset_location(item["image"])).write_bytes(b"preview")
        player.use_manifest(manifest)
