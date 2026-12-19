# Copyright (C) 2026 Jonas Brehmer

"""Stage, preview and atomically publish durable historical import batches."""

import hashlib
import io
import json
import os
import shutil
import time
import uuid
import zipfile
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import click
from flask import abort, current_app, redirect, render_template, request, send_file, url_for
import psycopg
from psycopg.types.json import Jsonb

from capture_media import purge_deleted_event_captures
from historical_media import (
    ImportProblem, RATIOS, capture_time, copy_browser_archive, has_space, inbox_identity, jpeg_entries,
    list_inbox, member_jpeg, open_inbox, open_zip, prepare_media, render_capture, sync_directory,
)

WORKER_LOCK = 867103992


def spool():
    return current_app.config["MEDIA_ROOT"] / ".imports"


def job_directory(batch_id):
    return spool() / str(batch_id)


@contextmanager
def archive_for(batch):
    if batch["inbox_stat"] is not None:
        with open_inbox(current_app.config["IMPORT_INBOX"], batch["archive_name"], batch["inbox_stat"]) as file:
            yield file
    else:
        try:
            file = (job_directory(batch["id"]) / "archive.zip").open("rb")
        except OSError as exc:
            raise ImportProblem("The staged ZIP is unavailable. Submit the archive again.") from exc
        with file:
            yield file


def select_batch(connection, batch_id):
    return connection.execute(
        """
        SELECT batch.*, settings.name, settings.event_date, settings.ratio, settings.visibility,
               settings.overlay, settings.logo, (event.id IS NOT NULL) AS published, event.deleted_at
        FROM historical_import_batches AS batch JOIN historical_sessions AS settings ON settings.id = batch.event_id
        LEFT JOIN events AS event ON event.id = batch.event_id WHERE batch.id = %s
        """, (batch_id,),
    ).fetchone()


def known_digests(connection, event_id, include_purged):
    return {row["import_sha256"] for row in connection.execute(
        """
        SELECT import_sha256 FROM photos WHERE event_id = %s AND source_type = 'historical_import'
        AND (purged_at IS NULL OR NOT %s)
        """, (event_id, include_purged),
    )}


def prepare_batch(connection, batch, prepared):
    seen = known_digests(connection, batch["event_id"], batch["include_purged"])
    captures = []
    duplicates = 0
    with archive_for(batch) as source, open_zip(source) as archive:
        entries, expanded = jpeg_entries(archive)
        has_space(prepared, expanded)
        connection.execute("UPDATE historical_import_batches SET total = %s WHERE id = %s", (len(entries), batch["id"]))
        for index, member in enumerate(entries, start=1):
            stream, digest = member_jpeg(archive, member)
            image = render_capture(stream, batch["ratio"], batch["overlay"], member.filename)
            if digest in seen:
                duplicates += 1
            else:
                has_space(prepared, member.file_size + 12 * 1024**2)
                seen.add(digest)
                capture_id = uuid.uuid5(batch["id"], digest)
                captured_at = capture_time(stream, batch["event_date"])
                prepare_media(prepared / str(capture_id), stream, image, batch["overlay"] is not None)
                captures.append((capture_id, batch["event_id"], capture_id, member.filename.rsplit("/", 1)[-1],
                                 captured_at, batch["id"], digest))
            if index % 10 == 0:
                connection.execute(
                    "UPDATE historical_import_batches SET processed = %s, duplicates = %s, updated_at = now() WHERE id = %s",
                    (index, duplicates, batch["id"]),
                )
    return captures, len(entries), duplicates


def publish_batch(connection, batch, prepared, captures, total, duplicates):
    root = current_app.config["MEDIA_ROOT"]
    journal = prepared.parent / "publishing.json"
    temporary = journal.with_suffix(".tmp")
    with temporary.open("w") as file:
        json.dump([str(row[0]) for row in captures], file)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(journal)
    sync_directory(journal.parent)
    with connection.transaction():
        published = connection.execute(
            "SELECT deleted_at FROM events WHERE id = %s FOR UPDATE", (batch["event_id"],),
        ).fetchone()
        if published and published["deleted_at"]:
            raise ImportProblem("This Gallery session was deleted.")
        if not published:
            connection.execute(
                """
                INSERT INTO events (id, name, event_date, is_public, is_link_shared, is_historical, uploads_closed_at)
                VALUES (%s, %s, %s, %s, %s, true, now())
                """, (batch["event_id"], batch["name"], batch["event_date"], batch["visibility"] == "public",
                      batch["visibility"] == "link"),
            )
            for kind in ("logo", "overlay"):
                image = batch[kind]
                if image:
                    connection.execute(
                        "INSERT INTO event_assets (event_id, kind, revision, png) VALUES (%s, %s, %s, %s)",
                        (batch["event_id"], kind, hashlib.sha256(image).hexdigest(), image),
                    )
        overlay_revision = hashlib.sha256(batch["overlay"]).hexdigest() if batch["overlay"] else None
        with connection.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO photos (id, event_id, upload_key, source_filename, captured_at, import_batch_id,
                                    import_sha256, source_type, applied_overlay_revision)
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'historical_import', %s)
                """, [(*capture, overlay_revision) for capture in captures],
            )
        for capture_id, *_ in captures:
            target = root / str(capture_id)
            if target.is_dir():
                # The insert above proves that a directory left by an interrupted transaction is unpublished.
                shutil.rmtree(target)
            (prepared / target.name).replace(target)
        sync_directory(root)
        connection.execute(
            """
            UPDATE historical_import_batches SET state = 'complete', total = %s, processed = %s, added = %s,
                duplicates = %s, updated_at = now() WHERE id = %s
            """, (total, total, len(captures), duplicates, batch["id"]),
        )


def clean_unpublished(connection, folder):
    journal = folder / "publishing.json"
    if not journal.is_file():
        return
    for raw_id in json.loads(journal.read_text()):
        capture_id = uuid.UUID(raw_id)
        if not connection.execute("SELECT id FROM photos WHERE id = %s", (capture_id,)).fetchone():
            shutil.rmtree(current_app.config["MEDIA_ROOT"] / str(capture_id), ignore_errors=True)
    journal.unlink()


def process_batch(connection, batch):
    folder = job_directory(batch["id"])
    prepared = folder / "prepared"
    try:
        clean_unpublished(connection, folder)
        if batch["deleted_at"]:
            raise ImportProblem("This Gallery session was deleted.")
        shutil.rmtree(prepared, ignore_errors=True)
        prepared.mkdir(parents=True)
        captures, total, duplicates = prepare_batch(connection, batch, prepared)
        publish_batch(connection, batch, prepared, captures, total, duplicates)
    except (ImportProblem, OSError, zipfile.BadZipFile, psycopg.IntegrityError) as exc:
        clean_unpublished(connection, folder)
        shutil.rmtree(prepared, ignore_errors=True)
        error = str(exc) if isinstance(exc, (ImportProblem, zipfile.BadZipFile)) else "Gallery could not prepare or publish this batch."
        click.echo(f"Historical import {batch['id']} failed: {exc}", err=True)
        connection.execute(
            "UPDATE historical_import_batches SET state = 'failed', error = %s, updated_at = now() WHERE id = %s",
            (error[:1000], batch["id"]),
        )
    else:
        shutil.rmtree(folder, ignore_errors=True)


def clean_spool(connection):
    connection.execute(
        """
        UPDATE historical_import_batches SET state = 'failed', error = 'Draft expired.'
        WHERE state = 'draft' AND updated_at < now() - interval '7 days'
        """,
    )
    if not spool().is_dir():
        return
    for folder in spool().iterdir():
        try:
            batch_id = uuid.UUID(folder.name)
        except ValueError:
            continue
        if folder.is_symlink() or not folder.is_dir():
            continue
        with connection.transaction():
            row = connection.execute(
                """
                SELECT state, updated_at < now() - interval '7 days' AS expired
                FROM historical_import_batches WHERE id = %s FOR UPDATE
                """, (batch_id,),
            ).fetchone()
            if ((row and (row["state"] == "complete" or (row["state"] == "failed" and row["expired"])))
                    or (not row and folder.exists() and time.time() - folder.stat().st_mtime > 86400)):
                clean_unpublished(connection, folder)
                shutil.rmtree(folder, ignore_errors=True)


def work_next(connection):
    if not connection.execute("SELECT pg_try_advisory_lock(%s) AS locked", (WORKER_LOCK,)).fetchone()["locked"]:
        return False
    try:
        job = connection.execute(
            """
            SELECT id FROM historical_import_batches WHERE state IN ('queued', 'running')
            ORDER BY state = 'running' DESC, created_at, id LIMIT 1
            """,
        ).fetchone()
        if not job:
            return False
        connection.execute(
            """
            UPDATE historical_import_batches SET state = 'running', processed = 0, duplicates = 0,
                error = NULL, updated_at = now() WHERE id = %s
            """, (job["id"],),
        )
        process_batch(connection, select_batch(connection, job["id"]))
        return True
    finally:
        connection.execute("SELECT pg_advisory_unlock(%s)", (WORKER_LOCK,))


def form_settings(prepared_asset):
    name = request.form.get("name", "").strip()
    if not 1 <= len(name) <= 200 or "\x00" in name:
        raise ImportProblem("Enter an event name of up to 200 characters.")
    try:
        event_date = date.fromisoformat(request.form.get("event_date", ""))
    except ValueError as exc:
        raise ImportProblem("Enter a valid event date.") from exc
    ratio = request.form.get("ratio")
    visibility = request.form.get("visibility")
    if ratio not in RATIOS or visibility not in ("private", "link", "public"):
        raise ImportProblem("Choose an aspect ratio and visibility.")
    assets = {}
    for kind in ("overlay", "logo"):
        upload = request.files.get(kind)
        assets[kind] = prepared_asset(upload.stream, kind) if upload and upload.filename else None
    return (name, event_date, ratio, visibility, assets["overlay"], assets["logo"])


def stage_archive(batch_id):
    inbox_zip = request.form.get("inbox_zip", "")
    upload = request.files.get("archive")
    if bool(inbox_zip) == bool(upload and upload.filename):
        raise ImportProblem("Choose either a browser ZIP or a ZIP in the SCP inbox.")
    if inbox_zip:
        name = inbox_zip
        identity = None
        with open_inbox(current_app.config["IMPORT_INBOX"], name) as file, open_zip(file) as archive:
            identity = inbox_identity(file)
            entries, _ = jpeg_entries(archive)
    else:
        name = Path(upload.filename.replace("\\", "/")).name[:250]
        identity = None
        folder = job_directory(batch_id)
        folder.mkdir(parents=True, exist_ok=True)
        copy_browser_archive(upload.stream, folder / "archive.zip")
        with (folder / "archive.zip").open("rb") as file, open_zip(file) as archive:
            entries, _ = jpeg_entries(archive)
    return name, Jsonb(identity) if identity else None, len(entries)


def register_historical_import(app, database, is_admin, check_csrf, current_account, prepared_asset):
    @app.cli.command("import-worker")
    @click.option("--once", is_flag=True, help="Run one cleanup pass and process at most one queued import.")
    def import_worker(once):
        """Process historical ZIPs and remove deleted session media."""
        connection = database()
        last_cleanup = None
        while True:
            if last_cleanup is None or time.monotonic() - last_cleanup >= 3600:
                clean_spool(connection)
                last_cleanup = time.monotonic()
            try:
                purged = purge_deleted_event_captures(connection, app.config["MEDIA_ROOT"])
            except OSError as exc:
                click.echo(f"Gallery session cleanup failed: {exc}", err=True)
                purged = False
            worked = work_next(connection) or purged
            if once:
                return
            if not worked:
                time.sleep(2)

    @app.get("/admin/imports")
    def historical_imports():
        if not is_admin():
            abort(403)
        batches = database().execute(
            """
            SELECT batch.id, batch.archive_name, batch.state, batch.created_at, batch.added, batch.duplicates,
                COALESCE(event.name, settings.name) AS name
            FROM historical_import_batches AS batch JOIN historical_sessions AS settings ON settings.id = batch.event_id
            LEFT JOIN events AS event ON event.id = batch.event_id
            WHERE event.deleted_at IS NULL ORDER BY batch.created_at DESC LIMIT 100
            """,
        ).fetchall()
        return render_template("historical-imports.html", batches=batches)

    @app.route("/admin/imports/new", methods=["GET", "POST"])
    @app.route("/admin/events/<uuid:event_id>/add-captures", methods=["GET", "POST"])
    def stage_historical_import(event_id=None):
        if not is_admin():
            abort(403)
        connection = database()
        event = None
        if event_id:
            event = connection.execute(
                "SELECT id, name FROM events WHERE id = %s AND is_historical AND deleted_at IS NULL", (event_id,),
            ).fetchone()
            if not event:
                abort(404)

        def editor(batch_id, error=None):
            return render_template("historical-stage.html", event=event, batch_id=batch_id, ratios=RATIOS,
                                   inbox=list_inbox(app.config["IMPORT_INBOX"]), error=error)

        if request.method == "GET":
            return editor(uuid.uuid4())
        check_csrf()
        try:
            batch_id = uuid.UUID(request.form.get("batch_id", ""))
        except ValueError:
            abort(400)
        try:
            with connection.transaction():
                connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 81374))", (str(batch_id),))
                existing = select_batch(connection, batch_id)
                actor = current_account()["id"]
                if existing:
                    if existing["created_by"] != actor or (event_id is not None and existing["event_id"] != event_id):
                        abort(409)
                    return redirect(url_for("historical_batch", batch_id=batch_id), code=303)
                destination = event_id or uuid.uuid4()
                if event is None:
                    settings = form_settings(prepared_asset)
                    connection.execute(
                        "INSERT INTO historical_sessions (id, name, event_date, ratio, visibility, overlay, logo) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s)", (destination, *settings),
                    )
                try:
                    name, identity, total = stage_archive(batch_id)
                except (ValueError, zipfile.BadZipFile, OSError):
                    shutil.rmtree(job_directory(batch_id), ignore_errors=True)
                    raise
                connection.execute(
                    """
                    INSERT INTO historical_import_batches
                        (id, event_id, created_by, archive_name, inbox_stat, total, include_purged)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """, (batch_id, destination, actor, name, identity, total, request.form.get("include_purged") == "1"),
                )
        except (ValueError, zipfile.BadZipFile, OSError) as exc:
            error = str(exc) if isinstance(exc, (ValueError, zipfile.BadZipFile)) else "Gallery could not stage this ZIP."
            return editor(batch_id, error), 400
        return redirect(url_for("historical_batch", batch_id=batch_id), code=303)

    @app.route("/admin/imports/<uuid:batch_id>", methods=["GET", "POST"])
    def historical_batch(batch_id):
        if not is_admin():
            abort(403)
        connection = database()
        if request.method == "POST":
            check_csrf()
            connection.execute(
                """
                UPDATE historical_import_batches SET state = 'queued', error = NULL, updated_at = now()
                WHERE id = %s AND state IN ('draft', 'failed')
                    AND NOT EXISTS (SELECT 1 FROM events WHERE id = historical_import_batches.event_id AND deleted_at IS NOT NULL)
                """, (batch_id,),
            )
            return redirect(url_for("historical_batch", batch_id=batch_id), code=303)
        batch = select_batch(connection, batch_id)
        if not batch or batch["deleted_at"]:
            abort(404)
        return render_template("historical-batch.html", batch=batch)

    @app.get("/admin/imports/<uuid:batch_id>/preview/<int:index>")
    def historical_preview(batch_id, index):
        if not is_admin():
            abort(403)
        batch = select_batch(database(), batch_id)
        if not batch or batch["deleted_at"] or batch["state"] != "draft" or index not in range(min(batch["total"], 3)):
            abort(404)
        try:
            with archive_for(batch) as source, open_zip(source) as archive:
                entries, _ = jpeg_entries(archive)
                entry = entries[index]
                stream, _ = member_jpeg(archive, entry)
                image = render_capture(stream, batch["ratio"], batch["overlay"], entry.filename)
                output = io.BytesIO()
                image.thumbnail((640, 640))
                image.save(output, "JPEG", quality=84)
        except (ValueError, OSError, zipfile.BadZipFile) as exc:
            abort(400, description=str(exc))
        output.seek(0)
        return send_file(output, mimetype="image/jpeg")
