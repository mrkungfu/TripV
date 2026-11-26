"""Trip sharing (public/private share links + user-to-user sharing + optional privacy redaction)."""

from __future__ import annotations

import json
import secrets
from typing import Any

from flask import Blueprint, g, jsonify, request

from server.auth import get_trip_access, require_auth
from server.db import get_db, new_id, row_to_dict, rows_to_dicts, utc_now
from server.services.reconcile import build_viewer_config, load_active_stops

bp = Blueprint("shares", __name__, url_prefix="/api/v1")


def _redact_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Strip sensitive booking fields (confirmation codes, phone numbers, detailed door codes) for public share links."""
    out = json.loads(json.dumps(cfg))
    for coll in ("legs", "stays", "events"):
        for item in out.get(coll) or []:
            if not isinstance(item, dict):
                continue
            item.pop("conf", None)
            item.pop("phone", None)
            item.pop("det", None)
    return out


@bp.get("/trips/<trip_id>/shares")
@require_auth
def list_shares(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role != "owner":
        return jsonify({"error": "forbidden", "message": "Only the trip owner can manage shares."}), 403

    rows = conn.execute(
        """
        SELECT s.id, s.trip_id, s.shared_with_user_id, u.email AS shared_with_email,
               s.share_token, s.role, s.redact_private, s.label, s.expires_at, s.created_at
        FROM trip_shares s
        LEFT JOIN users u ON u.id = s.shared_with_user_id
        WHERE s.trip_id = ? AND s.revoked_at IS NULL
        ORDER BY s.created_at DESC
        """,
        (trip_id,),
    ).fetchall()
    return jsonify({"shares": rows_to_dicts(rows)})


@bp.post("/trips/<trip_id>/shares")
@require_auth
def create_share(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role != "owner":
        return jsonify({"error": "forbidden", "message": "Only the trip owner can share this trip."}), 403

    body = request.get_json(silent=True) or {}
    share_role = str(body.get("role") or "viewer").lower()
    if share_role not in ("viewer", "editor"):
        return jsonify({"error": "invalid_role", "message": 'role must be "viewer" or "editor".'}), 400

    email = str(body.get("email") or "").strip().lower()
    shared_with_user_id = None
    share_token = None

    if email:
        target_user = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if not target_user:
            return jsonify({"error": "user_not_found", "message": f"No user found with email {email}."}), 404
        shared_with_user_id = target_user["id"]
    else:
        share_token = secrets.token_urlsafe(24)

    share_id = new_id()
    now = utc_now()
    redact_private = 1 if body.get("redact_private") else 0
    label = str(body.get("label") or "").strip()
    expires_at = body.get("expires_at")

    with conn:
        conn.execute(
            """
            INSERT INTO trip_shares (
                id, trip_id, shared_with_user_id, share_token, role,
                redact_private, label, expires_at, created_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                share_id,
                trip_id,
                shared_with_user_id,
                share_token,
                share_role,
                redact_private,
                label,
                expires_at,
                g.current_user["id"],
                now,
            ),
        )

    share = row_to_dict(conn.execute("SELECT * FROM trip_shares WHERE id = ?", (share_id,)).fetchone())
    assert share is not None
    if share_token:
        share["share_url"] = f"/api/v1/shared/{share_token}"
    return jsonify({"share": share}), 201


@bp.delete("/trips/<trip_id>/shares/<share_id>")
@require_auth
def revoke_share(trip_id: str, share_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role != "owner":
        return jsonify({"error": "forbidden", "message": "Only the trip owner can revoke shares."}), 403

    with conn:
        cur = conn.execute(
            "UPDATE trip_shares SET revoked_at = ? WHERE id = ? AND trip_id = ? AND revoked_at IS NULL",
            (utc_now(), share_id, trip_id),
        )
    if cur.rowcount == 0:
        return jsonify({"error": "not_found", "message": "Share not found."}), 404
    return jsonify({"ok": True})


@bp.get("/shared/<share_token>")
def get_shared_trip(share_token: str):
    """Public/token-based read endpoint for a shared trip link."""
    conn = get_db()
    now = utc_now()
    share = row_to_dict(
        conn.execute(
            """
            SELECT * FROM trip_shares
            WHERE share_token = ?
              AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > ?)
            """,
            (share_token, now),
        ).fetchone()
    )
    if not share:
        return jsonify({"error": "not_found", "message": "Share link is invalid or expired."}), 404

    trip = row_to_dict(
        conn.execute("SELECT * FROM trips WHERE id = ? AND deleted_at IS NULL", (share["trip_id"],)).fetchone()
    )
    if not trip:
        return jsonify({"error": "not_found", "message": "Shared trip no longer exists."}), 404

    stops = load_active_stops(conn, trip["id"])
    viewer_cfg = build_viewer_config(conn, trip, stops)
    if share["redact_private"]:
        viewer_cfg = _redact_config(viewer_cfg)

    return jsonify(
        {
            "share": {
                "role": share["role"],
                "redact_private": bool(share["redact_private"]),
                "label": share["label"],
                "expires_at": share["expires_at"],
            },
            "trip": {
                "id": trip["id"],
                "title": trip["title"],
                "start_date": trip["start_date"],
                "end_date": trip["end_date"],
                "version": trip["version"],
                "etag": trip["etag"],
                "updated_at": trip["updated_at"],
                "config": viewer_cfg,
                "stops": stops,
            },
        }
    )
