"""End-to-end inbound email storage, attachment extraction, parsing, and trip matching."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from server.config import Settings
from server.db import new_id, row_to_dict, utc_now
from server.parsers import DEFAULT_REGISTRY, ParseResult, ParserRegistry
from server.parsers.mime import extract_email, extract_inbound_token_from_address
from server.parsers.openrouter import OpenRouterError, OpenRouterParser
from server.services.airports import lookup_airport
from server.services.reconcile import parse_iso, persist_reconciliation_proposals
from server.services.storage import read_data_file, save_blob, save_raw_email, sha256_bytes


def _enrich_with_airports(conn: sqlite3.Connection, result: ParseResult) -> None:
    """Fill missing place coordinates for flight legs using the local OurAirports SQLite table."""
    for leg in result.legs:
        if leg.get("mode") != "flight":
            continue
        for field_key, place_field in (("from_airport", "from"), ("to_airport", "to")):
            code = (leg.get(field_key) or "").strip().upper()
            if not code:
                continue
            ap = lookup_airport(conn, code)
            if not ap:
                continue
            pk = leg.get(place_field) or code.lower()
            leg[place_field] = pk
            existing = result.places.get(pk) or {}
            if not existing.get("lat") and ap.get("latitude_deg") is not None:
                result.places[pk] = {
                    "n": existing.get("n") or ap.get("municipality") or ap.get("name") or code,
                    "r": existing.get("r") or ap.get("iso_region") or "",
                    "cc": existing.get("cc") or ap.get("iso_country") or "",
                    "lat": ap["latitude_deg"],
                    "lon": ap["longitude_deg"],
                    "off": existing.get("off", 0),
                }


def _extract_booking_dates(result: ParseResult) -> tuple[str | None, str | None]:
    dates: list[str] = []
    for leg in result.legs:
        for k in ("dep", "arr"):
            if leg.get(k):
                dates.append(str(leg[k])[:10])
    for stay in result.stays:
        for k in ("in", "out"):
            if stay.get(k):
                dates.append(str(stay[k])[:10])
    for ev in result.events:
        for k in ("start", "end"):
            if ev.get(k):
                dates.append(str(ev[k])[:10])
    dates = [d for d in dates if len(d) == 10 and d[4] == "-"]
    if not dates:
        return None, None
    return min(dates), max(dates)


def _match_user_trip(
    conn: sqlite3.Connection,
    user_id: str | None,
    result: ParseResult,
) -> str | None:
    """Find the user's trip whose date range overlaps the parsed booking (works for city-only trips too)."""
    if not user_id:
        return None
    b_start, b_end = _extract_booking_dates(result)
    if not b_start:
        return None
    b_start_dt = parse_iso(b_start)
    b_end_dt = parse_iso(b_end or b_start, end_of_day=True)
    if not b_start_dt or not b_end_dt:
        return None

    trips = conn.execute(
        """
        SELECT id, start_date, end_date FROM trips
        WHERE owner_id = ? AND deleted_at IS NULL
        ORDER BY updated_at DESC
        """,
        (user_id,),
    ).fetchall()

    for t in trips:
        t_start = parse_iso(t["start_date"])
        t_end = parse_iso(t["end_date"], end_of_day=True)
        # Fallback to trip_stops dates if start_date/end_date weren't explicitly populated
        if not t_start or not t_end:
            stop_bounds = conn.execute(
                """
                SELECT MIN(arrive_at) AS min_a, MAX(COALESCE(depart_at, arrive_at)) AS max_d
                FROM trip_stops WHERE trip_id = ? AND deleted_at IS NULL
                """,
                (t["id"],),
            ).fetchone()
            if stop_bounds:
                t_start = t_start or parse_iso(stop_bounds["min_a"])
                t_end = t_end or parse_iso(stop_bounds["max_d"], end_of_day=True)
        if not t_start or not t_end:
            continue
        # Allow a +/- 2 day buffer so flight departures just before/after a trip still match
        if b_start_dt.timestamp() <= t_end.timestamp() + 2 * 86400 and b_end_dt.timestamp() >= t_start.timestamp() - 2 * 86400:
            return t["id"]
    return None


def _resolve_user_for_email(
    conn: sqlite3.Connection,
    *,
    explicit_user_id: str | None,
    to_addr: str,
    from_addr: str,
) -> str | None:
    if explicit_user_id:
        return explicit_user_id
    token = extract_inbound_token_from_address(to_addr)
    if token:
        row = conn.execute("SELECT id FROM users WHERE inbound_token = ?", (token,)).fetchone()
        if row:
            return row["id"]
    # Fallback: match sender email to a registered user
    import email.utils

    _, sender = email.utils.parseaddr(from_addr or "")
    if sender:
        row = conn.execute("SELECT id FROM users WHERE email = ?", (sender.lower(),)).fetchone()
        if row:
            return row["id"]
    return None


def _run_parsers(
    conn: sqlite3.Connection,
    extracted,
    *,
    registry: ParserRegistry,
    ai_parser: OpenRouterParser | None,
) -> tuple[ParseResult | None, str, str, int, str | None]:
    """Return ``(result, parse_status, parse_method, needs_dedicated_parser, error_message)``."""
    dedicated_res, dedicated_errors = registry.try_dedicated(extracted)
    if dedicated_res is not None:
        _enrich_with_airports(conn, dedicated_res)
        status = "parsed" if dedicated_res.is_booking else "no_booking"
        return dedicated_res, status, dedicated_res.parse_method, 0, None

    # No dedicated parser matched (or all failed) -> flag for dedicated parser work & try OpenRouter AI
    if ai_parser and ai_parser.configured:
        try:
            ai_res = ai_parser.parse(extracted)
            _enrich_with_airports(conn, ai_res)
            status = "parsed" if ai_res.is_booking else "no_booking"
            return ai_res, status, ai_res.parse_method, 1, ("; ".join(dedicated_errors) or None)
        except OpenRouterError as exc:
            err = "; ".join(dedicated_errors + [str(exc)])
            return None, "failed", "ai:error", 1, err

    err_msg = "; ".join(dedicated_errors) if dedicated_errors else "No dedicated parser matched and OPENROUTER_API_KEY is not configured."
    return None, "pending", "none", 1, err_msg


def ingest_raw_email(
    conn: sqlite3.Connection,
    settings: Settings,
    raw_bytes: bytes,
    *,
    user_id: str | None = None,
    trip_id: str | None = None,
    envelope_to: str | None = None,
    registry: ParserRegistry | None = None,
    ai_parser: OpenRouterParser | None = None,
    allow_duplicate: bool = False,
) -> dict[str, Any]:
    """Persist an inbound email & useful attachments, run parsers (dedicated -> OpenRouter), and create proposals."""
    extracted = extract_email(raw_bytes)
    effective_to = envelope_to or extracted.to_addr
    resolved_user_id = _resolve_user_for_email(
        conn,
        explicit_user_id=user_id,
        to_addr=effective_to,
        from_addr=extracted.from_addr,
    )

    digest = sha256_bytes(raw_bytes)
    if not allow_duplicate:
        existing = conn.execute(
            "SELECT * FROM inbound_emails WHERE sha256 = ? AND COALESCE(user_id, '') = COALESCE(?, '') LIMIT 1",
            (digest, resolved_user_id),
        ).fetchone()
        if existing:
            return {"duplicate": True, "email": dict(existing), "attachments": [], "proposals": []}

    email_id = new_id()
    raw_path, _ = save_raw_email(settings, email_id, raw_bytes)
    now = utc_now()

    reg = registry if registry is not None else DEFAULT_REGISTRY
    ai = (
        ai_parser
        if ai_parser is not None
        else OpenRouterParser(
            api_key=settings.openrouter_api_key,
            model=settings.openrouter_model,
            base_url=settings.openrouter_base_url,
        )
    )

    result, parse_status, parse_method, needs_dedicated, err_msg = _run_parsers(
        conn, extracted, registry=reg, ai_parser=ai
    )

    matched_trip_id = trip_id
    if not matched_trip_id and result and result.is_booking:
        matched_trip_id = _match_user_trip(conn, resolved_user_id, result)

    review_status = "needs_review" if (result and result.is_booking) else "pending"
    extracted_json = json.dumps(result.to_extracted_dict()) if result else None
    parser_name = result.parser_name if result else ""
    confidence = result.confidence if result else None
    parsed_at = now if result else None

    with conn:
        conn.execute(
            """
            INSERT INTO inbound_emails (
                id, user_id, trip_id, message_id, sha256,
                from_addr, to_addr, subject, email_date, sender_domain,
                raw_path, headers_json, text_body, html_body,
                parse_status, parse_method, parser_name, needs_dedicated_parser,
                confidence, extracted_json, error_message, review_status,
                received_at, parsed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                email_id,
                resolved_user_id,
                matched_trip_id,
                extracted.message_id,
                digest,
                extracted.from_addr,
                effective_to,
                extracted.subject,
                extracted.email_date,
                extracted.sender_domain,
                raw_path,
                json.dumps(extracted.headers),
                extracted.text_body,
                extracted.html_body,
                parse_status,
                parse_method,
                parser_name,
                needs_dedicated,
                confidence,
                extracted_json,
                err_msg,
                review_status,
                now,
                parsed_at,
            ),
        )

    # Persist useful attachments (boarding passes, PDFs, QR/barcodes, .pkpass, .ics)
    saved_attachments: list[dict[str, Any]] = []
    for att in extracted.attachments:
        ext = Path(att.filename).suffix
        blob_path, blob_sha = save_blob(settings, att.data, ext=ext)
        att_id = new_id()
        with conn:
            conn.execute(
                """
                INSERT INTO attachments (
                    id, user_id, trip_id, email_id, entity_type, entity_id,
                    filename, content_type, size_bytes, sha256, storage_path,
                    kind, caption, created_at
                ) VALUES (?, ?, ?, ?, 'email', ?, ?, ?, ?, ?, ?, ?, '', ?)
                """,
                (
                    att_id,
                    resolved_user_id,
                    matched_trip_id,
                    email_id,
                    email_id,
                    att.filename,
                    att.content_type,
                    len(att.data),
                    blob_sha,
                    blob_path,
                    att.kind,
                    now,
                ),
            )
        saved_attachments.append(
            {
                "id": att_id,
                "filename": att.filename,
                "content_type": att.content_type,
                "size_bytes": len(att.data),
                "kind": att.kind,
            }
        )

    # Create a reviewable booking_import proposal on the matched trip (if any)
    proposals: list[dict[str, Any]] = []
    if matched_trip_id and result and result.is_booking:
        proposals = persist_reconciliation_proposals(
            conn,
            matched_trip_id,
            [
                {
                    "proposal_type": "booking_import",
                    "severity": "info",
                    "summary": result.summary or f"Booking from {extracted.subject or extracted.from_addr}",
                    "payload": {
                        "auto_applicable": False,
                        "email_id": email_id,
                        "parse_method": parse_method,
                        **result.to_extracted_dict(),
                    },
                }
            ],
            email_id=email_id,
        )

    email_row = row_to_dict(conn.execute("SELECT * FROM inbound_emails WHERE id = ?", (email_id,)).fetchone())
    return {
        "duplicate": False,
        "email": email_row,
        "attachments": saved_attachments,
        "proposals": proposals,
    }


def reparse_saved_email(
    conn: sqlite3.Connection,
    settings: Settings,
    email_id: str,
    *,
    registry: ParserRegistry | None = None,
    ai_parser: OpenRouterParser | None = None,
) -> dict[str, Any]:
    """Re-run parsers on a previously saved raw .eml file (useful as new dedicated parsers are added)."""
    row = row_to_dict(conn.execute("SELECT * FROM inbound_emails WHERE id = ?", (email_id,)).fetchone())
    if not row:
        raise KeyError(f"Email {email_id} not found.")

    raw_bytes = read_data_file(settings, row["raw_path"])
    extracted = extract_email(raw_bytes)

    reg = registry if registry is not None else DEFAULT_REGISTRY
    ai = (
        ai_parser
        if ai_parser is not None
        else OpenRouterParser(
            api_key=settings.openrouter_api_key,
            model=settings.openrouter_model,
            base_url=settings.openrouter_base_url,
        )
    )
    result, parse_status, parse_method, needs_dedicated, err_msg = _run_parsers(
        conn, extracted, registry=reg, ai_parser=ai
    )

    now = utc_now()
    extracted_json = json.dumps(result.to_extracted_dict()) if result else row["extracted_json"]
    parser_name = result.parser_name if result else ""
    confidence = result.confidence if result else row["confidence"]
    matched_trip_id = row["trip_id"]
    if not matched_trip_id and result and result.is_booking:
        matched_trip_id = _match_user_trip(conn, row["user_id"], result)

    with conn:
        conn.execute(
            """
            UPDATE inbound_emails
            SET trip_id = ?,
                parse_status = ?,
                parse_method = ?,
                parser_name = ?,
                needs_dedicated_parser = ?,
                confidence = ?,
                extracted_json = ?,
                error_message = ?,
                parsed_at = ?
            WHERE id = ?
            """,
            (
                matched_trip_id,
                parse_status,
                parse_method,
                parser_name,
                needs_dedicated,
                confidence,
                extracted_json,
                err_msg,
                now,
                email_id,
            ),
        )

    updated = row_to_dict(conn.execute("SELECT * FROM inbound_emails WHERE id = ?", (email_id,)).fetchone())
    assert updated is not None
    return updated
