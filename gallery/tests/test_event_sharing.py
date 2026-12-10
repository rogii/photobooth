import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from PIL import Image
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from werkzeug.security import generate_password_hash

@unittest.skipUnless(os.getenv("GALLERY_TEST_DATABASE_URL"), "Requires a PostgreSQL test database")
class EventSharingTests(unittest.TestCase):
    def setUp(self):
        from app import create_app

        test_url = os.environ["GALLERY_TEST_DATABASE_URL"]
        schema = "share_test_" + uuid4().hex
        server = psycopg.connect(test_url, autocommit=True)
        self.addCleanup(server.close)
        server.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        self.addCleanup(server.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        gallery_url = make_conninfo(test_url, options=f"-c search_path={schema}")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        with patch.dict(os.environ, {
            "GALLERY_DATABASE_URL": gallery_url,
            "GALLERY_MEDIA_ROOT": temporary.name,
            "GALLERY_SECRET_KEY": "temporary-event-sharing-test-key",
            "GALLERY_SECURE_COOKIES": "0",
        }):
            self.app = create_app()
        self.app.testing = True
        migration = self.app.test_cli_runner().invoke(args=["init-db"])
        self.assertEqual(migration.exit_code, 0, migration.exception)
        self.connection = psycopg.connect(gallery_url, autocommit=True)
        self.addCleanup(self.connection.close)
        account_password = generate_password_hash("test-admin-password", method="pbkdf2:sha256:1")
        self.connection.execute(
            "INSERT INTO gallery_accounts (id, username, password_hash, role) VALUES (%s, 'testadmin', %s, 'admin')",
            (uuid4(), account_password),
        )
        self.event_id = uuid4()
        self.photo_id = uuid4()
        booth_id = uuid4()
        self.connection.execute("INSERT INTO events (id, name) VALUES (%s, 'Private event')", (self.event_id,))
        self.connection.execute(
            "INSERT INTO booths (id, name, token_hash) VALUES (%s, 'test-booth', %s)", (booth_id, bytes(32)),
        )
        self.connection.execute(
            "INSERT INTO event_booths (event_id, booth_id, booth_session_id) VALUES (%s, %s, 'test-session')",
            (self.event_id, booth_id),
        )
        self.connection.execute(
            """
            INSERT INTO photos (id, event_id, upload_key, booth_id, origin_event_id, origin_booth_session_id)
            VALUES (%s, %s, %s, %s, %s, 'test-session')
            """, (self.photo_id, self.event_id, uuid4(), booth_id, self.event_id),
        )
        photo_dir = Path(temporary.name) / str(self.photo_id)
        photo_dir.mkdir()
        Image.new("RGB", (4, 4)).save(photo_dir / "thumb.jpg")
        self.event_path = f"/events/{self.event_id}"
        self.admin_share = f"/admin/events/{self.event_id}/share"
        self.admin = self.app.test_client()
        self.assertEqual(self.admin.post("/admin", data={
            "csrf": self.csrf(self.admin), "username": "testadmin", "password": "test-admin-password",
        }).status_code, 302)
        self.guest = self.app.test_client()

    def csrf(self, client):
        with client.session_transaction() as browser_session:
            return browser_session.setdefault("csrf", "test-csrf")

    def share_action(self, action, **data):
        return self.admin.post(self.admin_share, data={"csrf": self.csrf(self.admin), "action": action, **data})

    def share_link(self):
        response = self.admin.get("/admin")
        link = re.search(rb'href="([^"]+/share#[0-9a-f]{64})"', response.data)
        self.assertIsNotNone(link)
        return urlsplit(link.group(1).decode())

    def share_id(self):
        return self.connection.execute("SELECT guest_share_id FROM events WHERE id = %s", (self.event_id,)).fetchone()[0]

    def redeem(self, link, client=None):
        client = client or self.guest
        return client.post(link.path, data={"csrf": self.csrf(client), "token": link.fragment})

    def test_signed_in_admin_can_browse_public_events_without_management_controls(self):
        self.connection.execute("UPDATE events SET is_public = true WHERE id = %s", (self.event_id,))
        home = self.admin.get("/").data
        self.assertIn(b"Administration", home)
        self.assertIn(self.event_path.encode(), home)
        self.assertNotIn(b"/admin/booths", home)
        public = self.admin.get(self.event_path).data
        self.assertIn(str(self.photo_id).encode(), public)
        self.assertNotIn(b"Move to Deleted", public)

        capture_path = f"/admin/events/{self.event_id}/captures"
        self.assertIn(capture_path.encode(), self.admin.get("/admin").data)
        self.assertIn(b"Move to Deleted", self.admin.get(capture_path).data)
        self.assertEqual(self.guest.get(capture_path).status_code, 403)

    def test_report_review_has_its_own_page_and_archive(self):
        self.connection.execute(
            "INSERT INTO capture_feedback (photo_id, session_hash, kind, reason) VALUES (%s, %s, 'report', %s)",
            (self.photo_id, bytes(32), "Test moderation reason"),
        )
        report_path = "/admin/reports"
        archive_path = f"{report_path}?reports=archive"
        reason = b"Test moderation reason"
        self.assertNotIn(reason, self.admin.get("/admin").data)
        self.assertIn(reason, self.admin.get(report_path).data)
        self.assertTrue(self.guest.get(report_path).location.endswith("/admin"))
        self.assertTrue(self.admin.get("/admin?reports=archive").location.endswith(archive_path))

        review_path = f"/admin{self.event_path}/photos/{self.photo_id}/review"
        response = self.admin.post(review_path, data={"csrf": self.csrf(self.admin), "action": "keep"})
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.location.endswith(report_path))
        self.assertNotIn(reason, self.admin.get(report_path).data)
        self.assertIn(reason, self.admin.get(archive_path).data)

    def test_upvotes_count_once_per_browser_without_a_total_limit(self):
        self.connection.execute("UPDATE events SET is_public = true WHERE id = %s", (self.event_id,))
        path = f"{self.event_path}/photos/{self.photo_id}/feedback"

        for expected_votes in range(1, 11):
            with self.app.test_client() as guest:
                self.assertEqual(guest.get(path).json, {
                    "upvotes": expected_votes - 1, "upvoted": False, "reported": False,
                })
                vote = {"csrf": self.csrf(guest), "kind": "upvote"}
                self.assertEqual(guest.post(path, data=vote).json, {"upvotes": expected_votes})
                self.assertEqual(guest.post(path, data=vote).json, {"upvotes": expected_votes})
                self.assertEqual(guest.get(path).json, {
                    "upvotes": expected_votes, "upvoted": True, "reported": False,
                })

    def test_passwordless_link_and_existing_guest_are_revoked(self):
        photo_path = f"{self.event_path}/photos/{self.photo_id}/thumb"
        playlist_path = f"{self.event_path}/slideshow/photos"
        self.assertEqual(self.guest.get(self.event_path).status_code, 404)
        self.assertEqual(self.share_action("create").status_code, 303)
        link = self.share_link()
        first_share_id = self.share_id()
        self.assertEqual(self.share_action("create").status_code, 303)
        self.assertEqual(self.share_link(), link)
        with self.admin.get(self.admin_share + "/qr.png") as qr:
            self.assertEqual(qr.content_type, "image/png")
            self.assertTrue(qr.data.startswith(b"\x89PNG"))
            self.assertIn("no-store", qr.headers["Cache-Control"])
        self.assertEqual(self.guest.get(self.admin_share + "/qr.png").status_code, 403)
        self.assertEqual(self.guest.get(photo_path).status_code, 404)
        self.assertIn(b"event-share.js", self.guest.get(link.path).data)
        response = self.redeem(link)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.location, self.event_path)
        self.assertEqual(self.guest.get(self.event_path).status_code, 200)
        with self.guest.get(photo_path) as photo:
            self.assertEqual(photo.status_code, 200)
            self.assertIn("no-store", photo.headers["Cache-Control"])
        self.assertEqual(self.guest.get(playlist_path).status_code, 200)

        self.assertEqual(self.share_action("revoke", share_id=first_share_id).status_code, 303)
        for path in (self.event_path, photo_path, playlist_path, link.path):
            self.assertEqual(self.guest.get(path).status_code, 404)
        self.assertEqual(self.share_action("create").status_code, 303)
        self.assertEqual(self.share_action("revoke", share_id=first_share_id).status_code, 303)
        self.assertEqual(self.redeem(link).status_code, 404)
        self.assertEqual(self.guest.get(self.event_path).status_code, 404)
        self.assertEqual(self.redeem(self.share_link()).status_code, 303)

    def test_switching_to_a_qr_code_replaces_existing_password_access(self):
        password = "old-guest-password"
        self.connection.execute(
            "UPDATE events SET guest_password_hash = %s, is_link_shared = true WHERE id = %s",
            (generate_password_hash(password, method="pbkdf2:sha256:1"), self.event_id),
        )
        self.assertEqual(self.guest.post(self.event_path, data={
            "csrf": self.csrf(self.guest), "password": password,
        }).status_code, 302)
        self.assertEqual(self.guest.get(self.event_path).status_code, 200)
        self.assertEqual(self.share_action("create").status_code, 303)
        self.assertEqual(self.guest.get(self.event_path).status_code, 404)
        self.assertEqual(self.redeem(self.share_link()).status_code, 303)

    def test_public_visibility_retires_the_qr_code(self):
        self.assertEqual(self.share_action("create").status_code, 303)
        link = self.share_link()
        self.assertEqual(self.redeem(link).status_code, 303)
        for visibility in ("public", "private"):
            self.assertEqual(self.admin.post(f"/admin/events/{self.event_id}/edit", data={
                "csrf": self.csrf(self.admin), "name": "Private event", "visibility": visibility,
            }).status_code, 302)
            self.assertIsNone(self.share_id())
        self.assertEqual(self.redeem(link).status_code, 404)
        self.assertEqual(self.guest.get(self.event_path).status_code, 404)
