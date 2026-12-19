# Copyright (C) 2026 Jonas Brehmer

import errno
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import app
from gallery_media import capture_receipt


class CapturePersistenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_failed_flush_preserves_existing_queue_record(self):
        job = self.root / "job.json"
        job.write_bytes(b"old record")

        with patch("app.os.fsync", side_effect=OSError(errno.EIO, "Write failed")):
            with self.assertRaises(OSError):
                app.PhotoboothService.write_gallery_file(job, b"new record")

        self.assertEqual(job.read_bytes(), b"old record")
        self.assertEqual(list(self.root.iterdir()), [job])

    def test_media_and_receipt_are_synced_before_queue_publication(self):
        sessions = self.root / "sessions"
        queue = self.root / "upload-queue"
        photo = self.root / "event" / "capture.jpg"
        overlay = photo.parent / "overlay" / "capture_overlay.jpg"
        receipt = capture_receipt(sessions, "session", photo.name)
        job = queue / "session-capture.jpg.json"
        for path in (photo, overlay):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"JPEG data")
        service = app.PhotoboothService.__new__(app.PhotoboothService)
        service.upload_wakeup = threading.Event()
        synced = []
        sync_path = app.sync_path

        def record_sync(path):
            sync_path(path)
            synced.append(path)
            if path != queue:
                self.assertFalse(job.exists())
                return
            self.assertTrue(job.is_file())
            self.assertEqual(job.read_bytes(), receipt.read_bytes())
            self.assertFalse(service.upload_wakeup.is_set())

        with (
            patch.multiple(app, DATA=self.root, SESSIONS=sessions, UPLOAD_QUEUE=queue),
            patch("app.sync_path", side_effect=record_sync),
        ):
            service.queue_gallery_capture(photo, {"id": "session", "name": "Event"}, "2026-12-11T15:00:00+00:00")

        self.assertEqual(synced, [
            photo, overlay, overlay.parent, photo.parent, receipt.parent,
            receipt.parent.parent, sessions, self.root, queue,
        ])
        self.assertEqual(json.loads(job.read_bytes())["file"], str(photo))
        self.assertTrue(service.upload_wakeup.is_set())

    def test_shared_overlay_rebuilds_an_old_booth_photo_wall(self):
        root = self.root.resolve()
        sessions = root / "sessions"
        booth_session = sessions / "session"
        event = root / "Event"
        composite = event / "overlay" / "capture_overlay.jpg"
        original = event / "capture.jpg"
        artwork = root / "shared.png"
        booth_session.mkdir(parents=True)
        composite.parent.mkdir(parents=True)
        Image.new("RGB", (20, 20), "white").save(original)
        Image.new("RGB", (20, 20), "black").save(composite)
        Image.new("RGBA", (20, 20), "red").save(artwork)
        original_bytes, previous_bytes = original.read_bytes(), composite.read_bytes()
        (booth_session / "session.json").write_text(json.dumps({"id": "session", "name": "Event"}))

        service = app.PhotoboothService.__new__(app.PhotoboothService)
        service.session = {"id": "session", "name": "Event"}
        service.locked_session = None
        service.recent_photo = None
        service.config = {}
        service.busy = False
        service.state_lock = threading.RLock()
        service.stop_event = threading.Event()
        service.photo_wall_revision = 0
        with (
            patch.multiple(app, DATA=root, SESSIONS=sessions, LAST_SESSION=root / "last-session.json"),
            patch.object(service, "overlay_for_reapply", return_value=(artwork, False)),
        ):
            previous_url = service.photo_wall()[0]["url"]
            service.reapply_session_overlay(service.session)
            self.assertNotEqual(service.photo_wall()[0]["url"], previous_url)
            service.reapply_session_overlay(service.session)
        self.assertEqual(service.photo_wall_revision, 1)
        self.assertEqual(original.read_bytes(), original_bytes)
        self.assertEqual(composite.with_stem("capture_overlay_old1").read_bytes(), previous_bytes)
        self.assertFalse(composite.with_stem("capture_overlay_old2").exists())
        with Image.open(composite) as image:
            red, green, blue = image.getpixel((10, 10))
            self.assertGreater(red, 230)
            self.assertLess(max(green, blue), 20)
