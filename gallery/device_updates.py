"""Publish signed releases and queue device-specific installations."""

import base64
import hashlib
import io
import json
import secrets
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5
from zipfile import BadZipFile, ZipFile

import click
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from flask import abort, jsonify, redirect, render_template, request, send_file, url_for

MAX_RELEASE = 16 * 1024 * 1024
KINDS = {"booth", "tv"}
STATES = {"installed", "rolled_back", "failed"}


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def read_release(bundle, signature, key):
    if not isinstance(key, rsa.RSAPublicKey) or key.key_size < 3072:
        raise ValueError("Use an RSA release key of at least 3072 bits.")
    key.verify(signature, bundle, padding.PKCS1v15(), hashes.SHA256())
    with ZipFile(io.BytesIO(bundle)) as archive:
        if archive.getinfo("release.json").file_size > 1024:
            raise ValueError("Release metadata is too large.")
        release = json.loads(archive.read("release.json"))
    if (not isinstance(release, dict) or release.get("kind") not in KINDS
            or type(release.get("version")) is not int or not 1 <= release["version"] < 2**31
            or not isinstance(release.get("revision"), str) or len(release["revision"]) != 40
            or any(character not in "0123456789abcdef" for character in release["revision"])):
        raise ValueError("Invalid release metadata.")
    return release


def store_release(connection, release, bundle, signature, *, released_at=None, release_url=None):
    return connection.execute(
        """INSERT INTO device_releases (kind, version, revision, bundle, signature, released_at, release_url)
           VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING version""",
        (release["kind"], release["version"], release["revision"], bundle, signature, released_at, release_url),
    ).fetchone() is not None


def used_device_releases(connection):
    rows = connection.execute(
        """WITH active_agents AS (
               SELECT a.id, a.kind, a.installed_version FROM device_update_agents a
               LEFT JOIN booths b ON b.id = a.booth_id
               LEFT JOIN tv_displays t ON t.id = a.tv_id
               WHERE a.revoked_at IS NULL AND b.revoked_at IS NULL AND t.revoked_at IS NULL
           )
           SELECT kind, installed_version AS version FROM active_agents WHERE installed_version > 0
           UNION
           SELECT j.kind, j.version FROM device_update_jobs j
           JOIN active_agents a ON a.id = j.agent_id WHERE j.state IN ('queued', 'delivered')""",
    )
    return {(row["kind"], row["version"]) for row in rows}


def register_device_updates(app, database, is_admin, is_owner, check_csrf, audit_action):
    @app.cli.command("publish-device-release")
    @click.argument("bundle", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.argument("signature", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.option("--public-key", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path))
    def publish(bundle, signature, public_key):
        if bundle.stat().st_size > MAX_RELEASE or signature.stat().st_size > 1024:
            raise click.ClickException("Release or signature is too large.")
        content, signed = bundle.read_bytes(), signature.read_bytes()
        try:
            release = read_release(content, signed, serialization.load_pem_public_key(public_key.read_bytes()))
        except (InvalidSignature, BadZipFile, KeyError, TypeError, ValueError) as exc:
            raise click.ClickException("Invalid device release or signature.") from exc
        if not store_release(database(), release, content, signed):
            raise click.ClickException("That release version has already been published.")
        click.echo(f"Published {release['kind']} release {release['version']} ({release['revision']}).")

    @app.get("/admin/device-updates")
    def device_updates():
        if not is_admin():
            abort(403)
        connection = database()
        devices = connection.execute(
            """SELECT d.*, COALESCE(b.name, t.name) AS name, j.version AS requested_version,
                      j.state AS job_state, j.detail
               FROM device_update_agents d
               LEFT JOIN booths b ON b.id = d.booth_id
               LEFT JOIN tv_displays t ON t.id = d.tv_id
               LEFT JOIN LATERAL (
                 SELECT version, state, detail FROM device_update_jobs WHERE agent_id = d.id
                 ORDER BY created_at DESC LIMIT 1
               ) j ON TRUE
               WHERE d.revoked_at IS NULL AND (b.id IS NULL OR b.revoked_at IS NULL)
                 AND (t.id IS NULL OR t.revoked_at IS NULL)
               ORDER BY d.kind, name""",
        ).fetchall()
        releases = connection.execute(
            """SELECT kind, version, revision, released_at, release_url FROM device_releases
               WHERE deleted_at IS NULL ORDER BY version DESC, kind""",
        ).fetchall()
        targets = {
            "booth": connection.execute("SELECT id, name FROM booths WHERE revoked_at IS NULL ORDER BY name").fetchall(),
            "tv": connection.execute("SELECT id, name FROM tv_displays WHERE revoked_at IS NULL ORDER BY name").fetchall(),
        } if is_owner() else {}
        return render_template(
            "device-updates.html", devices=devices, releases=releases, targets=targets,
            used_releases=used_device_releases(connection),
        )

    @app.route("/admin/device-updates/releases/<kind>/<int:version>/delete", methods=["GET", "POST"])
    def delete_device_release(kind, version):
        if not is_admin():
            abort(403)
        if kind not in KINDS or not 1 <= version < 2**31:
            abort(404)
        deleting = request.method == "POST"
        if deleting:
            check_csrf()
            if request.form.get("confirm") != "1":
                abort(400)
        connection = database()
        with connection.transaction():
            # The queue takes a shared lock on this same row before creating a job.
            release = connection.execute(
                """SELECT kind, version, revision FROM device_releases
                   WHERE kind = %s AND version = %s AND deleted_at IS NULL"""
                + (" FOR UPDATE" if deleting else ""),
                (kind, version),
            ).fetchone()
            if not release:
                abort(404)
            in_use = (kind, version) in used_device_releases(connection)
            if deleting and not in_use:
                connection.execute(
                    """UPDATE device_releases SET deleted_at = now(), bundle = NULL, signature = NULL
                       WHERE kind = %s AND version = %s""",
                    (kind, version),
                )
                resource = uuid5(NAMESPACE_URL, f"urn:photobooth:device-release:{kind}:{version}")
                audit_action(connection, resource, "device_release_deleted",
                             detail=f"{kind} release {version} ({release['revision']})")
        if deleting and not in_use:
            return redirect(url_for("device_updates"), 303)
        return render_template("device-release-delete.html", release=release, in_use=in_use), 409 if in_use else 200

    @app.post("/admin/device-updates/enroll/<kind>")
    def enroll_update_device(kind):
        if not is_owner():
            abort(403)
        check_csrf()
        target = request.form.get("target", "", type=str)
        try:
            target = UUID(target)
        except ValueError:
            abort(400)
        connection = database()
        token = secrets.token_urlsafe(32)
        with connection.transaction():
            if kind == "booth":
                table, field = "booths", "booth_id"
            elif kind == "tv":
                table, field = "tv_displays", "tv_id"
            else:
                abort(404)
            target_row = connection.execute(
                f"SELECT name FROM {table} WHERE id = %s AND revoked_at IS NULL FOR UPDATE", (target,),
            ).fetchone()
            if not target_row:
                abort(404)
            connection.execute(
                f"UPDATE device_update_agents SET revoked_at = now() WHERE {field} = %s AND revoked_at IS NULL",
                (target,),
            )
            agent = connection.execute(
                f"INSERT INTO device_update_agents (kind, {field}, token_hash) VALUES (%s, %s, %s) RETURNING id",
                (kind, target, token_hash(token)),
            ).fetchone()
            audit_action(connection, agent["id"], "device_update_enrolled", detail=f"{kind} {target}")
        return render_template("device-update-credential.html", token=token, name=target_row["name"])

    @app.post("/admin/device-updates/<uuid:agent_id>")
    def manage_device_update(agent_id):
        if not is_admin():
            abort(403)
        check_csrf()
        connection = database()
        with connection.transaction():
            agent = connection.execute(
                "SELECT * FROM device_update_agents WHERE id = %s AND revoked_at IS NULL FOR UPDATE", (agent_id,),
            ).fetchone()
            if not agent:
                abort(404)
            if request.form.get("action") == "revoke":
                if not is_owner():
                    abort(403)
                connection.execute("UPDATE device_update_agents SET revoked_at = now() WHERE id = %s", (agent_id,))
                audit_action(connection, agent_id, "device_update_revoked")
            else:
                version = request.form.get("version", type=int)
                if (version is None or not 1 <= version < 2**31 or version <= agent["highest_version"]
                        or not connection.execute(
                            """SELECT 1 FROM device_releases
                               WHERE kind = %s AND version = %s AND deleted_at IS NULL FOR SHARE""",
                            (agent["kind"], version),
                        ).fetchone()):
                    abort(400)
                job = connection.execute(
                    """INSERT INTO device_update_jobs (agent_id, kind, version)
                       VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING id""",
                    (agent_id, agent["kind"], version),
                ).fetchone()
                if not job:
                    abort(409)
                audit_action(connection, job["id"], "device_update_queued", detail=f"Release {version} for {agent_id}")
        return redirect(url_for("device_updates"), 303)

    def authenticate(connection):
        if app.config["SESSION_COOKIE_SECURE"] and not request.is_secure:
            abort(403)
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if len(token) != 43 or not request.headers.get("Authorization", "").startswith("Bearer "):
            abort(401)
        agent = connection.execute(
            """SELECT d.* FROM device_update_agents d
               LEFT JOIN booths b ON b.id = d.booth_id LEFT JOIN tv_displays t ON t.id = d.tv_id
               WHERE d.token_hash = %s AND d.revoked_at IS NULL
                 AND (b.id IS NULL OR b.revoked_at IS NULL) AND (t.id IS NULL OR t.revoked_at IS NULL)
               FOR UPDATE OF d""",
            (token_hash(token),),
        ).fetchone()
        if not agent:
            abort(401)
        return agent

    @app.post("/api/device-updates")
    def device_update_checkin():
        request.max_content_length = 2048
        data = request.get_json()
        if not isinstance(data, dict):
            abort(400)
        version, highest = data.get("installed"), data.get("highest")
        if type(version) is not int or type(highest) is not int or not 0 <= version <= highest < 2**31:
            abort(400)
        connection = database()
        with connection.transaction():
            agent = authenticate(connection)
            connection.execute(
                """UPDATE device_update_agents SET last_seen = now(), installed_version = %s,
                   highest_version = GREATEST(highest_version, %s) WHERE id = %s""",
                (version, highest, agent["id"]),
            )
            job = connection.execute(
                """SELECT id, version, state FROM device_update_jobs
                   WHERE agent_id = %s AND state IN ('queued', 'delivered')""",
                (agent["id"],),
            ).fetchone()
            if not job:
                return jsonify(job=None)
            outcome = data.get("result")
            if isinstance(outcome, dict) and outcome.get("id") == str(job["id"]):
                state, detail = outcome.get("state"), outcome.get("detail")
                if isinstance(state, str) and state in STATES and isinstance(detail, str) and len(detail) <= 200:
                    connection.execute(
                        "UPDATE device_update_jobs SET state = %s, detail = %s WHERE id = %s",
                        (state, detail, job["id"]),
                    )
                    return jsonify(job=None)
            connection.execute("UPDATE device_update_jobs SET state = 'delivered' WHERE id = %s", (job["id"],))
            return jsonify(job={"id": str(job["id"]), "version": job["version"]})

    @app.get("/api/device-updates/<uuid:job_id>/bundle")
    def device_update_bundle(job_id):
        connection = database()
        with connection.transaction():
            agent = authenticate(connection)
            release = connection.execute(
                """SELECT r.bundle, r.signature FROM device_update_jobs j JOIN device_releases r
                   ON (r.kind, r.version) = (j.kind, j.version)
                   WHERE j.id = %s AND j.agent_id = %s AND j.state = 'delivered'
                     AND r.deleted_at IS NULL""",
                (job_id, agent["id"]),
            ).fetchone()
        if not release:
            abort(404)
        response = send_file(io.BytesIO(release["bundle"]), mimetype="application/zip", conditional=False)
        response.headers["X-Release-Signature"] = base64.b64encode(release["signature"]).decode("ascii")
        return response
