# Copyright (C) 2026 Jonas Brehmer

"""Publish the assigned playback library to a paired Raspberry Pi."""

from flask import abort, jsonify, render_template, request, url_for

from device_updates import device_release_status
from tv_power import authorized_report, offer_power, report_digest
from tv_rotation import PHOTO_ELIGIBLE, eligible_photo


def update_player_status(connection, display_id, photo_id):
    connection.execute(
        """
        INSERT INTO tv_display_status (display_id, last_seen, current_photo_id) VALUES (%s, now(), %s)
        ON CONFLICT (display_id) DO UPDATE SET last_seen = now(), current_photo_id = EXCLUDED.current_photo_id
        WHERE tv_display_status.last_seen <= now() - interval '10 seconds'
            OR tv_display_status.current_photo_id IS DISTINCT FROM EXCLUDED.current_photo_id
        """, (display_id, photo_id),
    )


def preview_url(root, photo_id, filename, endpoint):
    try:
        info = (root / str(photo_id) / filename).stat()
    except FileNotFoundError:
        return None
    return url_for(endpoint, photo_id=photo_id, version=info.st_mtime_ns, size=info.st_size)


def register_tv_sync(app, database, json_request, optional_uuid, event_qr_revision, layout_sizes):
    @app.get("/tv/sync")
    def tv_sync():
        connection = database()
        with connection.transaction():
            digest = report_digest()
            display = authorized_report(connection, digest) if digest else None
            if not display:
                abort(401)
            settings = connection.execute(
                """
                SELECT slide_seconds, rotation_degrees, layout, max_grid_photos, event_qr_corner,
                    config_revision, cycle_hours::float, favor_recent, slideshow_schedule FROM tv_displays WHERE id = %s
                """, (display["id"],),
            ).fetchone()
            events = connection.execute(
                """
                SELECT event.id, event.event_date, event.name, assignment.weight::float, assignment.is_live,
                    event.slideshow_live_seconds, event.is_public, event.is_link_shared, event.guest_password_hash,
                    event.guest_share_id, asset.revision AS logo
                FROM tv_assignments AS assignment JOIN events AS event ON event.id = assignment.event_id
                LEFT JOIN event_assets AS asset ON asset.event_id = event.id AND asset.kind = 'logo'
                WHERE assignment.display_id = %s AND event.deleted_at IS NULL
                ORDER BY event.id
                """, (display["id"],),
            ).fetchall()
            photos = connection.execute(
                f"""
                SELECT photo.id, photo.event_id, COALESCE(feed.position, 0) AS position, feedback.votes
                FROM tv_assignments AS assignment JOIN photos AS photo ON photo.event_id = assignment.event_id
                JOIN events AS event ON event.id = photo.event_id
                LEFT JOIN event_upload_feed AS feed ON feed.event_id = event.id AND feed.photo_id = photo.id
                CROSS JOIN LATERAL (
                    SELECT count(*) AS votes FROM capture_feedback WHERE photo_id = photo.id AND kind = 'upvote'
                ) AS feedback
                WHERE assignment.display_id = %s AND event.deleted_at IS NULL AND {PHOTO_ELIGIBLE}
                ORDER BY photo.created_at DESC, photo.id DESC
                """, (display["id"],),
            ).fetchall()

        root = app.config["MEDIA_ROOT"]
        grid_size = settings["max_grid_photos"] or layout_sizes[settings["layout"]]
        grid = settings["layout"] != "single"
        previews = []
        for photo in photos:
            image = preview_url(root, photo["id"], "display.jpg", "tv_photo")
            if image:
                tile = preview_url(root, photo["id"], "thumb.jpg", "tv_tile") if grid else None
                previews.append({**photo, "image": image, "tile": tile})
        sessions = []
        for event in events:
            event_id = event["id"]
            qr = event_qr_revision(event) if settings["event_qr_corner"] != "off" else None
            sessions.append({
                "id": event_id, "name": event["name"], "date": event["event_date"].isoformat(),
                "weight": event["weight"], "live": event["is_live"], "live_seconds": event["slideshow_live_seconds"],
                "logo": url_for("tv_event_logo", event_id=event_id, revision=event["logo"]) if grid and event["logo"] else None,
                "qr": url_for("tv_event_qr", event_id=event_id, revision=qr) if qr else None,
            })
        return jsonify(
            display=display["id"], settings={**settings, "grid_size": grid_size}, events=sessions, photos=previews,
            page=render_template("tv.html", rotation_degrees=settings["rotation_degrees"]),
        )

    @app.post("/tv/local-status")
    def tv_local_status():
        request.max_content_length = 1024
        payload = json_request()
        current = optional_uuid(payload.get("current"))
        digest = report_digest()
        connection = database()
        with connection.transaction():
            display = authorized_report(connection, digest) if digest else None
            if not display:
                abort(401)
            photo = eligible_photo(connection, display["id"], current)
            update_player_status(connection, display["id"], photo["id"] if photo else None)
            release = device_release_status(connection, "tv", display["id"]) if payload.get("release_status") is True else None
            return jsonify(power=offer_power(connection, display["id"], digest), release=release)
