"""Pair and authorize browser TV displays independently of Gallery accounts."""

import secrets
import uuid

from flask import abort, jsonify, redirect, render_template, request, send_from_directory, url_for

from owner_auth import session_digest

PAIR_COOKIE = "photobooth_tv_pair"
DEVICE_COOKIE = "photobooth_tv_device"
PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PAIR_SECONDS = 300
DEVICE_SECONDS = 365 * 24 * 60 * 60
PHOTO_ELIGIBLE = "NOT booth_deleted AND deleted_at IS NULL AND hidden_at IS NULL AND purged_at IS NULL"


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
        SELECT id, event_id, slide_seconds, config_revision FROM tv_displays
        WHERE credential_hash = %s AND revoked_at IS NULL
    """
    return connection.execute(query + (" FOR SHARE" if lock else ""), (device_hash(),)).fetchone()


def find_current_photo(connection, event_id, photo_id):
    if not event_id or not photo_id:
        return None
    return connection.execute(
        f"SELECT id, created_at FROM photos WHERE event_id = %s AND id = %s AND {PHOTO_ELIGIBLE}",
        (event_id, photo_id),
    ).fetchone()


def next_photo(connection, event_id, current):
    if not event_id:
        return None
    query = f"SELECT id FROM photos WHERE event_id = %s AND {PHOTO_ELIGIBLE}"
    order = " ORDER BY created_at, id LIMIT 1"
    if current:
        following = connection.execute(
            query + " AND (created_at, id) > (%s, %s)" + order,
            (event_id, current["created_at"], current["id"]),
        ).fetchone()
        if following:
            return following
    return connection.execute(query + order, (event_id,)).fetchone()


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
                    "INSERT INTO tv_displays (id, name, credential_hash, event_id) VALUES (%s, %s, %s, %s)",
                    (pending["id"], pending["approved_name"], session_digest(credential), pending["approved_event_id"]),
                )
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
            event_id = display["event_id"]
            current = find_current_photo(connection, event_id, current_id)
            photo = next_photo(connection, event_id, current) if payload.get("advance") is True or not current else current
            connection.execute(
                """
                INSERT INTO tv_display_status (display_id, last_seen, current_photo_id) VALUES (%s, now(), %s)
                ON CONFLICT (display_id) DO UPDATE SET last_seen = now(), current_photo_id = EXCLUDED.current_photo_id
                WHERE tv_display_status.last_seen <= now() - interval '10 seconds'
                    OR tv_display_status.current_photo_id IS DISTINCT FROM EXCLUDED.current_photo_id
                """, (display["id"], current["id"] if current else None),
            )
        return jsonify(
            event_id=event_id, revision=display["config_revision"], slide_seconds=display["slide_seconds"],
            current_allowed=current is not None, photo_id=photo["id"] if photo else None,
            photo_url=url_for("tv_photo", photo_id=photo["id"]) if photo else None,
        )

    @app.get("/tv/photos/<uuid:photo_id>")
    def tv_photo(photo_id):
        token_hash = device_hash()
        if not token_hash or not database().execute(
            f"""
            SELECT 1 FROM tv_displays JOIN photos ON photos.event_id = tv_displays.event_id
            WHERE credential_hash = %s AND revoked_at IS NULL AND photos.id = %s AND {PHOTO_ELIGIBLE}
            """, (token_hash, photo_id),
        ).fetchone():
            abort(404)
        return send_from_directory(app.config["MEDIA_ROOT"] / str(photo_id), "display.jpg", conditional=False)

    def event_choice(connection):
        event_id = optional_uuid(request.form.get("event_id"))
        if event_id and not connection.execute("SELECT id FROM events WHERE id = %s", (event_id,)).fetchone():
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
            SELECT tv.id, tv.name, tv.event_id, tv.slide_seconds, tv.revoked_at, status.last_seen,
                status.last_seen > now() - interval '30 seconds' AS online,
                CASE WHEN photo.event_id = tv.event_id AND NOT photo.booth_deleted AND photo.deleted_at IS NULL
                    AND photo.hidden_at IS NULL AND photo.purged_at IS NULL THEN photo.source_filename END AS current_capture
            FROM tv_displays AS tv LEFT JOIN tv_display_status AS status ON status.display_id = tv.id
                LEFT JOIN photos AS photo ON photo.id = status.current_photo_id
            ORDER BY tv.revoked_at NULLS FIRST, lower(tv.name), tv.id
            """,
        ).fetchall()
        events = connection.execute(
            """
            SELECT id, name, event_date, is_public, is_link_shared, guest_password_hash IS NOT NULL AS enabled
            FROM events ORDER BY event_date DESC, created_at DESC, id DESC
            """,
        ).fetchall()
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
                name, event_id = display_name(), event_choice(connection)
                seconds = request.form.get("slide_seconds", type=int)
                if seconds is None or not 1 <= seconds <= 120:
                    abort(400, description="Enter a slideshow interval of 1–120 whole seconds.")
                result = connection.execute(
                    """
                    UPDATE tv_displays SET name = %s, event_id = %s, slide_seconds = %s,
                        config_revision = config_revision + 1 WHERE id = %s AND revoked_at IS NULL
                    """, (name, event_id, seconds, display_id),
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
            connection.execute("DELETE FROM tv_display_status WHERE display_id = %s", (display_id,))
            audit_action(connection, display_id, audit_label)
        return redirect(url_for("admin_tvs"), code=303)
