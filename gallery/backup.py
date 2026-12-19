# Copyright (C) 2026 Jonas Brehmer

import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from flask import abort, current_app, redirect, render_template, request, url_for

SSH_OPTIONS = (
    "ssh -F /dev/null -i /etc/photobooth-gallery/backup-ssh/id_ed25519"
    " -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=10"
    " -o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=/dev/null"
    " -o UpdateHostKeys=no -o UserKnownHostsFile=/etc/photobooth-gallery/backup-ssh/known_hosts"
)


def valid_destination(destination):
    match = re.fullmatch(
        r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*@[a-zA-Z0-9][a-zA-Z0-9.-]*:(/[a-zA-Z0-9._/-]+)",
        destination,
    )
    return bool(match and all(part not in {".", "..", ""} for part in match[1].strip("/").split("/")))


def transfer_backup(database_url, media_root, destination):
    destination = destination.rstrip("/")
    with tempfile.TemporaryDirectory(prefix="gallery-backup-") as directory:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        dump = Path(directory) / f"gallery-{stamp}.dump"
        subprocess.run(
            ["pg_dump", "--format=custom", "--exclude-table-data=public.backup_settings",
             "--exclude-table-data=public.gallery_account_sessions",
             "--exclude-table-data=public.gallery_account_links",
             "--exclude-table-data=public.tv_pairings",
             "--exclude-table-data=public.tv_display_status",
             "--exclude-table-data=public.recovery_manifests",
             "--exclude-table-data=public.booth_admin_commands",
             "--exclude-table-data=public.booth_admin_status", "--file", str(dump), database_url],
            check=True,
        )

        # Send media first so every photo referenced by a published dump is already present.
        rsync = ["rsync", "--archive", "--protect-args", "--mkpath", "--timeout=120", "-e", SSH_OPTIONS]
        subprocess.run(
            [*rsync, "--exclude=.upload-*", "--exclude=/.imports/", "--", f"{media_root}/", f"{destination}/media/"], check=True,
        )
        subprocess.run([*rsync, "--", str(dump), f"{destination}/database/"], check=True)


def run_due_backup(connection):
    # The lock also protects against a CLI invocation while the timer is running.
    if not connection.execute("SELECT pg_try_advisory_lock(862193674) AS locked").fetchone()["locked"]:
        return
    connection.execute(
        """
        UPDATE backup_settings SET last_result = 'interrupted', last_finished_at = now()
        WHERE last_result = 'running'
        """
    )
    job = connection.execute(
        """
        UPDATE backup_settings
        SET requested_at = NULL, last_started_at = now(), last_result = 'running'
        WHERE destination IS NOT NULL AND (
            requested_at IS NOT NULL OR
            (daily AND (last_started_at IS NULL OR last_started_at <= now() - interval '24 hours'))
        )
        RETURNING destination
        """
    ).fetchone()
    if not job:
        return

    config = current_app.config
    try:
        transfer_backup(config["DATABASE_URL"], config["MEDIA_ROOT"], job["destination"])
    except (OSError, subprocess.CalledProcessError):
        connection.execute("UPDATE backup_settings SET last_result = 'failed', last_finished_at = now()")
        raise
    connection.execute(
        """
        UPDATE backup_settings
        SET last_result = 'succeeded', last_finished_at = now(), last_success_at = now()
        """
    )


def register_backup(app, database, is_owner, check_csrf):
    @app.route("/admin/backup", methods=["GET", "POST"])
    def backup_settings():
        if not is_owner():
            abort(403)
        connection = database()
        if request.method == "POST":
            check_csrf()
            action = request.form.get("action")
            if action == "run":
                updated = connection.execute(
                    "UPDATE backup_settings SET requested_at = now() WHERE destination IS NOT NULL"
                )
                if not updated.rowcount:
                    abort(400, description="Save a backup destination first.")
            elif action == "save":
                destination = request.form.get("destination", "").strip()
                daily = request.form.get("daily") == "1"
                if len(destination) > 250 or (destination and not valid_destination(destination)):
                    abort(400, description="Use a destination like backup@nas.example:/backups/gallery.")
                if daily and not destination:
                    abort(400, description="Daily backups require a destination.")
                connection.execute(
                    """
                    UPDATE backup_settings
                    SET destination = %s, daily = %s,
                        requested_at = CASE WHEN destination IS DISTINCT FROM %s THEN NULL ELSE requested_at END,
                        last_started_at = CASE WHEN destination IS DISTINCT FROM %s THEN NULL ELSE last_started_at END
                    """,
                    (destination or None, daily, destination or None, destination or None),
                )
            else:
                abort(400)
            return redirect(url_for("backup_settings"))
        settings = connection.execute("SELECT * FROM backup_settings").fetchone()
        return render_template("backup.html", settings=settings)

    @app.cli.command("backup-tick")
    def backup_tick():
        run_due_backup(database())
