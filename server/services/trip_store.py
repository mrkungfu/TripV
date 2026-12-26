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

LEG_MODES = ("flight", "bus", "car", "train", "ferry", "gap")
EVENT_KINDS = ("activity", "note", "gapnote")

_ID_PREFIX = {"trip_legs": "L", "trip_stays": "S", "trip_events": "E"}

_CONFIG_KNOWN_KEYS = {"title", "places", "legs", "stays", "events", "focus", "calendarOffset"}

_PLACE_KNOWN_KEYS = {
    "n", "r", "cc", "lat", "lon", "off", "c", "lbl",
    "name", "region", "country_code", "utc_offset", "color", "label", "google_place_id",
}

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


def _with_extra(out: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """Known fields first, in the documented order, then whatever else the config carried."""
    return {**out, **{k: v for k, v in extra.items() if k not in out}}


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
    return _with_extra(out, json.loads(row.get("extra_json") or "{}"))


def serialize_leg_row(row: dict[str, Any], *, include_server_id: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {}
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
    return _with_extra(out, json.loads(row.get("extra_json") or "{}"))


def serialize_stay_row(row: dict[str, Any], *, include_server_id: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {}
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
    return _with_extra(out, json.loads(row.get("extra_json") or "{}"))


def serialize_event_row(row: dict[str, Any], *, include_server_id: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {}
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
    return _with_extra(out, json.loads(row.get("extra_json") or "{}"))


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
    return _with_extra(cfg, json.loads(trip_row.get("meta_json") or "{}").get("config_extra") or {})


def _text(data: dict[str, Any], *keys: str) -> str:
    """First non-null value among ``keys`` as text (JSON null counts as absent)."""
    for k in keys:
        if data.get(k) is not None:
            return str(data[k])
    return ""


def _deleted_at(item: dict[str, Any], ts: str) -> str | None:
    """The UI's ``deleted`` flag decides: a ``deletedAt`` left behind by an undo is not a deletion."""
    if item.get("deleted"):
        return item.get("deletedAt") or item.get("deleted_at") or ts
    return item.get("deleted_at")


def _carry(given: Any, derived: Any, old_derived: Any, stored: Any) -> Any:
    """Value for a column the UI config doesn't show, when a full config is saved over a stored row.

    An explicit value wins; otherwise the value derived from visible text is used if that text
    now says something different; otherwise whatever the server already knew is kept.
    """
    if given:
        return given
    if derived != old_derived:
        return derived
    return stored or derived


def assign_item_ids(items: list[dict[str, Any]], prefix: str) -> list[dict[str, Any]]:
    """Give every item a unique ``id``, defaulting to the viewer's own ``L3`` / ``S2`` / ``E1`` numbering."""
    used = {str(x["id"]) for x in items if x.get("id")}
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        cid = str(item.get("id") or "")
        if not cid or cid in seen:
            n = idx + 1
            while f"{prefix}{n}" in used:
                n += 1
            cid = f"{prefix}{n}"
            used.add(cid)
        seen.add(cid)
        out.append({**item, "id": cid})
    return out


def _free_client_id(
    conn: sqlite3.Connection, table: str, trip_id: str, wanted: Any, *, row_id: str, sort_order: int
) -> str:
    """``wanted`` unless another row of the trip already uses it, else the next free default id."""
    taken = {
        r[0]
        for r in conn.execute(
            f"SELECT client_id FROM {table} WHERE trip_id = ? AND id <> ?", (trip_id, row_id)
        ).fetchall()
    }
    if wanted and str(wanted) not in taken:
        return str(wanted)
    n = sort_order + 1
    while f"{_ID_PREFIX[table]}{n}" in taken:
        n += 1
    return f"{_ID_PREFIX[table]}{n}"


def _next_sort_order(conn: sqlite3.Connection, table: str, trip_id: str) -> int:
    return (
        conn.execute(f"SELECT COALESCE(MAX(sort_order), -1) FROM {table} WHERE trip_id = ?", (trip_id,)).fetchone()[0]
        + 1
    )


def _write_row(conn: sqlite3.Connection, table: str, values: dict[str, Any]) -> dict[str, Any]:
    """Insert a row, or update it in place when its id exists (so rows that reference it keep their link)."""
    cols = list(values)
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c not in ("id", "trip_id", "created_at"))
    conn.execute(
        f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "
        f"ON CONFLICT(id) DO UPDATE SET {updates}",
        list(values.values()),
    )
    row = row_to_dict(conn.execute(f"SELECT * FROM {table} WHERE id = ?", (values["id"],)).fetchone())
    assert row is not None
    return row


def ensure_place(
    conn: sqlite3.Connection,
    trip_id: str,
    place_key: str,
    data: dict[str, Any] | None = None,
    *,
    sort_order: int | None = None,
    now: str | None = None,
    replace: bool = False,
) -> dict[str, Any]:
    """Upsert a place row inside ``trip_places``.

    Fields missing from ``data`` keep their stored value, unless ``replace`` is set (a full
    config was saved, so a missing field means it was removed).
    """
    ts = now or utc_now()
    p = data or {}
    existing = row_to_dict(
        conn.execute(
            "SELECT * FROM trip_places WHERE trip_id = ? AND place_key = ?",
            (trip_id, place_key),
        ).fetchone()
    )
    prev: dict[str, Any] = {} if replace or not existing else existing

    def given(*keys: str) -> bool:
        return any(k in p for k in keys)

    lat = float(p["lat"]) if p.get("lat") is not None else prev.get("lat", 0.0)
    lon = float(p["lon"]) if p.get("lon") is not None else prev.get("lon", 0.0)
    off = p.get("off") if p.get("off") is not None else p.get("utc_offset")
    label = p.get("lbl", p.get("label"))
    extra = json.loads(prev.get("extra_json") or "{}")
    extra.update({k: v for k, v in p.items() if k not in _PLACE_KNOWN_KEYS})

    if sort_order is None:
        sort_order = existing["sort_order"] if existing else _next_sort_order(conn, "trip_places", trip_id)

    return _write_row(
        conn,
        "trip_places",
        {
            "id": existing["id"] if existing else new_id(),
            "trip_id": trip_id,
            "place_key": place_key,
            "name": _text(p, "n", "name") or prev.get("name") or place_key,
            "region": _text(p, "r", "region") if given("r", "region") else prev.get("region", ""),
            "country_code": _text(p, "cc", "country_code")
            if given("cc", "country_code")
            else prev.get("country_code", ""),
            "lat": lat,
            "lon": lon,
            "utc_offset": int(off) if off is not None else prev.get("utc_offset", 0),
            "color": p.get("c", p.get("color")) if given("c", "color") else prev.get("color"),
            "label_json": (json.dumps(label) if label is not None else None)
            if given("lbl", "label")
            else prev.get("label_json"),
            "google_place_id": p.get("google_place_id", existing["google_place_id"] if existing else None),
            "sort_order": sort_order,
            "extra_json": json.dumps(extra),
            "created_at": ts,
            "updated_at": ts,
        },
    )


def _ensure_stub_places(conn: sqlite3.Connection, trip_id: str, keys: tuple[str, ...], ts: str) -> None:
    """Create placeholder places for keys an item refers to but the config doesn't define."""
    for pk in keys:
        if not conn.execute(
            "SELECT 1 FROM trip_places WHERE trip_id = ? AND place_key = ?", (trip_id, pk)
        ).fetchone():
            ensure_place(conn, trip_id, pk, {"n": pk}, now=ts)


def insert_leg(
    conn: sqlite3.Connection,
    trip_id: str,
    leg: dict[str, Any],
    *,
    sort_order: int | None = None,
    source_email_id: str | None = None,
    now: str | None = None,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Insert a leg, or save it over ``existing`` while keeping what the UI config doesn't carry."""
    ts = now or utc_now()
    mode = str(leg.get("mode") or "flight")
    if mode not in LEG_MODES:
        raise ValueError(f"Leg mode \"{mode}\" is not one of {', '.join(LEG_MODES)}.")
    from_key = str(leg.get("from") or leg.get("from_place_key") or "").strip()
    to_key = str(leg.get("to") or leg.get("to_place_key") or "").strip()
    if not from_key or not to_key:
        raise ValueError("Leg requires 'from' and 'to' place keys.")
    dep_at = str(leg.get("dep") or leg.get("dep_at") or "").strip()
    arr_at = str(leg.get("arr") or leg.get("arr_at") or "").strip()
    if not dep_at or not arr_at:
        raise ValueError("Leg requires 'dep' and 'arr' ISO timestamps.")
    _ensure_stub_places(conn, trip_id, (from_key, to_key), ts)

    old = existing or {}
    title = _text(leg, "title")
    op = _text(leg, "op", "operator")
    is_flight, was_flight = mode == "flight", old.get("mode") == "flight"
    pair = extract_airport_pair(title) if is_flight else (None, None)
    old_pair = extract_airport_pair(old.get("title")) if was_flight else (None, None)
    flight_num = _carry(
        leg.get("flightNumber") or leg.get("flight_number"),
        extract_flight_number(op) if is_flight else None,
        extract_flight_number(old.get("operator")) if was_flight else None,
        old.get("flight_number"),
    )
    # terminals, gates and the baggage belt only stay valid for the same departure
    same_departure = bool(old) and flight_num == old["flight_number"] and dep_at[:10] == old["dep_at"][:10]

    def live(ui_key: str, col: str) -> Any:
        return leg.get(ui_key) or leg.get(col) or (old.get(col) if same_departure else None)

    extra = {k: v for k, v in leg.items() if k not in _LEG_KNOWN_KEYS and not k.endswith("_at") and k not in (
        "client_id", "from_place_key", "to_place_key", "operator", "flight_number", "dep_airport", "arr_airport",
        "dep_terminal", "dep_gate", "arr_terminal", "arr_gate", "baggage_claim", "confirmation",
        "dep_addr", "arr_addr", "details", "source_email_id", "sort_order",
    )}
    rid = old.get("id") or new_id()
    if sort_order is None:
        sort_order = _next_sort_order(conn, "trip_legs", trip_id)
    return _write_row(
        conn,
        "trip_legs",
        {
            "id": rid,
            "trip_id": trip_id,
            "client_id": _free_client_id(
                conn, "trip_legs", trip_id, leg.get("id") or leg.get("client_id"), row_id=rid, sort_order=sort_order
            ),
            "mode": mode,
            "from_place_key": from_key,
            "to_place_key": to_key,
            "dep_at": dep_at,
            "arr_at": arr_at,
            "orig_dep_at": leg.get("origDep") or leg.get("orig_dep_at"),
            "orig_arr_at": leg.get("origArr") or leg.get("orig_arr_at"),
            "title": title,
            "operator": op,
            "flight_number": flight_num,
            "dep_airport": _carry(
                leg.get("depAirport") or leg.get("from_airport") or leg.get("dep_airport"),
                pair[0], old_pair[0], old.get("dep_airport"),
            ),
            "arr_airport": _carry(
                leg.get("arrAirport") or leg.get("to_airport") or leg.get("arr_airport"),
                pair[1], old_pair[1], old.get("arr_airport"),
            ),
            "dep_terminal": live("depTerminal", "dep_terminal"),
            "dep_gate": live("depGate", "dep_gate"),
            "arr_terminal": live("arrTerminal", "arr_terminal"),
            "arr_gate": live("arrGate", "arr_gate"),
            "baggage_claim": live("baggageClaim", "baggage_claim"),
            "confirmation": _text(leg, "conf", "confirmation"),
            "seat": _text(leg, "seat"),
            "phone": _text(leg, "phone"),
            "dep_addr": _text(leg, "depAddr", "dep_addr"),
            "arr_addr": _text(leg, "arrAddr", "arr_addr"),
            "warn": _text(leg, "warn"),
            "details": _text(leg, "det", "details"),
            "source_email_id": source_email_id
            or leg.get("sourceEmailId")
            or leg.get("source_email_id")
            or old.get("source_email_id"),
            "sort_order": sort_order,
            "extra_json": json.dumps(extra),
            "created_at": ts,
            "updated_at": ts,
            "deleted_at": _deleted_at(leg, ts),
        },
    )


def _google_place_id(item: dict[str, Any], old: dict[str, Any], place_key: str, address: str) -> str | None:
    """A stored Google place only stays valid while the item is still at the same address."""
    given = item.get("googlePlaceId") or item.get("google_place_id")
    if given or not old:
        return given
    return old["google_place_id"] if (old["place_key"], old["address"]) == (place_key, address) else None


def insert_stay(
    conn: sqlite3.Connection,
    trip_id: str,
    stay: dict[str, Any],
    *,
    sort_order: int | None = None,
    source_email_id: str | None = None,
    now: str | None = None,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Insert a stay, or save it over ``existing`` while keeping what the UI config doesn't carry."""
    ts = now or utc_now()
    place_key = str(stay.get("place") or stay.get("place_key") or "").strip()
    if not place_key:
        raise ValueError("Stay requires a 'place' key.")
    check_in = str(stay.get("in") or stay.get("check_in_at") or "").strip()
    check_out = str(stay.get("out") or stay.get("check_out_at") or "").strip()
    if not check_in or not check_out:
        raise ValueError("Stay requires 'in' and 'out' ISO timestamps.")
    _ensure_stub_places(conn, trip_id, (place_key,), ts)

    old = existing or {}
    address = _text(stay, "addr", "address")
    details = _text(stay, "det", "details")
    extra = {k: v for k, v in stay.items() if k not in _STAY_KNOWN_KEYS and k not in (
        "client_id", "place_key", "check_in_at", "check_out_at", "address", "google_place_id",
        "confirmation", "pin_code", "details", "source_email_id", "sort_order", "deleted_at",
    )}
    rid = old.get("id") or new_id()
    if sort_order is None:
        sort_order = _next_sort_order(conn, "trip_stays", trip_id)
    return _write_row(
        conn,
        "trip_stays",
        {
            "id": rid,
            "trip_id": trip_id,
            "client_id": _free_client_id(
                conn, "trip_stays", trip_id, stay.get("id") or stay.get("client_id"), row_id=rid, sort_order=sort_order
            ),
            "place_key": place_key,
            "name": str(stay.get("name") or f"Stay in {place_key}"),
            "check_in_at": check_in,
            "check_out_at": check_out,
            "address": address,
            "lat": float(stay["lat"]) if stay.get("lat") is not None else None,
            "lon": float(stay["lon"]) if stay.get("lon") is not None else None,
            "google_place_id": _google_place_id(stay, old, place_key, address),
            "phone": _text(stay, "phone"),
            "confirmation": _text(stay, "conf", "confirmation"),
            "pin_code": str(
                _carry(
                    stay.get("pinCode") or stay.get("pin_code"),
                    extract_pin_code(details),
                    extract_pin_code(old.get("details")),
                    old.get("pin_code"),
                )
            ),
            "warn": _text(stay, "warn"),
            "details": details,
            "source_email_id": source_email_id
            or stay.get("sourceEmailId")
            or stay.get("source_email_id")
            or old.get("source_email_id"),
            "sort_order": sort_order,
            "extra_json": json.dumps(extra),
            "created_at": ts,
            "updated_at": ts,
            "deleted_at": _deleted_at(stay, ts),
        },
    )


def insert_event(
    conn: sqlite3.Connection,
    trip_id: str,
    ev: dict[str, Any],
    *,
    sort_order: int | None = None,
    source_email_id: str | None = None,
    now: str | None = None,
    existing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Insert an event, or save it over ``existing`` while keeping what the UI config doesn't carry."""
    ts = now or utc_now()
    kind = str(ev.get("kind") or "activity")
    if kind not in EVENT_KINDS:
        raise ValueError(f"Event kind \"{kind}\" is not one of {', '.join(EVENT_KINDS)}.")
    place_key = str(ev.get("place") or ev.get("place_key") or "").strip()
    if not place_key:
        raise ValueError("Event requires a 'place' key.")
    start_at = str(ev.get("start") or ev.get("start_at") or "").strip()
    if not start_at:
        raise ValueError("Event requires a 'start' ISO timestamp.")
    _ensure_stub_places(conn, trip_id, (place_key,), ts)

    old = existing or {}
    address = _text(ev, "addr", "address")
    end_at = ev.get("end") or ev.get("end_at")
    off = ev.get("off") if ev.get("off") is not None else ev.get("utc_offset")
    extra = {k: v for k, v in ev.items() if k not in _EVENT_KNOWN_KEYS and k not in (
        "client_id", "place_key", "start_at", "end_at", "utc_offset", "address", "google_place_id",
        "confirmation", "details", "source_email_id", "sort_order", "deleted_at",
    )}
    rid = old.get("id") or new_id()
    if sort_order is None:
        sort_order = _next_sort_order(conn, "trip_events", trip_id)
    return _write_row(
        conn,
        "trip_events",
        {
            "id": rid,
            "trip_id": trip_id,
            "client_id": _free_client_id(
                conn, "trip_events", trip_id, ev.get("id") or ev.get("client_id"), row_id=rid, sort_order=sort_order
            ),
            "kind": kind,
            "place_key": place_key,
            "title": str(ev.get("title") or f"Event in {place_key}"),
            "start_at": start_at,
            "end_at": str(end_at) if end_at else None,
            "utc_offset": int(off) if off is not None else None,
            "address": address,
            "lat": float(ev["lat"]) if ev.get("lat") is not None else None,
            "lon": float(ev["lon"]) if ev.get("lon") is not None else None,
            "google_place_id": _google_place_id(ev, old, place_key, address),
            "phone": _text(ev, "phone"),
            "confirmation": _text(ev, "conf", "confirmation"),
            "warn": _text(ev, "warn"),
            "details": _text(ev, "det", "details"),
            "source_email_id": source_email_id
            or ev.get("sourceEmailId")
            or ev.get("source_email_id")
            or old.get("source_email_id"),
            "sort_order": sort_order,
            "extra_json": json.dumps(extra),
            "created_at": ts,
            "updated_at": ts,
            "deleted_at": _deleted_at(ev, ts),
        },
    )


def replace_trip_contents(
    conn: sqlite3.Connection,
    trip_id: str,
    cfg: dict[str, Any],
    *,
    now: str | None = None,
) -> None:
    """Save a full UI config over a trip's places, legs, stays, and events, inside a transaction.

    Items are matched to stored rows by their ``id``, so rows keep their server id (attachments
    and flight tracking point at it) and the columns the UI never sees. Rows that are no longer
    in the config are removed.
    """
    ts = now or utc_now()

    places = cfg.get("places") if isinstance(cfg.get("places"), dict) else {}
    for idx, (pk, pdata) in enumerate(places.items()):
        if isinstance(pdata, dict):
            ensure_place(conn, trip_id, str(pk), pdata, sort_order=idx, now=ts, replace=True)

    for coll, table, save in (
        ("legs", "trip_legs", insert_leg),
        ("stays", "trip_stays", insert_stay),
        ("events", "trip_events", insert_event),
    ):
        items = assign_item_ids([x for x in cfg.get(coll) or [] if isinstance(x, dict)], _ID_PREFIX[table])
        wanted = {x["id"] for x in items}
        stored: dict[str, dict[str, Any]] = {}
        for row in rows_to_dicts(conn.execute(f"SELECT * FROM {table} WHERE trip_id = ?", (trip_id,)).fetchall()):
            if row["client_id"] in wanted and row["client_id"] not in stored:
                stored[row["client_id"]] = row
            else:
                conn.execute(f"DELETE FROM {table} WHERE id = ?", (row["id"],))
        for idx, item in enumerate(items):
            save(conn, trip_id, item, sort_order=idx, now=ts, existing=stored.get(item["id"]))

    conn.execute(
        """
        DELETE FROM trip_places
        WHERE trip_id = :trip
          AND place_key NOT IN (SELECT value FROM json_each(:keep))
          AND place_key NOT IN (SELECT from_place_key FROM trip_legs WHERE trip_id = :trip)
          AND place_key NOT IN (SELECT to_place_key FROM trip_legs WHERE trip_id = :trip)
          AND place_key NOT IN (SELECT place_key FROM trip_stays WHERE trip_id = :trip)
          AND place_key NOT IN (SELECT place_key FROM trip_events WHERE trip_id = :trip)
        """,
        {"trip": trip_id, "keep": json.dumps([str(k) for k, v in places.items() if isinstance(v, dict)])},
    )


def merge_trip_meta(
    meta_json: str | None, *, name: Any = None, cfg: dict[str, Any] | None = None
) -> str:
    """Update a trip's ``meta_json``: its library name, and top-level config keys that have no column."""
    meta = json.loads(meta_json or "{}")
    if name is not None and str(name).strip():
        meta["name"] = str(name).strip()
    if cfg is not None:
        meta["config_extra"] = {k: v for k, v in cfg.items() if k not in _CONFIG_KNOWN_KEYS}
    return json.dumps(meta)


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
