"""Daily trip journals stored as Markdown (/api/v1/trips/<trip_id>/journals/...)."""

from __future__ import annotations

import json
import re

from flask import Blueprint, Response, g, jsonify, request

from server.auth import get_trip_access, require_auth
from server.db import get_db, new_id, row_to_dict, rows_to_dicts, utc_now

bp = Blueprint("journals", __name__, url_prefix="/api/v1/trips/<trip_id>/journals")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _serialize_entry(row: dict, photos: list[dict] | None = None) -> dict:
    out = {
        "id": row["id"],
        "trip_id": row["trip_id"],
        "author_id": row["author_id"],
        "entry_date": row["entry_date"],
        "place_key": row["place_key"],
        "title": row["title"],
        "body_md": row["body_md"],
        "mood": row["mood"],
        "tags": json.loads(row["tags_json"] or "[]"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if photos is not None:
        out["attachments"] = photos
    return out


@bp.get("")
@require_auth
def list_journals(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404

    rows = conn.execute(
        """
        SELECT * FROM journal_entries
        WHERE trip_id = ? AND deleted_at IS NULL
        ORDER BY entry_date ASC
        """,
        (trip_id,),
    ).fetchall()
    return jsonify({"entries": [_serialize_entry(dict(r)) for r in rows]})


@bp.get("/<entry_date>.md")
@require_auth
def export_journal_markdown(trip_id: str, entry_date: str):
    """Export a daily journal entry as a portable Markdown file with YAML frontmatter."""
    if not _DATE_RE.match(entry_date):
        return jsonify({"error": "invalid_date", "message": "Use YYYY-MM-DD."}), 400
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404

    row = row_to_dict(
        conn.execute(
            "SELECT * FROM journal_entries WHERE trip_id = ? AND entry_date = ? AND deleted_at IS NULL",
            (trip_id, entry_date),
        ).fetchone()
    )
    if not row:
        return jsonify({"error": "not_found", "message": "Journal entry not found."}), 404

    tags = json.loads(row["tags_json"] or "[]")
    fm_lines = [
        "---",
        f"date: {row['entry_date']}",
        f"trip: {json.dumps(trip['title'])}",
    ]
    if row["title"]:
        fm_lines.append(f"title: {json.dumps(row['title'])}")
    if row["place_key"]:
        fm_lines.append(f"place: {row['place_key']}")
    if row["mood"]:
        fm_lines.append(f"mood: {json.dumps(row['mood'])}")
    if tags:
        fm_lines.append(f"tags: {json.dumps(tags)}")
    fm_lines.append("---")
    md = "\n".join(fm_lines) + "\n\n" + (row["body_md"] or "") + "\n"
    return Response(
        md,
        mimetype="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'inline; filename="{entry_date}.md"'},
    )


@bp.get("/<entry_date>")
@require_auth
def get_journal(trip_id: str, entry_date: str):
    if not _DATE_RE.match(entry_date):
        return jsonify({"error": "invalid_date", "message": "Use YYYY-MM-DD."}), 400
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404

    row = row_to_dict(
        conn.execute(
            "SELECT * FROM journal_entries WHERE trip_id = ? AND entry_date = ? AND deleted_at IS NULL",
            (trip_id, entry_date),
        ).fetchone()
    )
    if not row:
        return jsonify({"error": "not_found", "message": "Journal entry not found."}), 404

    photos = rows_to_dicts(
        conn.execute(
            """
            SELECT id, filename, content_type, size_bytes, kind, caption, created_at
            FROM attachments
            WHERE entity_type = 'journal' AND entity_id = ? AND deleted_at IS NULL
            ORDER BY created_at ASC
            """,
            (row["id"],),
        ).fetchall()
    )
    return jsonify({"entry": _serialize_entry(row, photos=photos)})


@bp.put("/<entry_date>")
@require_auth
def upsert_journal(trip_id: str, entry_date: str):
    if not _DATE_RE.match(entry_date):
        return jsonify({"error": "invalid_date", "message": "Use YYYY-MM-DD."}), 400
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    body = request.get_json(silent=True) or {}
    now = utc_now()
    existing = row_to_dict(
        conn.execute(
            "SELECT * FROM journal_entries WHERE trip_id = ? AND entry_date = ? AND deleted_at IS NULL",
            (trip_id, entry_date),
        ).fetchone()
    )
    tags = body.get("tags")
    tags_json = json.dumps(tags if isinstance(tags, list) else (json.loads(existing["tags_json"]) if existing else []))

    if existing:
        entry_id = existing["id"]
        with conn:
            conn.execute(
                """
                UPDATE journal_entries
                SET title = ?, body_md = ?, place_key = ?, mood = ?, tags_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    str(body.get("title", existing["title"])),
                    str(body.get("body_md", existing["body_md"])),
                    body.get("place_key", existing["place_key"]),
                    body.get("mood", existing["mood"]),
                    tags_json,
                    now,
                    entry_id,
                ),
            )
        status_code = 200
    else:
        entry_id = new_id()
        with conn:
            conn.execute(
                """
                INSERT INTO journal_entries (
                    id, trip_id, author_id, entry_date, place_key, title, body_md,
                    mood, tags_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id,
                    trip_id,
                    g.current_user["id"],
                    entry_date,
                    body.get("place_key"),
                    str(body.get("title") or ""),
                    str(body.get("body_md") or ""),
                    body.get("mood"),
                    tags_json,
                    now,
                    now,
                ),
            )
        status_code = 201

    saved = row_to_dict(conn.execute("SELECT * FROM journal_entries WHERE id = ?", (entry_id,)).fetchone())
    assert saved is not None
    return jsonify({"entry": _serialize_entry(saved)}), status_code


@bp.delete("/<entry_date>")
@require_auth
def delete_journal(trip_id: str, entry_date: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    now = utc_now()
    with conn:
        cur = conn.execute(
            "UPDATE journal_entries SET deleted_at = ?, updated_at = ? WHERE trip_id = ? AND entry_date = ? AND deleted_at IS NULL",
            (now, now, trip_id, entry_date),
        )
    if cur.rowcount == 0:
        return jsonify({"error": "not_found", "message": "Journal entry not found."}), 404
    return jsonify({"ok": True})
