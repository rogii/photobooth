# Copyright (C) 2026 Jonas Brehmer

"""Publish signed releases and queue device-specific installations."""

import base64
import hashlib
import io
import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
from zipfile import BadZipFile, ZipFile

import click
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from flask import abort, jsonify, redirect, render_template, request, send_file, url_for

from release_labels import valid_release_label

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
            or ("semver" in release and not valid_release_label(release["semver"]))
            or not isinstance(release.get("revision"), str) or len(release["revision"]) != 40
            or any(character not in "0123456789abcdef" for character in release["revision"])):
        raise ValueError("Invalid release metadata.")
    return release


def store_release(connection, release, bundle, signature, *, released_at=None, release_url=None):
    return connection.execute(
        """INSERT INTO device_releases (kind, version, semver, revision, bundle, signature, released_at, release_url)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING version""",
        (release["kind"], release["version"], release.get("semver"), release["revision"], bundle, signature,
         released_at, release_url),
    ).fetchone() is not None


def release_usage(connection):
    rows = connection.execute(
        """WITH active_agents AS (
               SELECT a.id, a.kind, a.installed_version FROM device_update_agents a
               LEFT JOIN booths b ON b.id = a.booth_id
               LEFT JOIN tv_displays t ON t.id = a.tv_id
               WHERE a.revoked_at IS NULL AND b.revoked_at IS NULL AND t.revoked_at IS NULL
           ), usage_rows AS (
               SELECT kind, installed_version AS version, true AS installed FROM active_agents
               WHERE installed_version > 0
               UNION ALL
               SELECT j.kind, j.version, false AS installed FROM device_update_jobs j
               JOIN active_agents a ON a.id = j.agent_id WHERE j.state IN ('queued', 'delivered')
           )
           SELECT kind, version, count(*) FILTER (WHERE installed) AS clients
           FROM usage_rows GROUP BY kind, version""",
    )
    return {(row["kind"], row["version"]): row["clients"] for row in rows}


def device_update_controls(connection, kind):
    agents = connection.execute(
        """SELECT a.id, COALESCE(a.booth_id, a.tv_id) AS device_id, a.installed_version,
                  installed.semver AS installed_semver, a.highest_version, a.last_seen,
                  j.version AS requested_version, requested.semver AS requested_semver,
                  j.state AS job_state, j.detail
           FROM device_update_agents a
           LEFT JOIN device_releases installed ON (installed.kind, installed.version) = (a.kind, a.installed_version)
           LEFT JOIN LATERAL (
               SELECT version, state, detail FROM device_update_jobs WHERE agent_id = a.id
               ORDER BY created_at DESC LIMIT 1
           ) j ON TRUE
           LEFT JOIN device_releases requested ON (requested.kind, requested.version) = (a.kind, j.version)
           WHERE a.kind = %s AND a.revoked_at IS NULL""", (kind,),
    ).fetchall()
    if not agents:
        return {}
    releases = connection.execute(
        """SELECT version, semver, revision FROM device_releases
           WHERE kind = %s AND deleted_at IS NULL ORDER BY version DESC""", (kind,),
    ).fetchall()
    for agent in agents:
        agent["available"] = [release for release in releases if release["version"] > agent["highest_version"]]
    return {agent["device_id"]: agent for agent in agents}


def device_release_status(connection, kind, device_id):
    column = "booth_id" if kind == "booth" else "tv_id"
    row = connection.execute(
        f"""SELECT COALESCE(installed.semver, NULLIF(a.installed_version, 0)::text) AS installed,
                   newer.version AS sequence, COALESCE(newer.semver, newer.version::text) AS label
            FROM device_update_agents a
            LEFT JOIN device_releases installed ON (installed.kind, installed.version) = (a.kind, a.installed_version)
            LEFT JOIN LATERAL (
                SELECT version, semver FROM device_releases
                WHERE kind = a.kind AND deleted_at IS NULL AND version > GREATEST(a.installed_version, a.highest_version)
                ORDER BY version DESC LIMIT 1
            ) newer ON TRUE
            WHERE a.{column} = %s AND a.kind = %s AND a.revoked_at IS NULL""", (device_id, kind),
    ).fetchone()
    return {
        "installed": row["installed"] if row else None,
        "available": {"sequence": row["sequence"], "label": row["label"]} if row and row["sequence"] else None,
    }


def register_device_updates(app, database, authenticated_booth, authenticated_tv, is_admin, check_csrf, audit_action):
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
        label = release.get("semver") or release["version"]
        click.echo(f"Published {release['kind']} release {label} ({release['revision']}).")

    @app.get("/admin/device-updates")
    def device_updates():
        if not is_admin():
            abort(403)
        connection = database()
        releases = connection.execute(
            """SELECT kind, version, semver, revision, released_at, release_url FROM device_releases
               WHERE deleted_at IS NULL ORDER BY version DESC, kind""",
        ).fetchall()
        return render_template("device-updates.html", releases=releases, usage=release_usage(connection))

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
                """SELECT kind, version, semver, revision FROM device_releases
                   WHERE kind = %s AND version = %s AND deleted_at IS NULL"""
                + (" FOR UPDATE" if deleting else ""),
                (kind, version),
            ).fetchone()
            if not release:
                abort(404)
            in_use = (kind, version) in release_usage(connection)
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

    @app.post("/admin/device-updates/<uuid:agent_id>")
    def manage_device_update(agent_id):
        if not is_admin():
            abort(403)
        check_csrf()
        connection = database()
        with connection.transaction():
            agent = connection.execute(
                """SELECT d.* FROM device_update_agents d
                   LEFT JOIN booths b ON b.id = d.booth_id LEFT JOIN tv_displays t ON t.id = d.tv_id
                   WHERE d.id = %s AND d.revoked_at IS NULL AND b.revoked_at IS NULL AND t.revoked_at IS NULL
                   FOR UPDATE OF d""", (agent_id,),
            ).fetchone()
            if not agent:
                abort(404)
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
        if agent["kind"] == "booth":
            return redirect(url_for("manage_booth", booth_id=agent["booth_id"], _anchor="software-updates"), 303)
        return redirect(url_for("admin_tvs", _anchor=f"tv-{agent['tv_id']}"), 303)

    def authenticate(connection, *, register=False):
        if app.config["SESSION_COOKIE_SECURE"] and not request.is_secure:
            abort(403)
        kind = request.headers.get("X-Photobooth-Device")
        if kind == "booth":
            target = authenticated_booth(connection, lock=True)
            column = "booth_id"
        elif kind == "tv":
            target = authenticated_tv(connection)
            column = "tv_id"
        elif kind is None:
            # Previously installed updaters keep their existing credentials.
            header = request.headers.get("Authorization", "")
            token = header.removeprefix("Bearer ")
            if len(token) != 43 or not header.startswith("Bearer "):
                abort(401)
            agent = connection.execute(
                """SELECT d.* FROM device_update_agents d
                   LEFT JOIN booths b ON b.id = d.booth_id LEFT JOIN tv_displays t ON t.id = d.tv_id
                   WHERE d.token_hash = %s AND d.revoked_at IS NULL AND b.revoked_at IS NULL AND t.revoked_at IS NULL
                   FOR UPDATE OF d""", (token_hash(token),),
            ).fetchone()
            if not agent:
                abort(401)
            return agent
        else:
            abort(401)

        if register:
            connection.execute(
                f"""INSERT INTO device_update_agents (kind, {column}) VALUES (%s, %s)
                    ON CONFLICT ({column}) WHERE revoked_at IS NULL DO NOTHING""", (kind, target),
            )
        agent = connection.execute(
            f"""SELECT * FROM device_update_agents WHERE {column} = %s AND revoked_at IS NULL
                FOR UPDATE""", (target,),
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
        request_latest = data.get("request_latest", False)
        if type(request_latest) is not bool:
            abort(400)
        connection = database()
        with connection.transaction():
            agent = authenticate(connection, register=True)
            if request_latest and agent["kind"] != "booth":
                abort(403)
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
            outcome = data.get("result")
            if job and isinstance(outcome, dict) and outcome.get("id") == str(job["id"]):
                state, detail = outcome.get("state"), outcome.get("detail")
                if isinstance(state, str) and state in STATES and isinstance(detail, str) and len(detail) <= 200:
                    connection.execute(
                        "UPDATE device_update_jobs SET state = %s, detail = %s WHERE id = %s",
                        (state, detail, job["id"]),
                    )
                    job = None
            if not job and request_latest:
                # The authenticated booth can request its own latest eligible release.
                # Share-lock the release against deletion and keep an existing job ahead of this request.
                job = connection.execute(
                    """WITH latest AS (
                           SELECT version FROM device_releases
                           WHERE kind = 'booth' AND deleted_at IS NULL AND version > %s
                           ORDER BY version DESC LIMIT 1 FOR SHARE
                       )
                       INSERT INTO device_update_jobs (agent_id, kind, version)
                       SELECT %s, 'booth', version FROM latest RETURNING id, version""",
                    (max(highest, agent["highest_version"]), agent["id"]),
                ).fetchone()
                if not job:
                    return jsonify(job=None, up_to_date=True)
            if not job:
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
