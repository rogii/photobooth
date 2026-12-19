# Copyright (C) 2026 Jonas Brehmer

"""Pair and authorize browser TV displays independently of Gallery accounts."""

import ipaddress
import re
import secrets
import uuid
from decimal import Decimal, InvalidOperation

from flask import Response, abort, jsonify, redirect, render_template, request, send_from_directory, url_for
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from booth_admin import disk_space, format_duration
from localization import translate
from device_updates import device_release_status, device_update_controls
from owner_auth import session_digest
from tv_power import admin_power_status, authorized_report, claim_digest, offer_power, register_tv_power, report_digest
from tv_rotation import advance_playback, candidates, eligible_photo, estimated_shares, visible_grid_ids
from tv_schedule import HH_MM, schedule_timezone, slideshow_active
from tv_sync import preview_url, register_tv_sync, update_player_status

PAIR_COOKIE = "photobooth_tv_pair"
DEVICE_COOKIE = "photobooth_tv_device"
PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PAIR_SECONDS = 300
DEVICE_SECONDS = 365 * 24 * 60 * 60
TV_LAYOUT_SIZES = {"single": 1, "grid4": 4, "grid9": 9}
MAX_GRID_PHOTOS = 16
QR_CORNERS = {"off", "top-left", "top-right", "bottom-left", "bottom-right"}


def device_snapshot(payload):
    snapshot = {}
    if payload.get("power_controls") is True:
        snapshot["power_controls"] = True
    if isinstance(payload.get("display_connected"), bool):
        snapshot["display_connected"] = payload["display_connected"]
    for key, limit in (("hostname", 253), ("os", 150), ("wifi", 64)):
        value = payload.get(key)
        if isinstance(value, str) and len(value) <= limit and value.isprintable():
            snapshot[key] = value
    for key, limit in (
        ("uptime_seconds", 2**40), ("disk_total_bytes", 2**63), ("disk_free_bytes", 2**63),
        ("ram_total_bytes", 2**63), ("ram_used_bytes", 2**63),
        ("package_updates", 100000), ("package_lists_at", 253402300800),
    ):
        value = payload.get(key)
        if type(value) is int and 0 <= value < limit:
            snapshot[key] = value
    addresses = payload.get("addresses")
    if isinstance(addresses, list):
        ips = []
        for value in addresses[:12]:
            if not isinstance(value, str) or not re.fullmatch(r"[a-fA-F0-9:.]{1,45}", value):
                continue
            try:
                ips.append(str(ipaddress.ip_address(value)))
            except ValueError:
                continue
        snapshot["addresses"] = list(dict.fromkeys(ips))
    return snapshot


def link_device(connection, display_id, digest):
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        return
    try:
        with connection.transaction():
            connection.execute(
                """
                INSERT INTO tv_device_reports (display_id, credential_hash) VALUES (%s, %s)
                ON CONFLICT (display_id) DO UPDATE SET credential_hash = EXCLUDED.credential_hash
                WHERE tv_device_reports.credential_hash IS DISTINCT FROM EXCLUDED.credential_hash
                """, (display_id, bytes.fromhex(digest)),
            )
    except UniqueViolation:
        # A digest already bound to another display cannot be claimed here.
        return


def admin_displays(connection):
    return connection.execute(
        """
        SELECT tv.id, tv.name, tv.slide_seconds, tv.rotation_degrees, tv.layout,
            tv.max_grid_photos, tv.event_qr_corner, tv.cycle_hours, tv.slideshow_schedule,
            tv.favor_recent, tv.revoked_at, status.last_seen,
            status.last_seen > now() - interval '30 seconds' AS online,
            report.last_seen AS device_seen, report.last_seen > now() - interval '75 seconds' AS device_online,
            report.snapshot,
            power.action AS power_action, power.expires_at > now() AS power_pending,
            power.offered_at IS NOT NULL AS power_offered, power.dispatched_at IS NOT NULL AS power_sent,
            power.failed_at IS NOT NULL AS power_failed,
            CASE WHEN assignment.event_id IS NOT NULL AND NOT photo.booth_deleted AND photo.deleted_at IS NULL
                AND photo.hidden_at IS NULL AND photo.purged_at IS NULL THEN photo.source_filename END AS current_capture
        FROM tv_displays AS tv LEFT JOIN tv_display_status AS status ON status.display_id = tv.id
            LEFT JOIN tv_device_reports AS report ON report.display_id = tv.id
            LEFT JOIN tv_power_requests AS power ON power.display_id = tv.id AND power.credential_hash = report.credential_hash
            LEFT JOIN photos AS photo ON photo.id = status.current_photo_id
            LEFT JOIN tv_assignments AS assignment ON assignment.display_id = tv.id AND assignment.event_id = photo.event_id
        ORDER BY tv.revoked_at NULLS FIRST, lower(tv.name), tv.id
        """,
    ).fetchall()


def admin_status(display):
    report = display["snapshot"] or {}
    total, free = disk_space(report)
    ram_total = report.get("ram_total_bytes")
    ram_used = report.get("ram_used_bytes")
    ram = "—"
    if type(ram_total) is int and type(ram_used) is int and 0 <= ram_used <= ram_total and 0 < ram_total < 2**63:
        ram = translate(
            "{used:.2f} GiB of {total:.2f} GiB ({percent:.0f}%)",
            used=ram_used / 1024**3, total=ram_total / 1024**3, percent=100 * ram_used / ram_total,
        )
    package_updates = report.get("package_updates")
    return {
        "state": translate("Revoked" if display["revoked_at"] else "Online" if display["online"] else "Offline"),
        "revoked": bool(display["revoked_at"]),
        "last_seen": display["last_seen"].isoformat() if display["last_seen"] else "",
        "current_capture": display["current_capture"] if display["online"] and not display["revoked_at"] else "",
        "device_seen": display["device_seen"].isoformat() if display["device_seen"] else "",
        "device_state": translate("Online" if display["device_online"] and not display["revoked_at"] else "Offline"),
        "power": admin_power_status(display),
        "package_lists_at": report.get("package_lists_at"),
        "stats": {
            "hostname": report.get("hostname") or "—",
            "uptime": format_duration(report.get("uptime_seconds"), translate),
            "wifi": report.get("wifi") or "—",
            "addresses": ", ".join(report.get("addresses", [])) or "—",
            "os": report.get("os") or "—",
            "disk": translate("{free:.1f} GiB free of {total:.1f} GiB", free=free / 1024**3, total=total / 1024**3) if total else "—",
            "ram": ram,
            "package_updates": str(package_updates) if package_updates is not None else "—",
        },
    }


def device_cookie(response, name, value, max_age):
    response.set_cookie(name, value, max_age=max_age, secure=True, httponly=True, samesite="Strict", path="/tv")


def device_hash():
    return session_digest(request.cookies.get(DEVICE_COOKIE))


def json_request():
    payload = request.get_json()
    if not isinstance(payload, dict):
        abort(400)
    return payload


def optional_uuid(value):
    if value in ("", None):
        return None
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        abort(400)


def authorized_display(connection, *, lock=False):
    query = """
        SELECT id, slide_seconds, rotation_degrees, layout, max_grid_photos, event_qr_corner,
            config_revision, cycle_hours, favor_recent, slideshow_schedule FROM tv_displays
        WHERE credential_hash = %s AND revoked_at IS NULL
    """
    return connection.execute(query + (" FOR SHARE" if lock else ""), (device_hash(),)).fetchone()


def media_display(connection):
    digest = report_digest()
    if digest:
        return authorized_report(connection, digest)
    return authorized_display(connection) if device_hash() else None


def edit_slideshow_schedule(form):
    start = form.get("slideshow_start", "")
    end = form.get("slideshow_end", "")
    if not start and not end:
        return None
    if not HH_MM.fullmatch(start) or not HH_MM.fullmatch(end) or start == end:
        abort(400, description="Enter two different slideshow times, or leave both blank for all-day playback.")
    timezone = form.get("slideshow_timezone", "").strip()
    try:
        schedule_timezone(timezone)
    except ValueError:
        abort(400, description="Enter a valid time zone, such as Europe/Stockholm.")
    return Jsonb({"start": start, "end": end, "timezone": timezone, "cec": form.get("slideshow_cec") == "1"})


def tv_event_for_photo(connection, photo_id):
    return connection.execute(
        """
        SELECT event.id, event.name, event.is_public, event.is_link_shared, event.guest_password_hash,
            event.guest_share_id, asset.revision AS logo FROM photos AS photo
        JOIN events AS event ON event.id = photo.event_id
        LEFT JOIN event_assets AS asset ON asset.event_id = event.id AND asset.kind = 'logo'
        WHERE photo.id = %s
        """, (photo_id,),
    ).fetchone()


def grid_board(event, photo_ids, hold, root):
    return {
        "name": event["name"],
        "hold": hold,
        "logo": url_for("tv_event_logo", event_id=event["id"], revision=event["logo"]) if event["logo"] else None,
        "tiles": [{"id": photo_id, "url": preview_url(root, photo_id, "thumb.jpg", "tv_tile")
                   or url_for("tv_tile", photo_id=photo_id)} for photo_id in photo_ids],
    }


def event_qr_revision(event):
    if not event:
        return None
    if event["guest_share_id"]:
        return str(event["guest_share_id"])
    if event["is_public"] or event["is_link_shared"] or event["guest_password_hash"]:
        return "guest"
    return None


def bounded_decimal(value, minimum, maximum):
    try:
        result = Decimal(value)
        if result.is_finite() and Decimal(minimum) <= result <= Decimal(maximum):
            return result
    except (InvalidOperation, TypeError):
        pass
    abort(400, description="Enter a valid cycle duration and event weight.")


def assignments(connection, display_id):
    return {row["event_id"]: (row["weight"], row["is_live"]) for row in connection.execute(
        "SELECT event_id, weight, is_live FROM tv_assignments WHERE display_id = %s", (display_id,),
    )}


def save_assignments(connection, display_id, configured, *, allow_removed=False):
    if configured:
        available = connection.execute(
            "SELECT id FROM events WHERE id = ANY(%s) AND deleted_at IS NULL ORDER BY id FOR SHARE",
            (list(configured),),
        ).fetchall()
        if len(available) != len(configured) and not allow_removed:
            abort(409, description="A selected session was deleted. Review the assignments again.")
        configured = {row["id"]: configured[row["id"]] for row in available}
    connection.execute("DELETE FROM tv_assignments WHERE display_id = %s", (display_id,))
    with connection.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO tv_assignments (display_id, event_id, weight, is_live) VALUES (%s, %s, %s, %s)",
            [(display_id, event_id, weight, is_live) for event_id, (weight, is_live) in configured.items()],
        )


def edit_assignments(connection):
    ids = {optional_uuid(value) for value in request.form.getlist("event_id")}
    live = optional_uuid(request.form.get("live_event"))
    if None in ids or (live is not None and live not in ids):
        abort(400, description="Select an assigned event as the Live source.")
    if ids:
        found = connection.execute(
            "SELECT id, is_historical FROM events WHERE deleted_at IS NULL AND id = ANY(%s)", (list(ids),),
        ).fetchall()
        if len(found) != len(ids):
            abort(400)
        if any(event["id"] == live and event["is_historical"] for event in found):
            abort(400, description="Historical events are unavailable as a Live source.")
    return {
        event_id: (bounded_decimal(request.form.get(f"weight-{event_id}", "1"), "0.01", "1000"), event_id == live)
        for event_id in ids
    }


def register_tv_display(app, database, is_admin, check_csrf, login_allowed, audit_action, qr_png, event_share_url):
    register_tv_power(app, database, is_admin, check_csrf, audit_action, authorized_display, json_request, optional_uuid)
    register_tv_sync(app, database, json_request, optional_uuid, event_qr_revision, TV_LAYOUT_SIZES)

    @app.get("/tv")
    def tv_player():
        display = authorized_display(database()) if device_hash() else None
        return render_template("tv.html", rotation_degrees=display["rotation_degrees"] if display else 0)

    @app.post("/tv/pair")
    def tv_pair():
        json_request()
        connection = database()
        if device_hash() and authorized_display(connection):
            return jsonify(state="paired")
        registration_hash = session_digest(request.cookies.get(PAIR_COOKIE))
        with connection.transaction():
            pending = connection.execute(
                """
                SELECT id, code, approved_name, approved_event_id FROM tv_pairings
                WHERE registration_hash = %s AND expires_at > clock_timestamp() FOR UPDATE
                """, (registration_hash,),
            ).fetchone() if registration_hash else None
            if pending and pending["approved_name"]:
                credential = secrets.token_urlsafe(32)
                connection.execute(
                    "INSERT INTO tv_displays (id, name, credential_hash) VALUES (%s, %s, %s)",
                    (pending["id"], pending["approved_name"], session_digest(credential)),
                )
                if pending["approved_event_id"]:
                    save_assignments(connection, pending["id"], {pending["approved_event_id"]: (1, False)}, allow_removed=True)
                connection.execute("DELETE FROM tv_pairings WHERE id = %s", (pending["id"],))
                response = jsonify(state="paired")
                device_cookie(response, DEVICE_COOKIE, credential, DEVICE_SECONDS)
                device_cookie(response, PAIR_COOKIE, "", 0)
                return response
            if pending:
                return jsonify(state="pending", code=pending["code"])

        if not login_allowed(f"tv-pair:{request.remote_addr}"):
            abort(429)
        registration = secrets.token_urlsafe(32)
        with connection.transaction():
            connection.execute("DELETE FROM tv_pairings WHERE expires_at <= clock_timestamp()")
            for _ in range(5):
                code = "".join(secrets.choice(PAIR_ALPHABET) for _ in range(8))
                inserted = connection.execute(
                    """
                    INSERT INTO tv_pairings (id, code, registration_hash, expires_at)
                    VALUES (%s, %s, %s, clock_timestamp() + make_interval(secs => %s))
                    ON CONFLICT (code) DO NOTHING
                    """, (uuid.uuid4(), code, session_digest(registration), PAIR_SECONDS),
                )
                if inserted.rowcount:
                    response = jsonify(state="pending", code=code)
                    device_cookie(response, PAIR_COOKIE, registration, PAIR_SECONDS)
                    return response, 201
        abort(503)

    @app.post("/tv/state")
    def tv_state():
        root = app.config["MEDIA_ROOT"]
        payload = json_request()
        current_id = optional_uuid(payload.get("current"))
        backdrop_id = optional_uuid(payload.get("backdrop"))
        raw_tiles = payload.get("visible_tiles", [])
        if not isinstance(raw_tiles, list) or len(raw_tiles) > MAX_GRID_PHOTOS:
            abort(400)
        reported_tiles = list(dict.fromkeys(value for tile in raw_tiles if (value := optional_uuid(tile))))
        if not device_hash():
            abort(401)
        connection = database()
        with connection.transaction():
            display = authorized_display(connection, lock=True)
            if not display:
                abort(401)
            layout = display["layout"] if payload.get("grids") is True else "single"
            grid_size = (display["max_grid_photos"] or TV_LAYOUT_SIZES[layout]) if layout != "single" else None
            link_device(connection, display["id"], payload.get("device"))
            power = offer_power(connection, display["id"], claim_digest(payload.get("power_device")))
            release = device_release_status(connection, "tv", display["id"]) if payload.get("release_status") is True else None
            if not slideshow_active(display["slideshow_schedule"]):
                update_player_status(connection, display["id"], None)
                return jsonify(scheduled_off=True, power=power, release=release)
            visible_tiles = visible_grid_ids(connection, display["id"], reported_tiles)
            playback = advance_playback(
                connection, display, current_id, optional_uuid(payload.get("offer")),
                payload.get("live") is True, payload.get("advance") is True, payload.get("reconnect") is True,
                legacy="reconnect" not in payload, buffering=payload.get("buffer") is True and grid_size is None,
                grid_size=grid_size, visible_tiles=visible_tiles,
            )
            current = playback.pop("current")
            grid_ids = playback.pop("grid_ids")
            hold = playback.pop("hold_grid")
            qr_corner = display["event_qr_corner"]
            qr_enabled = qr_corner != "off"
            active_event = tv_event_for_photo(connection, playback["photo_id"]) if grid_ids or qr_enabled else None
            board = grid_board(active_event, grid_ids, hold, root) if active_event and grid_ids else None
            qr_revision = event_qr_revision(active_event) if qr_enabled else None
            event_qr = {
                "corner": qr_corner,
                "url": url_for("tv_event_qr", event_id=active_event["id"], revision=qr_revision),
            } if qr_revision else None
            backdrop_allowed = backdrop_id is not None and eligible_photo(connection, display["id"], backdrop_id) is not None
            assignment = connection.execute(
                "SELECT event_id FROM tv_assignments WHERE display_id = %s ORDER BY event_id LIMIT 1", (display["id"],),
            ).fetchone()
            update_player_status(connection, display["id"], current["id"] if current else None)
        photo_id = playback["photo_id"]
        buffer_photo_id = playback["buffer_photo_id"]
        return jsonify(
            **playback, revision=display["config_revision"], has_assignments=bool(assignment),
            rotation_degrees=display["rotation_degrees"],
            layout=layout, board=board, visible_tiles=visible_tiles, event_qr=event_qr,
            power=power, release=release,
            event_id=assignment["event_id"] if assignment else None, slide_seconds=display["slide_seconds"],
            current_allowed=current is not None, backdrop_allowed=backdrop_allowed,
            photo_url=(preview_url(root, photo_id, "display.jpg", "tv_photo")
                       or url_for("tv_photo", photo_id=photo_id)) if photo_id else None,
            buffer_photo_url=(preview_url(root, buffer_photo_id, "display.jpg", "tv_photo")
                              or url_for("tv_photo", photo_id=buffer_photo_id)) if buffer_photo_id else None,
        )

    @app.post("/tv/device-link")
    def tv_device_link():
        request.max_content_length = 1024
        claim = json_request().get("device")
        if not claim_digest(claim):
            abort(400)
        if not device_hash():
            abort(401)
        connection = database()
        with connection.transaction():
            display = authorized_display(connection, lock=True)
            if not display:
                abort(401)
            link_device(connection, display["id"], claim)
        return "", 204

    @app.post("/tv/report")
    def tv_report():
        header = request.headers.get("Authorization", "")
        digest = session_digest(header.removeprefix("Bearer ")) if header.startswith("Bearer ") else None
        if not digest:
            abort(401)
        request.max_content_length = 4096
        snapshot = device_snapshot(json_request())
        connection = database()
        with connection.transaction():
            report = authorized_report(connection, digest)
            if not report:
                abort(401)
            connection.execute(
                """
                UPDATE tv_device_reports SET last_seen = now(), snapshot = %s
                WHERE display_id = %s AND credential_hash = %s
                    AND (last_seen IS NULL OR last_seen <= now() - interval '7 seconds')
                """, (Jsonb(snapshot), report["id"], digest),
            )
        return "", 204

    @app.get("/tv/photos/<uuid:photo_id>")
    def tv_photo(photo_id, *, filename="display.jpg"):
        connection = database()
        display = media_display(connection)
        if not display or not eligible_photo(connection, display["id"], photo_id):
            abort(404)
        return send_from_directory(app.config["MEDIA_ROOT"] / str(photo_id), filename, conditional=False)

    @app.get("/tv/photos/<uuid:photo_id>/tile")
    def tv_tile(photo_id):
        return tv_photo(photo_id, filename="thumb.jpg")

    @app.get("/tv/events/<uuid:event_id>/logo/<revision>")
    def tv_event_logo(event_id, revision):
        connection = database()
        display = media_display(connection)
        if not display:
            abort(404)
        logo = connection.execute(
            """
            SELECT asset.png FROM tv_displays AS tv JOIN tv_assignments AS assignment ON assignment.display_id = tv.id
            JOIN events AS event ON event.id = assignment.event_id
            JOIN event_assets AS asset ON asset.event_id = event.id AND asset.kind = 'logo'
            WHERE tv.id = %s AND tv.revoked_at IS NULL AND event.deleted_at IS NULL
                AND event.id = %s AND asset.revision = %s
            """, (display["id"], event_id, revision),
        ).fetchone()
        if not logo:
            abort(404)
        return Response(logo["png"], mimetype="image/png")

    @app.get("/tv/events/<uuid:event_id>/qr/<revision>.png")
    def tv_event_qr(event_id, revision):
        connection = database()
        display = media_display(connection)
        if not display:
            abort(404)
        event = connection.execute(
            """
            SELECT event.id, event.is_public, event.is_link_shared, event.guest_password_hash, event.guest_share_id
            FROM tv_displays AS tv JOIN tv_assignments AS assignment ON assignment.display_id = tv.id
            JOIN events AS event ON event.id = assignment.event_id
            WHERE tv.id = %s AND tv.revoked_at IS NULL AND tv.event_qr_corner <> 'off'
                AND event.deleted_at IS NULL AND event.id = %s
            """, (display["id"], event_id),
        ).fetchone()
        if event_qr_revision(event) != revision:
            abort(404)
        link = event_share_url(event) if event["guest_share_id"] else url_for("browse", event_id=event_id, _external=True)
        return qr_png(link)

    def event_choice(connection):
        event_id = optional_uuid(request.form.get("event_id"))
        if event_id and not connection.execute(
            "SELECT id FROM events WHERE id = %s AND deleted_at IS NULL", (event_id,),
        ).fetchone():
            abort(400)
        return event_id

    def display_name():
        name = request.form.get("name", "").strip()
        if not 1 <= len(name) <= 120 or "\x00" in name:
            abort(400, description="Enter a display name of up to 120 characters.")
        return name

    @app.route("/admin/tvs", methods=["GET", "POST"])
    def admin_tvs():
        if not is_admin():
            abort(403)
        connection = database()
        if request.method == "POST":
            check_csrf()
            if not login_allowed(f"tv-approve:{request.remote_addr}"):
                abort(429)
            code = request.form.get("code", "").strip().upper()
            if len(code) != 8 or any(character not in PAIR_ALPHABET for character in code):
                abort(400, description="Enter the eight-character code shown on the TV.")
            name, event_id = display_name(), event_choice(connection)
            with connection.transaction():
                approved = connection.execute(
                    """
                    UPDATE tv_pairings SET approved_name = %s, approved_event_id = %s
                    WHERE code = %s AND expires_at > clock_timestamp() AND approved_name IS NULL
                    RETURNING id
                    """, (name, event_id, code),
                ).fetchone()
                if not approved:
                    abort(409, description="This pairing code has expired or already been approved.")
                audit_action(connection, approved["id"], "TV pairing approved")
            return redirect(url_for("admin_tvs", approved=1), code=303)

        displays = admin_displays(connection)
        events = connection.execute(
            """
            SELECT id, name, event_date, is_public, is_link_shared, is_historical, guest_password_hash IS NOT NULL AS enabled
            FROM events WHERE deleted_at IS NULL ORDER BY event_date DESC, created_at DESC, id DESC
            """,
        ).fetchall()
        for display in displays:
            display["assignments"] = assignments(connection, display["id"])
            display["status"] = admin_status(display)
        return render_template(
            "admin-tvs.html", displays=displays, events=events, approved=request.args.get("approved") == "1",
            updaters=device_update_controls(connection, "tv"),
        )

    @app.get("/admin/tvs/status")
    def admin_tv_status():
        if not is_admin():
            abort(403)
        return jsonify({str(display["id"]): admin_status(display) for display in admin_displays(database())})

    @app.post("/admin/tvs/<uuid:display_id>")
    def update_tv(display_id):
        if not is_admin():
            abort(403)
        check_csrf()
        connection = database()
        action = request.form.get("action")
        with connection.transaction():
            if action == "save":
                name = display_name()
                configured = edit_assignments(connection)
                cycle = bounded_decimal(request.form.get("cycle_hours", "12"), "0.01", "8760")
                seconds = request.form.get("slide_seconds", type=int)
                if seconds is None or not 1 <= seconds <= 120:
                    abort(400, description="Enter a slideshow interval of 1–120 whole seconds.")
                rotation = request.form.get("rotation_degrees")
                if rotation is not None and rotation not in {"0", "90", "180", "270"}:
                    abort(400, description="Select a valid screen rotation.")
                layout = request.form.get("layout")
                if layout is not None and layout not in TV_LAYOUT_SIZES:
                    abort(400, description="Select an available TV layout.")
                raw_max = request.form.get("max_grid_photos")
                max_grid_photos = request.form.get("max_grid_photos", type=int)
                if raw_max not in (None, "") and (max_grid_photos is None or not 1 <= max_grid_photos <= MAX_GRID_PHOTOS):
                    abort(400, description="Enter a maximum of 1–16 photos per frame.")
                qr_corner = request.form.get("event_qr_corner")
                if qr_corner is not None and qr_corner not in QR_CORNERS:
                    abort(400, description="Choose an available event QR position.")
                schedule_supplied = "slideshow_start" in request.form or "slideshow_end" in request.form
                schedule = edit_slideshow_schedule(request.form) if schedule_supplied else None
                result = connection.execute(
                    """
                    UPDATE tv_displays SET name = %s, slide_seconds = %s, cycle_hours = %s, favor_recent = %s,
                        rotation_degrees = COALESCE(%s, rotation_degrees),
                        layout = COALESCE(%s, layout),
                        max_grid_photos = CASE WHEN %s THEN %s ELSE max_grid_photos END,
                        event_qr_corner = COALESCE(%s, event_qr_corner),
                        slideshow_schedule = CASE WHEN %s THEN %s::jsonb ELSE slideshow_schedule END,
                        config_revision = config_revision + 1 WHERE id = %s AND revoked_at IS NULL
                    """, (name, seconds, cycle, request.form.get("recency") != "equal",
                          int(rotation) if rotation is not None else None, layout, raw_max is not None,
                          max_grid_photos, qr_corner, schedule_supplied, schedule, display_id),
                )
                audit_label = "TV settings updated"
            elif action == "revoke":
                result = connection.execute(
                    "UPDATE tv_displays SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL", (display_id,),
                )
                audit_label = "TV revoked"
            else:
                abort(400)
            if not result.rowcount:
                abort(404)
            if action == "save":
                save_assignments(connection, display_id, configured)
            else:
                connection.execute("UPDATE tv_device_reports SET credential_hash = NULL WHERE display_id = %s", (display_id,))
            connection.execute("DELETE FROM tv_display_status WHERE display_id = %s", (display_id,))
            audit_action(connection, display_id, audit_label)
        return redirect(url_for("admin_tvs"), code=303)

    @app.get("/admin/tvs/<uuid:display_id>/preview")
    def preview_tv(display_id):
        if not is_admin():
            abort(403)
        connection = database()
        display = connection.execute(
            "SELECT name, favor_recent FROM tv_displays WHERE id = %s AND revoked_at IS NULL", (display_id,),
        ).fetchone()
        if not display:
            abort(404)
        shares = estimated_shares(candidates(connection, display_id), display["favor_recent"])
        events = connection.execute(
            """
            SELECT event.id, event.name FROM tv_assignments AS assignment JOIN events AS event ON event.id = assignment.event_id
            WHERE assignment.display_id = %s ORDER BY event.event_date DESC, event.name, event.id
            """, (display_id,),
        ).fetchall()
        return render_template("tv-preview.html", display=display, events=events, shares=shares)

    @app.post("/admin/tvs/<uuid:display_id>/copy")
    def copy_tv(display_id):
        if not is_admin():
            abort(403)
        check_csrf()
        action = request.form.get("action")
        targets = {optional_uuid(value) for value in request.form.getlist("target")}
        if not targets or None in targets or display_id in targets or action not in {"review", "copy"}:
            abort(400)
        connection = database()
        with connection.transaction():
            rows = connection.execute(
                """
                SELECT id, name, config_revision, favor_recent FROM tv_displays
                WHERE id = ANY(%s) AND revoked_at IS NULL ORDER BY id FOR UPDATE
                """, ([display_id, *targets],),
            ).fetchall()
            if len(rows) != len(targets) + 1:
                abort(409)
            source = next(row for row in rows if row["id"] == display_id)
            settings = assignments(connection, display_id)
            names = {row["id"]: row["name"] for row in connection.execute("SELECT id, name FROM events")}
            for row in rows:
                if row["id"] == display_id:
                    continue
                existing = assignments(connection, row["id"])
                row["added"] = sorted(names[event] for event in settings.keys() - existing.keys())
                row["removed"] = sorted(names[event] for event in existing.keys() - settings.keys())
                row["changed"] = sorted(names[event] for event in settings.keys() & existing.keys()
                                        if settings[event] != existing[event])
            if action == "review":
                return render_template("tv-copy.html", source=source, displays=rows, targets=targets)
            if any(request.form.get(f"revision-{row['id']}", type=int) != row["config_revision"] for row in rows):
                abort(409, description="A display changed. Review the copy again.")
            for target in targets:
                save_assignments(connection, target, settings)
                connection.execute(
                    "UPDATE tv_displays SET favor_recent = %s, config_revision = config_revision + 1 WHERE id = %s",
                    (source["favor_recent"], target),
                )
                audit_action(connection, target, "TV session settings copied")
        return redirect(url_for("admin_tvs"), code=303)
