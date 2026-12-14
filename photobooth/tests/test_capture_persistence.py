import errno
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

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
