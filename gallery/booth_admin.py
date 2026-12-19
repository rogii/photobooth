# Copyright (C) 2026 Jonas Brehmer

"""Live status and confirmed administration commands for registered booths."""

import base64
import hashlib
import json
import math
import re
import uuid
from datetime import datetime, timedelta, timezone

from cryptography.fernet import Fernet, InvalidToken
from flask import abort, jsonify, redirect, render_template, request, url_for
from psycopg.types.json import Jsonb
from device_updates import device_release_status, device_update_controls
from localization import translate

ONLINE_FOR = timedelta(seconds=30)
SETTINGS = {
    "capture_layout": ("Capture layout", "choice"),
    "event_font": ("Event name font", "choice"),
    "capture_aspect_ratio": ("Capture aspect ratio", "choice"),
    "accent_color": ("Accent color", "choice"),
    "countdown_seconds": ("Single-photo countdown (seconds)", "int", 0, 30),
    "sequence_countdown_seconds": ("First sequence photo countdown (seconds)", "int", 0, 30),
    "capture_lead_seconds": ("Camera lead (seconds)", "float", 0, 5),
    "sequence_interval_seconds": ("Between shots (seconds)", "float", 0, 10),
    "idle_photo_wall_columns": ("Side gallery thumbnails", "int", 1, 12),
    "result_timeout_seconds": ("Result duration (seconds)", "int", 1, 300),
    "gpio_flash_enabled": ("GPIO flash", "bool"),
    "gpio_flash_pin": ("Flash GPIO pin", "int", 0, 27),
    "flash_seconds": ("Flash duration (seconds)", "float", 0, 5),
    "key_single": ("Single capture key", "key"),
    "key_sequence": ("Four-shot capture key", "key"),
    "save_on_camera": ("Save captures on camera", "bool"),
}
ACTIONS = {
    "settings": "Save settings", "pin": "Change admin PIN",
    "wifi_scan": "Scan Wi-Fi networks", "wifi_connect": "Join Wi-Fi network",
    "remote_scan": "Scan for Bluetooth remotes", "remote_devices": "List Bluetooth devices",
    "remote_pair": "Pair Bluetooth remote", "remote_forget": "Forget Bluetooth remote",
}


def connection_state(booth):
    if booth["revoked_at"]:
        return "revoked"
    if not booth["last_seen"]:
        return "waiting"
    return "online" if datetime.now(timezone.utc) - booth["last_seen"] < ONLINE_FOR else "offline"


CONNECTION_LABELS = {
    "revoked": "Access revoked", "waiting": "Awaiting first check-in",
    "online": "Online", "offline": "Offline",
}


def connection_status(booth):
    return CONNECTION_LABELS[connection_state(booth)]


def booth_status_rows(connection):
    rows = connection.execute(
        """
        SELECT booths.id, booths.name, booths.revoked_at, booth_admin_status.last_seen,
               booth_admin_status.snapshot->'system' AS system
        FROM booths LEFT JOIN booth_admin_status ON booth_admin_status.booth_id = booths.id
        ORDER BY booths.name
        """
    ).fetchall()
    for booth in rows:
        system = booth.pop("system") or {}
        state = connection_state(booth)
        booth["state"] = state
        booth["connection"] = translate(CONNECTION_LABELS[state])
        booth["last_seen"] = booth["last_seen"].isoformat() if booth["last_seen"] else ""
        booth["stats"] = display_stats(system)
        total, free = disk_space(system)
        booth["disk_used"] = round((total - free) * 100 / total) if total else None
    return rows


def controls_signature(snapshot):
    system = snapshot.get("system", {})
    controls = [snapshot.get("choices"), snapshot.get("limits")]
    controls += [system.get(key) for key in ("wifi_available", "remote_available", "remote_configured")]
    return hashlib.sha256(json.dumps(controls, sort_keys=True).encode()).hexdigest()


def format_duration(seconds, t):
    if type(seconds) is not int or seconds < 0:
        return "—"
    days, remaining = divmod(int(seconds), 86400)
    hours, seconds_left = divmod(remaining, 3600)
    minutes = seconds_left // 60
    return t("{days}d {hours}h {minutes}m", days=days, hours=hours, minutes=minutes) if days else t(
        "{hours}h {minutes}m", hours=hours, minutes=minutes,
    )


def disk_space(system):
    total = system.get("disk_total_bytes")
    free = system.get("disk_free_bytes")
    if type(total) is not int or type(free) is not int or not 0 < total < 2**64 or free < 0:
        return 0, 0
    return total, min(free, total)


def display_stats(system):
    t = translate
    def flag(key, enabled, disabled):
        return "—" if key not in system else enabled if system[key] else disabled

    total, free = disk_space(system)
    disk = t("{free:.1f} GiB free of {total:.1f} GiB", free=free / 1024**3, total=total / 1024**3) if total else "—"
    uptime = format_duration(system.get("uptime_seconds"), t)
    if uptime != "—" and system.get("uptime_source") == "service":
        uptime = t("{uptime} since service start", uptime=uptime)
    wifi = system.get("wifi_ssid") or "—"
    if system.get("wifi_connecting"):
        wifi = t("Connecting")
    elif system.get("hotspot"):
        ssid = system.get("wifi_hotspot_ssid")
        wifi = t("Setup hotspot ({ssid})", ssid=ssid) if ssid else t("Setup hotspot")
    elif wifi == "—" and system.get("wifi_available"):
        wifi = t("Not connected")
    wifi_message = system.get("wifi_message") or ""
    if system.get("wifi_ssid") and wifi_message == f"Connected to {system['wifi_ssid']}.":
        wifi_message = t("Connected to {ssid}.", ssid=system["wifi_ssid"])
    elif wifi_message:
        wifi_message = t(wifi_message)
    return {
        "hostname": system.get("hostname") or "—",
        "platform": system.get("platform") or "—",
        "uptime": uptime,
        "captures": system.get("captures_since_boot", "—"),
        "disk": disk,
        "event": system.get("active_session") or "—",
        "uploads": system.get("queued_uploads", "—"),
        "camera": flag("camera_ready", t("Ready"), t(system["camera_error"]) if system.get("camera_error") else t("Unavailable")),
        "booth": flag("busy", t("Capturing"), t("Idle")),
        "flash": t("Off") if system.get("gpio_flash_enabled") is False
                 else flag("flash_ready", t("Ready"), t("Unavailable")),
        "wifi": wifi,
        "wifi_ip": system.get("wifi_ip") or "—",
        "wifi_message": wifi_message,
        "remote": flag("remote_connected", t("Connected"),
                       t("Disconnected") if system.get("remote_configured") else t("Unpaired")),
    }


def snapshot_data(value):
    if not isinstance(value, dict) or not re.fullmatch(r"[a-f0-9]{64}", str(value.get("revision"))):
        abort(400, description="Expected a booth settings revision.")
    if any(not isinstance(value.get(key), dict) for key in ("settings", "choices", "limits", "system")):
        abort(400, description="Expected a booth status snapshot.")
    settings = {key: item for key, item in value["settings"].items()
                if key in SETTINGS and isinstance(item, (bool, int, float, str))}
    choices = {key: {k: v for k, v in group.items() if isinstance(v, str)}
               for key, group in value["choices"].items() if key in SETTINGS and isinstance(group, dict)}
    limits = {key: limit for key, limit in value["limits"].items() if key in SETTINGS and type(limit) is int}
    system = {key: item for key, item in value["system"].items() if isinstance(item, (str, bool, int))}
    for key in ("disk_free_bytes", "disk_total_bytes", "uptime_seconds"):
        if key in system and type(system[key]) is not int:
            abort(400, description="Expected numeric system status.")
    return {"revision": value["revision"], "settings": settings, "choices": choices, "limits": limits, "system": system}


def settings_payload(form, snapshot):
    if form.get("revision") != snapshot["revision"]:
        raise ValueError("Settings changed on the booth. Review the current values before saving.")
    changes = {}
    for key, previous in snapshot["settings"].items():
        if key not in form:
            continue
        name, kind, *bounds = SETTINGS[key]
        raw = form[key]
        try:
            if kind in {"int", "float"}:
                value = int(raw) if kind == "int" else float(raw)
                if value != previous and not (math.isfinite(value) and max(bounds[0], snapshot["limits"].get(key, 0)) <= value <= bounds[1]):
                    raise ValueError()
            elif kind == "bool" and raw in {"0", "1"}:
                value = raw == "1"
            elif kind == "choice" and raw in snapshot["choices"].get(key, {}):
                value = raw
            elif kind == "key" and len(raw) <= 1:
                value = raw
            else:
                raise ValueError()
        except (ValueError, OverflowError):
            raise ValueError(translate("Check the value for {setting}.", setting=translate(name))) from None
        if value != previous:
            changes[key] = value
    if not changes:
        raise ValueError("There are no settings changes to send.")
    return {"revision": snapshot["revision"], "changes": changes}


def action_payload(action, form, snapshot):
    if action == "settings":
        return settings_payload(form, snapshot)
    if action == "pin":
        current = form.get("current_pin", "")
        new = form.get("admin_pin", "")
        if not re.fullmatch("[0-9]{4}", current) or not re.fullmatch("[0-9]{4}", new):
            raise ValueError("Enter the current PIN and a new four-digit PIN.")
        if new != form.get("confirm_pin"):
            raise ValueError("The new PINs did not match.")
        return {"current_pin": current, "admin_pin": new}
    if action == "wifi_connect":
        ssid = form.get("ssid", "")
        password = form.get("password", "")
        security = form.get("security")
        if not 1 <= len(ssid.encode()) <= 32 or security not in {"open", "wpa-psk", "sae"} or len(password.encode()) > 1024:
            raise ValueError("Check the Wi-Fi network name, security type, and password.")
        return {"ssid": ssid, "security": security, "password": password if security != "open" else "",
                "hidden": form.get("hidden") == "1"}
    if action == "remote_pair":
        address = form.get("address", "").strip().upper()
        if not re.fullmatch(r"(?:[A-F0-9]{2}:){5}[A-F0-9]{2}", address):
            raise ValueError("Enter a Bluetooth address such as 00:11:22:33:44:55.")
        return {"address": address}
    return {}


def expire_commands(connection, booth_id):
    connection.execute(
        """
        UPDATE booth_admin_commands SET state = 'expired', payload = NULL
        WHERE booth_id = %s AND state IN ('queued', 'delivered') AND expires_at <= now()
        """, (booth_id,),
    )


def receive_ack(connection, booth_id, ack):
    if not isinstance(ack, dict) or ack.get("state") not in {"applied", "failed"}:
        return
    try:
        command_id = uuid.UUID(str(ack.get("id")))
    except ValueError:
        return
    items = ack.get("items")
    result = {"message": str(ack.get("message", ""))[:500], "items": items[:50] if isinstance(items, list) else []}
    connection.execute(
        """
        UPDATE booth_admin_commands SET state = %s, result = %s, payload = NULL
        WHERE booth_id = %s AND id = %s AND state = 'delivered'
        """, (ack["state"], Jsonb(result), booth_id, command_id),
    )


def register_booth_admin(app, database, authenticated_booth, is_admin, check_csrf):
    key = hashlib.sha256(("photobooth-admin-commands\0" + app.config["SECRET_KEY"]).encode()).digest()
    cipher = Fernet(base64.urlsafe_b64encode(key))

    def status(booth_id):
        row = database().execute(
            """
            SELECT booths.id, booths.name, booths.revoked_at, booth_admin_status.last_seen,
                   booth_admin_status.snapshot
            FROM booths LEFT JOIN booth_admin_status ON booth_admin_status.booth_id = booths.id
            WHERE booths.id = %s
            """, (booth_id,),
        ).fetchone()
        if not row:
            abort(404)
        return row

    def command_status(booth_id):
        connection = database()
        expire_commands(connection, booth_id)
        return connection.execute(
            "SELECT id, action, state, result FROM booth_admin_commands WHERE booth_id = %s",
            (booth_id,),
        ).fetchone()

    @app.put("/api/booth/admin")
    def booth_admin_checkin():
        if app.config["SESSION_COOKIE_SECURE"] and not request.is_secure:
            abort(403)
        request.max_content_length = 96 * 1024
        connection = database()
        with connection.transaction():
            booth_id = authenticated_booth(connection, lock=True)
            data = request.get_json()
            if not isinstance(data, dict):
                abort(400)
            snapshot = snapshot_data(data.get("snapshot"))
            connection.execute(
                """
                INSERT INTO booth_admin_status (booth_id, last_seen, snapshot) VALUES (%s, now(), %s)
                ON CONFLICT (booth_id) DO UPDATE SET last_seen = now(), snapshot = EXCLUDED.snapshot
                """, (booth_id, Jsonb(snapshot)),
            )
            receive_ack(connection, booth_id, data.get("ack"))
            expire_commands(connection, booth_id)
            response = {"command": None}
            if data.get("check_for_update") is True:
                response["available_update"] = device_release_status(connection, "booth", booth_id)["available"]
            queued = connection.execute(
                """
                UPDATE booth_admin_commands SET state = 'delivered'
                WHERE booth_id = %s AND state IN ('queued', 'delivered')
                RETURNING id, action, payload
                """, (booth_id,),
            ).fetchone()
            if not queued:
                return jsonify(response)
            try:
                payload = json.loads(cipher.decrypt(queued["payload"]))
            except InvalidToken:
                connection.execute(
                    "UPDATE booth_admin_commands SET state = 'expired', payload = NULL WHERE booth_id = %s",
                    (booth_id,),
                )
                return jsonify(response)
            response["command"] = {"id": queued["id"], "action": queued["action"], "payload": payload}
        return jsonify(response)

    @app.route("/admin/booths/<uuid:booth_id>", methods=["GET", "POST"])
    def manage_booth(booth_id):
        if not is_admin():
            abort(403)
        connection = database()
        error = None
        if request.method == "POST":
            check_csrf()
            action = request.form.get("action")
            if action not in ACTIONS:
                abort(400)
            try:
                with connection.transaction():
                    connection.execute("SELECT id FROM booths WHERE id = %s FOR UPDATE", (booth_id,))
                    booth = status(booth_id)
                    if connection_status(booth) != "Online":
                        raise ValueError("The booth is offline. Try again after its next check-in.")
                    previous = command_status(booth_id)
                    if previous and previous["state"] in {"queued", "delivered"}:
                        raise ValueError("Wait for the booth to finish the previous request.")
                    payload = action_payload(action, request.form, booth["snapshot"])
                    connection.execute(
                        """
                        INSERT INTO booth_admin_commands (booth_id, id, action, payload, state, expires_at)
                        VALUES (%s, %s, %s, %s, 'queued', now() + interval '2 minutes')
                        ON CONFLICT (booth_id) DO UPDATE SET id = EXCLUDED.id, action = EXCLUDED.action,
                            payload = EXCLUDED.payload, state = 'queued', result = NULL, expires_at = EXCLUDED.expires_at
                        """, (booth_id, uuid.uuid4(), action, cipher.encrypt(json.dumps(payload).encode())),
                    )
                return redirect(url_for("manage_booth", booth_id=booth_id), code=303)
            except ValueError as exc:
                error = str(exc)
        booth = status(booth_id)
        snapshot = booth["snapshot"] or {}
        return render_template(
            "booth-admin.html", booth=booth, connection=connection_status(booth), snapshot=snapshot,
            stats=display_stats(snapshot.get("system", {})), command=command_status(booth_id),
            settings=SETTINGS, actions=ACTIONS, controls=controls_signature(snapshot), error=error,
            updater=device_update_controls(connection, "booth").get(booth_id) if not booth["revoked_at"] else None,
        ), 409 if error else 200

    @app.get("/admin/booths/<uuid:booth_id>/status")
    def booth_admin_status(booth_id):
        if not is_admin():
            abort(403)
        booth = status(booth_id)
        snapshot = booth["snapshot"] or {}
        command = command_status(booth_id)
        connection = connection_status(booth)
        return jsonify(
            connection=connection, connection_label=translate(connection), revision=snapshot.get("revision") or "",
            controls=controls_signature(snapshot),
            last_seen=booth["last_seen"].isoformat() if booth["last_seen"] else "",
            stats=display_stats(snapshot.get("system", {})),
            command=f"{command['id']}:{command['state']}" if command else "",
        )


    @app.get("/admin/booths/status")
    def booths_admin_status():
        if not is_admin():
            abort(403)
        return jsonify({str(booth["id"]): booth for booth in booth_status_rows(database())})
