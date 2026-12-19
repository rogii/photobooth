# Copyright (C) 2026 Jonas Brehmer

"""Private capture files, admin downloads, and booth deletion synchronization."""

import hashlib
import io
import os
import shutil
import tempfile
import time
import zipfile
from itertools import islice
from pathlib import Path

import click
from flask import Response, abort, current_app, jsonify, redirect, render_template, request, send_from_directory, url_for
from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.exceptions import HTTPException
from werkzeug.utils import secure_filename

SEQUENCE_FRAMES = ("frame-1", "frame-2", "frame-3", "frame-4")
ATTACHMENTS = ("overlay", *SEQUENCE_FRAMES)
CAPTURE_VIEWS = {
    "all": "All captures",
    "deleted": "Deleted",
    "originals": "Originals",
    "framed": "Framed",
    "sequence": "Sequence individuals",
}
VIEW_ROLES = {
    "originals": ("original",),
    "framed": ("overlay",),
    "sequence": SEQUENCE_FRAMES,
}
MAX_IMAGE_PIXELS = 60_000_000


def decode_jpeg(stream, preview_size=None):
    try:
        with Image.open(stream, formats=["JPEG"]) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                abort(413)
            if preview_size:
                image.draft("RGB", preview_size)
            corrected = ImageOps.exif_transpose(image).convert("RGB")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        abort(400, description="Upload a valid JPEG image.")
    return corrected


def save_display_preview(image, destination):
    image.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
    image.save(destination, "JPEG", quality=88, optimize=True)


def save_previews(image, directory):
    save_display_preview(image, directory / "display.jpg")
    image.thumbnail((640, 640), Image.Resampling.LANCZOS)
    image.save(directory / "thumb.jpg", "JPEG", quality=82, optimize=True)


def composite_overlay(image, png, *, contain=False):
    with Image.open(io.BytesIO(png)) as source:
        resize = ImageOps.contain if contain else ImageOps.fit
        art = resize(source.convert("RGBA"), image.size, Image.Resampling.LANCZOS)
    background = image.convert("RGBA")
    background.alpha_composite(art, ((image.width - art.width) // 2, (image.height - art.height) // 2))
    return background.convert("RGB")


def legacy_overlay_preview(directory, original):
    # Older booth uploads only kept the framed look in the display preview.
    display = directory / "display.jpg"
    if not (directory / "overlay.jpg").is_file() and display.is_file():
        with io.BytesIO() as preview:
            save_display_preview(original, preview)
            preview.seek(0)
            if jpeg_digest(preview) != original_digest(display):
                return display
    return None


def publish_overlay(staged, directory, *, legacy=None):
    current = directory / "overlay.jpg"
    incoming = staged / current.name
    if current.is_file():
        if original_digest(current) == original_digest(incoming):
            if (directory / "display.jpg").is_file() and (directory / "thumb.jpg").is_file():
                return
            legacy = None
        else:
            legacy = current
    elif legacy and original_digest(legacy) == original_digest(staged / "display.jpg"):
        legacy = None
    if legacy:
        index = 1
        while (previous := directory / f"overlay_old{index}.jpg").exists():
            if previous.samefile(legacy):
                break
            index += 1
        else:
            # Preserve the previous file while leaving the current path available until replacement.
            os.link(legacy, previous)
    for variant in ("display.jpg", "thumb.jpg", "overlay.jpg"):
        path = staged / variant
        with path.open("rb") as stream:
            os.fsync(stream.fileno())
        path.replace(directory / variant)
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def reapply_next_overlay(connection, root, render_historical):
    candidate = connection.execute(
        """
        SELECT photo.id, photo.event_id
        FROM event_assets AS asset JOIN events AS event ON event.id = asset.event_id
        JOIN photos AS photo ON photo.event_id = event.id
        WHERE asset.kind = 'overlay' AND asset.reapply_existing AND event.deleted_at IS NULL
            AND photo.purged_at IS NULL AND photo.applied_overlay_revision IS DISTINCT FROM asset.revision
            AND (photo.overlay_retry_at IS NULL OR photo.overlay_retry_at <= now())
        ORDER BY photo.created_at, photo.id LIMIT 1
        """
    ).fetchone()
    if not candidate:
        return False
    with connection.transaction():
        event = connection.execute(
            "SELECT id FROM events WHERE id = %s AND deleted_at IS NULL FOR SHARE", (candidate["event_id"],),
        ).fetchone()
        if not event:
            return True
        capture = connection.execute(
            """
            SELECT asset.revision, asset.png, settings.ratio
            FROM photos AS photo JOIN event_assets AS asset ON asset.event_id = photo.event_id AND asset.kind = 'overlay'
            LEFT JOIN historical_sessions AS settings ON settings.id = photo.event_id
                AND photo.source_type = 'historical_import'
            WHERE photo.id = %s AND photo.event_id = %s AND photo.purged_at IS NULL AND asset.reapply_existing
                AND photo.applied_overlay_revision IS DISTINCT FROM asset.revision
                AND (photo.overlay_retry_at IS NULL OR photo.overlay_retry_at <= now())
            FOR UPDATE OF photo
            """, (candidate["id"], candidate["event_id"]),
        ).fetchone()
        if not capture:
            return True
        directory = root / str(candidate["id"])
        try:
            with tempfile.TemporaryDirectory(prefix=".upload-", dir=root) as temporary:
                staged = Path(temporary)
                legacy = None
                with (directory / "original.jpg").open("rb") as original:
                    if capture["ratio"]:
                        image = render_historical(original, capture["ratio"], capture["png"], "original.jpg", full_size=True)
                    else:
                        source = decode_jpeg(original)
                        image = composite_overlay(source, capture["png"])
                        legacy = legacy_overlay_preview(directory, source)
                image.save(staged / "overlay.jpg", "JPEG", quality=92, optimize=True)
                save_previews(image, staged)
                publish_overlay(staged, directory, legacy=legacy)
        except (OSError, ValueError, HTTPException) as error:
            current_app.logger.error("Could not reapply overlay to capture %s: %s", candidate["id"], error)
            connection.execute(
                "UPDATE photos SET overlay_retry_at = now() + interval '10 minutes' WHERE id = %s",
                (candidate["id"],),
            )
        else:
            connection.execute(
                "UPDATE photos SET applied_overlay_revision = %s, overlay_retry_at = NULL WHERE id = %s",
                (capture["revision"], candidate["id"]),
            )
    return True


def jpeg_digest(stream):
    digest = hashlib.sha256()
    for data in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(data)
    return digest.hexdigest()


def original_digest(path):
    try:
        with path.open("rb") as stream:
            return jpeg_digest(stream)
    except FileNotFoundError:
        return None


def find_legacy_upload(connection, booth_id, source_id, filename, stream):
    stream.seek(0)
    digest = jpeg_digest(stream)
    stream.seek(0)
    return find_capture_by_digest(connection, booth_id, source_id, filename, [digest])


def find_capture_by_digest(connection, booth_id, source_id, filename, digests):
    if not digests:
        return None
    root = current_app.config["MEDIA_ROOT"]
    rows = connection.execute(
        """
        SELECT id, purge_sha256 FROM photos WHERE booth_id = %s AND origin_booth_session_id = %s
            AND (source_filename = %s OR source_filename IS NULL)
        ORDER BY source_filename NULLS LAST, created_at, id
        """, (booth_id, source_id, filename),
    )
    return next((
        row["id"] for row in rows
        if (row["purge_sha256"] or original_digest(root / str(row["id"]) / "original.jpg")) in digests
    ), None)


def purge_capture(connection, photo, root, *, purge_on_booth=True):
    directory = root / str(photo["id"])
    digest = photo["purge_sha256"] or original_digest(directory / "original.jpg")
    try:
        shutil.rmtree(directory)
    except FileNotFoundError:
        if directory.exists():
            raise
    connection.execute(
        """
        UPDATE photos SET purged_at = COALESCE(purged_at, now()), purge_sha256 = %s,
            deleted_at = COALESCE(deleted_at, now()), purge_on_booth = %s WHERE id = %s
        """, (digest, purge_on_booth, photo["id"]),
    )


def purge_deleted_event_captures(connection, root, *, limit=25):
    pending = connection.execute(
        """
        SELECT photo.id FROM events AS event JOIN photos AS photo ON photo.event_id = event.id
        WHERE event.deleted_at IS NOT NULL AND photo.purged_at IS NULL
        ORDER BY event.deleted_at, photo.id LIMIT %s
        """, (limit,),
    ).fetchall()
    purged = False
    for row in pending:
        with connection.transaction():
            photo = connection.execute(
                "SELECT id, purge_sha256 FROM photos WHERE id = %s AND purged_at IS NULL FOR UPDATE SKIP LOCKED",
                (row["id"],),
            ).fetchone()
            if photo:
                purge_capture(connection, photo, root, purge_on_booth=False)
                purged = True
    return purged


def active_event_displays(connection, event_id):
    return connection.execute(
        """
        SELECT tv.id, tv.name FROM tv_display_status AS status
        JOIN tv_displays AS tv ON tv.id = status.display_id
        JOIN photos AS photo ON photo.id = status.current_photo_id
        JOIN tv_assignments AS assignment ON assignment.display_id = tv.id AND assignment.event_id = photo.event_id
        WHERE photo.event_id = %s AND tv.revoked_at IS NULL AND status.last_seen > now() - interval '30 seconds'
        ORDER BY lower(tv.name), tv.id
        """, (event_id,),
    ).fetchall()


def deletion_review(event_id, displays, booths):
    tv_ids = ",".join(sorted(str(tv["id"]) for tv in displays))
    booth_ids = ",".join(sorted(str(booth["id"]) for booth in booths))
    return hashlib.sha256(f"{event_id}|{tv_ids}|{booth_ids}".encode()).hexdigest()


def capture_files(photo, root):
    directory = root / str(photo["id"])
    return [role for role in ("original", *ATTACHMENTS) if (directory / f"{role}.jpg").is_file()]


def capture_page(connection, event_id, view, offset, limit, root, *, admin):
    query = """
        SELECT id, source_filename, source_type, booth_deleted, deleted_at, delete_ack_at, hidden_at, captured_at
        FROM photos
        WHERE event_id = %s AND purged_at IS NULL AND (booth_deleted OR deleted_at IS NOT NULL) = %s
            AND (%s OR hidden_at IS NULL)
        ORDER BY COALESCE(captured_at, created_at) DESC, created_at DESC, id DESC
    """
    params = (event_id, view == "deleted", admin)
    roles = VIEW_ROLES.get(view)
    if not roles:
        return connection.execute(query + " LIMIT %s OFFSET %s", (*params, limit, offset)).fetchall()
    photos = connection.execute(query, params)
    items = (
        photo | {"role": role}
        for photo in photos
        for role in roles
        if (root / str(photo["id"]) / f"{role}.jpg").is_file()
    )
    return list(islice(items, offset, offset + limit))


def capture_tags(photo):
    tags = []
    if photo["booth_deleted"]:
        tags.append("Deleted on booth")
    if photo["deleted_at"]:
        tags.append("Deleted in Gallery" if photo["delete_ack_at"] or photo["source_type"] == "historical_import"
                    else "Deleted in Gallery · awaiting booth")
    return tags


def safe_entry(label, fallback):
    return secure_filename(label or "") or fallback



class ZipOutput:
    def __init__(self):
        self.chunks = []

    def write(self, data):
        if data:
            self.chunks.append(data)
        return len(data)

    def flush(self):
        pass

    def drain(self):
        chunks, self.chunks = self.chunks, []
        yield from chunks


def stream_zip(entries):
    output = ZipOutput()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_STORED) as archive:
        for path, name in entries:
            try:
                source = path.open("rb")
            except FileNotFoundError:
                continue
            with source, archive.open(name, "w", force_zip64=True) as destination:
                while data := source.read(1024 * 1024):
                    destination.write(data)
                    yield from output.drain()
            yield from output.drain()
    yield from output.drain()


def register_capture_media(app, database, authenticated_booth, event_record, is_admin, check_csrf, audit_action,
                           render_historical):
    @app.cli.command("overlay-worker")
    @click.option("--once", is_flag=True, help="Process at most one capture.")
    def overlay_worker(once):
        """Rebuild captures with the session's current overlay."""
        connection = database()
        while True:
            worked = reapply_next_overlay(connection, app.config["MEDIA_ROOT"], render_historical)
            if once:
                return
            if not worked:
                time.sleep(2)

    def photo_record(event_id, photo_id, *, lock=False):
        event_record(event_id)
        row = database().execute(
            "SELECT * FROM photos WHERE id = %s AND event_id = %s" + (" FOR UPDATE" if lock else ""),
            (photo_id, event_id),
        ).fetchone()
        if not row or (row["purged_at"] and not lock):
            abort(404)
        return row

    @app.put("/api/booth/captures/<uuid:photo_id>/assets/<role>")
    def booth_capture_asset(photo_id, role):
        if role not in ATTACHMENTS:
            abort(404)
        if request.mimetype != "image/jpeg":
            abort(415)
        connection = database()
        booth_id = authenticated_booth(connection)
        capture = connection.execute(
            """
            SELECT photo.purged_at, event.deleted_at FROM photos AS photo JOIN events AS event ON event.id = photo.event_id
            WHERE photo.id = %s AND photo.booth_id = %s
            """, (photo_id, booth_id),
        ).fetchone()
        if not capture:
            abort(404)
        if capture["purged_at"] or capture["deleted_at"]:
            abort(410)
        root = app.config["MEDIA_ROOT"]
        directory = root / str(photo_id)
        with tempfile.TemporaryDirectory(prefix=".upload-", dir=root) as temporary:
            temporary = Path(temporary)
            staged = temporary / f"{role}.jpg"
            with staged.open("wb") as file:
                shutil.copyfileobj(request.stream, file)
            with staged.open("rb") as file:
                image = decode_jpeg(file)
            if role == "overlay":
                save_previews(image, temporary)
            with connection.transaction():
                capture = connection.execute(
                    """
                    SELECT photo.purged_at, event.deleted_at, EXISTS (
                        SELECT 1 FROM event_assets WHERE event_id = event.id AND kind = 'overlay' AND reapply_existing
                    ) AS managed_overlay FROM photos AS photo JOIN events AS event ON event.id = photo.event_id
                    WHERE photo.id = %s AND photo.booth_id = %s FOR SHARE OF event FOR UPDATE OF photo
                    """,
                    (photo_id, booth_id),
                ).fetchone()
                if not capture:
                    abort(404)
                if capture["purged_at"] or capture["deleted_at"]:
                    abort(410)
                if not directory.is_dir():
                    abort(409, description="Upload the capture original first.")
                if role == "overlay":
                    if not capture["managed_overlay"]:
                        publish_overlay(temporary, directory)
                        connection.execute(
                            "UPDATE photos SET applied_overlay_revision = NULL WHERE id = %s", (photo_id,),
                        )
                else:
                    staged.replace(directory / staged.name)
        return "", 204

    @app.get("/api/booth/deletions")
    def booth_deletions():
        connection = database()
        booth_id = authenticated_booth(connection)
        rows = connection.execute(
            """
            SELECT photos.id, photos.source_filename AS filename, photos.origin_booth_session_id AS session_id
            FROM photos
            WHERE photos.booth_id = %s AND photos.deleted_at IS NOT NULL
                AND photos.delete_ack_at IS NULL AND photos.purged_at IS NULL
            ORDER BY photos.deleted_at, photos.id LIMIT 50
            """, (booth_id,),
        ).fetchall()
        root = app.config["MEDIA_ROOT"]
        for row in rows:
            row["sha256"] = None if row["filename"] else original_digest(root / str(row["id"]) / "original.jpg")
        return jsonify(deletions=rows)

    @app.put("/api/booth/deletions/<uuid:photo_id>")
    def booth_ack_deletion(photo_id):
        connection = database()
        booth_id = authenticated_booth(connection)
        result = connection.execute(
            """
            UPDATE photos SET delete_ack_at = COALESCE(delete_ack_at, now())
            WHERE id = %s AND booth_id = %s AND deleted_at IS NOT NULL
            """, (photo_id, booth_id),
        )
        if not result.rowcount:
            abort(404)
        return jsonify(saved=True)

    @app.get("/api/booth/purges")
    def booth_purges():
        connection = database()
        booth_id = authenticated_booth(connection)
        rows = connection.execute(
            """
            SELECT photos.id, photos.source_filename AS filename, photos.purge_sha256 AS sha256,
                   photos.upload_key, photos.origin_booth_session_id AS session_id
            FROM photos
            WHERE photos.booth_id = %s AND photos.purged_at IS NOT NULL AND photos.purge_ack_at IS NULL
                AND photos.purge_on_booth
            ORDER BY photos.purged_at, photos.id LIMIT 50
            """, (booth_id,),
        ).fetchall()
        return jsonify(purges=rows)

    @app.put("/api/booth/purges/<uuid:photo_id>")
    def booth_ack_purge(photo_id):
        connection = database()
        booth_id = authenticated_booth(connection)
        result = connection.execute(
            """
            UPDATE photos SET purge_ack_at = COALESCE(purge_ack_at, now())
            WHERE id = %s AND booth_id = %s AND purged_at IS NOT NULL
            """, (photo_id, booth_id),
        )
        if not result.rowcount:
            abort(404)
        return jsonify(saved=True)

    @app.get("/api/booth/session-purges")
    def booth_session_purges():
        connection = database()
        booth_id = authenticated_booth(connection)
        rows = connection.execute(
            """
            SELECT event.id AS event_id, binding.booth_session_id AS session_id
            FROM event_booths AS binding JOIN events AS event ON event.id = binding.event_id
            WHERE binding.booth_id = %s AND binding.session_purge_ack_at IS NULL
                AND event.deleted_at IS NOT NULL AND event.purge_booth_sessions
            ORDER BY event.deleted_at, event.id LIMIT 50
            """, (booth_id,),
        ).fetchall()
        return jsonify(purges=rows)

    @app.put("/api/booth/session-purges/<uuid:event_id>")
    def booth_ack_session_purge(event_id):
        connection = database()
        booth_id = authenticated_booth(connection)
        with connection.transaction():
            binding = connection.execute(
                """
                UPDATE event_booths AS binding SET session_purge_ack_at = COALESCE(binding.session_purge_ack_at, now())
                FROM events AS event WHERE event.id = binding.event_id AND event.id = %s AND binding.booth_id = %s
                    AND event.deleted_at IS NOT NULL AND event.purge_booth_sessions
                RETURNING binding.booth_session_id
                """, (event_id, booth_id),
            ).fetchone()
            if not binding:
                abort(404)
            connection.execute(
                """
                UPDATE photos SET purge_ack_at = now()
                WHERE booth_id = %s AND origin_booth_session_id = %s AND purged_at IS NOT NULL AND purge_ack_at IS NULL
                """, (booth_id, binding["booth_session_id"]),
            )
        return jsonify(saved=True)

    @app.get("/admin/events/<uuid:event_id>/photos/<uuid:photo_id>/download/<role>")
    def download_capture(event_id, photo_id, role):
        if not is_admin():
            abort(403)
        if role not in ("original", *ATTACHMENTS):
            abort(404)
        photo = photo_record(event_id, photo_id)
        original = photo["source_filename"] or f"{photo_id}.jpg"
        download_name = original if role == "original" else f"{safe_entry(original.rsplit('.', 1)[0], str(photo_id))}-{role}.jpg"
        return send_from_directory(
            app.config["MEDIA_ROOT"] / str(photo_id), f"{role}.jpg",
            as_attachment=True, download_name=download_name,
        )

    @app.get("/admin/events/<uuid:event_id>/photos/<uuid:photo_id>/preview/<role>")
    def preview_capture(event_id, photo_id, role):
        if not is_admin():
            abort(403)
        if role not in ("original", *ATTACHMENTS):
            abort(404)
        photo_record(event_id, photo_id)
        directory = app.config["MEDIA_ROOT"] / str(photo_id)
        name = f"{role}.jpg"
        if request.args.get("size") != "thumb":
            download = request.args.get("download") == "1"
            return send_from_directory(
                directory, name, as_attachment=download,
                download_name=f"capture-{photo_id}-{role}.jpg" if download else None,
            )
        size = (640, 640)
        try:
            with (directory / name).open("rb") as stream:
                image = decode_jpeg(stream, preview_size=size)
        except FileNotFoundError:
            abort(404)
        image.thumbnail(size, Image.Resampling.LANCZOS)
        with io.BytesIO() as thumbnail:
            image.save(thumbnail, "JPEG", quality=82)
            return Response(thumbnail.getvalue(), mimetype="image/jpeg")

    @app.post("/admin/events/<uuid:event_id>/photos/<uuid:photo_id>/delete")
    def delete_gallery_capture(event_id, photo_id):
        if not is_admin():
            abort(403)
        check_csrf()
        connection = database()
        with connection.transaction():
            photo_record(event_id, photo_id, lock=True)
            connection.execute("UPDATE photos SET deleted_at = COALESCE(deleted_at, now()) WHERE id = %s", (photo_id,))
            audit_action(connection, photo_id, "Capture moved to Deleted")
        view = request.form.get("view")
        return redirect(url_for(
            "admin_event_captures", event_id=event_id, page=request.form.get("page", 1, type=int),
            view=view if view in CAPTURE_VIEWS and view != "all" else None,
        ), code=303)

    @app.post("/admin/events/<uuid:event_id>/photos/<uuid:photo_id>/purge")
    def purge_gallery_capture(event_id, photo_id):
        if not is_admin():
            abort(403)
        check_csrf()
        if request.form.get("confirm") != "1":
            abort(400, description="Confirm permanent deletion.")
        connection = database()
        with connection.transaction():
            photo = photo_record(event_id, photo_id, lock=True)
            if not (photo["booth_deleted"] or photo["deleted_at"]):
                abort(409, description="Move the capture to Deleted first.")
            purge_capture(connection, photo, app.config["MEDIA_ROOT"])
            audit_action(connection, photo_id, "Capture permanently deleted")
        return redirect(url_for("admin_event_captures", event_id=event_id, view="deleted"), code=303)

    @app.get("/admin/events/<uuid:event_id>/download")
    def download_event_zip(event_id):
        if not is_admin():
            abort(403)
        event = event_record(event_id)
        root = app.config["MEDIA_ROOT"]
        rows = database().execute(
            """
            SELECT photos.*, booths.name AS booth_name
            FROM photos LEFT JOIN booths ON booths.id = photos.booth_id
            WHERE photos.event_id = %s AND photos.purged_at IS NULL ORDER BY photos.created_at, photos.id
            """, (event_id,),
        ).fetchall()
        event_name = safe_entry(event["name"], "event")
        entries = []
        for photo in rows:
            booth_name = safe_entry(photo["booth_name"], "booth")
            primary_name = safe_entry(photo["source_filename"], "capture.jpg")
            capture_id = str(photo["id"])
            # Leave room for the ID and longest suffix within a 255-byte filename.
            directory = root / capture_id
            history = [
                file for file in sorted(directory.glob("overlay_old*.jpg"))
                if file.stem.removeprefix("overlay_old").isdigit()
            ]
            longest_suffix = max((len(file.name) for file in history), default=0)
            max_stem_length = 255 - len(f"-{capture_id}-") - max(len("original.jpg"), longest_suffix)
            stem = primary_name.rsplit(".", 1)[0][:max_stem_length]
            capture_name = f"{stem}-{capture_id}"
            prefix = (f"{event_name}/Imported" if photo["source_type"] == "historical_import"
                      else f"{event_name}/{booth_name}-{photo['booth_id']}")
            if capture_tags(photo):
                prefix += "/Deleted"
            for role in capture_files(photo, root):
                suffix = "framed" if role == "overlay" else role
                entries.append((directory / f"{role}.jpg", f"{prefix}/{capture_name}-{suffix}.jpg"))
            for file in history:
                suffix = file.name.replace("overlay", "framed", 1)
                entries.append((file, f"{prefix}/{capture_name}-{suffix}"))
        return Response(
            stream_zip(entries), mimetype="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{event_name}.zip"'},
        )

    @app.route("/admin/events/<uuid:event_id>/delete", methods=["GET", "POST"])
    def delete_event(event_id):
        if not is_admin():
            abort(403)
        connection = database()
        purge_booths = request.method == "POST" and request.form.get("purge_booths") == "1"
        if request.method == "POST":
            check_csrf()
            if request.form.get("confirm") != "1":
                abort(400, description="Confirm permanent deletion.")
        with connection.transaction():
            if request.method == "POST":
                # TV state updates lock the same display row before reporting the current photo.
                connection.execute(
                    """
                    SELECT tv.id FROM tv_displays AS tv JOIN tv_assignments AS assignment ON assignment.display_id = tv.id
                    WHERE assignment.event_id = %s ORDER BY tv.id FOR UPDATE OF tv
                    """, (event_id,),
                ).fetchall()
            event = connection.execute(
                "SELECT id, name, event_date FROM events WHERE id = %s AND deleted_at IS NULL"
                + (" FOR UPDATE" if request.method == "POST" else ""), (event_id,),
            ).fetchone()
            if not event:
                abort(404)
            booths = connection.execute(
                """
                SELECT booth.id, booth.name FROM event_booths AS binding JOIN booths AS booth ON booth.id = binding.booth_id
                WHERE binding.event_id = %s ORDER BY lower(booth.name), booth.id
                """, (event_id,),
            ).fetchall()
            displays = active_event_displays(connection, event_id)
            review = deletion_review(event_id, displays, booths)
            if request.method == "POST" and request.form.get("review") == review:
                purge_booths = purge_booths and bool(booths)
                connection.execute(
                    """
                    UPDATE events SET deleted_at = now(), uploads_closed_at = COALESCE(uploads_closed_at, now()),
                        is_public = false, is_link_shared = false, guest_password_hash = NULL, purge_booth_sessions = %s
                    WHERE id = %s
                    """, (purge_booths, event_id),
                )
                connection.execute(
                    """
                    WITH removed AS (DELETE FROM tv_assignments WHERE event_id = %s RETURNING display_id)
                    UPDATE tv_displays SET config_revision = config_revision + 1
                    WHERE id IN (SELECT display_id FROM removed)
                    """, (event_id,),
                )
                connection.execute("DELETE FROM event_assets WHERE event_id = %s", (event_id,))
                connection.execute(
                    "UPDATE historical_sessions SET overlay = NULL, logo = NULL WHERE id = %s", (event_id,),
                )
                action = "Session deleted and booth purge requested" if purge_booths else "Session permanently deleted from Gallery"
                audit_action(connection, event_id, action, detail=event["name"])
                return redirect(url_for("admin"), code=303)
        return render_template(
            "delete-event.html", event=event, displays=displays, booths=booths, purge_booths=purge_booths,
            review=review, changed=request.method == "POST",
        ), 409 if request.method == "POST" else 200
