"""Attachments & barcode/QR/photo asset API (/api/v1/attachments/...)."""

from __future__ import annotations

import base64
from pathlib import Path

from flask import Blueprint, Response, current_app, g, jsonify, request
from werkzeug.utils import secure_filename

from server.auth import get_trip_access, require_auth
from server.db import get_db, new_id, row_to_dict, rows_to_dicts, utc_now
from server.services.storage import read_data_file, save_blob

bp = Blueprint("attachments", __name__, url_prefix="/api/v1/attachments")


def _can_access_attachment(conn, att: dict, user_id: str) -> bool:
    if att.get("user_id") == user_id:
        return True
    if att.get("trip_id"):
        _, role = get_trip_access(conn, att["trip_id"], user_id)
        return role is not None
    return False


@bp.get("")
@require_auth
def list_attachments():
    conn = get_db()
    uid = g.current_user["id"]
    trip_id = request.args.get("trip_id")

    clauses = ["deleted_at IS NULL"]
    params: list = []

    if trip_id:
        _, role = get_trip_access(conn, trip_id, uid)
        if not role:
            return jsonify({"error": "not_found", "message": "Trip not found."}), 404
        clauses.append("trip_id = ?")
        params.append(trip_id)
    else:
        clauses.append("user_id = ?")
        params.append(uid)

    for col in ("email_id", "entity_type", "entity_id", "kind"):
        val = request.args.get(col)
        if val:
            clauses.append(f"{col} = ?")
            params.append(val)

    rows = conn.execute(
        f"""
        SELECT id, user_id, trip_id, email_id, entity_type, entity_id,
               filename, content_type, size_bytes, sha256, kind,
               barcode_format, barcode_payload, caption, created_at
        FROM attachments
        WHERE {' AND '.join(clauses)}
        ORDER BY created_at DESC
        """,
        params,
    ).fetchall()
    return jsonify({"attachments": rows_to_dicts(rows)})


@bp.post("")
@require_auth
def upload_attachment():
    """Upload a file via multipart/form-data or base64 JSON (QR/barcode, boarding pass, place/journal photo)."""
    conn = get_db()
    uid = g.current_user["id"]

    if "file" in request.files:
        f = request.files["file"]
        data = f.read()
        filename = secure_filename(f.filename or "upload.bin") or "upload.bin"
        content_type = f.mimetype or "application/octet-stream"
        meta = request.form
    else:
        body = request.get_json(silent=True) or {}
        b64 = body.get("data_base64")
        if not b64:
            return jsonify({"error": "missing_file", "message": "Provide multipart 'file' or JSON 'data_base64'."}), 400
        try:
            data = base64.b64decode(b64)
        except Exception:
            return jsonify({"error": "invalid_base64", "message": "Could not decode data_base64."}), 400
        filename = secure_filename(str(body.get("filename") or "upload.bin")) or "upload.bin"
        content_type = str(body.get("content_type") or "application/octet-stream")
        meta = body

    if not data:
        return jsonify({"error": "empty_file", "message": "Attachment is empty."}), 400

    trip_id = meta.get("trip_id") or None
    if trip_id:
        _, role = get_trip_access(conn, trip_id, uid)
        if role not in ("owner", "editor"):
            return jsonify({"error": "forbidden", "message": "No write access to that trip."}), 403

    settings = current_app.config["SETTINGS"]
    blob_path, digest = save_blob(settings, data, ext=Path(filename).suffix)
    att_id = new_id()
    now = utc_now()

    with conn:
        conn.execute(
            """
            INSERT INTO attachments (
                id, user_id, trip_id, email_id, entity_type, entity_id,
                filename, content_type, size_bytes, sha256, storage_path,
                kind, barcode_format, barcode_payload, caption, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                att_id,
                uid,
                trip_id,
                meta.get("email_id") or None,
                meta.get("entity_type") or None,
                meta.get("entity_id") or None,
                filename,
                content_type,
                len(data),
                digest,
                blob_path,
                meta.get("kind") or ("photo" if content_type.startswith("image/") else "file"),
                meta.get("barcode_format") or None,
                meta.get("barcode_payload") or None,
                str(meta.get("caption") or ""),
                now,
            ),
        )

    att = row_to_dict(
        conn.execute(
            """
            SELECT id, user_id, trip_id, email_id, entity_type, entity_id,
                   filename, content_type, size_bytes, sha256, kind,
                   barcode_format, barcode_payload, caption, created_at
            FROM attachments WHERE id = ?
            """,
            (att_id,),
        ).fetchone()
    )
    return jsonify({"attachment": att}), 201


@bp.get("/<att_id>")
@require_auth
def get_attachment(att_id: str):
    conn = get_db()
    att = row_to_dict(
        conn.execute("SELECT * FROM attachments WHERE id = ? AND deleted_at IS NULL", (att_id,)).fetchone()
    )
    if not att or not _can_access_attachment(conn, att, g.current_user["id"]):
        return jsonify({"error": "not_found", "message": "Attachment not found."}), 404
    att.pop("storage_path", None)
    return jsonify({"attachment": att})


@bp.get("/<att_id>/download")
@require_auth
def download_attachment(att_id: str):
    conn = get_db()
    att = row_to_dict(
        conn.execute("SELECT * FROM attachments WHERE id = ? AND deleted_at IS NULL", (att_id,)).fetchone()
    )
    if not att or not _can_access_attachment(conn, att, g.current_user["id"]):
        return jsonify({"error": "not_found", "message": "Attachment not found."}), 404

    blob = read_data_file(current_app.config["SETTINGS"], att["storage_path"])
    disp = "inline" if att["content_type"].startswith(("image/", "application/pdf")) else "attachment"
    return Response(
        blob,
        mimetype=att["content_type"],
        headers={"Content-Disposition": f'{disp}; filename="{att["filename"]}"'},
    )


@bp.patch("/<att_id>")
@require_auth
def update_attachment(att_id: str):
    conn = get_db()
    att = row_to_dict(
        conn.execute("SELECT * FROM attachments WHERE id = ? AND deleted_at IS NULL", (att_id,)).fetchone()
    )
    if not att or att.get("user_id") != g.current_user["id"]:
        return jsonify({"error": "not_found", "message": "Attachment not found."}), 404

    body = request.get_json(silent=True) or {}
    allowed = ("trip_id", "entity_type", "entity_id", "kind", "barcode_format", "barcode_payload", "caption")
    sets, vals = [], []
    for k in allowed:
        if k in body:
            sets.append(f"{k} = ?")
            vals.append(body[k])
    if not sets:
        return jsonify({"error": "no_fields", "message": "Nothing to update."}), 400
    vals.append(att_id)
    with conn:
        conn.execute(f"UPDATE attachments SET {', '.join(sets)} WHERE id = ?", vals)

    updated = row_to_dict(conn.execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone())
    assert updated is not None
    updated.pop("storage_path", None)
    return jsonify({"attachment": updated})


@bp.delete("/<att_id>")
@require_auth
def delete_attachment(att_id: str):
    conn = get_db()
    with conn:
        cur = conn.execute(
            "UPDATE attachments SET deleted_at = ? WHERE id = ? AND user_id = ? AND deleted_at IS NULL",
            (utc_now(), att_id, g.current_user["id"]),
        )
    if cur.rowcount == 0:
        return jsonify({"error": "not_found", "message": "Attachment not found."}), 404
    return jsonify({"ok": True})
