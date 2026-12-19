# Copyright (C) 2026 Jonas Brehmer

"""Confirmed, short-lived power requests for paired Raspberry Pi displays."""

import re
import uuid

from flask import abort, jsonify, redirect, request, url_for

from localization import translate
from owner_auth import session_digest

POWER_ACTIONS = {"shutdown", "restart"}


def claim_digest(value):
    if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value):
        return bytes.fromhex(value)
    return None


def report_digest():
    scheme, _, credential = request.headers.get("Authorization", "").partition(" ")
    return session_digest(credential) if scheme.lower() == "bearer" else None


def authorized_report(connection, digest, *, lock_report=False):
    return connection.execute(
        """
        SELECT tv.id FROM tv_device_reports AS report JOIN tv_displays AS tv ON tv.id = report.display_id
        WHERE report.credential_hash = %s AND tv.revoked_at IS NULL FOR SHARE OF tv
        """ + (", report" if lock_report else ""), (digest,),
    ).fetchone()


def authenticated_reporter(connection):
    digest = report_digest()
    report = authorized_report(connection, digest, lock_report=True) if digest else None
    if not report:
        abort(401)
    return report["id"]


def offer_power(connection, display_id, digest):
    if not digest:
        return None
    arguments = (display_id, digest)
    connection.execute(
        """
        UPDATE tv_power_requests SET offered_at = now()
        WHERE display_id = %s AND credential_hash = %s AND expires_at > now() AND offered_at IS NULL
        """, arguments,
    )
    return connection.execute(
        """
        SELECT id, action FROM tv_power_requests
        WHERE display_id = %s AND credential_hash = %s AND expires_at > now() AND failed_at IS NULL
        """, arguments,
    ).fetchone()


def admin_power_status(display):
    snapshot = display["snapshot"] or {}
    supported = bool(snapshot.get("power_controls")) and not display["revoked_at"]
    headless = snapshot.get("display_connected") is False
    action = display["power_action"]
    message = ""
    if supported and action:
        if display["power_failed"]:
            message = translate("The TV could not run the power command.")
        elif display["power_sent"]:
            message = translate("Restart sent." if action == "restart" else "Shutdown sent.")
        elif not display["power_pending"]:
            message = translate("The power request expired.")
        elif display["power_offered"]:
            message = translate("Power command countdown." if headless else "Countdown on the TV.")
        else:
            message = translate("Waiting for the TV to confirm.")
    return {
        "supported": supported,
        "enabled": bool(supported and display["device_online"] and (display["online"] or headless)
                        and (not display["power_pending"] or display["power_failed"])),
        "message": message,
    }


def register_tv_power(app, database, is_admin, check_csrf, audit_action, authorized_display, json_request, optional_uuid):
    @app.post("/admin/tvs/<uuid:display_id>/power")
    def request_tv_power(display_id):
        if not is_admin():
            abort(403)
        check_csrf()
        action = request.form.get("action")
        if action not in POWER_ACTIONS or request.form.get("confirmed") != "1":
            abort(400)
        connection = database()
        with connection.transaction():
            target = connection.execute(
                """
                SELECT report.credential_hash FROM tv_displays AS tv
                JOIN tv_device_reports AS report ON report.display_id = tv.id
                LEFT JOIN tv_display_status AS player ON player.display_id = tv.id
                WHERE tv.id = %s AND tv.revoked_at IS NULL AND report.credential_hash IS NOT NULL
                    AND report.last_seen > now() - interval '75 seconds'
                    AND report.snapshot @> '{"power_controls": true}'::jsonb
                    AND (player.last_seen > now() - interval '30 seconds'
                         OR report.snapshot @> '{"display_connected": false}'::jsonb)
                FOR SHARE OF tv
                """, (display_id,),
            ).fetchone()
            if not target:
                abort(409, description="The TV must be online to receive a power request.")
            queued = connection.execute(
                """
                INSERT INTO tv_power_requests (display_id, id, action, credential_hash, expires_at)
                VALUES (%s, %s, %s, %s, now() + interval '30 seconds')
                ON CONFLICT (display_id) DO UPDATE SET id = EXCLUDED.id, action = EXCLUDED.action,
                    credential_hash = EXCLUDED.credential_hash, expires_at = EXCLUDED.expires_at,
                    offered_at = NULL, ready_at = NULL, dispatched_at = NULL, failed_at = NULL
                WHERE tv_power_requests.expires_at <= now() OR tv_power_requests.failed_at IS NOT NULL
                """, (display_id, uuid.uuid4(), action, target["credential_hash"]),
            )
            if not queued.rowcount:
                abort(409, description="A power request is already in progress.")
            audit_action(connection, display_id, "TV restart requested" if action == "restart" else "TV shutdown requested")
        return redirect(url_for("admin_tvs"), code=303)

    @app.post("/tv/power-ready")
    def tv_power_ready():
        payload = json_request()
        digest = claim_digest(payload.get("device"))
        command_id = optional_uuid(payload.get("id"))
        if not digest or not command_id:
            abort(400)
        connection = database()
        with connection.transaction():
            bearer = report_digest()
            if bearer is not None and bearer != digest:
                abort(401)
            display = (authorized_report(connection, bearer, lock_report=True) if bearer is not None
                       else authorized_display(connection, lock=True))
            if not display:
                abort(401)
            ready = connection.execute(
                """
                UPDATE tv_power_requests AS power SET ready_at = COALESCE(power.ready_at, now())
                FROM tv_device_reports AS report
                WHERE power.display_id = %s AND power.id = %s AND power.credential_hash = %s
                    AND report.display_id = power.display_id AND report.credential_hash = power.credential_hash
                    AND power.expires_at > now() AND power.offered_at <= now() - interval '5 seconds'
                """, (display["id"], command_id, digest),
            )
            if not ready.rowcount:
                abort(409)
        return "", 204

    @app.post("/tv/power")
    def tv_power():
        header = request.headers.get("Authorization", "")
        digest = session_digest(header.removeprefix("Bearer ")) if header.startswith("Bearer ") else None
        if not digest:
            abort(401)
        request.max_content_length = 1024
        payload = json_request()
        failed = optional_uuid(payload.get("failed"))
        connection = database()
        with connection.transaction():
            display = authorized_report(connection, digest, lock_report=True)
            if not display:
                abort(401)
            if failed:
                connection.execute(
                    """
                    UPDATE tv_power_requests SET failed_at = now()
                    WHERE display_id = %s AND credential_hash = %s AND id = %s AND dispatched_at IS NOT NULL
                    """, (display["id"], digest, failed),
                )
            # With no HDMI output, retain the delay without waiting for a browser acknowledgement.
            if payload.get("display_connected") is False:
                connection.execute(
                    """
                    UPDATE tv_power_requests AS power
                    SET offered_at = COALESCE(power.offered_at, now()),
                        ready_at = CASE WHEN power.offered_at <= now() - interval '5 seconds'
                            THEN now() END
                    FROM tv_device_reports AS report
                    WHERE power.display_id = %s AND power.credential_hash = %s
                        AND power.expires_at > now() AND power.dispatched_at IS NULL
                        AND power.ready_at IS NULL AND power.failed_at IS NULL
                        AND report.display_id = power.display_id
                        AND report.credential_hash = power.credential_hash
                        AND report.last_seen > now() - interval '75 seconds'
                        AND report.snapshot @> '{"display_connected": false, "power_controls": true}'::jsonb
                    """, (display["id"], digest),
                )
            command = connection.execute(
                """
                UPDATE tv_power_requests SET dispatched_at = now()
                WHERE display_id = %s AND credential_hash = %s AND expires_at > now()
                    AND ready_at IS NOT NULL AND dispatched_at IS NULL
                RETURNING id, action
                """, (display["id"], digest),
            ).fetchone()
        return jsonify(command=command)
