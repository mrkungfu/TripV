"""Trips CRUD, sync (ETag/version/delta), normalized places/legs/stays/events, stops, and proposals."""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from flask import Blueprint, g, jsonify, make_response, request

from server.auth import get_trip_access, require_auth
from server.db import get_db, new_id, row_to_dict, rows_to_dicts, utc_now
from server.services.reconcile import (
    analyze_trip_reconciliation,
    apply_proposal,
    build_viewer_config,
    load_active_stops,
    persist_reconciliation_proposals,
)
from server.services.trip_store import (
    assemble_trip_config,
    bump_trip_version,
    compute_etag,
    derive_trip_date_bounds,
    ensure_place,
    extract_airport_pair,
    extract_flight_number,
    extract_pin_code,
    insert_event,
    insert_leg,
    insert_stay,
    merge_trip_meta,
    replace_trip_contents,
)

bp = Blueprint("trips", __name__, url_prefix="/api/v1/trips")


def _serialize_trip(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    *,
    role: str,
    stops: list[dict[str, Any]] | None = None,
    include_config: bool = True,
    pending_proposals_count: int | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": row["id"],
        "owner_id": row["owner_id"],
        "role": role,
        "slug": row["slug"],
        "name": json.loads(row["meta_json"] or "{}").get("name") or row["title"],
        "title": row["title"],
        "start_date": row["start_date"],
        "end_date": row["end_date"],
        "calendar_offset": row["calendar_offset"],
        "version": row["version"],
        "etag": row["etag"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "deleted_at": row["deleted_at"],
    }
    if include_config:
        out["config"] = assemble_trip_config(conn, row, include_deleted=True)
    if stops is not None:
        out["stops"] = stops
    if pending_proposals_count is not None:
        out["pending_proposals_count"] = pending_proposals_count
    return out


def _version_conflict(conn: sqlite3.Connection, trip: dict[str, Any], role: str):
    """409 that carries the current trip, so the client can merge without another request."""
    return (
        jsonify(
            {
                "error": "version_conflict",
                "message": "Trip was modified elsewhere. Merge with the current version and retry.",
                "current_version": trip["version"],
                "current_etag": trip["etag"],
                "trip": _serialize_trip(conn, trip, role=role),
            }
        ),
        409,
    )


@bp.get("")
@require_auth
def list_trips():
    """List owned & shared trips. Supports ``?since=<iso>&include_deleted=1`` for delta sync.

    ``since`` is inclusive: timestamps have one-second resolution, so a change made in the same
    second as the last sync is sent again rather than missed.
    """
    conn = get_db()
    uid = g.current_user["id"]
    since = request.args.get("since")
    include_deleted = request.args.get("include_deleted", "0").lower() in ("1", "true", "yes")
    include_config = request.args.get("include_config", "0").lower() in ("1", "true", "yes")
    now = utc_now()

    where_deleted = "" if include_deleted else "AND t.deleted_at IS NULL"
    where_since = "AND t.updated_at >= ?" if since else ""

    params: list[Any] = [uid]
    if since:
        params.append(since)

    owned = conn.execute(
        f"""
        SELECT t.* FROM trips t
        WHERE t.owner_id = ? {where_deleted} {where_since}
        ORDER BY t.updated_at DESC
        """,
        params,
    ).fetchall()

    shared_params: list[Any] = [uid, now]
    if since:
        shared_params.append(since)
    shared = conn.execute(
        f"""
        SELECT t.*, s.role AS shared_role
        FROM trip_shares s
        JOIN trips t ON t.id = s.trip_id
        WHERE s.shared_with_user_id = ?
          AND s.revoked_at IS NULL
          AND (s.expires_at IS NULL OR s.expires_at > ?)
          {where_deleted}
          {where_since}
        ORDER BY t.updated_at DESC
        """,
        shared_params,
    ).fetchall()

    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for r in owned:
        d = dict(r)
        seen.add(d["id"])
        items.append(_serialize_trip(conn, d, role="owner", include_config=include_config))
    for r in shared:
        d = dict(r)
        if d["id"] in seen:
            continue
        seen.add(d["id"])
        items.append(_serialize_trip(conn, d, role=d["shared_role"], include_config=include_config))

    return jsonify({"trips": items, "server_time": now})


@bp.post("")
@require_auth
def create_trip():
    """Create a trip — works with a full tripv config OR just city stops (no bookings yet).

    A client may choose the trip's ``id`` (a UUID). Repeating the request then returns the trip
    that already exists (200) instead of creating a duplicate.
    """
    body = request.get_json(silent=True) or {}
    cfg_raw = body.get("config") if isinstance(body.get("config"), dict) else {}
    title = str(body.get("title") or cfg_raw.get("title") or "").strip()
    if not title:
        return jsonify({"error": "missing_title", "message": "Trip title is required."}), 400

    stops_in = body.get("stops") if isinstance(body.get("stops"), list) else []
    conn = get_db()
    trip_id = new_id()
    if body.get("id"):
        try:
            trip_id = str(uuid.UUID(str(body["id"])))
        except ValueError:
            return jsonify({"error": "invalid_id", "message": "id must be a UUID."}), 400
        taken = row_to_dict(conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone())
        if taken:
            if taken["owner_id"] != g.current_user["id"] or taken["deleted_at"]:
                return jsonify({"error": "id_taken", "message": "That trip id is already used."}), 409
            return jsonify({"trip": _serialize_trip(conn, taken, role="owner")})
    now = utc_now()
    slug = str(body.get("slug") or "").strip() or None
    cal_off = body.get("calendar_offset", cfg_raw.get("calendarOffset"))
    focus = body.get("focus", cfg_raw.get("focus"))
    focus_json = json.dumps(focus) if isinstance(focus, list) else None

    try:
        with conn:
            conn.execute(
                """
                INSERT INTO trips (
                    id, owner_id, slug, title, start_date, end_date, calendar_offset,
                    focus_json, meta_json, version, etag, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'pending', ?, ?)
                """,
                (
                    trip_id,
                    g.current_user["id"],
                    slug,
                    title,
                    body.get("start_date"),
                    body.get("end_date"),
                    cal_off,
                    focus_json,
                    merge_trip_meta(None, name=body.get("name"), cfg=cfg_raw),
                    now,
                    now,
                ),
            )
            if cfg_raw:
                replace_trip_contents(conn, trip_id, cfg_raw, now=now)

            for idx, st in enumerate(stops_in):
                if not isinstance(st, dict):
                    continue
                pk = str(st.get("place_key") or f"stop{idx + 1}").strip()
                name = str(st.get("name") or pk).strip()
                conn.execute(
                    """
                    INSERT INTO trip_stops (
                        id, trip_id, place_key, name, region, country_code, lat, lon, utc_offset,
                        arrive_at, depart_at, sort_order, source, locked, notes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_id(),
                        trip_id,
                        pk,
                        name,
                        str(st.get("region") or ""),
                        str(st.get("country_code") or ""),
                        st.get("lat"),
                        st.get("lon"),
                        st.get("utc_offset"),
                        st.get("arrive_at"),
                        st.get("depart_at"),
                        int(st.get("sort_order", idx)),
                        str(st.get("source") or "manual"),
                        1 if st.get("locked") else 0,
                        str(st.get("notes") or ""),
                        now,
                        now,
                    ),
                )

            d0, d1 = derive_trip_date_bounds(conn, trip_id)
            start_date = body.get("start_date") or d0
            end_date = body.get("end_date") or d1
            tmp_row = row_to_dict(conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone())
            assert tmp_row is not None
            assembled = assemble_trip_config(conn, tmp_row, include_deleted=True)
            etag = compute_etag(assembled, 1)
            conn.execute(
                "UPDATE trips SET start_date = ?, end_date = ?, etag = ? WHERE id = ?",
                (start_date, end_date, etag, trip_id),
            )
    except (ValueError, sqlite3.IntegrityError) as exc:
        return jsonify({"error": "invalid_trip_data", "message": str(exc)}), 400

    trip_row = row_to_dict(conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone())
    assert trip_row is not None
    stops = load_active_stops(conn, trip_id)
    resp = make_response(
        jsonify({"trip": _serialize_trip(conn, trip_row, role="owner", stops=stops, pending_proposals_count=0)}),
        201,
    )
    resp.headers["ETag"] = f'"{etag}"'
    return resp


@bp.get("/<trip_id>")
@require_auth
def get_trip(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404

    inm = request.headers.get("If-None-Match", "").strip('"')
    if inm and inm == trip["etag"]:
        return "", 304

    stops = load_active_stops(conn, trip_id)
    pending_cnt = conn.execute(
        "SELECT COUNT(*) FROM trip_proposals WHERE trip_id = ? AND status = 'pending'",
        (trip_id,),
    ).fetchone()[0]
    resp = make_response(
        jsonify({"trip": _serialize_trip(conn, trip, role=role, stops=stops, pending_proposals_count=pending_cnt)})
    )
    resp.headers["ETag"] = f'"{trip["etag"]}"'
    return resp


@bp.put("/<trip_id>")
@require_auth
def update_trip(trip_id: str):
    """Update trip metadata and/or full config with optimistic concurrency (``base_version`` or ``If-Match``)."""
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access to this trip."}), 403

    body = request.get_json(silent=True) or {}

    if_match = request.headers.get("If-Match", "").strip('"')
    if if_match and if_match != trip["etag"]:
        return _version_conflict(conn, trip, role)
    if "base_version" in body and int(body["base_version"]) != int(trip["version"]):
        return _version_conflict(conn, trip, role)

    # A config is the whole trip, so optional keys missing from it were removed.
    cfg_in = body.get("config") if isinstance(body.get("config"), dict) else None
    new_title = str(body.get("title") or (cfg_in.get("title") if cfg_in else None) or trip["title"]).strip()
    cal_off = body.get(
        "calendar_offset",
        cfg_in.get("calendarOffset") if cfg_in is not None else trip["calendar_offset"],
    )
    focus_val = body.get("focus", cfg_in.get("focus") if cfg_in is not None else None)
    if isinstance(focus_val, list):
        focus_json = json.dumps(focus_val)
    else:
        focus_json = None if cfg_in is not None else trip["focus_json"]
    meta_json = merge_trip_meta(trip["meta_json"], name=body.get("name"), cfg=cfg_in)
    now = utc_now()

    try:
        with conn:
            # take the write lock, then make sure nobody saved since the version check above
            conn.execute("BEGIN IMMEDIATE")
            latest = row_to_dict(conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone())
            assert latest is not None
            if latest["version"] != trip["version"]:
                return _version_conflict(conn, latest, role)
            if cfg_in is not None:
                replace_trip_contents(conn, trip_id, cfg_in, now=now)
            conn.execute(
                "UPDATE trips SET title = ?, calendar_offset = ?, focus_json = ?, meta_json = ? WHERE id = ?",
                (new_title, cal_off, focus_json, meta_json, trip_id),
            )
            if "start_date" in body or "end_date" in body:
                conn.execute(
                    "UPDATE trips SET start_date = ?, end_date = ? WHERE id = ?",
                    (body.get("start_date", trip["start_date"]), body.get("end_date", trip["end_date"]), trip_id),
                )
            updated = bump_trip_version(
                conn,
                trip_id,
                now=now,
                recompute_dates=("start_date" not in body and "end_date" not in body),
            )
    except (ValueError, sqlite3.IntegrityError) as exc:
        return jsonify({"error": "invalid_trip_data", "message": str(exc)}), 400

    stops = load_active_stops(conn, trip_id)
    assembled = assemble_trip_config(conn, updated, include_deleted=True)
    proposals: list[dict[str, Any]] = []
    if body.get("reconcile", True) and stops:
        candidates = analyze_trip_reconciliation(stops, assembled)
        if candidates:
            proposals = persist_reconciliation_proposals(
                conn,
                trip_id,
                candidates,
                auto_apply_unlocked=bool(body.get("auto_apply_unlocked", False)),
            )
            stops = load_active_stops(conn, trip_id)
            updated = row_to_dict(conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone())
            assert updated is not None

    pending_cnt = conn.execute(
        "SELECT COUNT(*) FROM trip_proposals WHERE trip_id = ? AND status = 'pending'",
        (trip_id,),
    ).fetchone()[0]
    resp = make_response(
        jsonify(
            {
                "trip": _serialize_trip(conn, updated, role=role, stops=stops, pending_proposals_count=pending_cnt),
                "new_proposals": proposals,
            }
        )
    )
    resp.headers["ETag"] = f'"{updated["etag"]}"'
    return resp


@bp.delete("/<trip_id>")
@require_auth
def delete_trip(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role != "owner":
        return jsonify({"error": "forbidden", "message": "Only the trip owner can delete it."}), 403

    now = utc_now()
    with conn:
        conn.execute(
            "UPDATE trips SET deleted_at = ?, updated_at = ?, version = version + 1 WHERE id = ?",
            (now, now, trip_id),
        )
    return jsonify({"ok": True, "deleted_at": now})


@bp.get("/<trip_id>/viewer-config")
@require_auth
def get_viewer_config(trip_id: str):
    """Return tripv viewer-ready JSON (synthesizes gap legs if the trip only has city stops so far)."""
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    stops = load_active_stops(conn, trip_id)
    return jsonify(build_viewer_config(conn, trip, stops))


# ---------- Granular normalized CRUD: Places ----------

@bp.get("/<trip_id>/places")
@require_auth
def list_places(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    rows = conn.execute(
        "SELECT * FROM trip_places WHERE trip_id = ? ORDER BY sort_order ASC, place_key ASC",
        (trip_id,),
    ).fetchall()
    return jsonify({"places": rows_to_dicts(rows)})


@bp.put("/<trip_id>/places/<place_key>")
@require_auth
def upsert_place(trip_id: str, place_key: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    body = request.get_json(silent=True) or {}
    now = utc_now()
    with conn:
        place = ensure_place(conn, trip_id, place_key, body, now=now)
        updated_trip = bump_trip_version(conn, trip_id, now=now, recompute_dates=False)
    return jsonify({"place": place, "trip_version": updated_trip["version"]})


@bp.delete("/<trip_id>/places/<place_key>")
@require_auth
def delete_place(trip_id: str, place_key: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    try:
        with conn:
            cur = conn.execute(
                "DELETE FROM trip_places WHERE trip_id = ? AND place_key = ?",
                (trip_id, place_key),
            )
            if cur.rowcount == 0:
                return jsonify({"error": "not_found", "message": "Place not found."}), 404
            updated_trip = bump_trip_version(conn, trip_id, recompute_dates=False)
    except sqlite3.IntegrityError:
        return (
            jsonify(
                {
                    "error": "place_in_use",
                    "message": f'Place "{place_key}" is still referenced by legs, stays, or events.',
                }
            ),
            409,
        )
    return jsonify({"ok": True, "trip_version": updated_trip["version"]})


# ---------- Granular normalized CRUD: Legs (transport) ----------

@bp.get("/<trip_id>/legs")
@require_auth
def list_legs(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    include_deleted = request.args.get("include_deleted", "0").lower() in ("1", "true", "yes")
    clause = "" if include_deleted else "AND deleted_at IS NULL"
    rows = conn.execute(
        f"SELECT * FROM trip_legs WHERE trip_id = ? {clause} ORDER BY sort_order ASC, dep_at ASC",
        (trip_id,),
    ).fetchall()
    return jsonify({"legs": rows_to_dicts(rows)})


@bp.post("/<trip_id>/legs")
@require_auth
def create_leg(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    body = request.get_json(silent=True) or {}
    now = utc_now()
    try:
        with conn:
            leg = insert_leg(conn, trip_id, body, now=now)
            updated_trip = bump_trip_version(conn, trip_id, now=now)
    except ValueError as exc:
        return jsonify({"error": "invalid_leg", "message": str(exc)}), 400
    return jsonify({"leg": leg, "trip_version": updated_trip["version"]}), 201


@bp.patch("/<trip_id>/legs/<leg_id>")
@require_auth
def update_leg(trip_id: str, leg_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    existing = row_to_dict(
        conn.execute("SELECT * FROM trip_legs WHERE id = ? AND trip_id = ?", (leg_id, trip_id)).fetchone()
    )
    if not existing:
        return jsonify({"error": "not_found", "message": "Leg not found."}), 404

    body = request.get_json(silent=True) or {}
    field_map = {
        "client_id": "client_id",
        "mode": "mode",
        "from": "from_place_key",
        "from_place_key": "from_place_key",
        "to": "to_place_key",
        "to_place_key": "to_place_key",
        "dep": "dep_at",
        "dep_at": "dep_at",
        "arr": "arr_at",
        "arr_at": "arr_at",
        "origDep": "orig_dep_at",
        "orig_dep_at": "orig_dep_at",
        "origArr": "orig_arr_at",
        "orig_arr_at": "orig_arr_at",
        "title": "title",
        "op": "operator",
        "operator": "operator",
        "flightNumber": "flight_number",
        "flight_number": "flight_number",
        "depAirport": "dep_airport",
        "dep_airport": "dep_airport",
        "arrAirport": "arr_airport",
        "arr_airport": "arr_airport",
        "depTerminal": "dep_terminal",
        "dep_terminal": "dep_terminal",
        "depGate": "dep_gate",
        "dep_gate": "dep_gate",
        "arrTerminal": "arr_terminal",
        "arr_terminal": "arr_terminal",
        "arrGate": "arr_gate",
        "arr_gate": "arr_gate",
        "baggageClaim": "baggage_claim",
        "baggage_claim": "baggage_claim",
        "conf": "confirmation",
        "confirmation": "confirmation",
        "seat": "seat",
        "phone": "phone",
        "depAddr": "dep_addr",
        "dep_addr": "dep_addr",
        "arrAddr": "arr_addr",
        "arr_addr": "arr_addr",
        "warn": "warn",
        "det": "details",
        "details": "details",
        "sort_order": "sort_order",
        "deleted_at": "deleted_at",
    }
    updates: dict[str, Any] = {}
    for k, col in field_map.items():
        if k in body:
            updates[col] = body[k]
    if "operator" in updates and "flight_number" not in updates and (updates.get("mode") or existing["mode"]) == "flight":
        fn = extract_flight_number(updates["operator"])
        if fn:
            updates["flight_number"] = fn
    if "title" in updates and (updates.get("mode") or existing["mode"]) == "flight":
        ap0, ap1 = extract_airport_pair(updates["title"])
        if ap0 and "dep_airport" not in updates:
            updates["dep_airport"] = ap0
        if ap1 and "arr_airport" not in updates:
            updates["arr_airport"] = ap1
    if not updates:
        return jsonify({"error": "no_fields", "message": "Nothing to update."}), 400

    now = utc_now()
    updates["updated_at"] = now
    sets = [f"{col} = ?" for col in updates]
    vals = list(updates.values()) + [leg_id, trip_id]
    with conn:
        conn.execute(f"UPDATE trip_legs SET {', '.join(sets)} WHERE id = ? AND trip_id = ?", vals)
        updated_trip = bump_trip_version(conn, trip_id, now=now)

    leg = row_to_dict(conn.execute("SELECT * FROM trip_legs WHERE id = ?", (leg_id,)).fetchone())
    return jsonify({"leg": leg, "trip_version": updated_trip["version"]})


@bp.delete("/<trip_id>/legs/<leg_id>")
@require_auth
def delete_leg(trip_id: str, leg_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    now = utc_now()
    with conn:
        cur = conn.execute(
            "UPDATE trip_legs SET deleted_at = ?, updated_at = ? WHERE id = ? AND trip_id = ? AND deleted_at IS NULL",
            (now, now, leg_id, trip_id),
        )
        if cur.rowcount == 0:
            return jsonify({"error": "not_found", "message": "Leg not found."}), 404
        updated_trip = bump_trip_version(conn, trip_id, now=now)
    return jsonify({"ok": True, "deleted_at": now, "trip_version": updated_trip["version"]})


# ---------- Granular normalized CRUD: Stays (lodging) ----------

@bp.get("/<trip_id>/stays")
@require_auth
def list_stays(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    include_deleted = request.args.get("include_deleted", "0").lower() in ("1", "true", "yes")
    clause = "" if include_deleted else "AND deleted_at IS NULL"
    rows = conn.execute(
        f"SELECT * FROM trip_stays WHERE trip_id = ? {clause} ORDER BY sort_order ASC, check_in_at ASC",
        (trip_id,),
    ).fetchall()
    return jsonify({"stays": rows_to_dicts(rows)})


@bp.post("/<trip_id>/stays")
@require_auth
def create_stay(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    body = request.get_json(silent=True) or {}
    now = utc_now()
    try:
        with conn:
            stay = insert_stay(conn, trip_id, body, now=now)
            updated_trip = bump_trip_version(conn, trip_id, now=now)
    except ValueError as exc:
        return jsonify({"error": "invalid_stay", "message": str(exc)}), 400
    return jsonify({"stay": stay, "trip_version": updated_trip["version"]}), 201


@bp.patch("/<trip_id>/stays/<stay_id>")
@require_auth
def update_stay(trip_id: str, stay_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    if not conn.execute("SELECT 1 FROM trip_stays WHERE id = ? AND trip_id = ?", (stay_id, trip_id)).fetchone():
        return jsonify({"error": "not_found", "message": "Stay not found."}), 404

    body = request.get_json(silent=True) or {}
    field_map = {
        "client_id": "client_id",
        "place": "place_key",
        "place_key": "place_key",
        "name": "name",
        "in": "check_in_at",
        "check_in_at": "check_in_at",
        "out": "check_out_at",
        "check_out_at": "check_out_at",
        "addr": "address",
        "address": "address",
        "lat": "lat",
        "lon": "lon",
        "googlePlaceId": "google_place_id",
        "google_place_id": "google_place_id",
        "phone": "phone",
        "conf": "confirmation",
        "confirmation": "confirmation",
        "pinCode": "pin_code",
        "pin_code": "pin_code",
        "warn": "warn",
        "det": "details",
        "details": "details",
        "sort_order": "sort_order",
        "deleted_at": "deleted_at",
    }
    updates: dict[str, Any] = {}
    for k, col in field_map.items():
        if k in body:
            updates[col] = body[k]
    if "details" in updates and "pin_code" not in updates:
        pin = extract_pin_code(updates["details"])
        if pin:
            updates["pin_code"] = pin
    if not updates:
        return jsonify({"error": "no_fields", "message": "Nothing to update."}), 400

    now = utc_now()
    updates["updated_at"] = now
    sets = [f"{col} = ?" for col in updates]
    vals = list(updates.values()) + [stay_id, trip_id]
    with conn:
        conn.execute(f"UPDATE trip_stays SET {', '.join(sets)} WHERE id = ? AND trip_id = ?", vals)
        updated_trip = bump_trip_version(conn, trip_id, now=now)

    stay = row_to_dict(conn.execute("SELECT * FROM trip_stays WHERE id = ?", (stay_id,)).fetchone())
    return jsonify({"stay": stay, "trip_version": updated_trip["version"]})


@bp.delete("/<trip_id>/stays/<stay_id>")
@require_auth
def delete_stay(trip_id: str, stay_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    now = utc_now()
    with conn:
        cur = conn.execute(
            "UPDATE trip_stays SET deleted_at = ?, updated_at = ? WHERE id = ? AND trip_id = ? AND deleted_at IS NULL",
            (now, now, stay_id, trip_id),
        )
        if cur.rowcount == 0:
            return jsonify({"error": "not_found", "message": "Stay not found."}), 404
        updated_trip = bump_trip_version(conn, trip_id, now=now)
    return jsonify({"ok": True, "deleted_at": now, "trip_version": updated_trip["version"]})


# ---------- Granular normalized CRUD: Events (activities / notes / gapnotes) ----------

@bp.get("/<trip_id>/events")
@require_auth
def list_events(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    include_deleted = request.args.get("include_deleted", "0").lower() in ("1", "true", "yes")
    clause = "" if include_deleted else "AND deleted_at IS NULL"
    rows = conn.execute(
        f"SELECT * FROM trip_events WHERE trip_id = ? {clause} ORDER BY sort_order ASC, start_at ASC",
        (trip_id,),
    ).fetchall()
    return jsonify({"events": rows_to_dicts(rows)})


@bp.post("/<trip_id>/events")
@require_auth
def create_event(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    body = request.get_json(silent=True) or {}
    now = utc_now()
    try:
        with conn:
            ev = insert_event(conn, trip_id, body, now=now)
            updated_trip = bump_trip_version(conn, trip_id, now=now)
    except ValueError as exc:
        return jsonify({"error": "invalid_event", "message": str(exc)}), 400
    return jsonify({"event": ev, "trip_version": updated_trip["version"]}), 201


@bp.patch("/<trip_id>/events/<event_id>")
@require_auth
def update_event(trip_id: str, event_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    if not conn.execute("SELECT 1 FROM trip_events WHERE id = ? AND trip_id = ?", (event_id, trip_id)).fetchone():
        return jsonify({"error": "not_found", "message": "Event not found."}), 404

    body = request.get_json(silent=True) or {}
    field_map = {
        "client_id": "client_id",
        "kind": "kind",
        "place": "place_key",
        "place_key": "place_key",
        "title": "title",
        "start": "start_at",
        "start_at": "start_at",
        "end": "end_at",
        "end_at": "end_at",
        "off": "utc_offset",
        "utc_offset": "utc_offset",
        "addr": "address",
        "address": "address",
        "lat": "lat",
        "lon": "lon",
        "googlePlaceId": "google_place_id",
        "google_place_id": "google_place_id",
        "phone": "phone",
        "conf": "confirmation",
        "confirmation": "confirmation",
        "warn": "warn",
        "det": "details",
        "details": "details",
        "sort_order": "sort_order",
        "deleted_at": "deleted_at",
    }
    updates: dict[str, Any] = {}
    for k, col in field_map.items():
        if k in body:
            updates[col] = body[k]
    if not updates:
        return jsonify({"error": "no_fields", "message": "Nothing to update."}), 400

    now = utc_now()
    updates["updated_at"] = now
    sets = [f"{col} = ?" for col in updates]
    vals = list(updates.values()) + [event_id, trip_id]
    with conn:
        conn.execute(f"UPDATE trip_events SET {', '.join(sets)} WHERE id = ? AND trip_id = ?", vals)
        updated_trip = bump_trip_version(conn, trip_id, now=now)

    ev = row_to_dict(conn.execute("SELECT * FROM trip_events WHERE id = ?", (event_id,)).fetchone())
    return jsonify({"event": ev, "trip_version": updated_trip["version"]})


@bp.delete("/<trip_id>/events/<event_id>")
@require_auth
def delete_event(trip_id: str, event_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    now = utc_now()
    with conn:
        cur = conn.execute(
            "UPDATE trip_events SET deleted_at = ?, updated_at = ? WHERE id = ? AND trip_id = ? AND deleted_at IS NULL",
            (now, now, event_id, trip_id),
        )
        if cur.rowcount == 0:
            return jsonify({"error": "not_found", "message": "Event not found."}), 404
        updated_trip = bump_trip_version(conn, trip_id, now=now)
    return jsonify({"ok": True, "deleted_at": now, "trip_version": updated_trip["version"]})


# ---------- City stops (booking-free trip planning) ----------

@bp.get("/<trip_id>/stops")
@require_auth
def list_stops(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    return jsonify({"stops": load_active_stops(conn, trip_id)})


@bp.post("/<trip_id>/stops")
@require_auth
def create_stop(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    body = request.get_json(silent=True) or {}
    name = str(body.get("name") or "").strip()
    place_key = str(body.get("place_key") or "").strip()
    if not name:
        return jsonify({"error": "missing_name", "message": "Stop city/place name is required."}), 400
    if not place_key:
        place_key = "".join(ch for ch in name.lower() if ch.isalnum())[:12] or "stop"

    now = utc_now()
    stop_id = new_id()
    max_order = conn.execute(
        "SELECT COALESCE(MAX(sort_order), -1) FROM trip_stops WHERE trip_id = ? AND deleted_at IS NULL",
        (trip_id,),
    ).fetchone()[0]

    with conn:
        conn.execute(
            """
            INSERT INTO trip_stops (
                id, trip_id, place_key, name, region, country_code, lat, lon, utc_offset,
                arrive_at, depart_at, sort_order, source, locked, notes, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                stop_id,
                trip_id,
                place_key,
                name,
                str(body.get("region") or ""),
                str(body.get("country_code") or ""),
                body.get("lat"),
                body.get("lon"),
                body.get("utc_offset"),
                body.get("arrive_at"),
                body.get("depart_at"),
                int(body.get("sort_order", max_order + 1)),
                str(body.get("source") or "manual"),
                1 if body.get("locked") else 0,
                str(body.get("notes") or ""),
                now,
                now,
            ),
        )
        bump_trip_version(conn, trip_id, now=now, recompute_dates=False)

    stop = row_to_dict(conn.execute("SELECT * FROM trip_stops WHERE id = ?", (stop_id,)).fetchone())
    return jsonify({"stop": stop}), 201


@bp.patch("/<trip_id>/stops/<stop_id>")
@require_auth
def update_stop(trip_id: str, stop_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    body = request.get_json(silent=True) or {}
    allowed = (
        "place_key",
        "name",
        "region",
        "country_code",
        "lat",
        "lon",
        "utc_offset",
        "arrive_at",
        "depart_at",
        "sort_order",
        "locked",
        "notes",
    )
    sets: list[str] = []
    vals: list[Any] = []
    for k in allowed:
        if k in body:
            sets.append(f"{k} = ?")
            vals.append(int(bool(body[k])) if k == "locked" else body[k])
    if not sets:
        return jsonify({"error": "no_fields", "message": "No updatable fields provided."}), 400

    now = utc_now()
    sets.append("updated_at = ?")
    vals.extend([now, stop_id, trip_id])
    with conn:
        cur = conn.execute(
            f"UPDATE trip_stops SET {', '.join(sets)} WHERE id = ? AND trip_id = ? AND deleted_at IS NULL",
            vals,
        )
        if cur.rowcount == 0:
            return jsonify({"error": "not_found", "message": "Stop not found."}), 404
        bump_trip_version(conn, trip_id, now=now, recompute_dates=False)

    stop = row_to_dict(conn.execute("SELECT * FROM trip_stops WHERE id = ?", (stop_id,)).fetchone())
    return jsonify({"stop": stop})


@bp.delete("/<trip_id>/stops/<stop_id>")
@require_auth
def delete_stop(trip_id: str, stop_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    now = utc_now()
    with conn:
        cur = conn.execute(
            "UPDATE trip_stops SET deleted_at = ?, updated_at = ? WHERE id = ? AND trip_id = ? AND deleted_at IS NULL",
            (now, now, stop_id, trip_id),
        )
        if cur.rowcount == 0:
            return jsonify({"error": "not_found", "message": "Stop not found."}), 404
        bump_trip_version(conn, trip_id, now=now, recompute_dates=False)
    return jsonify({"ok": True})


# ---------- Reconciliation & Proposals ----------

@bp.post("/<trip_id>/reconcile")
@require_auth
def reconcile_trip(trip_id: str):
    """Analyze bookings against city stops and create proposals/alerts (or auto-apply unlocked shifts)."""
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    body = request.get_json(silent=True) or {}
    auto_apply = bool(body.get("auto_apply_unlocked", False))
    stops = load_active_stops(conn, trip_id)
    cfg = assemble_trip_config(conn, trip, include_deleted=True)
    candidates = analyze_trip_reconciliation(stops, cfg)
    created = persist_reconciliation_proposals(
        conn, trip_id, candidates, auto_apply_unlocked=auto_apply
    )
    return jsonify({"analyzed_count": len(candidates), "created_proposals": created, "stops": load_active_stops(conn, trip_id)})


@bp.get("/<trip_id>/proposals")
@require_auth
def list_proposals(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404

    status = request.args.get("status")
    if status:
        rows = conn.execute(
            "SELECT * FROM trip_proposals WHERE trip_id = ? AND status = ? ORDER BY created_at DESC",
            (trip_id, status),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM trip_proposals WHERE trip_id = ? ORDER BY created_at DESC",
            (trip_id,),
        ).fetchall()

    out = []
    for r in rows_to_dicts(rows):
        r["payload"] = json.loads(r.pop("payload_json") or "{}")
        out.append(r)
    return jsonify({"proposals": out})


@bp.post("/<trip_id>/proposals/<proposal_id>/resolve")
@require_auth
def resolve_proposal_route(trip_id: str, proposal_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404
    if role not in ("owner", "editor"):
        return jsonify({"error": "forbidden", "message": "Read-only access."}), 403

    proposal = row_to_dict(
        conn.execute(
            "SELECT * FROM trip_proposals WHERE id = ? AND trip_id = ?",
            (proposal_id, trip_id),
        ).fetchone()
    )
    if not proposal:
        return jsonify({"error": "not_found", "message": "Proposal not found."}), 404
    if proposal["status"] != "pending":
        return jsonify({"error": "already_resolved", "message": f"Proposal is already {proposal['status']}."}), 409

    body = request.get_json(silent=True) or {}
    action = str(body.get("action") or "").lower()
    if action not in ("approve", "dismiss"):
        return jsonify({"error": "invalid_action", "message": 'action must be "approve" or "dismiss".'}), 400

    if action == "dismiss":
        now = utc_now()
        with conn:
            conn.execute(
                "UPDATE trip_proposals SET status = 'dismissed', resolved_at = ?, resolved_by = ? WHERE id = ?",
                (now, g.current_user["id"], proposal_id),
            )
        updated = row_to_dict(conn.execute("SELECT * FROM trip_proposals WHERE id = ?", (proposal_id,)).fetchone())
    else:
        updated = apply_proposal(conn, trip=trip, proposal=proposal, user_id=g.current_user["id"])

    assert updated is not None
    updated["payload"] = json.loads(updated.pop("payload_json") or "{}")
    return jsonify({"proposal": updated})
