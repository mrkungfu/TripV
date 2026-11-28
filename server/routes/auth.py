"""Authentication & device token endpoints (/api/v1/auth/...)."""

from __future__ import annotations

import sqlite3

from flask import Blueprint, current_app, g, jsonify, request

from server.auth import create_user, issue_api_token, require_auth, verify_password
from server.db import get_db, rows_to_dicts, utc_now

bp = Blueprint("auth", __name__, url_prefix="/api/v1/auth")


def _user_payload(user: dict) -> dict:
    settings = current_app.config["SETTINGS"]
    domain = settings.inbound_email_domain
    is_admin = bool(user.get("is_admin")) or (str(user.get("email") or "").lower() in settings.admin_emails)
    return {
        "id": user["id"],
        "email": user["email"],
        "display_name": user["display_name"],
        "inbound_email": f"trips+{user['inbound_token']}@{domain}",
        "is_admin": is_admin,
        "created_at": user["created_at"],
    }


@bp.post("/register")
def register():
    body = request.get_json(silent=True) or {}
    email = str(body.get("email") or "").strip().lower()
    password = str(body.get("password") or "")
    display_name = str(body.get("display_name") or "").strip()
    device_name = str(body.get("device_name") or "default").strip()

    if not email or "@" not in email:
        return jsonify({"error": "invalid_email", "message": "A valid email address is required."}), 400
    if len(password) < 8:
        return jsonify({"error": "weak_password", "message": "Password must be at least 8 characters."}), 400

    conn = get_db()
    try:
        user = create_user(conn, email=email, password=password, display_name=display_name)
    except sqlite3.IntegrityError:
        return jsonify({"error": "email_exists", "message": "An account with that email already exists."}), 409

    raw_token, token_meta = issue_api_token(conn, user_id=user["id"], name=device_name)
    return (
        jsonify(
            {
                "user": _user_payload(user),
                "token": raw_token,
                "token_id": token_meta["id"],
            }
        ),
        201,
    )


@bp.post("/login")
def login():
    body = request.get_json(silent=True) or {}
    email = str(body.get("email") or "").strip().lower()
    password = str(body.get("password") or "")
    device_name = str(body.get("device_name") or "default").strip()

    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if not row or not verify_password(row["password_hash"], password):
        return jsonify({"error": "invalid_credentials", "message": "Invalid email or password."}), 401

    user = dict(row)
    raw_token, token_meta = issue_api_token(conn, user_id=user["id"], name=device_name)
    return jsonify(
        {
            "user": _user_payload(user),
            "token": raw_token,
            "token_id": token_meta["id"],
        }
    )


@bp.post("/logout")
@require_auth
def logout():
    conn = get_db()
    with conn:
        conn.execute(
            "UPDATE api_tokens SET revoked_at = ? WHERE id = ?",
            (utc_now(), g.current_token_id),
        )
    return jsonify({"ok": True})


@bp.get("/me")
@require_auth
def me():
    return jsonify({"user": _user_payload(g.current_user)})


@bp.get("/tokens")
@require_auth
def list_tokens():
    conn = get_db()
    rows = conn.execute(
        """
        SELECT id, name, created_at, last_used_at, expires_at
        FROM api_tokens
        WHERE user_id = ? AND revoked_at IS NULL
        ORDER BY created_at DESC
        """,
        (g.current_user["id"],),
    ).fetchall()
    return jsonify({"tokens": rows_to_dicts(rows)})


@bp.delete("/tokens/<token_id>")
@require_auth
def revoke_token(token_id: str):
    conn = get_db()
    with conn:
        cur = conn.execute(
            "UPDATE api_tokens SET revoked_at = ? WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
            (utc_now(), token_id, g.current_user["id"]),
        )
    if cur.rowcount == 0:
        return jsonify({"error": "not_found", "message": "Token not found."}), 404
    return jsonify({"ok": True})
