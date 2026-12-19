# Copyright (C) 2026 Jonas Brehmer

"""Account management, invitations and personal password changes."""

import secrets
import uuid

from flask import abort, redirect, render_template, request, url_for
from werkzeug.security import generate_password_hash

from owner_auth import (
    authenticated_account, record_account_action, revoke_account_access, session_digest, username_key,
)

ASSIGNABLE_ROLES = {"admin": "Admin", "coordinator": "Event coordinator", "user": "User"}
SCOPED_ROLES = {"coordinator", "user"}


def account_event_ids(connection, account_id):
    return [row["event_id"] for row in connection.execute(
        "SELECT event_id FROM gallery_account_events WHERE account_id = %s", (account_id,),
    )]


def save_event_access(connection, account_id, *, allow_assignments):
    connection.execute("DELETE FROM gallery_account_events WHERE account_id = %s", (account_id,))
    if allow_assignments:
        try:
            ids = {uuid.UUID(value) for value in request.form.getlist("event_id")}
        except ValueError:
            abort(400)
        saved = connection.execute(
            """
            INSERT INTO gallery_account_events (account_id, event_id)
            SELECT %s, id FROM events WHERE deleted_at IS NULL AND id = ANY(%s)
            """, (account_id, list(ids)),
        )
        if saved.rowcount != len(ids):
            abort(400)


def issue_link(connection, account_id):
    token = secrets.token_urlsafe(32)
    connection.execute(
        """
        INSERT INTO gallery_account_links (token_hash, account_id, expires_at)
        VALUES (%s, %s, now() + interval '1 hour')
        """, (session_digest(token), account_id),
    )
    return f"{url_for('accept_account', _external=True)}#{token}"


def new_password():
    password = request.form.get("new_password", "")
    if 8 <= len(password) <= 256 and password == request.form.get("confirm_password"):
        return password
    return None


def register_account_admin(app, database, current_account, is_owner, check_csrf, login_allowed):
    def password_editor(setup, *, token=None, error=None):
        return render_template("account-password.html", setup=setup, token=token, error=error), 400 if error else 200

    def require_owner_password(connection):
        account = current_account()
        verified = authenticated_account(connection, account["username"], request.form.get("password", ""), lock=True)
        if not verified or verified["role"] != "owner":
            abort(403, description="Incorrect username or password.")
        return verified["id"]

    def limit_reauthentication():
        if not login_allowed(f"reauthenticate:{current_account()['id']}:{request.remote_addr}"):
            abort(429, description="Too many attempts. Try again later.")

    def account_editor(target=None):
        events = database().execute(
            "SELECT id, name, event_date FROM events WHERE deleted_at IS NULL ORDER BY event_date DESC, created_at DESC, id DESC",
        ).fetchall()
        return render_template(
            "account-editor.html", target=target, roles=ASSIGNABLE_ROLES, events=events,
            assigned=account_event_ids(database(), target["id"]) if target else (),
        )

    @app.get("/admin/users")
    def manage_accounts():
        if not is_owner():
            abort(403)
        connection = database()
        accounts = connection.execute(
            """
            SELECT id, username, role, enabled, password_hash IS NULL AS needs_password
            FROM gallery_accounts WHERE role <> 'owner' ORDER BY username_key
            """,
        ).fetchall()
        audit = connection.execute(
            """
            SELECT audit.action, audit.detail, audit.created_at, actor.username AS actor,
                COALESCE(target.username, booth.name, event.name, tv.name, audit.resource_id::text) AS target
            FROM gallery_account_audit AS audit
            JOIN gallery_accounts AS actor ON actor.id = audit.actor_id
            LEFT JOIN gallery_accounts AS target ON target.id = audit.resource_id
            LEFT JOIN booths AS booth ON booth.id = audit.resource_id
            LEFT JOIN events AS event ON event.id = audit.resource_id
            LEFT JOIN tv_displays AS tv ON tv.id = audit.resource_id
            ORDER BY audit.id DESC LIMIT 50
            """,
        ).fetchall()
        return render_template("accounts.html", accounts=accounts, roles=ASSIGNABLE_ROLES, audit=audit)

    @app.route("/admin/users/add", methods=["GET", "POST"])
    def add_account():
        if not is_owner():
            abort(403)
        if request.method == "GET":
            return account_editor()
        check_csrf()
        limit_reauthentication()
        username = request.form.get("username", "")
        role = request.form.get("role", "")
        if username_key(username) is None or role not in ASSIGNABLE_ROLES:
            abort(400)
        connection = database()
        account_id = uuid.uuid4()
        with connection.transaction():
            actor_id = require_owner_password(connection)
            inserted = connection.execute(
                """
                INSERT INTO gallery_accounts (id, username, role) VALUES (%s, %s, %s)
                ON CONFLICT DO NOTHING
                """, (account_id, username, role),
            )
            if not inserted.rowcount:
                abort(409, description="That username is already in use.")
            save_event_access(connection, account_id, allow_assignments=role in SCOPED_ROLES)
            link = issue_link(connection, account_id)
            record_account_action(connection, actor_id, account_id, "Account invited")
        return render_template("account-link.html", link=link)

    @app.route("/admin/users/<uuid:account_id>", methods=["GET", "POST"])
    def edit_account(account_id):
        if not is_owner():
            abort(403)
        connection = database()
        query = """
            SELECT id, username, role, enabled FROM gallery_accounts WHERE id = %s AND role <> 'owner'
        """
        if request.method == "GET":
            target = connection.execute(query, (account_id,)).fetchone()
            if not target:
                abort(404)
            return account_editor(target)
        check_csrf()
        limit_reauthentication()
        action = request.form.get("action")
        link = None
        with connection.transaction():
            actor_id = require_owner_password(connection)
            target = connection.execute(query + " FOR UPDATE", (account_id,)).fetchone()
            if not target:
                abort(404)
            if action == "save":
                role = request.form.get("role", "")
                if role not in ASSIGNABLE_ROLES:
                    abort(400)
                connection.execute("UPDATE gallery_accounts SET role = %s WHERE id = %s", (role, account_id))
                save_event_access(connection, account_id, allow_assignments=role == target["role"] and role in SCOPED_ROLES)
                audit_action = "Account permissions updated"
            elif action in {"enable", "disable"}:
                connection.execute(
                    "UPDATE gallery_accounts SET enabled = %s WHERE id = %s", (action == "enable", account_id),
                )
                audit_action = "Account enabled" if action == "enable" else "Account disabled"
            elif action == "reset" and target["enabled"]:
                connection.execute("UPDATE gallery_accounts SET password_hash = NULL WHERE id = %s", (account_id,))
                audit_action = "Account reset link issued"
            elif action == "cancel":
                connection.execute("DELETE FROM gallery_account_links WHERE account_id = %s", (account_id,))
                record_account_action(connection, actor_id, account_id, "Account link cancelled")
                return redirect(url_for("edit_account", account_id=account_id), code=303)
            else:
                abort(400)
            revoke_account_access(connection, account_id)
            if action == "reset":
                link = issue_link(connection, account_id)
            record_account_action(connection, actor_id, account_id, audit_action)
        if link:
            return render_template("account-link.html", link=link)
        return redirect(url_for("edit_account", account_id=account_id), code=303)

    @app.route("/account/setup", methods=["GET", "POST"])
    def accept_account():
        if request.method == "GET":
            return password_editor(True)
        check_csrf()
        token = request.form.get("token")
        token_hash = session_digest(token)
        if token_hash is None:
            abort(400, description="This setup or reset link has expired or already been used.")
        password = new_password()
        if password is None:
            return password_editor(True, token=token, error="Enter matching passwords of 8 to 256 characters.")
        connection = database()
        with connection.transaction():
            account = connection.execute(
                """
                SELECT account.id FROM gallery_account_links AS link
                JOIN gallery_accounts AS account ON account.id = link.account_id
                WHERE link.token_hash = %s AND link.expires_at > now() AND account.enabled AND account.role <> 'owner'
                FOR UPDATE OF account
                """, (token_hash,),
            ).fetchone()
            if not account or not connection.execute(
                "DELETE FROM gallery_account_links WHERE token_hash = %s AND expires_at > now()", (token_hash,),
            ).rowcount:
                abort(400, description="This setup or reset link has expired or already been used.")
            account_id = account["id"]
            connection.execute(
                "UPDATE gallery_accounts SET password_hash = %s WHERE id = %s", (generate_password_hash(password), account_id),
            )
            revoke_account_access(connection, account_id)
            record_account_action(connection, account_id, account_id, "Account password set")
        return redirect(url_for("admin"), code=303)

    @app.route("/account/password", methods=["GET", "POST"])
    def change_account_password():
        account = current_account()
        if not account:
            abort(403)
        if request.method == "GET":
            return password_editor(False)
        check_csrf()
        limit_reauthentication()
        password = new_password()
        if password is None:
            return password_editor(False, error="Enter matching passwords of 8 to 256 characters.")
        connection = database()
        with connection.transaction():
            # Lock before checking the old password so concurrent changes cannot overwrite each other.
            connection.execute("SELECT id FROM gallery_accounts WHERE id = %s FOR UPDATE", (account["id"],))
            verified = authenticated_account(connection, account["username"], request.form.get("password", ""))
            if verified is None:
                abort(403, description="Incorrect username or password.")
            account_id = account["id"]
            connection.execute(
                "UPDATE gallery_accounts SET password_hash = %s WHERE id = %s", (generate_password_hash(password), account_id),
            )
            revoke_account_access(connection, account_id)
            record_account_action(connection, account_id, account_id, "Account password changed")
        return redirect(url_for("admin"), code=303)
