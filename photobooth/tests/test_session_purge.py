# Copyright (C) 2026 Jonas Brehmer

import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import app
from gallery_media import sync_gallery_session_purges


class SessionPurgeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        paths = {
            "DATA": root, "SESSIONS": root / "sessions", "UPLOAD_QUEUE": root / "upload-queue",
            "CAPTURE_PURGES": root / ".capture-purges", "GALLERY_BRANDING": root / ".gallery-branding",
            "LAST_SESSION": root / "last-session.json", "LOCKED_SESSION": root / "locked-session.json",
            "DISPLAY_FILE": root / "latest-display.jpg", "NEXT_DISPLAY_FILE": root / "latest-display-next.jpg",
        }
        patcher = patch.multiple(app, **paths)
        patcher.start()
        self.addCleanup(patcher.stop)
        app.SESSIONS.mkdir()
        app.UPLOAD_QUEUE.mkdir()
        self.event_id = str(uuid4())
        self.target = ("https://gallery.example/api/uploads", "booth-key")
        self.api = "https://gallery.example/api/booth"
        self.service = app.PhotoboothService.__new__(app.PhotoboothService)
        service = self.service
        service.state_lock = threading.Lock()
        service.stop_event = threading.Event()
        service.gallery_status_wakeup = threading.Event()
        service.gallery_environment = "production"
        service.config = {"upload_url": self.target[0], "upload_token": self.target[1]}
        service.footer_logo_dir = root / "footer-logos"
        service.busy = False
        service.session = service.last_session = service.locked_session = None
        service.recent_photo_session_id = None
        service.photo_wall_revision = 0
        service.recovery = Mock()
        service.gallery_request = Mock(return_value={
            "purges": [{"event_id": self.event_id, "session_id": "selected"}],
        })
        self.ack = f"{self.api}/session-purges/{self.event_id}"

    def make_session(self, session_id, event_id):
        photo_dir = f"photos-{session_id}"
        metadata = {"id": session_id, "photo_dir": photo_dir, "gallery_event_id": event_id}
        folder = app.SESSIONS / session_id
        folder.mkdir()
        (folder / "session.json").write_text(json.dumps(metadata))
        (app.DATA / photo_dir).mkdir()
        (app.DATA / photo_dir / "unsynced.jpg").write_bytes(b"capture")
        job = app.UPLOAD_QUEUE / f"{session_id}.json"
        job.write_text(json.dumps({"session_id": session_id}))
        return job

    def sync(self):
        sync_gallery_session_purges(self.service, self.api, self.target)

    def test_disconnect_after_cleanup_can_retry_and_acknowledge(self):
        job = self.make_session("selected", self.event_id)
        other_job = self.make_session("other", str(uuid4()))
        selected = {"id": "selected"}
        self.service.session = self.service.last_session = self.service.locked_session = selected
        self.service.recent_photo_session_id = "selected"
        for path in (app.LAST_SESSION, app.LOCKED_SESSION, app.DISPLAY_FILE):
            path.touch()

        def request(url, _token, **_kwargs):
            if url == self.ack:
                raise OSError("Connection lost")
            return {"purges": [{"event_id": self.event_id, "session_id": "selected"}]}

        self.service.gallery_request.side_effect = request
        with self.assertRaises(OSError):
            self.sync()
        self.assertFalse((app.SESSIONS / "selected").exists())
        self.assertFalse((app.DATA / "photos-selected").exists())
        self.assertFalse(job.exists())
        self.assertFalse(app.DISPLAY_FILE.exists())
        self.assertFalse(app.LOCKED_SESSION.exists())
        self.assertIsNone(self.service.session)
        self.assertTrue(other_job.exists())
        self.assertTrue((app.DATA / "photos-other" / "unsynced.jpg").exists())
        self.service.gallery_request.side_effect = None
        self.sync()
        self.service.gallery_request.assert_called_with(self.ack, self.target[1], payload={})

    def test_no_acknowledgment_while_busy_or_for_a_different_event(self):
        job = self.make_session("selected", str(uuid4()))
        self.service.busy = True
        self.sync()
        self.service.busy = False
        self.sync()
        self.assertTrue(job.exists())
        self.assertTrue((app.DATA / "photos-selected" / "unsynced.jpg").exists())
        self.assertEqual(self.service.gallery_request.call_count, 2)
        self.assertTrue(all(call.args[0] == f"{self.api}/session-purges"
                            for call in self.service.gallery_request.call_args_list))

    def test_media_error_keeps_request_pending(self):
        job = self.make_session("selected", self.event_id)
        with patch("app.shutil.rmtree", side_effect=PermissionError("Could not remove media")):
            self.sync()
        self.assertTrue(job.exists())
        self.assertTrue((app.SESSIONS / "selected").exists())
        self.service.gallery_request.assert_called_once_with(f"{self.api}/session-purges", self.target[1])
