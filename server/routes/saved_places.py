"""Saved places (restaurants, sights, cafes, memorable spots with Markdown notes & photos)."""

from __future__ import annotations

import json

from flask import Blueprint, g, jsonify, request

from server.auth import get_trip_access, require_auth
from server.db import get_db, new_id, row_to_dict, rows_to_dicts, utc_now

bp = Blueprint("saved_places", __name__, url_prefix="/api/v1/saved-places")


def _serialize_place(row: dict, photos: list[dict] | None = None) -> dict:
    out = {
        "id": row["id"],
        "user_id": row["user_id"],
        "trip_id": row["trip_id"],
        "place_key": row["place_key"],
        "name": row["name"],
        "category": row["category"],
        "address": row["address"],
        "lat": row["lat"],
        "lon": row["lon"],
        "google_place_id": row["google_place_id"],
        "url": row["url"],
        "phone": row["phone"],
        "rating": row["rating"],
        "visited": bool(row["visited"]),
        "visited_at": row["visited_at"],
        "notes_md": row["notes_md"],
        "tags": json.loads(row["tags_json"] or "[]"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if photos is not None:
        out["attachments"] = photos
    return out


@bp.get("")
@require_auth
def list_saved_places():
    conn = get_db()
    uid = g.current_user["id"]
    clauses = ["deleted_at IS NULL"]
    params: list = []

    trip_id = request.args.get("trip_id")
    if trip_id:
        _, role = get_trip_access(conn, trip_id, uid)
        if not role:
            return jsonify({"error": "not_found", "message": "Trip not found."}), 404
        clauses.append("trip_id = ?")
        params.append(trip_id)
    else:
        clauses.append("user_id = ?")
        params.append(uid)

    for col in ("category", "place_key"):
        val = request.args.get(col)
        if val:
            clauses.append(f"{col} = ?")
            params.append(val)

    visited = request.args.get("visited")
    if visited is not None:
        clauses.append("visited = ?")
        params.append(1 if visited.lower() in ("1", "true", "yes") else 0)

    q = (request.args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        clauses.append("(name LIKE ? COLLATE NOCASE OR address LIKE ? COLLATE NOCASE OR notes_md LIKE ? COLLATE NOCASE)")
        params.extend([like, like, like])

    rows = conn.execute(
        f"SELECT * FROM saved_places WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC",
        params,
    ).fetchall()
    return jsonify({"saved_places": [_serialize_place(dict(r)) for r in rows]})


@bp.post("")
@require_auth
def create_saved_place():
    conn = get_db()
    uid = g.current_user["id"]
    body = request.get_json(silent=True) or {}
    name = str(body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "missing_name", "message": "Place name is required."}), 400

    trip_id = body.get("trip_id") or None
    if trip_id:
        _, role = get_trip_access(conn, trip_id, uid)
        if role not in ("owner", "editor"):
            return jsonify({"error": "forbidden", "message": "No write access to that trip."}), 403

    place_id = new_id()
    now = utc_now()
    tags = body.get("tags") if isinstance(body.get("tags"), list) else []

    with conn:
        conn.execute(
            """
            INSERT INTO saved_places (
                id, user_id, trip_id, place_key, name, category, address, lat, lon,
                google_place_id, url, phone, rating, visited, visited_at, notes_md,
                tags_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                place_id,
                uid,
                trip_id,
                body.get("place_key"),
                name,
                str(body.get("category") or "sight"),
                str(body.get("address") or ""),
                body.get("lat"),
                body.get("lon"),
                body.get("google_place_id"),
                str(body.get("url") or ""),
                str(body.get("phone") or ""),
                body.get("rating"),
                1 if body.get("visited") else 0,
                body.get("visited_at"),
                str(body.get("notes_md") or ""),
                json.dumps(tags),
                now,
                now,
            ),
        )

    row = row_to_dict(conn.execute("SELECT * FROM saved_places WHERE id = ?", (place_id,)).fetchone())
    assert row is not None
    return jsonify({"saved_place": _serialize_place(row, photos=[])}), 201


@bp.get("/<place_id>")
@require_auth
def get_saved_place(place_id: str):
    conn = get_db()
    row = row_to_dict(
        conn.execute("SELECT * FROM saved_places WHERE id = ? AND deleted_at IS NULL", (place_id,)).fetchone()
    )
    if not row:
        return jsonify({"error": "not_found", "message": "Saved place not found."}), 404
    if row["user_id"] != g.current_user["id"]:
        if not row["trip_id"] or not get_trip_access(conn, row["trip_id"], g.current_user["id"])[1]:
            return jsonify({"error": "not_found", "message": "Saved place not found."}), 404

    photos = rows_to_dicts(
        conn.execute(
            """
            SELECT id, filename, content_type, size_bytes, kind, caption, created_at
            FROM attachments
            WHERE entity_type = 'saved_place' AND entity_id = ? AND deleted_at IS NULL
            ORDER BY created_at ASC
            """,
            (place_id,),
        ).fetchall()
    )
    return jsonify({"saved_place": _serialize_place(row, photos=photos)})


@bp.patch("/<place_id>")
@require_auth
def update_saved_place(place_id: str):
    conn = get_db()
    row = row_to_dict(
        conn.execute("SELECT * FROM saved_places WHERE id = ? AND deleted_at IS NULL", (place_id,)).fetchone()
    )
    if not row or row["user_id"] != g.current_user["id"]:
        return jsonify({"error": "not_found", "message": "Saved place not found."}), 404

    body = request.get_json(silent=True) or {}
    allowed = (
        "trip_id",
        "place_key",
        "name",
        "category",
        "address",
        "lat",
        "lon",
        "google_place_id",
        "url",
        "phone",
        "rating",
        "visited",
        "visited_at",
        "notes_md",
    )
    sets, vals = [], []
    for k in allowed:
        if k in body:
            sets.append(f"{k} = ?")
            vals.append(int(bool(body[k])) if k == "visited" else body[k])
    if "tags" in body and isinstance(body["tags"], list):
        sets.append("tags_json = ?")
        vals.append(json.dumps(body["tags"]))

    if not sets:
        return jsonify({"error": "no_fields", "message": "Nothing to update."}), 400

    sets.append("updated_at = ?")
    vals.extend([utc_now(), place_id])
    with conn:
        conn.execute(f"UPDATE saved_places SET {', '.join(sets)} WHERE id = ?", vals)

    updated = row_to_dict(conn.execute("SELECT * FROM saved_places WHERE id = ?", (place_id,)).fetchone())
    assert updated is not None
    return jsonify({"saved_place": _serialize_place(updated)})


@bp.delete("/<place_id>")
@require_auth
def delete_saved_place(place_id: str):
    conn = get_db()
    now = utc_now()
    with conn:
        cur = conn.execute(
            "UPDATE saved_places SET deleted_at = ?, updated_at = ? WHERE id = ? AND user_id = ? AND deleted_at IS NULL",
            (now, now, place_id, g.current_user["id"]),
        )
    if cur.rowcount == 0:
        return jsonify({"error": "not_found", "message": "Saved place not found."}), 404
    return jsonify({"ok": True})
