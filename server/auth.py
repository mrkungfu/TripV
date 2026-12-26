"""Authentication, opaque Bearer tokens (web + future iOS), and trip permissions."""

from __future__ import annotations

import hashlib
import secrets
from functools import wraps
from typing import Any, Callable

from flask import current_app, g, jsonify, request
from werkzeug.security import check_password_hash, generate_password_hash

from server.db import get_db, new_id, row_to_dict, utc_now


SESSION_COOKIE = "tripv_session"
SESSION_DAYS = 180


def hash_password(password: str) -> str:
    return generate_password_hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    return check_password_hash(password_hash, password)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_user(
    conn,
    *,
    email: str,
    password: str,
    display_name: str = "",
    is_admin: bool = False,
) -> dict[str, Any]:
    now = utc_now()
    user_id = new_id()
    inbound_token = secrets.token_urlsafe(12)
    email_norm = email.strip().lower()
    with conn:
        conn.execute(
            """
            INSERT INTO users (id, email, display_name, password_hash, inbound_token, is_admin, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, email_norm, display_name.strip(), hash_password(password), inbound_token, int(is_admin), now, now),
        )
    row = conn.execute(
        "SELECT id, email, display_name, inbound_token, is_admin, created_at, updated_at FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()
    user = dict(row)
    user["is_admin"] = bool(user["is_admin"])
    return user


def set_user_admin(conn, *, email: str, is_admin: bool = True) -> dict[str, Any] | None:
    email_norm = email.strip().lower()
    with conn:
        cur = conn.execute(
            "UPDATE users SET is_admin = ?, updated_at = ? WHERE email = ?",
            (int(is_admin), utc_now(), email_norm),
        )
    if cur.rowcount == 0:
        return None
    row = conn.execute(
        "SELECT id, email, display_name, inbound_token, is_admin, created_at, updated_at FROM users WHERE email = ?",
        (email_norm,),
    ).fetchone()
    if not row:
        return None
    user = dict(row)
    user["is_admin"] = bool(user["is_admin"])
    return user


def is_user_admin(user: dict[str, Any], admin_emails: tuple[str, ...] = ()) -> bool:
    return bool(user.get("is_admin")) or (str(user.get("email") or "").strip().lower() in admin_emails)


def issue_api_token(
    conn,
    *,
    user_id: str,
    name: str = "default",
    expires_at: str | None = None,
) -> tuple[str, dict[str, Any]]:
    raw_token = f"tripv_{secrets.token_urlsafe(32)}"
    token_id = new_id()
    now = utc_now()
    with conn:
        conn.execute(
            """
            INSERT INTO api_tokens (id, user_id, name, token_hash, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (token_id, user_id, name.strip() or "default", hash_token(raw_token), now, expires_at),
        )
    row = conn.execute(
        "SELECT id, user_id, name, created_at, last_used_at, expires_at FROM api_tokens WHERE id = ?",
        (token_id,),
    ).fetchone()
    return raw_token, dict(row)


def _extract_token() -> str | None:
    """The API token: a Bearer header (iOS, scripts), else the web app's HttpOnly session cookie."""
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok:
            return tok
    # Browsers attach the cookie by themselves, so writes must come from our own pages
    # (on top of the cookie's SameSite=Lax).
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("Sec-Fetch-Site") in (
        "cross-site",
        "same-site",
    ):
        return None
    return request.cookies.get(SESSION_COOKIE) or None


def authenticate_request() -> dict[str, Any] | None:
    """Resolve current user from the Bearer token or session cookie, caching on flask.g."""
    if hasattr(g, "current_user"):
        return g.current_user

    raw_token = _extract_token()
    if not raw_token:
        g.current_user = None
        g.current_token_id = None
        return None

    conn = get_db()
    now = utc_now()
    row = conn.execute(
        """
        SELECT t.id AS token_id, t.expires_at, t.revoked_at,
               u.id, u.email, u.display_name, u.inbound_token, u.is_admin, u.created_at, u.updated_at
        FROM api_tokens t
        JOIN users u ON u.id = t.user_id
        WHERE t.token_hash = ?
        """,
        (hash_token(raw_token),),
    ).fetchone()

    if not row or row["revoked_at"] is not None:
        g.current_user = None
        g.current_token_id = None
        return None

    if row["expires_at"] and row["expires_at"] < now:
        g.current_user = None
        g.current_token_id = None
        return None

    with conn:
        conn.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (now, row["token_id"]))

    settings = current_app.config.get("SETTINGS")
    admin_emails = getattr(settings, "admin_emails", ()) if settings else ()
    user = {
        "id": row["id"],
        "email": row["email"],
        "display_name": row["display_name"],
        "inbound_token": row["inbound_token"],
        "is_admin": bool(row["is_admin"]) or (row["email"].lower() in admin_emails),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    g.current_user = user
    g.current_token_id = row["token_id"]
    return user


def require_auth(fn: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        user = authenticate_request()
        if user is None:
            return jsonify({"error": "authentication_required", "message": "Sign in or send a valid Bearer token."}), 401
        return fn(*args, **kwargs)

    return wrapper


def require_admin(fn: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        user = authenticate_request()
        if user is None:
            return jsonify({"error": "authentication_required", "message": "Sign in or send a valid Bearer token."}), 401
        if not user.get("is_admin"):
            return jsonify({"error": "admin_required", "message": "Admin privileges required."}), 403
        return fn(*args, **kwargs)

    return wrapper


def get_trip_access(conn, trip_id: str, user_id: str) -> tuple[dict[str, Any] | None, str | None]:
    """Return ``(trip_row_dict, role)`` where role is 'owner' | 'editor' | 'viewer' | None."""
    trip = row_to_dict(
        conn.execute(
            "SELECT * FROM trips WHERE id = ? AND deleted_at IS NULL",
            (trip_id,),
        ).fetchone()
    )
    if not trip:
        return None, None
    if trip["owner_id"] == user_id:
        return trip, "owner"

    now = utc_now()
    share = conn.execute(
        """
        SELECT role FROM trip_shares
        WHERE trip_id = ?
          AND shared_with_user_id = ?
          AND revoked_at IS NULL
          AND (expires_at IS NULL OR expires_at > ?)
        ORDER BY CASE role WHEN 'editor' THEN 1 ELSE 2 END
        LIMIT 1
        """,
        (trip_id, user_id, now),
    ).fetchone()
    if share:
        return trip, share["role"]
    return trip, None
