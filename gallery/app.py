import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path

import click
import psycopg
from flask import (
    Flask, Response, abort, current_app, g, jsonify, redirect, render_template, request,
    send_from_directory, session, url_for,
)
from PIL import Image, ImageOps
from psycopg.rows import dict_row
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from backup import register_backup
from booth_admin import booth_status_rows, register_booth_admin
from capture_media import (
    CAPTURE_VIEWS, capture_files, capture_page, capture_tags, decode_jpeg,
    find_capture_by_digest, find_legacy_upload, purge_capture, register_capture_media, save_previews,
)

PAGE_SIZE = 48
SLIDESHOW_TRANSITIONS = {"instant": "Instant", "fade": "Fade", "slide": "Slide", "zoom": "Zoom"}
STANDARD_LOGO_DIR = Path(__file__).resolve().parent / "static" / "standard-logos"
STANDARD_LOGOS = json.loads((STANDARD_LOGO_DIR / "logos.json").read_text())


def valid_logo_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[a-f0-9]{32}|[a-f0-9]{64})--.{1,48}\.png", value):
        return False
    name = value.split("--", 1)[1][:-4]
    return all(char.isalnum() or char in " -_" for char in name)


def logo_library(connection):
    rows = connection.execute("SELECT id FROM logo_library WHERE png IS NOT NULL ORDER BY id").fetchall()
    return sorted(((row["id"], row["id"].split("--", 1)[1][:-4]) for row in rows),
                  key=lambda logo: logo[1].casefold())


def database():
    if "database" not in g:
        g.database = psycopg.connect(
            current_app.config["DATABASE_URL"], row_factory=dict_row, autocommit=True,
        )
    return g.database


def event_record(event_id):
    event = database().execute("SELECT * FROM events WHERE id = %s", (event_id,)).fetchone()
    if event is None:
        abort(404)
    return event


def digest(value):
    return hashlib.sha256(value.encode()).digest()


def guest_grant(event):
    return digest(event["guest_password_hash"]).hex()


def is_admin():
    return session.get("admin") == digest(current_app.config["ADMIN_PASSWORD"]).hex()


def can_view(event):
    if event["is_public"] or is_admin():
        return True
    return bool(
        event["guest_password_hash"]
        and session.get("events", {}).get(str(event["id"])) == guest_grant(event)
    )


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


def lock_visible_capture(connection, event_id, photo_id):
    return connection.execute(
        """
        SELECT id FROM photos WHERE id = %s AND event_id = %s AND NOT booth_deleted
            AND deleted_at IS NULL AND purged_at IS NULL AND hidden_at IS NULL FOR UPDATE
        """, (photo_id, event_id),
    ).fetchone()


def check_csrf():
    expected = session.get("csrf")
    supplied = request.form.get("csrf", "")
    if not expected or not hmac.compare_digest(expected.encode(), supplied.encode()):
        abort(400)


def login_allowed(bucket):
    with database().transaction():
        database().execute("DELETE FROM login_attempts WHERE expires_at <= now()")
        record = database().execute(
            """
            INSERT INTO login_attempts (bucket, attempts, expires_at)
            VALUES (%s, 1, now() + interval '15 minutes')
            ON CONFLICT (bucket) DO UPDATE SET attempts = login_attempts.attempts + 1
            WHERE login_attempts.attempts < 10
            RETURNING attempts
            """,
            (bucket,),
        ).fetchone()
    return record is not None


def save_photo(upload, media_root, photo_id, overlay):
    # Keep the original private. Guest images omit the original metadata.
    corrected = decode_jpeg(upload.stream)
    corrected.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
    if overlay:
        with Image.open(io.BytesIO(overlay)) as source:
            overlay_image = ImageOps.fit(source, corrected.size, Image.Resampling.LANCZOS)
            composited = corrected.convert("RGBA")
            composited.alpha_composite(overlay_image)
            corrected = composited.convert("RGB")
    destination = media_root / str(photo_id)
    destination.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".upload-", dir=media_root) as temporary:
        temporary = Path(temporary)
        upload.stream.seek(0)
        with (temporary / "original.jpg").open("wb") as file:
            shutil.copyfileobj(upload.stream, file)
        if overlay:
            corrected.save(temporary / "overlay.jpg", "JPEG", quality=88, optimize=True)
        save_previews(corrected, temporary)
        for file in temporary.iterdir():
            with file.open("rb") as opened:
                os.fsync(opened.fileno())
            file.replace(destination / file.name)
        for directory in (destination, media_root):
            fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


def authenticated_booth(connection, *, lock=False):
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token or len(token) > 256:
        abort(401)
    booth = connection.execute(
        "SELECT id FROM booths WHERE token_hash = %s AND revoked_at IS NULL" + (" FOR UPDATE" if lock else ""),
        (digest(token),),
    ).fetchone()
    if not booth:
        abort(401)
    return booth["id"]


def booth_session_id(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 128
            or not all(char.isascii() and (char.isalnum() or char in "-_") for char in value)):
        abort(400, description="Supply a valid booth session ID.")
    return value


def event_name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 200 or "\x00" in value:
        abort(400, description="Supply a valid event name.")
    return value.strip()


def parse_event_id(value):
    if value is None:
        return None
    try:
        return uuid.UUID(value)
    except (AttributeError, TypeError, ValueError):
        abort(400, description="Supply a valid Gallery event ID.")


def bind_event(connection, booth_id, source_id, name, requested_event):
    query = "SELECT event_id FROM event_booths WHERE booth_id = %s AND booth_session_id = %s"
    key = (booth_id, source_id)
    binding = connection.execute(query, key).fetchone()
    if binding is None:
        # Serialize new bindings for this booth, including concurrent photo retries.
        connection.execute("SELECT id FROM booths WHERE id = %s FOR NO KEY UPDATE", (booth_id,))
        binding = connection.execute(query, key).fetchone()
    if binding:
        if requested_event is not None and binding["event_id"] != requested_event:
            abort(409, description="This booth session is linked to another event.")
        return binding["event_id"]

    if requested_event is None:
        requested_event = uuid.uuid5(booth_id, source_id)
        connection.execute(
            "INSERT INTO events (id, booth_id, booth_session_id, name) VALUES (%s, %s, %s, %s)",
            (requested_event, booth_id, source_id, name),
        )
    else:
        if not connection.execute("SELECT id FROM events WHERE id = %s", (requested_event,)).fetchone():
            abort(404, description="Gallery event not found.")
        if connection.execute(
            "SELECT 1 FROM event_booths WHERE event_id = %s AND booth_id = %s",
            (requested_event, booth_id),
        ).fetchone():
            abort(409, description="This booth has already joined the event.")
    connection.execute(
        "INSERT INTO event_booths (event_id, booth_id, booth_session_id) VALUES (%s, %s, %s)",
        (requested_event, booth_id, source_id),
    )
    return requested_event


def prepared_asset(stream, kind):
    limit = 8 * 1024 * 1024 if kind == "overlay" else 2 * 1024 * 1024
    formats = ("PNG", "WEBP") if kind == "overlay" else ("PNG", "JPEG", "WEBP")
    raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError(f"Choose a {kind} no larger than {limit // (1024 * 1024)} MB.")
    try:
        with Image.open(io.BytesIO(raw), formats=formats) as source:
            if max(source.size) > 4096:
                raise ValueError(f"The {kind} must be 4096 pixels or smaller on each side.")
            image = ImageOps.exif_transpose(source).convert("RGBA")
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError(f"Choose a valid {', '.join(formats)} image for the {kind}.") from exc
    if kind == "logo":
        image.thumbnail((384, 192), Image.Resampling.LANCZOS)
    image.info.clear()
    output = io.BytesIO()
    image.save(output, "PNG", optimize=True)
    if output.tell() > limit:
        raise ValueError(f"The {kind} is too large after conversion to PNG.")
    return output.getvalue()


def event_assets(connection, event_id):
    return {
        row["kind"]: row["revision"]
        for row in connection.execute("SELECT kind, revision FROM event_assets WHERE event_id = %s", (event_id,))
    }


def asset_png(connection, event_id, kind, revision):
    asset = connection.execute(
        "SELECT png FROM event_assets WHERE event_id = %s AND kind = %s AND revision = %s",
        (event_id, kind, revision),
    ).fetchone()
    if not asset:
        abort(404)
    return Response(asset["png"], mimetype="image/png")


def create_app():
    app = Flask(__name__)
    app.config.from_mapping(
        DATABASE_URL=os.environ["GALLERY_DATABASE_URL"],
        MEDIA_ROOT=Path(os.environ["GALLERY_MEDIA_ROOT"]).resolve(),
        ADMIN_PASSWORD=os.environ["GALLERY_ADMIN_PASSWORD"],
        SECRET_KEY=os.environ["GALLERY_SECRET_KEY"],
        MAX_CONTENT_LENGTH=32 * 1024 * 1024,
        MAX_FORM_PARTS=12,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.getenv("GALLERY_SECURE_COOKIES", "1") == "1",
        SESSION_COOKIE_NAME="photobooth_gallery",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    )
    if any(len(app.config[key]) < 24 for key in ("SECRET_KEY", "ADMIN_PASSWORD")):
        raise ValueError("Gallery secret and admin password must each be at least 24 characters.")
    if os.getenv("GALLERY_TRUST_PROXY") == "1":
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    @app.teardown_appcontext
    def close_database(_error):
        if connection := g.pop("database", None):
            connection.close()

    @app.after_request
    def protect_responses(response):
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        return response

    @app.context_processor
    def template_context():
        return {"csrf_token": csrf_token, "is_admin": is_admin}

    @app.get("/")
    def index():
        events = database().execute(
            """
            SELECT event.id, event.name, ARRAY(
                SELECT photo.id FROM photos AS photo
                WHERE photo.event_id = event.id AND NOT photo.booth_deleted AND photo.deleted_at IS NULL
                    AND photo.hidden_at IS NULL
                ORDER BY random() LIMIT 3
            ) AS sample_photo_ids
            FROM events AS event WHERE event.is_public
            ORDER BY event.created_at DESC, event.id DESC
            """
        ).fetchall()
        return render_template("index.html", events=events)

    @app.get("/healthz")
    def health():
        database().execute("SELECT 1 FROM photos LIMIT 1")
        media_root = app.config["MEDIA_ROOT"]
        if not media_root.is_dir() or not os.access(media_root, os.W_OK | os.X_OK):
            abort(503)
        return jsonify(status="ok")

    @app.get("/api/booth/events")
    def booth_events():
        connection = database()
        booth_id = authenticated_booth(connection)
        events = connection.execute(
            """
            SELECT events.id, events.name, events.created_at, event_booths.booth_session_id AS session_id,
                   COALESCE((SELECT jsonb_object_agg(kind, revision) FROM event_assets
                             WHERE event_id = events.id), '{}'::jsonb) AS assets
            FROM events LEFT JOIN event_booths ON event_booths.event_id = events.id
                AND event_booths.booth_id = %s
            ORDER BY events.created_at DESC
            """,
            (booth_id,),
        ).fetchall()
        return jsonify(events=[{
            **event, "created_at": event["created_at"].isoformat(),
        } for event in events])

    @app.get("/api/booth/events/<uuid:event_id>/assets/<kind>/<revision>")
    def booth_event_asset(event_id, kind, revision):
        connection = database()
        authenticated_booth(connection)
        return asset_png(connection, event_id, kind, revision)

    @app.get("/api/booth/logos")
    def booth_logos():
        connection = database()
        authenticated_booth(connection)
        rows = connection.execute(
            "SELECT id, CASE WHEN png IS NOT NULL THEN revision END AS revision FROM logo_library ORDER BY id"
        ).fetchall()
        return jsonify(logos=rows)

    def library_logo_png(logo_id):
        row = database().execute("SELECT png FROM logo_library WHERE id = %s", (logo_id,)).fetchone()
        if not row or row["png"] is None:
            abort(404)
        return Response(row["png"], mimetype="image/png")

    @app.route("/api/booth/logos/<logo_id>", methods=["GET", "PUT"])
    def booth_logo(logo_id):
        connection = database()
        authenticated_booth(connection)
        if not valid_logo_id(logo_id):
            abort(404)
        if request.method == "GET":
            return library_logo_png(logo_id)
        if request.mimetype != "image/png":
            abort(415)
        try:
            png = prepared_asset(request.stream, "logo")
        except ValueError as exc:
            abort(400, description=str(exc))
        # A retry cannot overwrite a logo or restore a removed library entry.
        connection.execute(
            "INSERT INTO logo_library (id, revision, png) VALUES (%s, %s, %s) ON CONFLICT (id) DO NOTHING",
            (logo_id, hashlib.sha256(png).hexdigest(), png),
        )
        return jsonify(saved=True)

    @app.get("/events/<uuid:event_id>/logo/<revision>")
    def event_logo(event_id, revision):
        if not can_view(event_record(event_id)):
            abort(404)
        return asset_png(database(), event_id, "logo", revision)

    @app.put("/api/booth/sessions/<source_id>")
    def booth_session(source_id):
        connection = database()
        booth_id = authenticated_booth(connection)
        payload = request.get_json()
        if not isinstance(payload, dict):
            abort(400)
        source_id = booth_session_id(source_id)
        requested_event = parse_event_id(payload.get("event_id"))
        name = event_name(payload.get("name")) if requested_event is None else None
        with connection.transaction():
            event_id = bind_event(connection, booth_id, source_id, name, requested_event)
        return jsonify(event_id=event_id)

    @app.post("/api/uploads")
    def upload():
        connection = database()
        booth_id = authenticated_booth(connection)
        source_id = booth_session_id(request.form.get("session_id"))
        name = event_name(request.form.get("session_name"))
        requested_event = parse_event_id(request.form.get("event_id"))
        image = request.files.get("image")
        if not image:
            abort(400, description="Supply a JPEG.")
        try:
            upload_key = uuid.UUID(request.form.get("idempotency_key", ""))
        except ValueError:
            abort(400, description="Supply a valid upload key.")
        filename = image.filename
        if not filename or len(filename) > 250 or "/" in filename or "\\" in filename or "\x00" in filename:
            abort(400, description="Supply a capture filename.")
        deleted = request.form.get("booth_deleted") == "1"
        with connection.transaction():
            event_id = bind_event(connection, booth_id, source_id, name, requested_event)
            legacy_id = None
            if request.form.get("legacy_lookup") == "1":
                known_key = connection.execute(
                    "SELECT 1 FROM photos WHERE event_id = %s AND booth_id = %s AND upload_key = %s",
                    (event_id, booth_id, upload_key),
                ).fetchone()
                if not known_key:
                    legacy_id = find_legacy_upload(connection, event_id, booth_id, filename, image.stream)
            if legacy_id:
                photo_id = legacy_id
                updated = connection.execute(
                    """
                    UPDATE photos SET source_filename = %s, booth_deleted = booth_deleted OR %s
                    WHERE id = %s AND purged_at IS NULL
                    """,
                    (filename, deleted, photo_id),
                )
                if not updated.rowcount:
                    abort(410)
                created = False
            else:
                photo_id = uuid.uuid5(event_id, f"{booth_id}:{upload_key}")
                inserted = connection.execute(
                    """
                    INSERT INTO photos (id, event_id, booth_id, upload_key, source_filename, booth_deleted)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (event_id, booth_id, upload_key) DO NOTHING RETURNING id
                    """,
                    (photo_id, event_id, booth_id, upload_key, filename, deleted),
                ).fetchone()
                created = inserted is not None
                if created:
                    overlay = connection.execute(
                        "SELECT png FROM event_assets WHERE event_id = %s AND kind = 'overlay'", (event_id,),
                    ).fetchone()
                    save_photo(image, app.config["MEDIA_ROOT"], photo_id, overlay["png"] if overlay else None)
                else:
                    updated = connection.execute(
                        """
                        UPDATE photos SET source_filename = COALESCE(source_filename, %s),
                            booth_deleted = booth_deleted OR %s
                        WHERE event_id = %s AND booth_id = %s AND upload_key = %s AND purged_at IS NULL
                        RETURNING id
                        """,
                        (filename, deleted, event_id, booth_id, upload_key),
                    ).fetchone()
                    if not updated:
                        abort(410)
                    photo_id = updated["id"]
        return jsonify(photo_id=photo_id, capture_assets=True), 201 if created else 200

    @app.put("/api/booth/sessions/<source_id>/purges/<uuid:upload_key>")
    def booth_purge_capture(source_id, upload_key):
        source_id = booth_session_id(source_id)
        payload = request.get_json()
        if not isinstance(payload, dict):
            abort(400)
        name = event_name(payload.get("session_name"))
        requested_event = parse_event_id(payload.get("event_id"))
        filename = payload.get("filename")
        digests = payload.get("digests")
        if (not isinstance(filename, str) or not 1 <= len(filename) <= 250
                or any(char in filename for char in ("/", "\\", "\x00"))
                or not isinstance(digests, list) or not 1 <= len(digests) <= 2
                or not all(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) for value in digests)):
            abort(400, description="Supply a capture filename and its digest.")
        connection = database()
        with connection.transaction():
            booth_id = authenticated_booth(connection)
            event_id = bind_event(connection, booth_id, source_id, name, requested_event)
            new_id = uuid.uuid5(event_id, f"{booth_id}:{upload_key}")
            matching_id = (
                find_capture_by_digest(connection, event_id, booth_id, filename, digests)
                if payload.get("legacy_lookup") is True else None
            )
            photo = connection.execute(
                """
                INSERT INTO photos (id, event_id, booth_id, upload_key, source_filename,
                                    deleted_at, purged_at, purge_sha256, purge_ack_at)
                VALUES (%s, %s, %s, %s, %s, now(), now(), %s, now())
                ON CONFLICT (event_id, booth_id, upload_key) DO UPDATE SET upload_key = EXCLUDED.upload_key
                RETURNING id
                """, (new_id, event_id, booth_id, upload_key, filename, digests[0]),
            ).fetchone()
            ids = {photo["id"]}
            if matching_id:
                ids.add(matching_id)
            for record in connection.execute(
                "SELECT * FROM photos WHERE id = ANY(%s) ORDER BY id FOR UPDATE", (list(ids),)
            ).fetchall():
                purge_capture(connection, record, app.config["MEDIA_ROOT"])
                connection.execute("UPDATE photos SET purge_ack_at = now() WHERE id = %s", (record["id"],))
        return jsonify(saved=True)

    @app.route("/events/<uuid:event_id>", methods=["GET", "POST"])
    def browse(event_id):
        event = event_record(event_id)
        if not event["is_public"] and not event["guest_password_hash"] and not is_admin():
            abort(404)
        if request.method == "POST":
            check_csrf()
            page = "slideshow" if request.args.get("view") == "slideshow" else "browse"
            if event["is_public"]:
                return redirect(url_for(page, event_id=event_id))
            if not login_allowed(f"guest:{event_id}:{request.remote_addr}"):
                return render_template("login.html", event=event, error="Too many attempts. Try again later."), 429
            password = request.form.get("password", "")
            if len(password) <= 128 and check_password_hash(event["guest_password_hash"] or "", password):
                grants = session.get("events", {})
                grants.pop(str(event_id), None)
                grants[str(event_id)] = guest_grant(event)
                session["events"] = dict(list(grants.items())[-12:])
                session.permanent = True
                return redirect(url_for(page, event_id=event_id))
            return render_template("login.html", event=event, error="Incorrect event password."), 401
        if not can_view(event):
            return render_template("login.html", event=event)
        if request.args.get("view") == "slideshow":
            return redirect(url_for("slideshow", event_id=event_id))
        page = request.args.get("page", 1, type=int)
        if not 1 <= page <= 1_000_000:
            abort(404)
        admin = is_admin()
        view = request.args.get("view", "all")
        if not admin or view not in CAPTURE_VIEWS:
            view = "all"
        root = app.config["MEDIA_ROOT"]
        photos = capture_page(database(), event_id, view, (page - 1) * PAGE_SIZE, PAGE_SIZE + 1, root, admin=admin)
        feedback = {}
        if view == "all" and photos:
            rows = database().execute(
                """
                SELECT photo_id, count(*) FILTER (WHERE kind = 'upvote') AS upvotes,
                    bool_or(kind = 'upvote' AND session_hash = %(session)s) AS upvoted,
                    bool_or(kind = 'report' AND session_hash = %(session)s) AS reported
                FROM capture_feedback WHERE photo_id = ANY(%(photos)s)
                GROUP BY photo_id
                """, {"session": digest(csrf_token()), "photos": [record["id"] for record in photos[:PAGE_SIZE]]},
            )
            feedback = {row["photo_id"]: row for row in rows}
        if admin:
            for record in photos[:PAGE_SIZE]:
                role = record.get("role")
                record["files"] = [role] if role else capture_files(record, root)
                record["tags"] = capture_tags(record)
        return render_template(
            "event.html", event=event, photos=photos[:PAGE_SIZE], admin=admin,
            view=view, capture_views=CAPTURE_VIEWS, feedback=feedback,
            page=page, page_size=PAGE_SIZE, has_next=len(photos) > PAGE_SIZE,
            logo=event_assets(database(), event_id).get("logo"),
        )

    @app.post("/events/<uuid:event_id>/photos/<uuid:photo_id>/feedback")
    def submit_capture_feedback(event_id, photo_id):
        if not can_view(event_record(event_id)):
            abort(404)
        check_csrf()
        kind = request.form.get("kind")
        if kind not in {"upvote", "report"}:
            abort(400)
        connection = database()
        with connection.transaction():
            if not lock_visible_capture(connection, event_id, photo_id):
                abort(404)
            connection.execute(
                """
                INSERT INTO capture_feedback (photo_id, session_hash, kind) VALUES (%s, %s, %s)
                ON CONFLICT DO NOTHING
                """, (photo_id, digest(csrf_token()), kind),
            )
            if kind == "upvote":
                total = connection.execute(
                    "SELECT count(*) AS upvotes FROM capture_feedback WHERE photo_id = %s AND kind = 'upvote'",
                    (photo_id,),
                ).fetchone()
                return jsonify(total)
        return "", 204

    @app.get("/events/<uuid:event_id>/slideshow")
    def slideshow(event_id):
        event = event_record(event_id)
        if not can_view(event):
            return redirect(url_for("browse", event_id=event_id, view="slideshow"))
        return render_template("slideshow.html", event=event)

    @app.get("/events/<uuid:event_id>/slideshow/photos")
    def slideshow_photos(event_id):
        if not can_view(event_record(event_id)):
            abort(404)
        photos = database().execute(
            """
            SELECT id FROM photos WHERE event_id = %s AND NOT booth_deleted AND deleted_at IS NULL
                AND hidden_at IS NULL
            ORDER BY created_at, id
            """, (event_id,),
        )
        photo_ids = [photo["id"] for photo in photos]
        revision = hashlib.sha256(b"".join(photo_id.bytes for photo_id in photo_ids)).hexdigest()
        if request.if_none_match.contains_weak(revision):
            response = app.response_class(status=304)
        else:
            response = jsonify(photos=[
                url_for("photo", event_id=event_id, photo_id=photo_id, variant="display")
                for photo_id in photo_ids
            ])
        response.set_etag(revision)
        return response

    @app.get("/events/<uuid:event_id>/photos/<uuid:photo_id>/<variant>")
    def photo(event_id, photo_id, variant):
        if variant not in {"thumb", "display"} or not can_view(event_record(event_id)):
            abort(404)
        photo = database().execute(
            """SELECT id FROM photos WHERE id = %s AND event_id = %s AND purged_at IS NULL
               AND (%s OR (NOT booth_deleted AND deleted_at IS NULL AND hidden_at IS NULL))""",
            (photo_id, event_id, is_admin()),
        ).fetchone()
        if not photo:
            abort(404)
        return send_from_directory(app.config["MEDIA_ROOT"] / str(photo_id), f"{variant}.jpg")

    @app.route("/admin", methods=["GET", "POST"])
    def admin():
        if request.method == "POST":
            check_csrf()
            if not login_allowed(f"admin:{request.remote_addr}"):
                return render_template("login.html", error="Too many attempts. Try again later."), 429
            password = request.form.get("password", "")
            if hmac.compare_digest(password.encode(), app.config["ADMIN_PASSWORD"].encode()):
                session.clear()
                session["admin"] = digest(app.config["ADMIN_PASSWORD"]).hex()
                session.permanent = True
                return redirect(url_for("admin"))
            return render_template("login.html", error="Incorrect administrator password."), 401
        if not is_admin():
            return render_template("login.html")
        events = database().execute(
            """
            SELECT events.id, events.name, events.is_public, events.guest_password_hash IS NOT NULL AS enabled,
                   ARRAY(SELECT booths.name FROM event_booths JOIN booths ON booths.id = event_booths.booth_id
                         WHERE event_booths.event_id = events.id ORDER BY booths.name) AS booth_names,
                   (SELECT count(*) FROM photos WHERE event_id = events.id AND purged_at IS NULL) AS photo_count
            FROM events
            ORDER BY events.created_at DESC
            """
        ).fetchall()
        reports = database().execute(
            """
            SELECT photos.id, photos.event_id, events.name AS event_name, count(*) AS report_count
            FROM capture_feedback JOIN photos ON photos.id = capture_feedback.photo_id
                JOIN events ON events.id = photos.event_id
            WHERE kind = 'report' AND NOT reviewed AND NOT photos.booth_deleted
                AND photos.deleted_at IS NULL AND photos.purged_at IS NULL AND photos.hidden_at IS NULL
            GROUP BY photos.id, events.name ORDER BY min(capture_feedback.created_at), photos.id
            """
        ).fetchall()
        return render_template("admin.html", events=events, reports=reports)

    @app.post("/admin/events/<uuid:event_id>/photos/<uuid:photo_id>/review")
    def review_capture(event_id, photo_id):
        if not is_admin():
            abort(403)
        check_csrf()
        action = request.form.get("action")
        if action not in {"keep", "hide"}:
            abort(400)
        connection = database()
        with connection.transaction():
            if lock_visible_capture(connection, event_id, photo_id):
                reports = connection.execute(
                    "UPDATE capture_feedback SET reviewed = true WHERE photo_id = %s AND kind = 'report' AND NOT reviewed",
                    (photo_id,),
                )
                if reports.rowcount and action == "hide":
                    connection.execute("UPDATE photos SET hidden_at = now() WHERE id = %s", (photo_id,))
        return redirect(url_for("admin", _anchor="reported-captures"), code=303)

    @app.route("/admin/events/new", methods=["GET", "POST"])
    @app.route("/admin/events/<uuid:event_id>/edit", methods=["GET", "POST"])
    def prepare_event(event_id=None):
        if not is_admin():
            abort(403)
        connection = database()
        event = event_record(event_id) if event_id else None
        assets = event_assets(connection, event_id) if event_id else {}
        defaults = {"slideshow_seconds": 5, "slideshow_transition": "instant", "slideshow_live_seconds": 10}
        settings = {key: event[key] if event else default for key, default in defaults.items()}
        is_public = event["is_public"] if event else False

        def editor(**context):
            return render_template(
                "prepare-event.html", event=event, assets=assets, is_public=is_public,
                transitions=SLIDESHOW_TRANSITIONS, standard_logos=STANDARD_LOGOS,
                uploaded_logos=logo_library(connection), **settings, **context,
            )

        logo_choice = "keep" if assets.get("logo") else "none"
        if request.method == "GET":
            return editor(logo_choice=logo_choice)
        check_csrf()
        name = request.form.get("name", "").strip()
        settings = {key: request.form.get(key, value) for key, value in settings.items()}
        is_public = request.form.get("visibility", "public" if is_public else "unlisted") == "public"
        changes = {}
        new_logo_id = None
        try:
            for key, label in (("slideshow_seconds", "slideshow interval"), ("slideshow_live_seconds", "Live duration")):
                try:
                    seconds = int(settings[key])
                except ValueError:
                    seconds = 0
                if not 1 <= seconds <= 120:
                    raise ValueError(f"Enter a {label} of 1–120 whole seconds.")
                settings[key] = seconds
            if settings["slideshow_transition"] not in SLIDESHOW_TRANSITIONS:
                raise ValueError("Choose an available slideshow transition.")
            if not 1 <= len(name) <= 200 or "\x00" in name:
                raise ValueError("Enter an event name of up to 200 characters.")
            overlay = request.files.get("overlay")
            if overlay and overlay.filename:
                changes["overlay"] = prepared_asset(overlay.stream, "overlay")
            elif request.form.get("remove_overlay") == "1":
                changes["overlay"] = None
            logo_choice = request.form.get("logo_choice", logo_choice)
            upload = request.files.get("logo")
            if upload and upload.filename:
                changes["logo"] = prepared_asset(upload.stream, "logo")
                logo_name = secure_filename(Path(upload.filename).stem)[:48] or "Logo"
                new_logo_id = f"{uuid.uuid4().hex}--{logo_name}.png"
            elif logo_choice == "none" or request.form.get("remove_logo") == "1":
                changes["logo"] = None
            elif logo_choice in STANDARD_LOGOS:
                changes["logo"] = (STANDARD_LOGO_DIR / logo_choice).read_bytes()
            elif logo_choice != "keep":
                row = connection.execute("SELECT png FROM logo_library WHERE id = %s", (logo_choice,)).fetchone()
                if not row or row["png"] is None:
                    raise ValueError("Choose an available logo.")
                changes["logo"] = row["png"]
        except ValueError as exc:
            return editor(name=name, logo_choice=logo_choice, error=str(exc)), 400
        values = (name, is_public, settings["slideshow_seconds"], settings["slideshow_transition"],
                  settings["slideshow_live_seconds"])
        with connection.transaction():
            if new_logo_id:
                png = changes["logo"]
                connection.execute(
                    "INSERT INTO logo_library (id, revision, png) VALUES (%s, %s, %s)",
                    (new_logo_id, hashlib.sha256(png).hexdigest(), png),
                )
            if event_id:
                connection.execute(
                    """
                    UPDATE events SET name = %s, is_public = %s, slideshow_seconds = %s,
                        slideshow_transition = %s, slideshow_live_seconds = %s WHERE id = %s
                    """, (*values, event_id),
                )
            else:
                event_id = uuid.uuid4()
                connection.execute(
                    """
                    INSERT INTO events (name, is_public, slideshow_seconds, slideshow_transition, slideshow_live_seconds, id)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """, (*values, event_id),
                )
            for kind, png in changes.items():
                if png is None:
                    connection.execute("DELETE FROM event_assets WHERE event_id = %s AND kind = %s", (event_id, kind))
                else:
                    connection.execute(
                        """
                        INSERT INTO event_assets (event_id, kind, revision, png) VALUES (%s, %s, %s, %s)
                        ON CONFLICT (event_id, kind) DO UPDATE SET revision = EXCLUDED.revision, png = EXCLUDED.png
                        """,
                        (event_id, kind, hashlib.sha256(png).hexdigest(), png),
                    )
        return redirect(url_for("admin"))

    @app.get("/admin/logos")
    def admin_logos():
        if not is_admin():
            abort(403)
        return render_template("logos.html", uploaded_logos=logo_library(database()))

    @app.get("/admin/logos/<logo_id>")
    def admin_logo(logo_id):
        if not is_admin():
            abort(403)
        return library_logo_png(logo_id)

    @app.post("/admin/logos/<logo_id>/remove")
    def remove_library_logo(logo_id):
        if not is_admin():
            abort(403)
        check_csrf()
        if not valid_logo_id(logo_id):
            abort(404)
        database().execute("UPDATE logo_library SET png = NULL WHERE id = %s", (logo_id,))
        return redirect(url_for("admin_logos"))

    @app.get("/admin/events/<uuid:event_id>/assets/<kind>/<revision>")
    def admin_event_asset(event_id, kind, revision):
        if not is_admin():
            abort(403)
        return asset_png(database(), event_id, kind, revision)

    @app.post("/admin/events/<uuid:event_id>")
    def update_event(event_id):
        if not is_admin():
            abort(403)
        check_csrf()
        event_record(event_id)
        action = request.form.get("action")
        password = request.form.get("password", "")
        if action == "enable" and 8 <= len(password) <= 128:
            password_hash = generate_password_hash(password)
        elif action == "disable":
            password_hash = None
        else:
            abort(400, description="Use a guest password between 8 and 128 characters.")
        connection = database()
        connection.execute("UPDATE events SET guest_password_hash = %s WHERE id = %s", (password_hash, event_id))
        return redirect(url_for("admin"))

    @app.post("/logout")
    def logout():
        check_csrf()
        session.clear()
        return redirect(url_for("index"))

    @app.cli.command("init-db")
    def init_db():
        schema = Path(__file__).with_name("schema.sql").read_text()
        with database().transaction():
            database().execute(schema)
        click.echo("Gallery schema is ready.")

    def booth_action(action, name):
        if not 1 <= len(name) <= 120 or "\x00" in name:
            raise ValueError("Enter a booth name of up to 120 characters.")
        token = secrets.token_urlsafe(32) if action != "revoke" else None
        connection = database()
        try:
            with connection.transaction():
                if action == "add":
                    connection.execute(
                        "INSERT INTO booths (id, name, token_hash) VALUES (%s, %s, %s)",
                        (uuid.uuid4(), name, digest(token)),
                    )
                else:
                    if action == "rotate":
                        updated = connection.execute(
                            "UPDATE booths SET token_hash = %s, revoked_at = NULL WHERE name = %s RETURNING id",
                            (digest(token), name),
                        ).fetchone()
                    else:
                        updated = connection.execute(
                            "UPDATE booths SET revoked_at = now() WHERE name = %s RETURNING id", (name,),
                        ).fetchone()
                    if not updated:
                        raise ValueError("Booth not found.")
                    connection.execute(
                        """
                        UPDATE booth_admin_commands SET state = 'expired', payload = NULL
                        WHERE booth_id = %s AND state IN ('queued', 'delivered')
                        """, (updated["id"],),
                    )
                    if action == "rotate":
                        connection.execute("DELETE FROM booth_admin_status WHERE booth_id = %s", (updated["id"],))
        except psycopg.errors.UniqueViolation:
            raise ValueError("A booth with that name already exists.") from None
        return token

    @app.route("/admin/booths", methods=["GET", "POST"])
    def admin_booths():
        if not is_admin():
            abort(403)
        credential = None
        error = None
        if request.method == "POST":
            check_csrf()
            action = request.form.get("action")
            if action not in {"add", "rotate", "revoke"}:
                abort(400)
            try:
                credential = booth_action(action, request.form.get("name", "").strip())
            except ValueError as exc:
                error = str(exc)
            if action == "revoke" and not error:
                return redirect(url_for("admin_booths"))
        booths = booth_status_rows(database())
        return render_template("booths.html", booths=booths, credential=credential, error=error), 400 if error else 200

    def cli_booth_action(action, name):
        try:
            token = booth_action(action, name.strip())
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        if token:
            click.echo(token)

    @app.cli.command("add-booth")
    @click.argument("name")
    def add_booth(name):
        cli_booth_action("add", name)

    @app.cli.command("rotate-booth-token")
    @click.argument("name")
    def rotate_booth_token(name):
        cli_booth_action("rotate", name)

    @app.cli.command("revoke-booth")
    @click.argument("name")
    def revoke_booth(name):
        cli_booth_action("revoke", name)

    register_capture_media(app, database, authenticated_booth, event_record, is_admin, check_csrf)
    register_backup(app, database, is_admin, check_csrf)
    register_booth_admin(app, database, authenticated_booth, is_admin, check_csrf)
    return app
