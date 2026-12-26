"""Relational SQLite persistence and UI-JSON serialization for trips, places, legs, stays, and events."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any

from server.db import new_id, row_to_dict, rows_to_dicts, utc_now

_FLIGHT_OP_RE = re.compile(r"^\s*([A-Z][A-Z0-9]|[A-Z0-9][A-Z])\s*(\d{1,4})\b")
_AIRPORT_TITLE_RE = re.compile(r"^\s*([A-Z]{3})\s*(?:→|->|–|—|-|to)\s*([A-Z]{3})\b")
_PIN_RE = re.compile(r"\bPIN(?:\s+Code)?\s*[:#]\s*([A-Z0-9-]{3,12})\b", re.IGNORECASE)

_LEG_KNOWN_KEYS = {
    "id",
    "server_id",
    "mode",
    "from",
    "to",
    "dep",
    "arr",
    "origDep",
    "origArr",
    "title",
    "op",
    "flightNumber",
    "depAirport",
    "arrAirport",
    "from_airport",
    "to_airport",
    "depTerminal",
    "depGate",
    "arrTerminal",
    "arrGate",
    "baggageClaim",
    "conf",
    "seat",
    "phone",
    "depAddr",
    "arrAddr",
    "warn",
    "det",
    "deleted",
    "deletedAt",
    "sourceEmailId",
}

_STAY_KNOWN_KEYS = {
    "id",
    "server_id",
    "place",
    "name",
    "in",
    "out",
    "addr",
    "lat",
    "lon",
    "googlePlaceId",
    "phone",
    "conf",
    "pinCode",
    "warn",
    "det",
    "deleted",
    "deletedAt",
    "sourceEmailId",
}

_EVENT_KNOWN_KEYS = {
    "id",
    "server_id",
    "kind",
    "place",
    "title",
    "start",
    "end",
    "off",
    "addr",
    "lat",
    "lon",
    "googlePlaceId",
    "phone",
    "conf",
    "warn",
    "det",
    "deleted",
    "deletedAt",
    "sourceEmailId",
}


def extract_flight_number(operator: str | None) -> str | None:
    if not operator:
        return None
    m = _FLIGHT_OP_RE.match(operator)
    return f"{m.group(1)}{m.group(2)}" if m else None


def extract_airport_pair(title: str | None) -> tuple[str | None, str | None]:
    if not title:
        return None, None
    m = _AIRPORT_TITLE_RE.match(title)
    return (m.group(1), m.group(2)) if m else (None, None)


def extract_pin_code(details: str | None) -> str:
    if not details:
        return ""
    m = _PIN_RE.search(details)
    return m.group(1) if m else ""


def compute_etag(payload: Any, version: int) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(f"v{version}:{encoded}".encode("utf-8")).hexdigest()[:16]


def serialize_place_row(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "n": row["name"],
        "r": row["region"] or "",
        "cc": row["country_code"] or "",
        "lat": row["lat"],
        "lon": row["lon"],
        "off": row["utc_offset"],
    }
    if row.get("color"):
        out["c"] = row["color"]
    if row.get("label_json"):
        out["lbl"] = json.loads(row["label_json"])
    return out


def serialize_leg_row(row: dict[str, Any], *, include_server_id: bool = False) -> dict[str, Any]:
    extra = json.loads(row.get("extra_json") or "{}")
    out: dict[str, Any] = dict(extra)
    if row.get("client_id"):
        out["id"] = row["client_id"]
    if include_server_id:
        out["server_id"] = row["id"]
    out["mode"] = row["mode"]
    out["from"] = row["from_place_key"]
    out["to"] = row["to_place_key"]
    out["dep"] = row["dep_at"]
    out["arr"] = row["arr_at"]
    if row.get("title"):
        out["title"] = row["title"]
    if row.get("operator"):
        out["op"] = row["operator"]
    if row.get("confirmation"):
        out["conf"] = row["confirmation"]
    if row.get("seat"):
        out["seat"] = row["seat"]
    if row.get("phone"):
        out["phone"] = row["phone"]
    if row.get("dep_addr"):
        out["depAddr"] = row["dep_addr"]
    if row.get("arr_addr"):
        out["arrAddr"] = row["arr_addr"]
    if row.get("warn"):
        out["warn"] = row["warn"]
    if row.get("details"):
        out["det"] = row["details"]
    if row.get("orig_dep_at"):
        out["origDep"] = row["orig_dep_at"]
    if row.get("orig_arr_at"):
        out["origArr"] = row["orig_arr_at"]
    if row.get("deleted_at"):
        out["deleted"] = True
        out["deletedAt"] = row["deleted_at"]
    return out


def serialize_stay_row(row: dict[str, Any], *, include_server_id: bool = False) -> dict[str, Any]:
    extra = json.loads(row.get("extra_json") or "{}")
    out: dict[str, Any] = dict(extra)
    if row.get("client_id"):
        out["id"] = row["client_id"]
    if include_server_id:
        out["server_id"] = row["id"]
    out["place"] = row["place_key"]
    out["name"] = row["name"]
    out["in"] = row["check_in_at"]
    out["out"] = row["check_out_at"]
    if row.get("address"):
        out["addr"] = row["address"]
    if row.get("lat") is not None and row.get("lon") is not None:
        out["lat"] = row["lat"]
        out["lon"] = row["lon"]
    if row.get("phone"):
        out["phone"] = row["phone"]
    if row.get("confirmation"):
        out["conf"] = row["confirmation"]
    if row.get("warn"):
        out["warn"] = row["warn"]
    if row.get("details"):
        out["det"] = row["details"]
    if row.get("deleted_at"):
        out["deleted"] = True
        out["deletedAt"] = row["deleted_at"]
    return out


def serialize_event_row(row: dict[str, Any], *, include_server_id: bool = False) -> dict[str, Any]:
    extra = json.loads(row.get("extra_json") or "{}")
    out: dict[str, Any] = dict(extra)
    if row.get("client_id"):
        out["id"] = row["client_id"]
    if include_server_id:
        out["server_id"] = row["id"]
    out["kind"] = row["kind"]
    out["place"] = row["place_key"]
    out["title"] = row["title"]
    out["start"] = row["start_at"]
    if row.get("end_at"):
        out["end"] = row["end_at"]
    if row.get("utc_offset") is not None:
        out["off"] = row["utc_offset"]
    if row.get("address"):
        out["addr"] = row["address"]
    if row.get("lat") is not None and row.get("lon") is not None:
        out["lat"] = row["lat"]
        out["lon"] = row["lon"]
    if row.get("phone"):
        out["phone"] = row["phone"]
    if row.get("confirmation"):
        out["conf"] = row["confirmation"]
    if row.get("warn"):
        out["warn"] = row["warn"]
    if row.get("details"):
        out["det"] = row["details"]
    if row.get("deleted_at"):
        out["deleted"] = True
        out["deletedAt"] = row["deleted_at"]
    return out


def assemble_trip_config(
    conn: sqlite3.Connection,
    trip_row: dict[str, Any],
    *,
    include_deleted: bool = True,
    include_server_ids: bool = False,
) -> dict[str, Any]:
    """Assemble the exact tripv UI JSON structure from the normalized SQLite tables."""
    tid = trip_row["id"]
    places_rows = rows_to_dicts(
        conn.execute(
            "SELECT * FROM trip_places WHERE trip_id = ? ORDER BY sort_order ASC, place_key ASC",
            (tid,),
        ).fetchall()
    )
    del_clause = "" if include_deleted else "AND deleted_at IS NULL"
    legs_rows = rows_to_dicts(
        conn.execute(
            f"SELECT * FROM trip_legs WHERE trip_id = ? {del_clause} ORDER BY sort_order ASC, dep_at ASC",
            (tid,),
        ).fetchall()
    )
    stays_rows = rows_to_dicts(
        conn.execute(
            f"SELECT * FROM trip_stays WHERE trip_id = ? {del_clause} ORDER BY sort_order ASC, check_in_at ASC",
            (tid,),
        ).fetchall()
    )
    events_rows = rows_to_dicts(
        conn.execute(
            f"SELECT * FROM trip_events WHERE trip_id = ? {del_clause} ORDER BY sort_order ASC, start_at ASC",
            (tid,),
        ).fetchall()
    )

    cfg: dict[str, Any] = {
        "title": trip_row["title"],
        "places": {r["place_key"]: serialize_place_row(r) for r in places_rows},
        "legs": [serialize_leg_row(r, include_server_id=include_server_ids) for r in legs_rows],
        "stays": [serialize_stay_row(r, include_server_id=include_server_ids) for r in stays_rows],
        "events": [serialize_event_row(r, include_server_id=include_server_ids) for r in events_rows],
    }
    if trip_row.get("focus_json"):
        cfg["focus"] = json.loads(trip_row["focus_json"])
    if trip_row.get("calendar_offset") is not None:
        cfg["calendarOffset"] = trip_row["calendar_offset"]
    return cfg


def ensure_place(
    conn: sqlite3.Connection,
    trip_id: str,
    place_key: str,
    data: dict[str, Any] | None = None,
    *,
    sort_order: int | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Upsert a place row inside ``trip_places``."""
    ts = now or utc_now()
    p = data or {}
    existing = row_to_dict(
        conn.execute(
            "SELECT * FROM trip_places WHERE trip_id = ? AND place_key = ?",
            (trip_id, place_key),
        ).fetchone()
    )
    name = str(p.get("n") or p.get("name") or (existing["name"] if existing else place_key))
    region = str(p.get("r") if "r" in p else p.get("region", existing["region"] if existing else ""))
    cc = str(p.get("cc") if "cc" in p else p.get("country_code", existing["country_code"] if existing else ""))
    lat = float(p["lat"]) if p.get("lat") is not None else (existing["lat"] if existing else 0.0)
    lon = float(p["lon"]) if p.get("lon") is not None else (existing["lon"] if existing else 0.0)
    off = int(p["off"]) if p.get("off") is not None else (
        int(p["utc_offset"]) if p.get("utc_offset") is not None else (existing["utc_offset"] if existing else 0)
    )
    color = p.get("c", p.get("color", existing["color"] if existing else None))
    lbl = p.get("lbl", p.get("label"))
    lbl_json = json.dumps(lbl) if lbl is not None else (existing["label_json"] if existing else None)
    google_pid = p.get("google_place_id", existing["google_place_id"] if existing else None)

    if sort_order is None:
        if existing:
            sort_order = existing["sort_order"]
        else:
            sort_order = (
                conn.execute(
                    "SELECT COALESCE(MAX(sort_order), -1) FROM trip_places WHERE trip_id = ?",
                    (trip_id,),
                ).fetchone()[0]
                + 1
            )

    if existing:
        conn.execute(
            """
            UPDATE trip_places
            SET name = ?, region = ?, country_code = ?, lat = ?, lon = ?, utc_offset = ?,
                color = ?, label_json = ?, google_place_id = ?, sort_order = ?, updated_at = ?
            WHERE id = ?
            """,
            (name, region, cc, lat, lon, off, color, lbl_json, google_pid, sort_order, ts, existing["id"]),
        )
        pid = existing["id"]
    else:
        pid = new_id()
        conn.execute(
            """
            INSERT INTO trip_places (
                id, trip_id, place_key, name, region, country_code, lat, lon, utc_offset,
                color, label_json, google_place_id, sort_order, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (pid, trip_id, place_key, name, region, cc, lat, lon, off, color, lbl_json, google_pid, sort_order, ts, ts),
        )
    row = row_to_dict(conn.execute("SELECT * FROM trip_places WHERE id = ?", (pid,)).fetchone())
    assert row is not None
    return row


def insert_leg(
    conn: sqlite3.Connection,
    trip_id: str,
    leg: dict[str, Any],
    *,
    sort_order: int | None = None,
    source_email_id: str | None = None,
    now: str | None = None,
    leg_id: str | None = None,
) -> dict[str, Any]:
    ts = now or utc_now()
    mode = str(leg.get("mode") or "flight")
    from_key = str(leg.get("from") or leg.get("from_place_key") or "").strip()
    to_key = str(leg.get("to") or leg.get("to_place_key") or "").strip()
    if not from_key or not to_key:
        raise ValueError("Leg requires 'from' and 'to' place keys.")
    dep_at = str(leg.get("dep") or leg.get("dep_at") or "").strip()
    arr_at = str(leg.get("arr") or leg.get("arr_at") or "").strip()
    if not dep_at or not arr_at:
        raise ValueError("Leg requires 'dep' and 'arr' ISO timestamps.")

    # Auto-create stub places if referenced by an imported leg without an explicit places map
    for pk in (from_key, to_key):
        exists = conn.execute(
            "SELECT 1 FROM trip_places WHERE trip_id = ? AND place_key = ?", (trip_id, pk)
        ).fetchone()
        if not exists:
            ensure_place(conn, trip_id, pk, {"n": pk}, now=ts)

    title = str(leg.get("title") or "")
    op = str(leg.get("op") if "op" in leg else leg.get("operator", ""))
    flight_num = leg.get("flightNumber") or leg.get("flight_number") or (extract_flight_number(op) if mode == "flight" else None)
    ap_from, ap_to = extract_airport_pair(title) if mode == "flight" else (None, None)
    dep_ap = leg.get("depAirport") or leg.get("from_airport") or leg.get("dep_airport") or ap_from
    arr_ap = leg.get("arrAirport") or leg.get("to_airport") or leg.get("arr_airport") or ap_to

    deleted_at = leg.get("deletedAt") or leg.get("deleted_at") or (ts if leg.get("deleted") else None)
    extra = {k: v for k, v in leg.items() if k not in _LEG_KNOWN_KEYS and not k.endswith("_at") and k not in (
        "from_place_key", "to_place_key", "operator", "flight_number", "dep_airport", "arr_airport",
        "dep_terminal", "dep_gate", "arr_terminal", "arr_gate", "baggage_claim", "confirmation",
        "dep_addr", "arr_addr", "details", "source_email_id", "sort_order",
    )}

    if sort_order is None:
        sort_order = (
            conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) FROM trip_legs WHERE trip_id = ?", (trip_id,)
            ).fetchone()[0]
            + 1
        )

    rid = leg_id or new_id()
    conn.execute(
        """
        INSERT INTO trip_legs (
            id, trip_id, client_id, mode, from_place_key, to_place_key,
            dep_at, arr_at, orig_dep_at, orig_arr_at,
            title, operator, flight_number, dep_airport, arr_airport,
            dep_terminal, dep_gate, arr_terminal, arr_gate, baggage_claim,
            confirmation, seat, phone, dep_addr, arr_addr, warn, details,
            source_email_id, sort_order, extra_json, created_at, updated_at, deleted_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            rid,
            trip_id,
            leg.get("id") or leg.get("client_id"),
            mode,
            from_key,
            to_key,
            dep_at,
            arr_at,
            leg.get("origDep") or leg.get("orig_dep_at"),
            leg.get("origArr") or leg.get("orig_arr_at"),
            title,
            op,
            flight_num,
            dep_ap,
            arr_ap,
            leg.get("depTerminal") or leg.get("dep_terminal"),
            leg.get("depGate") or leg.get("dep_gate"),
            leg.get("arrTerminal") or leg.get("arr_terminal"),
            leg.get("arrGate") or leg.get("arr_gate"),
            leg.get("baggageClaim") or leg.get("baggage_claim"),
            str(leg.get("conf") if "conf" in leg else leg.get("confirmation", "")),
            str(leg.get("seat") or ""),
            str(leg.get("phone") or ""),
            str(leg.get("depAddr") if "depAddr" in leg else leg.get("dep_addr", "")),
            str(leg.get("arrAddr") if "arrAddr" in leg else leg.get("arr_addr", "")),
            str(leg.get("warn") or ""),
            str(leg.get("det") if "det" in leg else leg.get("details", "")),
            source_email_id or leg.get("sourceEmailId") or leg.get("source_email_id"),
            sort_order,
            json.dumps(extra),
            ts,
            ts,
            deleted_at,
        ),
    )
    row = row_to_dict(conn.execute("SELECT * FROM trip_legs WHERE id = ?", (rid,)).fetchone())
    assert row is not None
    return row


def insert_stay(
    conn: sqlite3.Connection,
    trip_id: str,
    stay: dict[str, Any],
    *,
    sort_order: int | None = None,
    source_email_id: str | None = None,
    now: str | None = None,
    stay_id: str | None = None,
) -> dict[str, Any]:
    ts = now or utc_now()
    place_key = str(stay.get("place") or stay.get("place_key") or "").strip()
    if not place_key:
        raise ValueError("Stay requires a 'place' key.")
    check_in = str(stay.get("in") or stay.get("check_in_at") or "").strip()
    check_out = str(stay.get("out") or stay.get("check_out_at") or "").strip()
    if not check_in or not check_out:
        raise ValueError("Stay requires 'in' and 'out' ISO timestamps.")

    if not conn.execute(
        "SELECT 1 FROM trip_places WHERE trip_id = ? AND place_key = ?", (trip_id, place_key)
    ).fetchone():
        ensure_place(conn, trip_id, place_key, {"n": place_key}, now=ts)

    details = str(stay.get("det") if "det" in stay else stay.get("details", ""))
    pin_code = str(stay.get("pinCode") or stay.get("pin_code") or extract_pin_code(details))
    deleted_at = stay.get("deletedAt") or stay.get("deleted_at") or (ts if stay.get("deleted") else None)
    extra = {k: v for k, v in stay.items() if k not in _STAY_KNOWN_KEYS and k not in (
        "place_key", "check_in_at", "check_out_at", "address", "google_place_id",
        "confirmation", "pin_code", "details", "source_email_id", "sort_order", "deleted_at",
    )}

    if sort_order is None:
        sort_order = (
            conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) FROM trip_stays WHERE trip_id = ?", (trip_id,)
            ).fetchone()[0]
            + 1
        )

    rid = stay_id or new_id()
    conn.execute(
        """
        INSERT INTO trip_stays (
            id, trip_id, client_id, place_key, name, check_in_at, check_out_at,
            address, lat, lon, google_place_id, phone, confirmation, pin_code,
            warn, details, source_email_id, sort_order, extra_json,
            created_at, updated_at, deleted_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            rid,
            trip_id,
            stay.get("id") or stay.get("client_id"),
            place_key,
            str(stay.get("name") or f"Stay in {place_key}"),
            check_in,
            check_out,
            str(stay.get("addr") if "addr" in stay else stay.get("address", "")),
            float(stay["lat"]) if stay.get("lat") is not None else None,
            float(stay["lon"]) if stay.get("lon") is not None else None,
            stay.get("googlePlaceId") or stay.get("google_place_id"),
            str(stay.get("phone") or ""),
            str(stay.get("conf") if "conf" in stay else stay.get("confirmation", "")),
            pin_code,
            str(stay.get("warn") or ""),
            details,
            source_email_id or stay.get("sourceEmailId") or stay.get("source_email_id"),
            sort_order,
            json.dumps(extra),
            ts,
            ts,
            deleted_at,
        ),
    )
    row = row_to_dict(conn.execute("SELECT * FROM trip_stays WHERE id = ?", (rid,)).fetchone())
    assert row is not None
    return row


def insert_event(
    conn: sqlite3.Connection,
    trip_id: str,
    ev: dict[str, Any],
    *,
    sort_order: int | None = None,
    source_email_id: str | None = None,
    now: str | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    ts = now or utc_now()
    place_key = str(ev.get("place") or ev.get("place_key") or "").strip()
    if not place_key:
        raise ValueError("Event requires a 'place' key.")
    start_at = str(ev.get("start") or ev.get("start_at") or "").strip()
    if not start_at:
        raise ValueError("Event requires a 'start' ISO timestamp.")

    if not conn.execute(
        "SELECT 1 FROM trip_places WHERE trip_id = ? AND place_key = ?", (trip_id, place_key)
    ).fetchone():
        ensure_place(conn, trip_id, place_key, {"n": place_key}, now=ts)

    kind = str(ev.get("kind") or "activity")
    end_at = ev.get("end") or ev.get("end_at") or None
    off = ev.get("off") if ev.get("off") is not None else ev.get("utc_offset")
    deleted_at = ev.get("deletedAt") or ev.get("deleted_at") or (ts if ev.get("deleted") else None)
    extra = {k: v for k, v in ev.items() if k not in _EVENT_KNOWN_KEYS and k not in (
        "place_key", "start_at", "end_at", "utc_offset", "address", "google_place_id",
        "confirmation", "details", "source_email_id", "sort_order", "deleted_at",
    )}

    if sort_order is None:
        sort_order = (
            conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) FROM trip_events WHERE trip_id = ?", (trip_id,)
            ).fetchone()[0]
            + 1
        )

    rid = event_id or new_id()
    conn.execute(
        """
        INSERT INTO trip_events (
            id, trip_id, client_id, kind, place_key, title, start_at, end_at, utc_offset,
            address, lat, lon, google_place_id, phone, confirmation,
            warn, details, source_email_id, sort_order, extra_json,
            created_at, updated_at, deleted_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            rid,
            trip_id,
            ev.get("id") or ev.get("client_id"),
            kind,
            place_key,
            str(ev.get("title") or f"Event in {place_key}"),
            start_at,
            str(end_at) if end_at else None,
            int(off) if off is not None else None,
            str(ev.get("addr") if "addr" in ev else ev.get("address", "")),
            float(ev["lat"]) if ev.get("lat") is not None else None,
            float(ev["lon"]) if ev.get("lon") is not None else None,
            ev.get("googlePlaceId") or ev.get("google_place_id"),
            str(ev.get("phone") or ""),
            str(ev.get("conf") if "conf" in ev else ev.get("confirmation", "")),
            str(ev.get("warn") or ""),
            str(ev.get("det") if "det" in ev else ev.get("details", "")),
            source_email_id or ev.get("sourceEmailId") or ev.get("source_email_id"),
            sort_order,
            json.dumps(extra),
            ts,
            ts,
            deleted_at,
        ),
    )
    row = row_to_dict(conn.execute("SELECT * FROM trip_events WHERE id = ?", (rid,)).fetchone())
    assert row is not None
    return row


def replace_trip_contents(
    conn: sqlite3.Connection,
    trip_id: str,
    cfg: dict[str, Any],
    *,
    now: str | None = None,
) -> None:
    """Replace a trip's places, legs, stays, and events from a full UI config payload inside a transaction."""
    ts = now or utc_now()

    # Clear child booking tables before places due to composite FKs
    conn.execute("DELETE FROM trip_legs WHERE trip_id = ?", (trip_id,))
    conn.execute("DELETE FROM trip_stays WHERE trip_id = ?", (trip_id,))
    conn.execute("DELETE FROM trip_events WHERE trip_id = ?", (trip_id,))
    conn.execute("DELETE FROM trip_places WHERE trip_id = ?", (trip_id,))

    places = cfg.get("places") if isinstance(cfg.get("places"), dict) else {}
    for idx, (pk, pdata) in enumerate(places.items()):
        if isinstance(pdata, dict):
            ensure_place(conn, trip_id, str(pk), pdata, sort_order=idx, now=ts)

    for idx, leg in enumerate(cfg.get("legs") or []):
        if isinstance(leg, dict):
            insert_leg(conn, trip_id, leg, sort_order=idx, now=ts)

    for idx, stay in enumerate(cfg.get("stays") or []):
        if isinstance(stay, dict):
            insert_stay(conn, trip_id, stay, sort_order=idx, now=ts)

    for idx, ev in enumerate(cfg.get("events") or []):
        if isinstance(ev, dict):
            insert_event(conn, trip_id, ev, sort_order=idx, now=ts)


def derive_trip_date_bounds(conn: sqlite3.Connection, trip_id: str) -> tuple[str | None, str | None]:
    """Compute earliest and latest YYYY-MM-DD across active legs, stays, events, and city stops."""
    dates: list[str] = []
    for sql in (
        "SELECT dep_at, arr_at FROM trip_legs WHERE trip_id = ? AND deleted_at IS NULL",
        "SELECT check_in_at, check_out_at FROM trip_stays WHERE trip_id = ? AND deleted_at IS NULL",
        "SELECT start_at, end_at FROM trip_events WHERE trip_id = ? AND deleted_at IS NULL",
        "SELECT arrive_at, depart_at FROM trip_stops WHERE trip_id = ? AND deleted_at IS NULL",
    ):
        for r in conn.execute(sql, (trip_id,)).fetchall():
            for val in (r[0], r[1]):
                if val and len(str(val)) >= 10 and str(val)[4] == "-":
                    dates.append(str(val)[:10])
    return (min(dates), max(dates)) if dates else (None, None)


def bump_trip_version(
    conn: sqlite3.Connection,
    trip_id: str,
    *,
    now: str | None = None,
    recompute_dates: bool = True,
) -> dict[str, Any]:
    """Increment trip version, refresh etag + updated_at (+ optional date bounds), and return updated row."""
    ts = now or utc_now()
    trip = row_to_dict(conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone())
    assert trip is not None
    new_version = int(trip["version"]) + 1
    cfg = assemble_trip_config(conn, trip)
    new_etag = compute_etag(cfg, new_version)

    start_date, end_date = trip["start_date"], trip["end_date"]
    if recompute_dates:
        d0, d1 = derive_trip_date_bounds(conn, trip_id)
        if d0:
            start_date = d0
        if d1:
            end_date = d1

    conn.execute(
        """
        UPDATE trips
        SET version = ?, etag = ?, start_date = ?, end_date = ?, updated_at = ?
        WHERE id = ?
        """,
        (new_version, new_etag, start_date, end_date, ts, trip_id),
    )
    updated = row_to_dict(conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone())
    assert updated is not None
    return updated
