"""Inbound email ingestion webhook + email reference, flagging, and re-parsing API."""

from __future__ import annotations

import hmac
import json

from flask import Blueprint, Response, current_app, g, jsonify, request

from server.auth import authenticate_request, require_auth
from server.db import get_db, row_to_dict, rows_to_dicts
from server.services.email_pipeline import ingest_raw_email, reparse_saved_email
from server.services.storage import read_data_file

bp = Blueprint("emails", __name__, url_prefix="/api/v1")


def _verify_inbound_secret() -> bool:
    expected = current_app.config["SETTINGS"].inbound_email_secret
    if not expected:
        return False
    supplied = request.headers.get("X-Inbound-Secret") or ""
    if not supplied:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
    return bool(supplied) and hmac.compare_digest(supplied, expected)


def _format_email_row(row: dict, *, include_bodies: bool = False) -> dict:
    out = {
        "id": row["id"],
        "user_id": row["user_id"],
        "trip_id": row["trip_id"],
        "message_id": row["message_id"],
        "from_addr": row["from_addr"],
        "to_addr": row["to_addr"],
        "subject": row["subject"],
        "email_date": row["email_date"],
        "sender_domain": row["sender_domain"],
        "parse_status": row["parse_status"],
        "parse_method": row["parse_method"],
        "parser_name": row["parser_name"],
        "needs_dedicated_parser": bool(row["needs_dedicated_parser"]),
        "confidence": row["confidence"],
        "extracted": json.loads(row["extracted_json"]) if row["extracted_json"] else None,
        "error_message": row["error_message"],
        "review_status": row["review_status"],
        "received_at": row["received_at"],
        "parsed_at": row["parsed_at"],
    }
    if include_bodies:
        out["headers"] = json.loads(row["headers_json"] or "{}")
        out["text_body"] = row["text_body"]
        out["html_body"] = row["html_body"]
    return out


@bp.post("/inbound/email")
def inbound_email_webhook():
    """Accept forwarded RFC 822 emails from Cloudflare Email Workers, webhooks, or authenticated uploads."""
    user = authenticate_request()
    secret_ok = _verify_inbound_secret()
    if user is None and not secret_ok:
        return (
            jsonify(
                {
                    "error": "unauthorized",
                    "message": "Provide valid X-Inbound-Secret header or Bearer user token.",
                }
            ),
            401,
        )

    envelope_to = request.headers.get("X-Envelope-To") or request.args.get("to")
    trip_id = request.args.get("trip_id")
    allow_dup = request.args.get("allow_duplicate", "0").lower() in ("1", "true", "yes")
    raw_bytes: bytes | None = None

    ct = (request.content_type or "").lower()
    if "application/json" in ct:
        body = request.get_json(silent=True) or {}
        raw_str = body.get("raw_eml") or body.get("raw")
        if raw_str:
            raw_bytes = raw_str.encode("utf-8") if isinstance(raw_str, str) else bytes(raw_str)
        envelope_to = body.get("envelope_to") or envelope_to
        trip_id = body.get("trip_id") or trip_id
    elif "multipart/form-data" in ct and "file" in request.files:
        raw_bytes = request.files["file"].read()
        envelope_to = request.form.get("envelope_to") or envelope_to
        trip_id = request.form.get("trip_id") or trip_id
    else:
        raw_bytes = request.get_data()

    if not raw_bytes:
        return jsonify({"error": "empty_payload", "message": "Empty email payload."}), 400

    conn = get_db()
    settings = current_app.config["SETTINGS"]
    res = ingest_raw_email(
        conn,
        settings,
        raw_bytes,
        user_id=user["id"] if user else None,
        trip_id=trip_id,
        envelope_to=envelope_to,
        registry=current_app.config.get("PARSER_REGISTRY"),
        ai_parser=current_app.config.get("AI_PARSER"),
        allow_duplicate=allow_dup,
    )

    return (
        jsonify(
            {
                "duplicate": res["duplicate"],
                "email": _format_email_row(res["email"]),
                "attachments": res["attachments"],
                "proposals": res["proposals"],
            }
        ),
        200 if res["duplicate"] else 201,
    )


@bp.get("/emails")
@require_auth
def list_emails():
    """List saved emails with filtering for AI-flagged senders (``needs_dedicated_parser=true``)."""
    conn = get_db()
    clauses = ["user_id = ?"]
    params: list = [g.current_user["id"]]

    flagged = request.args.get("needs_dedicated_parser")
    if flagged is not None:
        clauses.append("needs_dedicated_parser = ?")
        params.append(1 if flagged.lower() in ("1", "true", "yes") else 0)

    for col in ("sender_domain", "trip_id", "parse_status", "review_status"):
        val = request.args.get(col)
        if val:
            clauses.append(f"{col} = ?")
            params.append(val)

    limit = max(1, min(int(request.args.get("limit", "50")), 200))
    params.append(limit)
    rows = conn.execute(
        f"""
        SELECT * FROM inbound_emails
        WHERE {' AND '.join(clauses)}
        ORDER BY received_at DESC
        LIMIT ?
        """,
        params,
    ).fetchall()

    domain_summary = conn.execute(
        """
        SELECT sender_domain, COUNT(*) AS count
        FROM inbound_emails
        WHERE user_id = ? AND needs_dedicated_parser = 1
        GROUP BY sender_domain
        ORDER BY count DESC
        """,
        (g.current_user["id"],),
    ).fetchall()

    return jsonify(
        {
            "emails": [_format_email_row(dict(r)) for r in rows],
            "flagged_domains": rows_to_dicts(domain_summary),
        }
    )


@bp.get("/emails/<email_id>")
@require_auth
def get_email(email_id: str):
    conn = get_db()
    row = row_to_dict(
        conn.execute(
            "SELECT * FROM inbound_emails WHERE id = ? AND user_id = ?",
            (email_id, g.current_user["id"]),
        ).fetchone()
    )
    if not row:
        return jsonify({"error": "not_found", "message": "Email not found."}), 404

    atts = rows_to_dicts(
        conn.execute(
            """
            SELECT id, filename, content_type, size_bytes, kind, barcode_format, barcode_payload, caption, created_at
            FROM attachments WHERE email_id = ? AND deleted_at IS NULL
            ORDER BY created_at ASC
            """,
            (email_id,),
        ).fetchall()
    )
    return jsonify({"email": _format_email_row(row, include_bodies=True), "attachments": atts})


@bp.get("/emails/<email_id>/raw")
@require_auth
def download_raw_email(email_id: str):
    conn = get_db()
    row = row_to_dict(
        conn.execute(
            "SELECT id, raw_path FROM inbound_emails WHERE id = ? AND user_id = ?",
            (email_id, g.current_user["id"]),
        ).fetchone()
    )
    if not row:
        return jsonify({"error": "not_found", "message": "Email not found."}), 404

    raw = read_data_file(current_app.config["SETTINGS"], row["raw_path"])
    return Response(
        raw,
        mimetype="message/rfc822",
        headers={"Content-Disposition": f'attachment; filename="{email_id}.eml"'},
    )


@bp.post("/emails/<email_id>/reparse")
@require_auth
def reparse_email(email_id: str):
    conn = get_db()
    row = conn.execute(
        "SELECT id FROM inbound_emails WHERE id = ? AND user_id = ?",
        (email_id, g.current_user["id"]),
    ).fetchone()
    if not row:
        return jsonify({"error": "not_found", "message": "Email not found."}), 404

    updated = reparse_saved_email(
        conn,
        current_app.config["SETTINGS"],
        email_id,
        registry=current_app.config.get("PARSER_REGISTRY"),
        ai_parser=current_app.config.get("AI_PARSER"),
    )
    return jsonify({"email": _format_email_row(updated)})


@bp.patch("/emails/<email_id>")
@require_auth
def patch_email(email_id: str):
    conn = get_db()
    body = request.get_json(silent=True) or {}
    sets: list[str] = []
    vals: list = []

    if "trip_id" in body:
        sets.append("trip_id = ?")
        vals.append(body["trip_id"])
    if "review_status" in body:
        if body["review_status"] not in ("pending", "applied", "needs_review", "ignored"):
            return jsonify({"error": "invalid_status", "message": "Invalid review_status."}), 400
        sets.append("review_status = ?")
        vals.append(body["review_status"])

    if not sets:
        return jsonify({"error": "no_fields", "message": "Nothing to update."}), 400

    vals.extend([email_id, g.current_user["id"]])
    with conn:
        cur = conn.execute(
            f"UPDATE inbound_emails SET {', '.join(sets)} WHERE id = ? AND user_id = ?",
            vals,
        )
    if cur.rowcount == 0:
        return jsonify({"error": "not_found", "message": "Email not found."}), 404

    updated = row_to_dict(conn.execute("SELECT * FROM inbound_emails WHERE id = ?", (email_id,)).fetchone())
    assert updated is not None
    return jsonify({"email": _format_email_row(updated)})
