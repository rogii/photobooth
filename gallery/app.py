# Copyright (C) 2026 Jonas Brehmer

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
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import click
import psycopg
import qrcode
from flask import (
    Flask, Response, abort, current_app, g, jsonify, redirect, render_template, request,
    send_from_directory, session, url_for,
)
from PIL import Image, ImageOps
from psycopg.rows import dict_row
from werkzeug.exceptions import Conflict
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from account_admin import account_event_ids, register_account_admin
from backup import register_backup
from device_release_sync import register_device_release_sync
from device_updates import register_device_updates
from booth_admin import booth_status_rows, register_booth_admin
from capture_media import (
    CAPTURE_VIEWS, capture_files, capture_page, capture_tags, composite_overlay, decode_jpeg,
    find_capture_by_digest, find_legacy_upload, purge_capture, register_capture_media, save_previews,
)
from historical_import import register_historical_import
from historical_media import render_capture
from localization import LANGUAGES, gallery_language, translate
from owner_auth import (
    account_for_session, record_account_action, register_owner_commands, session_digest, sign_in_account, username_key,
)
from recovery import capture_route, register_recovery
from tv_display import register_tv_display
from tv_power import authenticated_reporter
from tv_rotation import live_uploads, publish_upload, upload_head

PAGE_SIZE = 48
REPORT_PAGE_SIZE = 24
REPORT_REASON_MAX_LENGTH = 500
MAX_REPORT_THRESHOLD = 2_147_483_647
SLIDESHOW_TRANSITIONS = {"instant": "Instant", "fade": "Fade", "slide": "Slide", "zoom": "Zoom"}
STANDARD_LOGO_DIR = Path(__file__).resolve().parent / "static" / "standard-logos"
STANDARD_LOGOS = json.loads((STANDARD_LOGO_DIR / "logos.json").read_text())


class SessionClosed(Conflict):
    def __init__(self, event_id):
        super().__init__()
        self.event_id = event_id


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


def gallery_preferences():
    if "gallery_preferences" not in g:
        g.gallery_preferences = database().execute(
            "SELECT language, report_hide_threshold FROM gallery_settings WHERE singleton",
        ).fetchone()
        if g.gallery_preferences["report_hide_threshold"] is None:
            g.gallery_preferences["report_hide_threshold"] = current_app.config["REPORT_HIDE_THRESHOLD"]
    return g.gallery_preferences


def event_record(event_id):
    event = database().execute("SELECT * FROM events WHERE id = %s AND deleted_at IS NULL", (event_id,)).fetchone()
    if event is None:
        abort(404)
    return event


def digest(value):
    return hashlib.sha256(value.encode()).digest()


def guest_grant(event):
    return digest(event["guest_password_hash"]).hex()


def event_share_token(event):
    # Derive a stable bearer token without storing it in the database.
    message = f"event-share:{event['id']}:{event['guest_share_id']}".encode()
    return hmac.new(current_app.secret_key.encode(), message, hashlib.sha256).hexdigest()


def event_share_url(event):
    # Fragments stay out of web server request logs and referrers.
    return url_for("redeem_event_share", event_id=event["id"], _external=True) + "#" + event_share_token(event)


def current_account():
    if "gallery_account" not in g:
        token_hash = session_digest(session.get("account_session"))
        g.gallery_account = account_for_session(database(), token_hash) if token_hash else None
    return g.gallery_account


def account_role():
    account = current_account()
    return account["role"] if account else None


def is_owner():
    return account_role() == "owner"


def is_admin():
    return account_role() in {"owner", "admin"}


def assigned_event_ids():
    if "assigned_event_ids" not in g:
        account = current_account()
        g.assigned_event_ids = account_event_ids(database(), account["id"]) if account else []
    return g.assigned_event_ids


def can_manage_event(event_id):
    return is_admin() or (event_id is not None and account_role() == "coordinator" and event_id in assigned_event_ids())


def audit_action(connection, resource_id, action, *, detail=None):
    record_account_action(connection, current_account()["id"], resource_id, action, detail=detail)


def can_view(event):
    if (event["is_public"] or is_admin()
            or (account_role() in {"coordinator", "user"} and event["id"] in assigned_event_ids())):
        return True
    if event["guest_share_id"]:
        return session.get("event_shares", {}).get(str(event["id"])) == str(event["guest_share_id"])
    if event["guest_password_hash"]:
        return session.get("events", {}).get(str(event["id"])) == guest_grant(event)
    return event["is_link_shared"]


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


def qr_png(link):
    code = io.BytesIO()
    qrcode.make(link, box_size=8).save(code, "PNG")
    return Response(code.getvalue(), mimetype="image/png")


def lock_capture_for_moderation(connection, event_id, photo_id, *, include_hidden=False):
    return connection.execute(
        """
        SELECT photo.hidden_at FROM photos AS photo JOIN events AS event ON event.id = photo.event_id
        WHERE photo.id = %s AND photo.event_id = %s AND event.deleted_at IS NULL AND NOT photo.booth_deleted
            AND photo.deleted_at IS NULL AND photo.purged_at IS NULL AND (%s OR photo.hidden_at IS NULL)
        FOR UPDATE OF photo
        """, (photo_id, event_id, include_hidden),
    ).fetchone()


def resolve_capture_reports(connection, photo_id, resolution):
    reports = connection.execute(
        """
        UPDATE capture_feedback SET reviewed = true, resolution = %s
        WHERE photo_id = %s AND kind = 'report' AND NOT reviewed
        """, (resolution, photo_id),
    )
    if reports.rowcount and resolution in {"hide", "auto_hide"}:
        connection.execute("UPDATE photos SET hidden_at = now() WHERE id = %s", (photo_id,))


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
        corrected = composite_overlay(corrected, overlay)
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


def parse_capture_time(value):
    if not value or len(value) > 40:
        return None
    try:
        captured_at = datetime.fromisoformat(value)
    except ValueError:
        return None
    if captured_at.tzinfo is None or captured_at > datetime.now(timezone.utc) + timedelta(minutes=5):
        return None
    return captured_at


def event_upload_closed(connection, event_id, *, block_booth_purge=False):
    # A closure update must wait for uploads that have started accepting new captures.
    event = connection.execute(
        "SELECT uploads_closed_at, is_historical, deleted_at, purge_booth_sessions FROM events WHERE id = %s FOR SHARE",
        (event_id,),
    ).fetchone()
    if event is None:
        abort(404, description="Gallery event not found.")
    if block_booth_purge and event["purge_booth_sessions"]:
        raise SessionClosed(event_id)
    return bool(event["is_historical"] or event["uploads_closed_at"] or event["deleted_at"])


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
        if event_upload_closed(connection, requested_event):
            raise SessionClosed(requested_event)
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
        raise ValueError(translate("Choose an image no larger than {size} MB.", size=limit // (1024 * 1024)))
    try:
        with Image.open(io.BytesIO(raw), formats=formats) as source:
            if max(source.size) > 4096:
                raise ValueError(translate("The image must be 4096 pixels or smaller on each side."))
            image = ImageOps.exif_transpose(source).convert("RGBA")
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError(translate("Choose a valid image ({formats}).", formats=", ".join(formats))) from exc
    if kind == "logo":
        image.thumbnail((384, 192), Image.Resampling.LANCZOS)
    image.info.clear()
    output = io.BytesIO()
    image.save(output, "PNG", optimize=True)
    if output.tell() > limit:
        raise ValueError(translate("The image is too large after conversion to PNG."))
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


def event_title_logos(connection, event_ids):
    if not event_ids:
        return {}
    rows = connection.execute(
        """
        SELECT event_id, revision AS logo, true AS event_logo FROM event_assets
        WHERE event_id = ANY(%(events)s) AND kind = 'logo'
        UNION ALL
        SELECT DISTINCT binding.event_id, binding.footer_logo_id, false
        FROM event_booths AS binding
        LEFT JOIN logo_library AS library ON library.id = binding.footer_logo_id
        WHERE binding.event_id = ANY(%(events)s)
            AND (binding.footer_logo_id = ANY(%(standard)s) OR library.png IS NOT NULL)
            AND NOT EXISTS (
                SELECT 1 FROM event_assets
                WHERE event_id = binding.event_id AND kind = 'logo'
            )
        ORDER BY event_id, logo
        """, {"events": event_ids, "standard": list(STANDARD_LOGOS)},
    )
    urls = {}
    for row in rows:
        event_id, logo = row["event_id"], row["logo"]
        if row["event_logo"]:
            url = url_for("event_logo", event_id=event_id, revision=logo)
        elif logo in STANDARD_LOGOS:
            url = url_for("static", filename=f"standard-logos/{logo}")
        else:
            url = url_for("event_booth_logo", event_id=event_id, logo_id=logo)
        urls.setdefault(event_id, []).append(url)
    return urls


def create_app():
    app = Flask(__name__)
    app.config.from_mapping(
        DATABASE_URL=os.environ["GALLERY_DATABASE_URL"],
        MEDIA_ROOT=Path(os.environ["GALLERY_MEDIA_ROOT"]).resolve(),
        IMPORT_INBOX=Path(os.getenv("GALLERY_IMPORT_INBOX", "/var/lib/photobooth-gallery/import-inbox")),
        SECRET_KEY=os.environ["GALLERY_SECRET_KEY"],
        REPORT_HIDE_THRESHOLD=int(os.getenv("GALLERY_REPORT_HIDE_THRESHOLD", "3")),
        MAX_CONTENT_LENGTH=32 * 1024 * 1024,
        MAX_FORM_PARTS=12,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.getenv("GALLERY_SECURE_COOKIES", "1") == "1",
        SESSION_COOKIE_NAME="photobooth_gallery",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    )
    if len(app.config["SECRET_KEY"]) < 24:
        raise ValueError("Gallery secret must be at least 24 characters.")
    if not 1 <= app.config["REPORT_HIDE_THRESHOLD"] <= MAX_REPORT_THRESHOLD:
        raise ValueError("GALLERY_REPORT_HIDE_THRESHOLD must be a positive integer.")
    app.extensions["gallery_preferences"] = gallery_preferences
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
        return {
            "csrf_token": csrf_token, "is_admin": is_admin, "is_owner": is_owner,
            "account_role": account_role(), "gallery_t": translate,
            "gallery_language": gallery_language(), "event_share_url": event_share_url,
        }

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(409)
    @app.errorhandler(429)
    def gallery_error(error):
        if request.path.startswith(("/api/", "/static/")):
            return error
        headings = {
            400: "Bad request", 403: "Access denied", 404: "Page not found",
            409: "Conflict", 429: "Too many attempts. Try again later.",
        }
        description = error.description if error.description != type(error).description else None
        return render_template("error.html", heading=headings[error.code], description=description), error.code

    @app.errorhandler(SessionClosed)
    def session_closed(error):
        return jsonify(error="session_closed", event_id=error.event_id), 409

    @app.get("/")
    def index():
        events = database().execute(
            """
            SELECT event.id, event.name, event.event_date, ARRAY(
                SELECT photo.id FROM photos AS photo
                WHERE photo.event_id = event.id AND NOT photo.booth_deleted AND photo.deleted_at IS NULL
                    AND photo.hidden_at IS NULL
                ORDER BY random() LIMIT 3
            ) AS sample_photo_ids
            FROM events AS event WHERE event.is_public AND event.deleted_at IS NULL
            ORDER BY event.event_date DESC, event.created_at DESC, event.id DESC
            """
        ).fetchall()
        return render_template(
            "index.html", events=events,
            event_logos=event_title_logos(database(), [event["id"] for event in events]),
        )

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
            SELECT events.id, events.name, events.created_at, events.event_date,
                   events.uploads_closed_at IS NOT NULL AS uploads_closed, event_booths.booth_session_id AS session_id,
                   (SELECT revision FROM event_assets WHERE event_id = events.id AND kind = 'overlay'
                    AND reapply_existing AND events.deleted_at IS NULL) AS overlay_reapply,
                   COALESCE((SELECT jsonb_object_agg(kind, revision) FROM event_assets
                             WHERE event_id = events.id), '{}'::jsonb) AS assets
            FROM events LEFT JOIN event_booths ON event_booths.event_id = events.id
                AND event_booths.booth_id = %s
            WHERE NOT events.is_historical AND (
                (events.uploads_closed_at IS NULL AND events.deleted_at IS NULL) OR event_booths.booth_session_id IS NOT NULL
            )
            ORDER BY events.event_date DESC, events.created_at DESC, events.id DESC
            """,
            (booth_id,),
        ).fetchall()
        return jsonify(events=[{
            **event, "created_at": event["created_at"].isoformat(), "event_date": event["event_date"].isoformat(),
        } for event in events])

    @app.get("/api/booth/events/<uuid:event_id>/assets/<kind>/<revision>")
    def booth_event_asset(event_id, kind, revision):
        connection = database()
        authenticated_booth(connection)
        if event_record(event_id)["is_historical"]:
            abort(404)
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

    @app.get("/events/<uuid:event_id>/booth-logo/<logo_id>")
    def event_booth_logo(event_id, logo_id):
        if not can_view(event_record(event_id)) or not valid_logo_id(logo_id):
            abort(404)
        if not database().execute(
            "SELECT 1 FROM event_booths WHERE event_id = %s AND footer_logo_id = %s LIMIT 1",
            (event_id, logo_id),
        ).fetchone():
            abort(404)
        return library_logo_png(logo_id)

    @app.get("/events/<uuid:event_id>/qr.png")
    def event_qr(event_id):
        event = event_record(event_id)
        if not can_view(event) or not (event["is_public"] or event["is_link_shared"] or event["guest_password_hash"]):
            abort(404)
        return qr_png(url_for("browse", event_id=event_id, _external=True))

    @app.route("/events/<uuid:event_id>/share", methods=["GET", "POST"])
    def redeem_event_share(event_id):
        event = event_record(event_id)
        if not event["guest_share_id"]:
            abort(404)
        if request.method == "GET":
            return render_template("event-share.html", event_id=event_id)
        check_csrf()
        token = request.form.get("token", "")
        if len(token) != 64 or not hmac.compare_digest(token.encode(), event_share_token(event).encode()):
            abort(404)
        grants = session.get("event_shares", {})
        grants.pop(str(event_id), None)
        grants[str(event_id)] = str(event["guest_share_id"])
        session["event_shares"] = dict(list(grants.items())[-12:])
        session.permanent = True
        return redirect(url_for("browse", event_id=event_id), code=303)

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
        logo_id = payload.get("footer_logo_id")
        if logo_id is not None and (not isinstance(logo_id, str)
                                    or (logo_id not in STANDARD_LOGOS and not valid_logo_id(logo_id))):
            abort(400, description="Supply a valid booth logo ID.")
        with connection.transaction():
            event_id = bind_event(connection, booth_id, source_id, name, requested_event)
            if "footer_logo_id" in payload:
                connection.execute(
                    """
                    UPDATE event_booths SET footer_logo_id = %s
                    WHERE booth_id = %s AND booth_session_id = %s AND footer_logo_id IS DISTINCT FROM %s
                    """, (logo_id, booth_id, source_id, logo_id),
                )
        return jsonify(event_id=event_id)

    @app.get("/api/booth/sessions/<source_id>/capture-status")
    def booth_capture_status(source_id):
        connection = database()
        booth_id = authenticated_booth(connection)
        source_id = booth_session_id(source_id)
        requested_event = parse_event_id(request.args.get("event_id"))
        row = connection.execute(
            """
            SELECT event.is_historical OR event.uploads_closed_at IS NOT NULL OR event.deleted_at IS NOT NULL AS closed
            FROM events AS event
            WHERE event.id = COALESCE((
                SELECT binding.event_id FROM event_booths AS binding
                WHERE binding.booth_id = %s AND binding.booth_session_id = %s
            ), %s)
            """, (booth_id, source_id, requested_event),
        ).fetchone()
        return jsonify(uploads_closed=bool(row and row["closed"]))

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
        captured_at = parse_capture_time(request.form.get("captured_at"))
        with connection.transaction():
            origin_event_id = bind_event(connection, booth_id, source_id, name, requested_event)
            closed = event_upload_closed(connection, origin_event_id, block_booth_purge=True)
            route = capture_route(connection, booth_id, source_id, upload_key)
            event_id = route["destination_event_id"] if route else origin_event_id
            legacy_lookup = request.form.get("legacy_lookup") == "1"
            legacy_id = None
            known_key = connection.execute(
                """
                SELECT event.deleted_at FROM photos AS photo JOIN events AS event ON event.id = photo.event_id
                WHERE photo.booth_id = %s AND photo.origin_booth_session_id = %s AND photo.upload_key = %s
                """,
                (booth_id, source_id, upload_key),
            ).fetchone()
            if known_key and known_key["deleted_at"]:
                abort(410)
            if legacy_lookup and not known_key and not route:
                legacy_id = find_legacy_upload(connection, booth_id, source_id, filename, image.stream)
            if not (known_key or legacy_id):
                destination_closed = event_upload_closed(connection, event_id) if route else closed
                if destination_closed:
                    raise SessionClosed(event_id)
            if legacy_id:
                photo_id = legacy_id
                updated = connection.execute(
                    """
                    UPDATE photos SET source_filename = %s, booth_deleted = booth_deleted OR %s,
                        captured_at = COALESCE(captured_at, %s)
                    WHERE id = %s AND purged_at IS NULL
                    """,
                    (filename, deleted, captured_at, photo_id),
                )
                if not updated.rowcount:
                    abort(410)
                created = False
            else:
                photo_id = uuid.uuid5(origin_event_id, f"{booth_id}:{upload_key}")
                inserted = connection.execute(
                    """
                    INSERT INTO photos (id, event_id, origin_event_id, booth_id, origin_booth_session_id,
                                        upload_key, source_filename, booth_deleted, captured_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (booth_id, origin_booth_session_id, upload_key) DO NOTHING RETURNING id
                    """,
                    (photo_id, event_id, origin_event_id, booth_id, source_id, upload_key, filename, deleted, captured_at),
                ).fetchone()
                created = inserted is not None
                if created:
                    overlay = connection.execute(
                        "SELECT png, revision, reapply_existing FROM event_assets WHERE event_id = %s AND kind = 'overlay'",
                        (event_id,),
                    ).fetchone()
                    save_photo(image, app.config["MEDIA_ROOT"], photo_id, overlay["png"] if overlay else None)
                    if overlay and overlay["reapply_existing"]:
                        connection.execute(
                            "UPDATE photos SET applied_overlay_revision = %s WHERE id = %s",
                            (overlay["revision"], photo_id),
                        )
                    publish_upload(connection, event_id, photo_id)
                else:
                    updated = connection.execute(
                        """
                        UPDATE photos SET source_filename = COALESCE(source_filename, %s),
                            booth_deleted = booth_deleted OR %s, captured_at = COALESCE(captured_at, %s)
                        WHERE booth_id = %s AND origin_booth_session_id = %s
                            AND upload_key = %s AND purged_at IS NULL
                        RETURNING id
                        """,
                        (filename, deleted, captured_at, booth_id, source_id, upload_key),
                    ).fetchone()
                    if not updated:
                        abort(410)
                    photo_id = updated["id"]
        return jsonify(photo_id=photo_id, capture_assets=True, recovery=route is not None), 201 if created else 200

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
            origin_event_id = bind_event(connection, booth_id, source_id, name, requested_event)
            event_upload_closed(connection, origin_event_id)
            route = capture_route(connection, booth_id, source_id, upload_key)
            event_id = route["destination_event_id"] if route else origin_event_id
            new_id = uuid.uuid5(origin_event_id, f"{booth_id}:{upload_key}")
            matching_id = (
                find_capture_by_digest(connection, booth_id, source_id, filename, digests)
                if payload.get("legacy_lookup") is True and not route else None
            )
            photo = connection.execute(
                """
                INSERT INTO photos (id, event_id, origin_event_id, booth_id, origin_booth_session_id,
                                    upload_key, source_filename,
                                    deleted_at, purged_at, purge_sha256, purge_ack_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, now(), now(), %s, now())
                ON CONFLICT (booth_id, origin_booth_session_id, upload_key)
                    DO UPDATE SET upload_key = EXCLUDED.upload_key
                RETURNING id
                """, (new_id, event_id, origin_event_id, booth_id, source_id, upload_key, filename, digests[0]),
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
        if not event["guest_password_hash"] and not can_view(event):
            abort(404)
        if request.method == "POST":
            check_csrf()
            page = "slideshow" if request.args.get("view") == "slideshow" else "browse"
            if event["is_public"] or not event["guest_password_hash"]:
                return redirect(url_for(page, event_id=event_id))
            if not login_allowed(f"guest:{event_id}:{request.remote_addr}"):
                return render_template("login.html", event=event, error="Too many attempts. Try again later."), 429
            password = request.form.get("password", "")
            if len(password) <= 128 and check_password_hash(event["guest_password_hash"], password):
                grants = session.get("events", {})
                grants.pop(str(event_id), None)
                grants[str(event_id)] = guest_grant(event)
                session["events"] = dict(list(grants.items())[-12:])
                session.permanent = True
                return redirect(url_for(page, event_id=event_id))
            return render_template("login.html", event=event, error="Incorrect event password."), 401
        if not can_view(event):
            return render_template("login.html", event=event)
        view = request.args.get("view")
        if view == "slideshow":
            return redirect(url_for("slideshow", event_id=event_id))
        if view in CAPTURE_VIEWS and is_admin():
            return redirect(url_for("admin_event_captures", event_id=event_id, view=view, page=request.args.get("page")))
        return render_event_gallery(event)

    @app.get("/admin/events/<uuid:event_id>/captures")
    def admin_event_captures(event_id):
        if not is_admin():
            abort(403)
        return render_event_gallery(event_record(event_id), admin=True)

    def render_event_gallery(event, *, admin=False):
        event_id = event["id"]
        page = request.args.get("page", 1, type=int)
        if not 1 <= page <= 1_000_000:
            abort(404)
        view = request.args.get("view", "all")
        if not admin or view not in CAPTURE_VIEWS:
            view = "all"
        root = app.config["MEDIA_ROOT"]
        photos = capture_page(database(), event_id, view, (page - 1) * PAGE_SIZE, PAGE_SIZE + 1, root, admin=admin)
        if admin:
            for record in photos[:PAGE_SIZE]:
                role = record.get("role")
                record["files"] = [role] if role else capture_files(record, root)
                record["tags"] = capture_tags(record)
        return render_template(
            "event.html", event=event, photos=photos[:PAGE_SIZE], admin=admin,
            view=view, capture_views=CAPTURE_VIEWS,
            page=page, page_size=PAGE_SIZE, has_next=len(photos) > PAGE_SIZE,
            event_logos=event_title_logos(database(), [event_id]),
            report_reason_max_length=REPORT_REASON_MAX_LENGTH,
        )

    @app.route("/events/<uuid:event_id>/photos/<uuid:photo_id>/feedback", methods=["GET", "POST"])
    def submit_capture_feedback(event_id, photo_id):
        if not can_view(event_record(event_id)):
            abort(404)
        if request.method == "GET":
            state = database().execute(
                """
                SELECT count(*) FILTER (WHERE feedback.kind = 'upvote') AS upvotes,
                    coalesce(bool_or(feedback.kind = 'upvote' AND feedback.session_hash = %(session)s), false) AS upvoted,
                    coalesce(bool_or(feedback.kind = 'report' AND feedback.session_hash = %(session)s), false) AS reported
                FROM photos LEFT JOIN capture_feedback AS feedback ON feedback.photo_id = photos.id
                WHERE photos.id = %(photo)s AND photos.event_id = %(event)s AND NOT photos.booth_deleted
                    AND photos.deleted_at IS NULL AND photos.purged_at IS NULL AND photos.hidden_at IS NULL
                GROUP BY photos.id
                """, {"session": digest(csrf_token()), "photo": photo_id, "event": event_id},
            ).fetchone()
            if state is None:
                abort(404)
            return jsonify(state)
        check_csrf()
        kind = request.form.get("kind")
        if kind not in {"upvote", "report"}:
            abort(400)
        reason = None
        if kind == "report":
            reason = request.form.get("reason", "").strip()
            if not 1 <= len(reason) <= REPORT_REASON_MAX_LENGTH or "\x00" in reason:
                abort(400, description=translate(
                    "Enter a report reason of 1 to {count} characters.", count=REPORT_REASON_MAX_LENGTH,
                ))
        connection = database()
        with connection.transaction():
            if not lock_capture_for_moderation(connection, event_id, photo_id):
                abort(404)
            inserted = connection.execute(
                """
                INSERT INTO capture_feedback (photo_id, session_hash, kind, reason) VALUES (%s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """, (photo_id, digest(csrf_token()), kind, reason),
            )
            if kind == "upvote":
                total = connection.execute(
                    "SELECT count(*) AS upvotes FROM capture_feedback WHERE photo_id = %s AND kind = 'upvote'",
                    (photo_id,),
                ).fetchone()
                return jsonify(total)
            if inserted.rowcount:
                pending = connection.execute(
                    """
                    SELECT count(*) AS total FROM capture_feedback
                    WHERE photo_id = %s AND kind = 'report' AND NOT reviewed
                    """, (photo_id,),
                ).fetchone()["total"]
                if pending >= gallery_preferences()["report_hide_threshold"]:
                    resolve_capture_reports(connection, photo_id, "auto_hide")
        return "", 204

    @app.get("/events/<uuid:event_id>/slideshow")
    def slideshow(event_id):
        event = event_record(event_id)
        if not can_view(event):
            return redirect(url_for("browse", event_id=event_id, view="slideshow"))
        return render_template("slideshow.html", event=event)

    @app.get("/events/<uuid:event_id>/slideshow/photos")
    def slideshow_photos(event_id):
        event = event_record(event_id)
        if not can_view(event):
            abort(404)
        include_live = "live_cursor" in request.args
        include_latest = request.args.get("include_latest") == "1"
        head = upload_head(database(), event_id) if include_live else None
        photos = database().execute(
            """
            SELECT id, captured_at
            FROM photos WHERE event_id = %s AND NOT booth_deleted AND deleted_at IS NULL
                AND hidden_at IS NULL AND purged_at IS NULL
            ORDER BY CASE WHEN %s THEN COALESCE(captured_at, created_at) END, created_at, id
            """, (event_id, include_latest),
        ).fetchall()
        photo_ids = [photo["id"] for photo in photos]
        revision_data = b"".join(photo_id.bytes for photo_id in photo_ids)
        if include_latest:
            capture_times = [photo["captured_at"].isoformat() if photo["captured_at"] else "" for photo in photos]
            revision_data += b"\x00popup\x00" + b"\x00".join(value.encode("ascii") for value in capture_times)
        revision = hashlib.sha256(revision_data).hexdigest()
        unchanged = request.if_none_match.contains_weak(revision)
        if unchanged and not include_live:
            response = app.response_class(status=304)
        else:
            payload = {} if unchanged else {"photos": [
                url_for("photo", event_id=event_id, photo_id=photo_id, variant="display")
                for photo_id in photo_ids
            ]}
            if include_latest and not unchanged:
                payload["latest"] = payload["photos"][-1] if photos else None
                payload["capture_times"] = {
                    url: value for url, value in zip(payload["photos"], capture_times) if value
                }
            if include_live:
                after = request.args.get("live_cursor", type=int)
                available = not event["is_historical"] and event["uploads_closed_at"] is None
                arrivals = live_uploads(database(), event_id, after, head, limit=100) if (
                    available and after is not None and 0 <= after <= head
                ) else []
                payload["live_available"] = available
                payload["live_cursor"] = str(arrivals[-1]["position"] if len(arrivals) == 100 else head)
                payload["live"] = [
                    url_for("photo", event_id=event_id, photo_id=row["id"], variant="display") for row in arrivals
                ]
            response = jsonify(payload)
        response.set_etag(revision)
        return response

    @app.get("/events/<uuid:event_id>/photos/<uuid:photo_id>/<variant>")
    def photo(event_id, photo_id, variant):
        if variant not in {"thumb", "display"} or not can_view(event_record(event_id)):
            abort(404)
        photo = database().execute(
            """SELECT id FROM photos WHERE id = %s AND event_id = %s AND purged_at IS NULL
               AND (%s OR (NOT booth_deleted AND deleted_at IS NULL AND (%s OR hidden_at IS NULL)))""",
            (photo_id, event_id, is_admin(), can_manage_event(event_id)),
        ).fetchone()
        if not photo:
            abort(404)
        download = variant == "display" and request.args.get("download") == "1"
        return send_from_directory(
            app.config["MEDIA_ROOT"] / str(photo_id), f"{variant}.jpg",
            as_attachment=download, download_name=f"capture-{photo_id}.jpg" if download else None,
        )

    @app.route("/admin", methods=["GET", "POST"])
    def admin():
        if request.method == "POST":
            check_csrf()
            username = request.form.get("username", "")
            if not login_allowed(f"account-address:{request.remote_addr}") or not login_allowed(
                f"account-username:{username_key(username) or '-'}",
            ):
                return render_template("login.html", error="Too many attempts. Try again later."), 429
            password = request.form.get("password", "")
            if token := sign_in_account(database(), username, password):
                revoke_account_session()
                session.pop("admin", None)
                session.pop("csrf", None)
                session["account_session"] = token
                session.permanent = True
                return redirect(url_for("admin"))
            return render_template("login.html", error="Incorrect username or password."), 401
        role = account_role()
        if not role:
            return render_template("login.html")
        if role == "user":
            return redirect(url_for("my_events"))
        if "reports" in request.args or "report_page" in request.args:
            return redirect(url_for("admin_reports", reports=request.args.get("reports"),
                                    report_page=request.args.get("report_page")))
        global_admin = is_admin()
        scoped_events = [] if global_admin else assigned_event_ids()
        events = database().execute(
            """
            SELECT events.id, events.name, events.event_date, events.is_public, events.is_link_shared, events.is_historical,
                   events.guest_share_id,
                   events.guest_password_hash IS NOT NULL AS enabled,
                   ARRAY(SELECT booths.name FROM event_booths JOIN booths ON booths.id = event_booths.booth_id
                         WHERE event_booths.event_id = events.id ORDER BY booths.name) AS booth_names,
                   (SELECT count(*) FROM photos WHERE event_id = events.id AND purged_at IS NULL
                       AND (%s OR (NOT booth_deleted AND deleted_at IS NULL))) AS photo_count
            FROM events WHERE events.deleted_at IS NULL AND (%s OR events.id = ANY(%s))
            ORDER BY events.event_date DESC, events.created_at DESC, events.id DESC
            """, (global_admin, global_admin, scoped_events),
        ).fetchall()
        return render_template(
            "admin.html", events=events,
            event_logos=event_title_logos(database(), [event["id"] for event in events]),
        )

    @app.get("/admin/reports")
    def admin_reports():
        role = account_role()
        if not role:
            return redirect(url_for("admin"))
        if role not in {"owner", "admin", "coordinator"}:
            abort(403)
        global_admin = is_admin()
        scoped_events = [] if global_admin else assigned_event_ids()
        archived = request.args.get("reports") == "archive"
        report_page = request.args.get("report_page", 1, type=int)
        if not 1 <= report_page <= 1_000_000:
            abort(404)
        reports = database().execute(
            """
            SELECT photos.id, photos.event_id, events.name AS event_name, photos.purged_at, photos.hidden_at,
                (NOT photos.booth_deleted AND photos.deleted_at IS NULL AND photos.purged_at IS NULL) AS available,
                jsonb_agg(jsonb_build_object(
                    'reason', capture_feedback.reason, 'resolution', capture_feedback.resolution,
                    'reviewed', capture_feedback.reviewed
                ) ORDER BY capture_feedback.created_at, capture_feedback.session_hash) AS reasons
            FROM capture_feedback JOIN photos ON photos.id = capture_feedback.photo_id
                JOIN events ON events.id = photos.event_id
            WHERE kind = 'report' AND events.deleted_at IS NULL AND (%s OR events.id = ANY(%s)) AND %s = (
                reviewed OR photos.booth_deleted OR photos.deleted_at IS NOT NULL
                OR photos.purged_at IS NOT NULL OR photos.hidden_at IS NOT NULL
            )
            GROUP BY photos.id, events.name
            ORDER BY CASE WHEN %s THEN max(capture_feedback.created_at) END DESC,
                min(capture_feedback.created_at), photos.id
            LIMIT %s OFFSET %s
            """, (global_admin, scoped_events, archived, archived, REPORT_PAGE_SIZE + 1,
                  (report_page - 1) * REPORT_PAGE_SIZE),
        ).fetchall()
        return render_template(
            "admin-reports.html", reports=reports[:REPORT_PAGE_SIZE],
            archived=archived, report_page=report_page, has_more_reports=len(reports) > REPORT_PAGE_SIZE,
        )

    @app.get("/account/events")
    def my_events():
        if account_role() not in {"coordinator", "user"}:
            abort(403)
        events = database().execute(
            """
            SELECT id, name, event_date FROM events WHERE deleted_at IS NULL AND id = ANY(%s)
            ORDER BY event_date DESC, created_at DESC, id DESC
            """, (assigned_event_ids(),),
        ).fetchall()
        return render_template("my-events.html", events=events)

    @app.post("/admin/events/<uuid:event_id>/photos/<uuid:photo_id>/review")
    def review_capture(event_id, photo_id):
        if not can_manage_event(event_id):
            abort(403)
        check_csrf()
        action = request.form.get("action")
        if action not in {"keep", "hide"}:
            abort(400)
        connection = database()
        with connection.transaction():
            if lock_capture_for_moderation(connection, event_id, photo_id):
                resolve_capture_reports(connection, photo_id, action)
                audit_action(connection, photo_id, "Capture hidden" if action == "hide" else "Capture report reviewed")
        return redirect(url_for("admin_reports"), code=303)

    @app.post("/admin/events/<uuid:event_id>/photos/<uuid:photo_id>/visibility")
    def update_archived_capture_visibility(event_id, photo_id):
        if not can_manage_event(event_id):
            abort(403)
        check_csrf()
        action = request.form.get("action")
        if action not in {"hide", "unhide"}:
            abort(400)
        connection = database()
        with connection.transaction():
            capture = lock_capture_for_moderation(connection, event_id, photo_id, include_hidden=True)
            if not capture or not connection.execute(
                """
                SELECT 1 FROM capture_feedback WHERE photo_id = %s AND kind = 'report'
                    AND (reviewed OR %s) LIMIT 1
                """, (photo_id, capture["hidden_at"] is not None),
            ).fetchone():
                abort(404)
            if action == "hide":
                resolve_capture_reports(connection, photo_id, "hide")
                connection.execute(
                    "UPDATE photos SET hidden_at = now() WHERE id = %s AND hidden_at IS NULL", (photo_id,),
                )
            else:
                connection.execute("UPDATE photos SET hidden_at = NULL WHERE id = %s", (photo_id,))
            audit_action(connection, photo_id, "Capture hidden" if action == "hide" else "Capture unhidden")
        return redirect(url_for("admin_reports", reports="archive"), code=303)

    @app.route("/admin/events/new", methods=["GET", "POST"])
    @app.route("/admin/events/<uuid:event_id>/edit", methods=["GET", "POST"])
    def prepare_event(event_id=None):
        if not can_manage_event(event_id):
            abort(403)
        global_admin = is_admin()
        connection = database()
        event = event_record(event_id) if event_id else None
        assets = event_assets(connection, event_id) if event_id else {}
        defaults = {"slideshow_seconds": 5, "slideshow_transition": "instant", "slideshow_live_seconds": 10}
        settings = {key: event[key] if event else default for key, default in defaults.items()}
        event_date = (event["event_date"] if event else datetime.now(timezone.utc).date()).isoformat()
        visibility = "private"
        if event and event["is_public"]:
            visibility = "public"
        elif event and (event["is_link_shared"] or event["guest_password_hash"]):
            visibility = "link"

        def editor(**context):
            return render_template(
                "prepare-event.html", event=event, assets=assets, visibility=visibility, event_date=event_date,
                transitions=SLIDESHOW_TRANSITIONS, standard_logos=STANDARD_LOGOS,
                uploaded_logos=logo_library(connection), **settings, **context,
            )

        logo_choice = "keep" if assets.get("logo") else "none"
        if request.method == "GET":
            return editor(logo_choice=logo_choice)
        check_csrf()
        submitted_visibility = request.form.get("visibility")
        submitted_date = request.form.get("event_date")
        if not global_admin and (submitted_visibility is not None or submitted_date is not None):
            abort(403)
        if submitted_visibility is not None:
            if submitted_visibility not in {"private", "link", "public"}:
                abort(400)
            visibility = submitted_visibility
        name = request.form.get("name", "").strip()
        settings = {key: request.form.get(key, value) for key, value in settings.items()}
        changes = {}
        new_logo_id = None
        updated_date = None
        try:
            if submitted_date is not None:
                try:
                    updated_date = date.fromisoformat(submitted_date)
                    if updated_date.isoformat() != submitted_date:
                        raise ValueError
                except ValueError:
                    raise ValueError("Enter a valid event date.") from None
                event_date = submitted_date
            for key, message in (
                ("slideshow_seconds", "Enter a slideshow interval of 1–120 whole seconds."),
                ("slideshow_live_seconds", "Enter a Live duration of 1–120 whole seconds."),
            ):
                try:
                    seconds = int(settings[key])
                except ValueError:
                    seconds = 0
                if not 1 <= seconds <= 120:
                    raise ValueError(message)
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
                if global_admin:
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
        values = (name, settings["slideshow_seconds"], settings["slideshow_transition"],
                  settings["slideshow_live_seconds"])
        with connection.transaction():
            if new_logo_id:
                png = changes["logo"]
                connection.execute(
                    "INSERT INTO logo_library (id, revision, png) VALUES (%s, %s, %s)",
                    (new_logo_id, hashlib.sha256(png).hexdigest(), png),
                )
            if event_id:
                changed = connection.execute(
                    """
                    UPDATE events SET name = %s, event_date = COALESCE(%s, event_date), slideshow_seconds = %s,
                        slideshow_transition = %s, slideshow_live_seconds = %s WHERE id = %s AND deleted_at IS NULL
                    """, (name, updated_date, *values[1:], event_id),
                )
                if not changed.rowcount:
                    abort(404)
                if submitted_visibility is not None:
                    is_public = visibility == "public"
                    is_link_shared = visibility == "link"
                    is_private = visibility == "private"
                    changed = connection.execute(
                        """
                        UPDATE events SET is_public = %s, is_link_shared = %s,
                            guest_password_hash = CASE WHEN %s THEN NULL ELSE guest_password_hash END,
                            guest_share_id = CASE WHEN %s THEN guest_share_id ELSE NULL END
                        WHERE id = %s AND (is_public IS DISTINCT FROM %s OR is_link_shared IS DISTINCT FROM %s
                            OR (%s AND guest_password_hash IS NOT NULL))
                        """, (is_public, is_link_shared, is_private, is_private, event_id,
                              is_public, is_link_shared, is_private),
                    )
                    if changed.rowcount:
                        audit_action(connection, event_id, "Event guest access updated")
            else:
                event_id = uuid.uuid4()
                connection.execute(
                    """
                    INSERT INTO events (name, slideshow_seconds, slideshow_transition, slideshow_live_seconds,
                                        is_public, is_link_shared, id, event_date)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """, (*values, visibility == "public", visibility == "link", event_id,
                          updated_date or datetime.now(timezone.utc).date()),
                )
            for kind, png in changes.items():
                if kind == "overlay" and event is not None and event["is_historical"]:
                    connection.execute("UPDATE historical_sessions SET overlay = %s WHERE id = %s", (png, event_id))
                if png is None:
                    connection.execute("DELETE FROM event_assets WHERE event_id = %s AND kind = %s", (event_id, kind))
                else:
                    connection.execute(
                        """
                        INSERT INTO event_assets (event_id, kind, revision, png, reapply_existing)
                        VALUES (%s, %s, %s, %s, %s)
                        ON CONFLICT (event_id, kind) DO UPDATE SET revision = EXCLUDED.revision,
                            png = EXCLUDED.png, reapply_existing = EXCLUDED.reapply_existing
                        """,
                        (event_id, kind, hashlib.sha256(png).hexdigest(), png, kind == "overlay" and event is not None),
                    )
        return redirect(url_for("admin"))

    @app.get("/admin/logos")
    def admin_logos():
        if not is_admin():
            abort(403)
        return render_template("logos.html", uploaded_logos=logo_library(database()))

    @app.get("/admin/logos/<logo_id>")
    def admin_logo(logo_id):
        if not can_manage_event(request.args.get("event_id", type=parse_event_id)):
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
        if not can_manage_event(event_id):
            abort(403)
        event_record(event_id)
        return asset_png(database(), event_id, kind, revision)

    @app.get("/admin/events/<uuid:event_id>/share/qr.png")
    def event_share_qr(event_id):
        if not is_admin():
            abort(403)
        event = event_record(event_id)
        if not event["guest_share_id"]:
            abort(404)
        return qr_png(event_share_url(event))

    @app.post("/admin/events/<uuid:event_id>/share")
    def manage_event_share(event_id):
        if not is_admin():
            abort(403)
        check_csrf()
        event = event_record(event_id)
        if event["is_public"]:
            abort(409)
        action = request.form.get("action")
        connection = database()
        with connection.transaction():
            if action == "create":
                changed = connection.execute(
                    """
                    UPDATE events SET guest_share_id = %s, is_link_shared = false, guest_password_hash = NULL
                    WHERE id = %s AND deleted_at IS NULL AND NOT is_public AND guest_share_id IS NULL
                    """, (uuid.uuid4(), event_id),
                )
                audit = "Event share QR code created"
            elif action == "revoke":
                share_id = parse_event_id(request.form.get("share_id"))
                if share_id is None:
                    abort(400)
                changed = connection.execute(
                    """
                    UPDATE events SET guest_share_id = NULL
                    WHERE id = %s AND guest_share_id = %s AND deleted_at IS NULL
                    """,
                    (event_id, share_id),
                )
                audit = "Event share QR code revoked"
            else:
                abort(400)
            if changed.rowcount:
                audit_action(connection, event_id, audit)
        return redirect(url_for("admin", share=str(event_id) if action == "create" else None,
                                _anchor=f"event-{event_id}"), code=303)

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
        elif action in {"disable", "remove-password"}:
            password_hash = None
        else:
            abort(400, description="Use a guest password between 8 and 128 characters.")
        connection = database()
        with connection.transaction():
            updated = connection.execute(
                """
                UPDATE events SET guest_password_hash = %s, is_link_shared = %s, guest_share_id = NULL
                WHERE id = %s AND deleted_at IS NULL AND NOT is_public
                    AND (%s <> 'remove-password' OR guest_password_hash IS NOT NULL)
                """, (password_hash, action != "disable", event_id, action),
            )
            if not updated.rowcount:
                abort(409)
            audit_action(connection, event_id, "Event guest access updated")
        return redirect(url_for("admin"))

    def revoke_account_session():
        if token_hash := session_digest(session.get("account_session")):
            database().execute("DELETE FROM gallery_account_sessions WHERE token_hash = %s", (token_hash,))

    @app.post("/logout")
    def logout():
        check_csrf()
        revoke_account_session()
        session.clear()
        return redirect(url_for("index"))

    @app.route("/admin/settings", methods=["GET", "POST"])
    def admin_settings():
        if not is_admin():
            abort(403)
        settings = gallery_preferences()
        error = None
        if request.method == "POST":
            check_csrf()
            language = request.form.get("language", "")
            threshold = request.form.get("report_hide_threshold", type=int)
            if language and language not in LANGUAGES:
                error = "Choose an available language."
            elif threshold is None or not 1 <= threshold <= MAX_REPORT_THRESHOLD:
                error = "Enter a positive whole number for the report threshold."
            else:
                database().execute(
                    "UPDATE gallery_settings SET language = %s, report_hide_threshold = %s WHERE singleton",
                    (language or None, threshold),
                )
                return redirect(url_for("admin_settings", saved=1), code=303)
        return render_template(
            "settings.html", settings=settings, languages=sorted(LANGUAGES.items()),
            max_report_threshold=MAX_REPORT_THRESHOLD, error=error,
            saved=request.args.get("saved") == "1" and not error,
        ), 400 if error else 200

    @app.cli.command("init-db")
    def init_db():
        schema = Path(__file__).with_name("schema.sql").read_text()
        with database().transaction():
            database().execute(schema)
        click.echo("Gallery schema is ready.")

    def booth_action(action, name, *, actor_id=None):
        if not 1 <= len(name) <= 120 or "\x00" in name:
            raise ValueError("Enter a booth name of up to 120 characters.")
        token = secrets.token_urlsafe(32) if action != "revoke" else None
        connection = database()
        try:
            with connection.transaction():
                if action == "add":
                    booth_id = uuid.uuid4()
                    connection.execute(
                        "INSERT INTO booths (id, name, token_hash) VALUES (%s, %s, %s)",
                        (booth_id, name, digest(token)),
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
                    booth_id = updated["id"]
                    connection.execute(
                        """
                        UPDATE booth_admin_commands SET state = 'expired', payload = NULL
                        WHERE booth_id = %s AND state IN ('queued', 'delivered')
                        """, (updated["id"],),
                    )
                    if action == "rotate":
                        connection.execute("DELETE FROM booth_admin_status WHERE booth_id = %s", (updated["id"],))
                if actor_id:
                    audit_label = {"add": "Booth enrolled", "rotate": "Booth credential rotated", "revoke": "Booth revoked"}
                    record_account_action(connection, actor_id, booth_id, audit_label[action])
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
                credential = booth_action(action, request.form.get("name", "").strip(), actor_id=current_account()["id"])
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

    register_capture_media(app, database, authenticated_booth, event_record, is_admin, check_csrf, audit_action,
                           render_capture)
    register_backup(app, database, is_owner, check_csrf)
    register_device_updates(app, database, authenticated_booth, authenticated_reporter, is_admin, check_csrf, audit_action)
    register_device_release_sync(app, database)
    register_booth_admin(app, database, authenticated_booth, is_admin, check_csrf)
    register_owner_commands(app, database)
    register_account_admin(app, database, current_account, is_owner, check_csrf, login_allowed)
    register_tv_display(app, database, is_admin, check_csrf, login_allowed, audit_action, qr_png, event_share_url)
    register_recovery(app, database, authenticated_booth, booth_session_id, can_manage_event, is_admin,
                      check_csrf, current_account, audit_action)
    register_historical_import(app, database, is_admin, check_csrf, current_account, prepared_asset)
    return app
