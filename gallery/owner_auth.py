# Copyright (C) 2026 Jonas Brehmer

"""Local Owner provisioning and revocable browser sessions."""

import hashlib
import re
import secrets
import uuid

import click
from werkzeug.security import check_password_hash, generate_password_hash

ACCOUNT_SESSION_SECONDS = 12 * 60 * 60
DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_urlsafe(32))


def username_key(username):
    if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{2,63}", username):
        return username.lower()
    return None


def session_digest(token):
    if isinstance(token, str) and re.fullmatch(r"[a-zA-Z0-9_-]{43}", token):
        return hashlib.sha256(token.encode()).digest()
    return None


def account_for_session(connection, token_hash):
    return connection.execute(
        """
        SELECT account.id, account.username, account.role FROM gallery_account_sessions AS session
        JOIN gallery_accounts AS account ON account.id = session.account_id
        WHERE session.token_hash = %s AND session.expires_at > now() AND account.enabled
        """, (token_hash,),
    ).fetchone()


def authenticated_account(connection, username, password, *, lock=False):
    query = "SELECT id, role, password_hash FROM gallery_accounts WHERE username_key = %s AND enabled"
    if lock:
        query += " FOR SHARE"
    account = connection.execute(query, (username_key(username),)).fetchone()
    password_hash = account["password_hash"] if account else None
    valid = len(password) <= 256 and check_password_hash(password_hash or DUMMY_PASSWORD_HASH, password)
    return account if valid and password_hash else None


def sign_in_account(connection, username, password):
    with connection.transaction():
        account = authenticated_account(connection, username, password, lock=True)
        if account is None:
            return None
        token = secrets.token_urlsafe(32)
        connection.execute("DELETE FROM gallery_account_sessions WHERE expires_at <= now()")
        connection.execute(
            """
            INSERT INTO gallery_account_sessions (token_hash, account_id, expires_at)
            VALUES (%s, %s, now() + make_interval(secs => %s))
            """, (session_digest(token), account["id"], ACCOUNT_SESSION_SECONDS),
        )
    return token


def revoke_account_access(connection, account_id):
    connection.execute("DELETE FROM gallery_account_sessions WHERE account_id = %s", (account_id,))
    connection.execute("DELETE FROM gallery_account_links WHERE account_id = %s", (account_id,))


def record_account_action(connection, actor_id, resource_id, action, *, detail=None):
    connection.execute(
        "INSERT INTO gallery_account_audit (actor_id, resource_id, action, detail) VALUES (%s, %s, %s, %s)",
        (actor_id, resource_id, action, detail),
    )


def require_terminal():
    if not click.get_text_stream("stdin").isatty():
        raise click.ClickException("Run this command in an interactive terminal so the password stays hidden.")


def prompt_password_hash():
    require_terminal()
    while True:
        password = click.prompt("Owner password", hide_input=True, confirmation_prompt=True)
        if 8 <= len(password) <= 256:
            return generate_password_hash(password)
        click.echo("Use an Owner password between 8 and 256 characters.", err=True)


def register_owner_commands(app, database):
    @app.cli.command("setup-owner")
    def setup_owner():
        """Create the initial Gallery Owner from an interactive terminal."""
        connection = database()
        if connection.execute("SELECT 1 FROM gallery_accounts WHERE role = 'owner'").fetchone():
            click.echo("The Gallery Owner already exists.")
            return
        username = click.prompt("Owner username")
        if username_key(username) is None:
            raise click.ClickException(
                "Use 3 to 64 letters, digits, dots, underscores or hyphens, starting with a letter or digit."
            )
        account = connection.execute(
            """
            INSERT INTO gallery_accounts (id, username, password_hash, role)
            VALUES (%s, %s, %s, 'owner')
            ON CONFLICT DO NOTHING RETURNING id
            """, (uuid.uuid4(), username, prompt_password_hash()),
        ).fetchone()
        if account is None:
            raise click.ClickException("Owner setup changed while this command was running. Run verify-owner.")
        click.echo("The Gallery Owner was created.")

    @app.cli.command("verify-owner")
    def verify_owner():
        """Verify Owner credentials before switching Gallery sign-in."""
        require_terminal()
        username = click.prompt("Owner username")
        password = click.prompt("Owner password", hide_input=True)
        account = authenticated_account(database(), username, password)
        if not account or account["role"] != "owner":
            raise click.ClickException("The Owner credentials could not be verified.")
        click.echo("The Owner credentials were verified.")

    @app.cli.command("reset-owner-password")
    def reset_owner_password():
        """Reset the existing Gallery Owner password and revoke all its browser sessions."""
        connection = database()
        if not connection.execute("SELECT 1 FROM gallery_accounts WHERE role = 'owner'").fetchone():
            raise click.ClickException("Run setup-owner to create the Gallery Owner first.")
        password_hash = prompt_password_hash()
        with connection.transaction():
            account = connection.execute(
                """
                UPDATE gallery_accounts SET password_hash = %s WHERE role = 'owner' RETURNING id
                """, (password_hash,),
            ).fetchone()
            revoke_account_access(connection, account["id"])
            record_account_action(connection, account["id"], account["id"], "Owner password reset")
        click.echo("The Owner password was reset and its browser sessions were signed out.")
