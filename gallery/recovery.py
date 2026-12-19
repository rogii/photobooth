# Copyright (C) 2026 Jonas Brehmer

"""Close upload destinations and route explicit booth capture snapshots."""

import uuid

from flask import abort, jsonify, redirect, render_template, request, url_for
from psycopg.types.json import Jsonb

MAX_MANIFEST = 20_000
MAX_OPERATION = 5000


def parse_uuid(value):
    try:
        return uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        abort(400)


def capture_route(connection, booth_id, source_id, upload_key):
    return connection.execute(
        """
        SELECT operation.destination_event_id, operation.id FROM recovery_routes AS route
        JOIN recovery_operations AS operation ON operation.id = route.operation_id
        WHERE route.booth_id = %s AND route.booth_session_id = %s AND route.upload_key = %s
        """, (booth_id, source_id, upload_key),
    ).fetchone()


def confirm_route(connection, operation_id, booth_id, source_id, keys, name, surface, actor_id=None):
    if not keys or len(keys) > MAX_OPERATION or not 1 <= len(name) <= 200 or "\x00" in name:
        abort(400)
    # Serialize retries even if the operation ID is submitted with a different source.
    connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 41481))", (str(operation_id),))
    existing = connection.execute(
        """
        SELECT operation.*, event.name FROM recovery_operations AS operation JOIN events AS event
            ON event.id = operation.destination_event_id WHERE operation.id = %s
        """, (operation_id,),
    ).fetchone()
    if existing:
        if existing["booth_id"] != booth_id or existing["booth_session_id"] != source_id:
            abort(409)
        previous_keys = connection.execute(
            "SELECT upload_key FROM recovery_routes WHERE operation_id = %s", (operation_id,),
        ).fetchall()
        if {row["upload_key"] for row in previous_keys} != keys:
            abort(409)
        return {"destination": existing["name"], "event_id": existing["destination_event_id"]}
    source = connection.execute(
        """
        SELECT event.id, event.uploads_closed_at, event.purge_booth_sessions FROM event_booths AS binding
        JOIN events AS event ON event.id = binding.event_id
        WHERE binding.booth_id = %s AND binding.booth_session_id = %s FOR UPDATE OF event
        """, (booth_id, source_id),
    ).fetchone()
    if not source or not source["uploads_closed_at"]:
        return {"error": "source_open"}
    if source["purge_booth_sessions"]:
        return {"error": "source_purged"}
    conflicts = connection.execute(
        """
        SELECT route.upload_key, event.name FROM recovery_routes AS route
        JOIN recovery_operations AS operation ON operation.id = route.operation_id
        JOIN events AS event ON event.id = operation.destination_event_id
        WHERE route.booth_id = %s AND route.booth_session_id = %s AND route.upload_key = ANY(%s)
        UNION ALL
        SELECT photo.upload_key, event.name FROM photos AS photo JOIN events AS event ON event.id = photo.event_id
        WHERE photo.booth_id = %s AND photo.origin_booth_session_id = %s AND photo.upload_key = ANY(%s)
        """, (booth_id, source_id, list(keys), booth_id, source_id, list(keys)),
    ).fetchall()
    if conflicts:
        destinations = {str(row["upload_key"]): row["name"] for row in conflicts}
        return {"error": "overlap", "destinations": destinations}
    destination = uuid.uuid4()
    connection.execute("INSERT INTO events (id, name) VALUES (%s, %s)", (destination, name))
    connection.execute(
        """
        INSERT INTO recovery_operations
            (id, booth_id, booth_session_id, source_event_id, destination_event_id, actor_id, surface)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """, (operation_id, booth_id, source_id, source["id"], destination, actor_id, surface),
    )
    connection.execute(
        """
        INSERT INTO recovery_routes (booth_id, booth_session_id, upload_key, operation_id)
        SELECT %s, %s, key, %s FROM unnest(%s::uuid[]) AS items(key)
        """, (booth_id, source_id, operation_id, list(keys)),
    )
    return {"destination": name, "event_id": destination}


def operation_reports(connection, *, event_id=None, booth_id=None):
    return connection.execute(
        """
        SELECT operation.id, operation.surface, operation.created_at, event.id AS destination_id,
            event.name AS destination, booth.name AS booth_name, actor.username AS actor, count(*) AS total,
            count(*) FILTER (WHERE route.completed_at IS NOT NULL OR photo.purged_at IS NOT NULL) AS completed,
            count(*) FILTER (WHERE route.failed_at IS NOT NULL AND route.completed_at IS NULL
                AND photo.purged_at IS NULL) AS failed
        FROM recovery_operations AS operation JOIN events AS event ON event.id = operation.destination_event_id
        JOIN booths AS booth ON booth.id = operation.booth_id
        LEFT JOIN gallery_accounts AS actor ON actor.id = operation.actor_id
        JOIN recovery_routes AS route ON route.operation_id = operation.id
        LEFT JOIN photos AS photo ON photo.booth_id = route.booth_id
            AND photo.origin_booth_session_id = route.booth_session_id AND photo.upload_key = route.upload_key
        WHERE (%s::uuid IS NULL OR operation.source_event_id = %s)
            AND (%s::uuid IS NULL OR operation.booth_id = %s)
        GROUP BY operation.id, event.id, booth.id, actor.id ORDER BY operation.created_at DESC LIMIT 100
        """, (event_id, event_id, booth_id, booth_id),
    ).fetchall()


def report_manifest(connection, booth_id, captures, session_id):
    if not isinstance(captures, list) or len(captures) > MAX_MANIFEST:
        abort(400)
    manifest = {}
    for item in captures:
        if not isinstance(item, dict):
            abort(400)
        source_id = session_id(item.get("session_id"))
        upload_key = str(parse_uuid(item.get("key")))
        filename = item.get("filename")
        if not isinstance(filename, str) or not 1 <= len(filename) <= 250 or "\x00" in filename:
            abort(400)
        manifest.setdefault(source_id, {})[upload_key] = filename
    connection.execute(
        """
        INSERT INTO recovery_manifests (booth_id, captures) VALUES (%s, %s)
        ON CONFLICT (booth_id) DO UPDATE SET captures = EXCLUDED.captures, reported_at = now()
        """, (booth_id, Jsonb(manifest)),
    )
    rows = connection.execute(
        """
        SELECT src.session_id, item.upload_key, origin.uploads_closed_at IS NOT NULL AS closed,
            photo.id IS NOT NULL AS accepted, destination.name AS destination,
            destination.uploads_closed_at IS NOT NULL AS destination_closed,
            route.failed_at IS NOT NULL AND route.completed_at IS NULL AS failed
        FROM jsonb_each(%s::jsonb) AS src(session_id, items)
        CROSS JOIN LATERAL jsonb_object_keys(src.items) AS item(upload_key)
        LEFT JOIN event_booths AS binding ON binding.booth_id = %s AND binding.booth_session_id = src.session_id
        LEFT JOIN events AS origin ON origin.id = binding.event_id
        LEFT JOIN photos AS photo ON photo.booth_id = binding.booth_id
            AND photo.origin_booth_session_id = src.session_id AND photo.upload_key = item.upload_key::uuid
        LEFT JOIN recovery_routes AS route ON route.booth_id = binding.booth_id
            AND route.booth_session_id = src.session_id AND route.upload_key = item.upload_key::uuid
        LEFT JOIN recovery_operations AS operation ON operation.id = route.operation_id
        LEFT JOIN events AS destination ON destination.id = operation.destination_event_id
        """, (Jsonb(manifest), booth_id),
    ).fetchall()
    closed = connection.execute(
        """
        SELECT binding.booth_session_id FROM event_booths AS binding JOIN events AS event ON event.id = binding.event_id
        WHERE binding.booth_id = %s AND event.uploads_closed_at IS NOT NULL
        """, (booth_id,),
    ).fetchall()
    held, ready, destinations, failed = {}, {}, {}, {}
    for row in rows:
        source_id, key = row["session_id"], row["upload_key"]
        if row["accepted"] or (row["destination"] and not row["destination_closed"]):
            ready.setdefault(source_id, []).append(key)
        elif row["closed"] or row["destination_closed"]:
            held.setdefault(source_id, []).append(key)
        if row["destination"]:
            destinations.setdefault(source_id, {})[key] = row["destination"]
        if row["failed"]:
            failed.setdefault(source_id, []).append(key)
    return {"held": held, "ready": ready, "closed": [row["booth_session_id"] for row in closed],
            "destinations": destinations, "failed": failed, "operations": operation_reports(connection, booth_id=booth_id)}


def register_recovery(app, database, authenticated_booth, session_id, can_manage_event, is_admin, check_csrf,
                      current_account, audit_action):
    @app.put("/api/booth/recovery")
    def recovery_manifest():
        payload = request.get_json()
        if not isinstance(payload, dict):
            abort(400)
        connection = database()
        with connection.transaction():
            return jsonify(report_manifest(connection, authenticated_booth(connection), payload.get("captures"), session_id))

    @app.put("/api/booth/recovery/operations/<uuid:operation_id>")
    def booth_recovery(operation_id):
        payload = request.get_json()
        if not isinstance(payload, dict) or payload.get("surface") not in ("local", "remote"):
            abort(400)
        raw_keys = payload.get("keys")
        if not isinstance(raw_keys, list) or len(raw_keys) > MAX_OPERATION:
            abort(400)
        name = payload.get("name")
        if not isinstance(name, str):
            abort(400)
        connection = database()
        with connection.transaction():
            result = confirm_route(connection, operation_id, authenticated_booth(connection),
                                   session_id(payload.get("session_id")), {parse_uuid(item) for item in raw_keys},
                                   name.strip(), payload["surface"])
        return jsonify(result), 409 if "error" in result else 200

    @app.put("/api/booth/recovery/<source_id>/captures/<uuid:upload_key>")
    def finish_recovery_capture(source_id, upload_key):
        payload = request.get_json()
        if not isinstance(payload, dict) or payload.get("state") not in ("complete", "failed"):
            abort(400)
        connection = database()
        booth_id = authenticated_booth(connection)
        result = connection.execute(
            """
            UPDATE recovery_routes AS route SET
                completed_at = CASE WHEN %s THEN COALESCE(completed_at, now()) ELSE completed_at END,
                failed_at = CASE WHEN %s OR completed_at IS NOT NULL THEN NULL ELSE now() END
            WHERE route.booth_id = %s AND route.booth_session_id = %s AND route.upload_key = %s
            AND (NOT %s OR EXISTS (
                SELECT 1 FROM photos AS photo JOIN recovery_operations AS operation ON operation.id = route.operation_id
                WHERE photo.event_id = operation.destination_event_id AND photo.booth_id = route.booth_id
                    AND photo.origin_booth_session_id = route.booth_session_id AND photo.upload_key = route.upload_key
            ))
            """, (payload["state"] == "complete", payload["state"] == "complete", booth_id,
                  session_id(source_id), upload_key, payload["state"] == "complete"),
        )
        if not result.rowcount:
            abort(404)
        return jsonify(saved=True)

    @app.route("/admin/events/<uuid:event_id>/recovery", methods=["GET", "POST"])
    def recover_event(event_id):
        if not can_manage_event(event_id):
            abort(403)
        connection = database()
        event = connection.execute("SELECT * FROM events WHERE id = %s AND deleted_at IS NULL", (event_id,)).fetchone()
        if not event:
            abort(404)
        if event["is_historical"]:
            abort(409, description="Historical events are permanently closed to booth uploads.")
        error = None
        destinations = []
        if request.method == "POST":
            check_csrf()
            action = request.form.get("action")
            if action in {"close", "reopen"}:
                if action == "close" and request.form.get("confirm") != "1":
                    abort(400)
                reason = request.form.get("reason", "").strip()
                if len(reason) > 500 or "\x00" in reason:
                    abort(400)
                with connection.transaction():
                    changed = connection.execute(
                        """
                        UPDATE events SET uploads_closed_at = CASE WHEN %s THEN now() END,
                            upload_closure_reason = %s
                        WHERE id = %s AND deleted_at IS NULL AND (uploads_closed_at IS NOT NULL) <> %s
                        """, (action == "close", reason if action == "close" else None, event_id, action == "close"),
                    )
                    if changed.rowcount:
                        audit_action(connection, event_id, "Event uploads closed" if action == "close" else "Event uploads reopened",
                                     detail=reason or None)
                return redirect(url_for("recover_event", event_id=event_id), code=303)
            if action != "reassign" or not is_admin():
                abort(403)
            booth_id = parse_uuid(request.form.get("booth_id"))
            source_id = session_id(request.form.get("session_id"))
            keys = {parse_uuid(item) for item in request.form.getlist("key")}
            operation_id = parse_uuid(request.form.get("operation_id"))
            with connection.transaction():
                binding = connection.execute(
                    """
                    SELECT manifest.captures FROM event_booths AS binding
                    LEFT JOIN recovery_manifests AS manifest ON manifest.booth_id = binding.booth_id
                    WHERE binding.event_id = %s AND binding.booth_id = %s AND binding.booth_session_id = %s
                    """, (event_id, booth_id, source_id),
                ).fetchone()
                reported = (binding["captures"] or {}).get(source_id, {}) if binding else {}
                if not keys or not {str(key) for key in keys} <= reported.keys():
                    # Previously accepted operations remain idempotent after the booth reports new data.
                    if not connection.execute(
                        "SELECT 1 FROM recovery_operations WHERE id = %s AND source_event_id = %s", (operation_id, event_id),
                    ).fetchone():
                        abort(409, description="The booth queue changed. Review the remaining captures.")
                result = confirm_route(connection, operation_id, booth_id, source_id, keys,
                                       request.form.get("name", "").strip(), "gallery", current_account()["id"])
                if "error" not in result:
                    return redirect(url_for("recover_event", event_id=event_id), code=303)
                if result["error"] == "source_purged":
                    abort(409, description="This Gallery session was deleted and its booth copies are queued for purge.")
                error = "The event reopened. Queued uploads can continue." if result["error"] == "source_open" else (
                    "Some captures already have a destination. Review the remaining captures."
                )
                destinations = sorted(set(result.get("destinations", {}).values()))
        queues = connection.execute(
            """
            SELECT booth.id, booth.name, binding.booth_session_id, manifest.reported_at,
                COALESCE(status.last_seen > now() - interval '30 seconds', false) AS online,
                manifest.captures -> binding.booth_session_id AS entries
            FROM event_booths AS binding JOIN booths AS booth ON booth.id = binding.booth_id
            LEFT JOIN recovery_manifests AS manifest ON manifest.booth_id = booth.id
            LEFT JOIN booth_admin_status AS status ON status.booth_id = booth.id
            WHERE binding.event_id = %s ORDER BY booth.name
            """, (event_id,),
        ).fetchall()
        for queue in queues:
            resolved = connection.execute(
                """
                SELECT upload_key FROM photos WHERE booth_id = %s AND origin_booth_session_id = %s
                UNION SELECT upload_key FROM recovery_routes WHERE booth_id = %s AND booth_session_id = %s
                """, (queue["id"], queue["booth_session_id"], queue["id"], queue["booth_session_id"]),
            ).fetchall()
            resolved_keys = {str(row["upload_key"]) for row in resolved}
            queue["entries"] = {key: name for key, name in (queue["entries"] or {}).items()
                                if key not in resolved_keys}
            queue["pending_count"] = len(queue["entries"])
            queue["entries"] = dict(list(queue["entries"].items())[:MAX_OPERATION])
            queue["operation_id"] = uuid.uuid4()
        operations = operation_reports(connection, event_id=event_id) if is_admin() else []
        return render_template("recovery.html", event=event, queues=queues, operations=operations,
                               error=error, destinations=destinations), 409 if error else 200
