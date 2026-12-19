# Copyright (C) 2026 Jonas Brehmer

from datetime import date, datetime, timedelta, timezone
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from tv_rotation import advance_playback, draw

DISPLAY = {"id": 1, "cycle_hours": 12, "favor_recent": False, "config_revision": 1, "slide_seconds": 10}
PHOTO = {"id": 2, "event_id": 1, "votes": 0, "seen": True, "weight": 1, "event_date": date(2026, 12, 1)}
NEXT = {**PHOTO, "id": 3, "seen": False}
SEED = UUID(int=1)


class BufferTests(unittest.TestCase):
    def test_preview_predicts_the_draw_without_resetting_history(self):
        connection = Mock()
        now = datetime.now(timezone.utc)
        state = {"cycle_started_at": now - timedelta(hours=12), "last_regular_id": PHOTO["id"]}

        with patch("tv_rotation.candidates", side_effect=[[PHOTO, NEXT], [dict(PHOTO, seen=False), NEXT]]):
            preview = draw(connection, DISPLAY, state, now, seed=SEED, preview=True)
            connection.execute.assert_not_called()
            self.assertIsNotNone(state["cycle_started_at"])
            selected = draw(connection, DISPLAY, state, now, seed=SEED)

        self.assertEqual(preview["id"], selected["id"])
        self.assertIsNone(state["cycle_started_at"])
        connection.execute.assert_called_once()

    def test_preview_does_not_consume_history_until_the_new_offer_is_shown(self):
        connection = Mock()
        state = {
            "display_id": DISPLAY["id"], "revision": 1, "cycle_started_at": None,
            "last_regular_id": None, "offer_photo_id": PHOTO["id"], "offer_token": SEED,
            "offer_favorite": False, "live_event_id": None, "live_cursor": None,
            "live_photo_id": None, "live_acknowledged": False, "live_burst": 0,
            "regular_break": False, "buffer_seed": None, "buffer_photo_id": None, "live_pass_last_id": None,
        }
        connection.execute.return_value.fetchone.return_value = state
        photos = {PHOTO["id"]: PHOTO, NEXT["id"]: NEXT}
        with (
            patch("tv_rotation.current_live_source", return_value=None),
            patch("tv_rotation.eligible_photo", side_effect=lambda _c, _d, photo_id: photos.get(photo_id)),
            patch("tv_rotation.candidates", return_value=[PHOTO, NEXT]),
        ):
            playing = advance_playback(connection, DISPLAY, PHOTO["id"], SEED, False, False, False, buffering=True)
            self.assertEqual(playing["photo_id"], PHOTO["id"])
            self.assertEqual(playing["buffer_photo_id"], NEXT["id"])
            self.assertIsNone(playing["offer"])
            self.assertEqual(self.seen(connection), [PHOTO["id"]])

            advanced = advance_playback(connection, DISPLAY, PHOTO["id"], SEED, False, True, False, buffering=True)
            self.assertEqual(advanced["photo_id"], NEXT["id"])
            self.assertIsNotNone(advanced["offer"])
            self.assertEqual(self.seen(connection), [PHOTO["id"]])

            advance_playback(connection, DISPLAY, NEXT["id"], advanced["offer"], False, False, False, buffering=True)
            self.assertEqual(self.seen(connection), [PHOTO["id"], NEXT["id"]])

    def seen(self, connection):
        return [
            call.args[1][1] for call in connection.execute.call_args_list
            if "INSERT INTO tv_rotation_seen " in call.args[0]
        ]


class LiveRotationTests(unittest.TestCase):
    def test_deferral_waits_for_other_eligible_photos_across_weight_groups(self):
        favorite = {**PHOTO, "id": 4, "votes": 3}
        state = {
            "display_id": DISPLAY["id"], "cycle_started_at": None,
            "last_regular_id": PHOTO["id"], "live_pass_last_id": NEXT["id"],
        }
        records = [{"photo_id": NEXT["id"], "was_live": True}, {"photo_id": PHOTO["id"], "was_live": False}]
        connection = Mock()
        connection.execute.return_value = records
        with patch("tv_rotation.candidates", return_value=[PHOTO, NEXT, favorite]):
            selected = draw(connection, DISPLAY, state, datetime.now(timezone.utc), seed=SEED)
            self.assertEqual(selected["id"], favorite["id"])
            self.assertEqual(state["live_pass_last_id"], NEXT["id"])

            records.append({"photo_id": favorite["id"], "was_live": False})
            draw(connection, DISPLAY, state, datetime.now(timezone.utc), seed=SEED)
            self.assertIsNone(state["live_pass_last_id"])
            self.assertTrue(any("DELETE FROM tv_rotation_live_pass" in call.args[0]
                                for call in connection.execute.call_args_list))

    def test_a_single_live_photo_remains_playable(self):
        connection = Mock()
        connection.execute.return_value = [{"photo_id": NEXT["id"], "was_live": True}]
        state = {
            "display_id": DISPLAY["id"], "cycle_started_at": None,
            "last_regular_id": NEXT["id"], "live_pass_last_id": NEXT["id"],
        }
        with patch("tv_rotation.candidates", return_value=[NEXT]):
            selected = draw(connection, DISPLAY, state, datetime.now(timezone.utc))
        self.assertEqual(selected["id"], NEXT["id"])
        self.assertIsNone(state["live_pass_last_id"])


if __name__ == "__main__":
    unittest.main()
