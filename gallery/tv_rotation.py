# Copyright (C) 2026 Jonas Brehmer

"""Persistent weighted TV rotation and commit-ordered Live arrivals."""

import random
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone

PHOTO_ELIGIBLE = "NOT photo.booth_deleted AND photo.deleted_at IS NULL AND photo.hidden_at IS NULL AND photo.purged_at IS NULL"


def publish_upload(connection, event_id, photo_id):
    # This separate per-event row serializes publication after the image has been saved.
    connection.execute(
        """
        WITH head AS (
            INSERT INTO event_upload_heads (event_id, position) VALUES (%s, 1)
            ON CONFLICT (event_id) DO UPDATE SET position = event_upload_heads.position + 1
            RETURNING event_id, position
        )
        INSERT INTO event_upload_feed (event_id, position, photo_id)
        SELECT event_id, position, %s FROM head
        """, (event_id, photo_id),
    )


def upload_head(connection, event_id):
    row = connection.execute("SELECT position FROM event_upload_heads WHERE event_id = %s", (event_id,)).fetchone()
    return row["position"] if row else 0


def live_uploads(connection, event_id, after, through, *, limit):
    if not event_id:
        return []
    return connection.execute(
        f"""
        SELECT feed.position, photo.id FROM event_upload_feed AS feed JOIN photos AS photo ON photo.id = feed.photo_id
        WHERE feed.event_id = %s AND photo.event_id = feed.event_id
            AND feed.position > %s AND feed.position <= %s AND {PHOTO_ELIGIBLE}
        ORDER BY feed.position LIMIT %s
        """, (event_id, after, through, limit),
    ).fetchall()


def candidates(connection, display_id, *, grid=False):
    return connection.execute(
        f"""
        SELECT photo.id, photo.event_id, event.event_date, assignment.weight, feedback.votes,
            EXISTS (
                SELECT 1 FROM tv_rotation_seen AS seen
                WHERE seen.display_id = assignment.display_id AND seen.photo_id = photo.id
                    AND (%s OR seen.favorite = (feedback.votes > 0))
            ) AS seen
        FROM tv_assignments AS assignment JOIN events AS event ON event.id = assignment.event_id
        JOIN photos AS photo ON photo.event_id = assignment.event_id
        CROSS JOIN LATERAL (
            SELECT count(*) AS votes FROM capture_feedback WHERE photo_id = photo.id AND kind = 'upvote'
        ) AS feedback
        WHERE assignment.display_id = %s AND event.deleted_at IS NULL AND {PHOTO_ELIGIBLE}
        ORDER BY photo.id
        """, (grid, display_id),
    ).fetchall()


def event_weights(photos, newest, favor_recent):
    return {
        photo["event_id"]: float(photo["weight"]) * (
            max(0.10, 2 ** (-(newest - photo["event_date"]).days / 30)) if favor_recent else 1
        )
        for photo in photos
    }


def available_groups(photos):
    favorites = [photo for photo in photos if photo["votes"] > 0]
    others = [photo for photo in photos if photo["votes"] == 0]
    unseen_favorites = [photo for photo in favorites if not photo["seen"]]
    unseen_others = [photo for photo in others if not photo["seen"]]
    return favorites, others, unseen_favorites, unseen_others


def estimated_shares(photos, favor_recent):
    if not photos:
        return {}
    newest = max(photo["event_date"] for photo in photos)
    favorites, others, unseen_favorites, unseen_others = available_groups(photos)
    favorite_pool = unseen_favorites or favorites
    other_pool = unseen_others if favorites else (unseen_others or others)
    favorite_share = 0.9 if favorite_pool and other_pool else float(bool(favorite_pool))
    shares = defaultdict(float)
    for group, fraction in ((favorite_pool, favorite_share), (other_pool, 1 - favorite_share)):
        weights = event_weights(group, newest, favor_recent)
        total = sum(weights.values())
        for event_id, weight in weights.items():
            shares[event_id] += fraction * weight / total
    return shares


def live_pass_candidates(connection, state, photos, *, preview):
    last_live = state.get("live_pass_last_id")
    if not last_live:
        return None
    display_id = state["display_id"]
    visited = {row["photo_id"]: row["was_live"] for row in connection.execute(
        "SELECT photo_id, was_live FROM tv_rotation_live_pass WHERE display_id = %s", (display_id,),
    )}
    deferred = [photo for photo in photos if visited.get(photo["id"]) is True]
    if deferred:
        # A buffered preview predicts the draw after the regular slide finishes.
        completed_next = state["last_regular_id"] if preview else None
        remaining = [photo for photo in photos if photo["id"] not in visited and photo["id"] != completed_next]
        if remaining:
            return remaining
    if not preview:
        connection.execute("DELETE FROM tv_rotation_live_pass WHERE display_id = %s", (display_id,))
        state["live_pass_last_id"] = None
    if len(deferred) == len(photos) > 1:
        return [photo for photo in photos if photo["id"] != last_live]
    return None


def draw(connection, display, state, now, *, seed=None, preview=False, grid=False):
    display_id = display["id"]
    started = state["cycle_started_at"]
    reset_cycle = started and now >= started + timedelta(hours=float(display["cycle_hours"]))
    if reset_cycle and not preview:
        connection.execute("DELETE FROM tv_rotation_seen WHERE display_id = %s", (display_id,))
        state["cycle_started_at"] = None
    photos = candidates(connection, display_id, grid=True) if grid else candidates(connection, display_id)
    if not photos:
        return None
    pass_pool = live_pass_candidates(connection, state, photos, preview=preview)
    if pass_pool is not None:
        photos = pass_pool
    if grid:
        unseen = [photo for photo in photos if not photo["seen"]]
        if unseen:
            photos = unseen
        elif pass_pool is None:
            connection.execute("DELETE FROM tv_rotation_seen WHERE display_id = %s", (display_id,))
            photos = [dict(photo, seen=False) for photo in photos]
    if reset_cycle and preview:
        photos = [dict(photo, seen=False) for photo in photos]
    rng = random.Random(seed.int) if seed else random
    favorites, others, unseen_favorites, unseen_others = available_groups(photos)
    favorite_pool = unseen_favorites or favorites
    other_pool = unseen_others if favorites and pass_pool is None and not grid else (unseen_others or others)
    use_favorites = bool(favorite_pool) and (not other_pool or rng.random() < 0.9)
    pool = favorite_pool if use_favorites else other_pool
    if not preview and not grid and pass_pool is None and ((use_favorites and not unseen_favorites) or (not favorites and not unseen_others)):
        connection.execute(
            "DELETE FROM tv_rotation_seen WHERE display_id = %s AND favorite = %s", (display_id, use_favorites),
        )
    if len(pool) > 1:
        pool = [photo for photo in pool if photo["id"] != state["last_regular_id"]]
    newest = max(photo["event_date"] for photo in photos)
    weights = event_weights(pool, newest, display["favor_recent"])
    chosen_event = rng.choices(list(weights), weights=list(weights.values()))[0]
    event_pool = [photo for photo in pool if photo["event_id"] == chosen_event]
    if not use_favorites:
        return rng.choice(event_pool)
    highest = max(photo["votes"] for photo in favorites if photo["event_id"] == chosen_event)
    return rng.choices(event_pool, weights=[1 + 2 * photo["votes"] / highest for photo in event_pool])[0]


def eligible_photo(connection, display_id, photo_id):
    if photo_id is None:
        return None
    return connection.execute(
        f"""
        SELECT photo.id, photo.event_id FROM photos AS photo
        JOIN tv_assignments AS assignment ON assignment.event_id = photo.event_id
        JOIN events AS event ON event.id = photo.event_id
        WHERE assignment.display_id = %s AND photo.id = %s AND event.deleted_at IS NULL AND {PHOTO_ELIGIBLE}
        """, (display_id, photo_id),
    ).fetchone()


def visible_grid_ids(connection, display_id, photo_ids):
    if not photo_ids:
        return []
    eligible = {row["id"] for row in connection.execute(
        f"""
        SELECT photo.id FROM photos AS photo JOIN events AS event ON event.id = photo.event_id
        JOIN tv_assignments AS assignment ON assignment.event_id = event.id
        WHERE assignment.display_id = %s AND photo.id = ANY(%s) AND event.deleted_at IS NULL
            AND {PHOTO_ELIGIBLE}
            AND NOT EXISTS (
                SELECT 1 FROM tv_rotation_live_pass
                WHERE display_id = assignment.display_id AND photo_id = photo.id AND was_live
            )
        """, (display_id, photo_ids),
    )}
    return [photo_id for photo_id in photo_ids if photo_id in eligible]


def grid_companions(connection, display_id, anchor_id, count, live_pass):
    return [row["id"] for row in connection.execute(
        f"""
        SELECT photo.id FROM photos AS anchor
        JOIN photos AS photo ON photo.event_id = anchor.event_id
        WHERE anchor.id = %s AND photo.id <> anchor.id AND {PHOTO_ELIGIBLE}
            AND NOT EXISTS (
                SELECT 1 FROM tv_rotation_live_pass
                WHERE display_id = %s AND photo_id = photo.id AND (was_live OR %s)
            )
            AND (%s OR NOT EXISTS (
                SELECT 1 FROM tv_rotation_seen WHERE display_id = %s AND photo_id = photo.id
            ))
        ORDER BY md5(photo.id::text || anchor.id::text), photo.id
        LIMIT %s
        """, (anchor_id, display_id, live_pass, live_pass, display_id, count),
    )]


def small_grid_event(connection, anchor_id, limit):
    return connection.execute(
        f"""
        SELECT photo.id, photo.event_id FROM photos AS anchor JOIN photos AS photo ON photo.event_id = anchor.event_id
        WHERE anchor.id = %s AND {PHOTO_ELIGIBLE}
        ORDER BY photo.id LIMIT %s
        """, (anchor_id, limit + 1),
    ).fetchall()


def has_other_tv_events(connection, display_id, event_id):
    return connection.execute(
        f"""
        SELECT 1 FROM tv_assignments AS assignment JOIN events AS event ON event.id = assignment.event_id
        JOIN photos AS photo ON photo.event_id = event.id
        WHERE assignment.display_id = %s AND event.id <> %s AND event.deleted_at IS NULL AND {PHOTO_ELIGIBLE}
        LIMIT 1
        """, (display_id, event_id),
    ).fetchone() is not None

def current_live_source(connection, display_id):
    return connection.execute(
        """
        SELECT event.id, event.slideshow_live_seconds FROM tv_assignments AS assignment
        JOIN events AS event ON event.id = assignment.event_id
        WHERE assignment.display_id = %s AND assignment.is_live AND NOT event.is_historical
            AND event.uploads_closed_at IS NULL AND event.deleted_at IS NULL
        """, (display_id,),
    ).fetchone()


def offer_regular(state, photo_id, favorite):
    state.update(offer_photo_id=photo_id, offer_token=uuid.uuid4(), offer_favorite=favorite, offer_grid_ids=[])


def advance_playback(connection, display, current_id, offer_token, is_live, advance, reconnect, *,
                     legacy=False, buffering=False, grid_size=None, visible_tiles=()):
    display_id = display["id"]
    now = datetime.now(timezone.utc)
    connection.execute("INSERT INTO tv_rotation (display_id) VALUES (%s) ON CONFLICT DO NOTHING", (display_id,))
    state = connection.execute("SELECT * FROM tv_rotation WHERE display_id = %s FOR UPDATE", (display_id,)).fetchone()
    previous_state = state.copy()
    source = None if legacy else current_live_source(connection, display_id)
    live_event_id = source["id"] if source else None
    if reconnect or live_event_id != state["live_event_id"]:
        state.update(live_event_id=live_event_id, live_cursor=upload_head(connection, live_event_id),
                     live_photo_id=None, live_acknowledged=False, live_burst=0, regular_break=False,
                     buffer_seed=None, buffer_photo_id=None)
    if state["revision"] != display["config_revision"]:
        state["revision"] = display["config_revision"]
        state.update(buffer_seed=None, buffer_photo_id=None)
        state.update(offer_grid_ids=[], last_grid_ids=[])
        if not eligible_photo(connection, display_id, state["offer_photo_id"]):
            state.update(offer_photo_id=None, offer_token=None, offer_favorite=None)

    current = eligible_photo(connection, display_id, current_id)
    if is_live and (not current or current["event_id"] != live_event_id or current_id != state["live_photo_id"]):
        current = None
    if current and is_live and not state["live_acknowledged"]:
        if state["live_pass_last_id"] and not state["live_burst"]:
            connection.execute(
                "DELETE FROM tv_rotation_live_pass WHERE display_id = %s AND NOT was_live", (display_id,),
            )
        connection.execute(
            """
            INSERT INTO tv_rotation_live_pass (display_id, photo_id, was_live) VALUES (%s, %s, true)
            ON CONFLICT (display_id, photo_id) DO UPDATE SET was_live = true
            """, (display_id, current_id),
        )
        state["live_pass_last_id"] = current_id
        state.update(live_acknowledged=True, live_burst=state["live_burst"] + 1)
    acknowledges_offer = legacy or (offer_token is not None and offer_token == state["offer_token"])
    regular_tiles = []
    if current and not is_live and grid_size is not None:
        grid_ids = state.get("offer_grid_ids", []) if current_id == state["offer_photo_id"] else state.get("last_grid_ids", [])
        regular_tiles = [photo_id for photo_id in visible_tiles if photo_id != current_id and photo_id in grid_ids]
    if current and not is_live and acknowledges_offer and current_id == state["offer_photo_id"]:
        if grid_size is None or current_id in visible_tiles:
            connection.execute(
                "INSERT INTO tv_rotation_seen (display_id, photo_id, favorite) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                (display_id, current_id, state["offer_favorite"]),
            )
        if regular_tiles:
            connection.execute(
                """
                INSERT INTO tv_rotation_seen (display_id, photo_id, favorite)
                SELECT %s, photo_id, EXISTS (
                    SELECT 1 FROM capture_feedback WHERE capture_feedback.photo_id = tiles.photo_id AND kind = 'upvote'
                ) FROM unnest(%s::uuid[]) AS tiles(photo_id) ON CONFLICT DO NOTHING
                """, (display_id, regular_tiles),
            )
        state["cycle_started_at"] = state["cycle_started_at"] or now
        state.update(last_regular_id=current_id, last_grid_ids=state.get("offer_grid_ids", []),
                     offer_photo_id=None, offer_token=None, offer_favorite=None, offer_grid_ids=[])

    regular_advance = bool(advance and current and not is_live)
    live_advance = bool(advance and current and is_live)
    if regular_advance and grid_size is not None and not (state["live_pass_last_id"] or state["regular_break"]):
        album = small_grid_event(connection, current_id, grid_size)
        if album and len(album) <= grid_size and not has_other_tv_events(connection, display_id, album[0]["event_id"]):
            regular_advance = False
    if regular_advance:
        state["regular_break"] = False
        if state["live_pass_last_id"]:
            finished_tiles = list(regular_tiles)
            if grid_size is None or current_id in visible_tiles:
                finished_tiles.append(current_id)
            connection.execute(
                """
                INSERT INTO tv_rotation_live_pass (display_id, photo_id, was_live)
                SELECT %s, photo_id, false FROM unnest(%s::uuid[]) AS tiles(photo_id)
                ON CONFLICT (display_id, photo_id) DO NOTHING
                """, (display_id, finished_tiles),
            )
    live_photo = eligible_photo(connection, display_id, state["live_photo_id"])
    if not live_photo or live_advance:
        if state["live_burst"] >= 5:
            state["regular_break"] = True
        state["live_photo_id"] = None
        state["live_acknowledged"] = False
        live_photo = None
        if source and not state["regular_break"]:
            head = upload_head(connection, live_event_id)
            arrivals = live_uploads(connection, live_event_id, state["live_cursor"], head, limit=1)
            if arrivals:
                live_photo = arrivals[0]
                state.update(live_cursor=live_photo["position"], live_photo_id=live_photo["id"])
            else:
                state["live_cursor"] = head
        if not live_photo:
            state["live_burst"] = 0

    if live_photo:
        photo_id = live_photo["id"]
        state.update(buffer_seed=None, buffer_photo_id=None)
    else:
        offered = eligible_photo(connection, display_id, state["offer_photo_id"])
        if not offered:
            state.update(offer_photo_id=None, offer_token=None, offer_favorite=None)
        regular = offered or (None if regular_advance else eligible_photo(connection, display_id, state["last_regular_id"]))
        if state["live_pass_last_id"] and regular and (is_live or regular["id"] != current_id):
            deferred = connection.execute(
                "SELECT 1 FROM tv_rotation_live_pass WHERE display_id = %s AND photo_id = %s AND was_live",
                (display_id, regular["id"]),
            ).fetchone()
            if deferred:
                state.update(offer_photo_id=None, offer_token=None, offer_favorite=None)
                regular = None
        if not regular:
            seed = state["buffer_seed"] if regular_advance else None
            regular = draw(connection, display, state, now, seed=seed, grid=grid_size is not None)
            state.update(buffer_seed=None, buffer_photo_id=None)
            if regular:
                offer_regular(state, regular["id"], regular["votes"] > 0)
        photo_id = regular["id"] if regular else None

    grid_ids = []
    hold_grid = False
    if not live_photo and photo_id and grid_size is not None:
        if state["offer_photo_id"] != photo_id and not state.get("last_grid_ids"):
            # A layout change can convert the current single photo into a new grid offer.
            offer_regular(state, photo_id, False)
        grid_key = "offer_grid_ids" if state["offer_photo_id"] == photo_id else "last_grid_ids"
        album = small_grid_event(connection, photo_id, grid_size)
        if album and len(album) <= grid_size:
            grid_ids = visible_grid_ids(connection, display_id, [photo["id"] for photo in album])
            if not state["offer_photo_id"] and state[grid_key] != grid_ids:
                offer_regular(state, photo_id, False)
                grid_key = "offer_grid_ids"
            state[grid_key] = grid_ids
            hold_grid = (not state["regular_break"] and len(grid_ids) == len(album)
                         and not has_other_tv_events(connection, display_id, album[0]["event_id"]))
        else:
            if not state.get(grid_key):
                state[grid_key] = [
                    photo_id, *grid_companions(connection, display_id, photo_id, grid_size - 1, bool(state["live_pass_last_id"])),
                ]
            grid_ids = visible_grid_ids(connection, display_id, state[grid_key][:grid_size])

    buffered = None
    if (buffering and current and not is_live and not regular_advance and not live_photo
            and photo_id == current_id == state["last_regular_id"] and not state["offer_token"]):
        if state["buffer_seed"] is None:
            seed = uuid.uuid4()
            next_photo = draw(connection, display, state, now, seed=seed, preview=True)
            state.update(buffer_seed=seed, buffer_photo_id=next_photo["id"] if next_photo else None)
        if state["buffer_photo_id"] != photo_id:
            buffered = eligible_photo(connection, display_id, state["buffer_photo_id"])

    if state != previous_state:
        connection.execute(
            """
            UPDATE tv_rotation SET cycle_started_at = %(cycle_started_at)s, last_regular_id = %(last_regular_id)s,
                offer_photo_id = %(offer_photo_id)s, offer_token = %(offer_token)s, offer_favorite = %(offer_favorite)s,
                live_event_id = %(live_event_id)s, live_cursor = %(live_cursor)s, live_photo_id = %(live_photo_id)s,
                live_acknowledged = %(live_acknowledged)s, live_burst = %(live_burst)s,
                regular_break = %(regular_break)s, revision = %(revision)s,
                buffer_seed = %(buffer_seed)s, buffer_photo_id = %(buffer_photo_id)s,
                live_pass_last_id = %(live_pass_last_id)s,
                offer_grid_ids = %(offer_grid_ids)s, last_grid_ids = %(last_grid_ids)s
            WHERE display_id = %(display_id)s
            """, state,
        )
    return {
        "current": current, "photo_id": photo_id, "offer": None if live_photo else state["offer_token"],
        "buffer_photo_id": buffered["id"] if buffered else None,
        "grid_ids": grid_ids,
        "hold_grid": hold_grid,
        "live": bool(live_photo), "regular_break": state["regular_break"],
        "seconds": source["slideshow_live_seconds"] if live_photo else display["slide_seconds"],
    }
