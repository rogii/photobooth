"""Pair and authorize browser TV displays independently of Gallery accounts."""

import secrets
import uuid
from decimal import Decimal, InvalidOperation

from flask import abort, jsonify, redirect, render_template, request, send_from_directory, url_for

from owner_auth import session_digest
from tv_rotation import PHOTO_ELIGIBLE, advance_playback, candidates, estimated_shares

PAIR_COOKIE = "photobooth_tv_pair"
DEVICE_COOKIE = "photobooth_tv_device"
PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PAIR_SECONDS = 300
DEVICE_SECONDS = 365 * 24 * 60 * 60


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
        SELECT id, slide_seconds, config_revision, cycle_hours, favor_recent FROM tv_displays
        WHERE credential_hash = %s AND revoked_at IS NULL
    """
    return connection.execute(query + (" FOR SHARE" if lock else ""), (device_hash(),)).fetchone()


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


def register_tv_display(app, database, is_admin, check_csrf, login_allowed, audit_action):
    @app.get("/tv")
    def tv_player():
        return render_template("tv.html")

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
        payload = json_request()
        current_id = optional_uuid(payload.get("current"))
        if not device_hash():
            abort(401)
        connection = database()
        with connection.transaction():
            display = authorized_display(connection, lock=True)
            if not display:
                abort(401)
            playback = advance_playback(
                connection, display, current_id, optional_uuid(payload.get("offer")),
                payload.get("live") is True, payload.get("advance") is True, payload.get("reconnect") is True,
                legacy="reconnect" not in payload, buffering=payload.get("buffer") is True,
            )
            current = playback.pop("current")
            assignment = connection.execute(
                "SELECT event_id FROM tv_assignments WHERE display_id = %s ORDER BY event_id LIMIT 1", (display["id"],),
            ).fetchone()
            connection.execute(
                """
                INSERT INTO tv_display_status (display_id, last_seen, current_photo_id) VALUES (%s, now(), %s)
                ON CONFLICT (display_id) DO UPDATE SET last_seen = now(), current_photo_id = EXCLUDED.current_photo_id
                WHERE tv_display_status.last_seen <= now() - interval '10 seconds'
                    OR tv_display_status.current_photo_id IS DISTINCT FROM EXCLUDED.current_photo_id
                """, (display["id"], current["id"] if current else None),
            )
        photo_id = playback["photo_id"]
        buffer_photo_id = playback["buffer_photo_id"]
        return jsonify(
            **playback, revision=display["config_revision"], has_assignments=bool(assignment),
            event_id=assignment["event_id"] if assignment else None, slide_seconds=display["slide_seconds"],
            current_allowed=current is not None, photo_url=url_for("tv_photo", photo_id=photo_id) if photo_id else None,
            buffer_photo_url=url_for("tv_photo", photo_id=buffer_photo_id) if buffer_photo_id else None,
        )

    @app.get("/tv/photos/<uuid:photo_id>")
    def tv_photo(photo_id):
        token_hash = device_hash()
        if not token_hash or not database().execute(
            f"""
            SELECT 1 FROM tv_displays JOIN tv_assignments ON tv_assignments.display_id = tv_displays.id
            JOIN photos AS photo ON photo.event_id = tv_assignments.event_id
            JOIN events ON events.id = photo.event_id
            WHERE credential_hash = %s AND revoked_at IS NULL AND photo.id = %s AND events.deleted_at IS NULL AND {PHOTO_ELIGIBLE}
            """, (token_hash, photo_id),
        ).fetchone():
            abort(404)
        return send_from_directory(app.config["MEDIA_ROOT"] / str(photo_id), "display.jpg", conditional=False)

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

        displays = connection.execute(
            """
            SELECT tv.id, tv.name, tv.slide_seconds, tv.cycle_hours, tv.favor_recent, tv.revoked_at, status.last_seen,
                status.last_seen > now() - interval '30 seconds' AS online,
                CASE WHEN assignment.event_id IS NOT NULL AND NOT photo.booth_deleted AND photo.deleted_at IS NULL
                    AND photo.hidden_at IS NULL AND photo.purged_at IS NULL THEN photo.source_filename END AS current_capture
            FROM tv_displays AS tv LEFT JOIN tv_display_status AS status ON status.display_id = tv.id
                LEFT JOIN photos AS photo ON photo.id = status.current_photo_id
                LEFT JOIN tv_assignments AS assignment ON assignment.display_id = tv.id AND assignment.event_id = photo.event_id
            ORDER BY tv.revoked_at NULLS FIRST, lower(tv.name), tv.id
            """,
        ).fetchall()
        events = connection.execute(
            """
            SELECT id, name, event_date, is_public, is_link_shared, is_historical, guest_password_hash IS NOT NULL AS enabled
            FROM events WHERE deleted_at IS NULL ORDER BY event_date DESC, created_at DESC, id DESC
            """,
        ).fetchall()
        for display in displays:
            display["assignments"] = assignments(connection, display["id"])
        return render_template("admin-tvs.html", displays=displays, events=events, approved=request.args.get("approved") == "1")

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
                result = connection.execute(
                    """
                    UPDATE tv_displays SET name = %s, slide_seconds = %s, cycle_hours = %s, favor_recent = %s,
                        config_revision = config_revision + 1 WHERE id = %s AND revoked_at IS NULL
                    """, (name, seconds, cycle, request.form.get("recency") != "equal", display_id),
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
