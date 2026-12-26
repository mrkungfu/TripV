"""City-stop vs booking reconciliation engine and viewer-config synthesis.

Supports trips that start with only city stops (no bookings yet) and progressively
detects when incoming or edited bookings cross planned stop boundaries, conflict with
another city, or introduce new stops.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from server.db import new_id, row_to_dict, rows_to_dicts, utc_now
from server.services.trip_store import (
    assemble_trip_config,
    bump_trip_version,
    ensure_place,
    insert_event,
    insert_leg,
    insert_stay,
)


def parse_iso(value: str | None, *, end_of_day: bool = False) -> datetime | None:
    """Parse an ISO-8601 date or datetime into a timezone-aware UTC datetime."""
    if not value:
        return None
    s = value.strip()
    if not s:
        return None
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        s = f"{s}T23:59:59+00:00" if end_of_day else f"{s}T00:00:00+00:00"
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _closest_stop_for_place(
    stops: list[dict[str, Any]],
    place_key: str,
    target_dt: datetime | None,
) -> dict[str, Any] | None:
    matching = [s for s in stops if s.get("place_key") == place_key]
    if not matching:
        return None
    if len(matching) == 1 or target_dt is None:
        return matching[0]

    def _dist(stop: dict[str, Any]) -> float:
        a = parse_iso(stop.get("arrive_at"))
        b = parse_iso(stop.get("depart_at"), end_of_day=True)
        if a and b:
            if a <= target_dt <= b:
                return 0.0
            return min(abs((target_dt - a).total_seconds()), abs((target_dt - b).total_seconds()))
        ref = a or b
        if ref:
            return abs((target_dt - ref).total_seconds())
        return float("inf")

    return min(matching, key=_dist)


def analyze_trip_reconciliation(
    stops: list[dict[str, Any]],
    config: dict[str, Any],
) -> list[dict[str, Any]]:
    """Inspect bookings against planned city stops and return reconciliation proposals/alerts."""
    proposals: list[dict[str, Any]] = []
    places = config.get("places") if isinstance(config.get("places"), dict) else {}
    legs = [l for l in (config.get("legs") or []) if isinstance(l, dict) and not l.get("deleted")]
    stays = [s for s in (config.get("stays") or []) if isinstance(s, dict) and not s.get("deleted")]

    # 1. Check stays against planned city stops
    for stay in stays:
        place_key = stay.get("place")
        if not place_key:
            continue
        stay_name = stay.get("name") or f"Stay in {place_key}"
        in_iso = stay.get("in")
        out_iso = stay.get("out")
        in_dt = parse_iso(in_iso)
        out_dt = parse_iso(out_iso, end_of_day=True)
        mid_dt = in_dt or out_dt

        stop = _closest_stop_for_place(stops, place_key, mid_dt)
        if stop is None:
            place_meta = places.get(place_key) or {}
            proposals.append(
                {
                    "proposal_type": "stop_insert",
                    "severity": "info",
                    "summary": f'Stay "{stay_name}" is in "{place_meta.get("n", place_key)}", which has no planned city stop yet.',
                    "payload": {
                        "auto_applicable": False,
                        "place_key": place_key,
                        "name": place_meta.get("n", place_key),
                        "region": place_meta.get("r", ""),
                        "country_code": place_meta.get("cc", ""),
                        "lat": place_meta.get("lat"),
                        "lon": place_meta.get("lon"),
                        "utc_offset": place_meta.get("off"),
                        "arrive_at": in_iso,
                        "depart_at": out_iso,
                        "source_booking": {"kind": "stay", "id": stay.get("id"), "name": stay_name},
                    },
                }
            )
        else:
            stop_start = parse_iso(stop.get("arrive_at"))
            stop_end = parse_iso(stop.get("depart_at"), end_of_day=True)
            locked = bool(stop.get("locked"))

            if in_dt and (stop_start is None or in_dt < stop_start):
                proposals.append(
                    {
                        "proposal_type": "stop_extend_start",
                        "severity": "warning" if locked else "info",
                        "summary": (
                            f'Stay "{stay_name}" checks in ({in_iso}) before planned arrival in '
                            f'{stop["name"]} ({stop.get("arrive_at") or "unset"}).'
                        ),
                        "payload": {
                            "auto_applicable": not locked,
                            "stop_id": stop["id"],
                            "place_key": place_key,
                            "field": "arrive_at",
                            "old_value": stop.get("arrive_at"),
                            "new_value": in_iso,
                            "locked": locked,
                            "source_booking": {"kind": "stay", "id": stay.get("id"), "name": stay_name},
                        },
                    }
                )
            if out_dt and (stop_end is None or out_dt > stop_end):
                proposals.append(
                    {
                        "proposal_type": "stop_extend_end",
                        "severity": "warning" if locked else "info",
                        "summary": (
                            f'Stay "{stay_name}" checks out ({out_iso}) after planned departure from '
                            f'{stop["name"]} ({stop.get("depart_at") or "unset"}).'
                        ),
                        "payload": {
                            "auto_applicable": not locked,
                            "stop_id": stop["id"],
                            "place_key": place_key,
                            "field": "depart_at",
                            "old_value": stop.get("depart_at"),
                            "new_value": out_iso,
                            "locked": locked,
                            "source_booking": {"kind": "stay", "id": stay.get("id"), "name": stay_name},
                        },
                    }
                )

        # Check if this stay crosses into a DIFFERENT city's planned stop window
        if in_dt and out_dt:
            for other in stops:
                if other.get("place_key") == place_key:
                    continue
                o_start = parse_iso(other.get("arrive_at"))
                o_end = parse_iso(other.get("depart_at"), end_of_day=True)
                if o_start and o_end and in_dt < o_end and out_dt > o_start:
                    proposals.append(
                        {
                            "proposal_type": "location_mismatch",
                            "severity": "conflict",
                            "summary": (
                                f'Stay "{stay_name}" ({place_key}, {in_iso} to {out_iso}) overlaps '
                                f'planned stop in {other["name"]} ({other.get("arrive_at")} to {other.get("depart_at")}).'
                            ),
                            "payload": {
                                "auto_applicable": False,
                                "stay_id": stay.get("id"),
                                "stay_place": place_key,
                                "conflicting_stop_id": other["id"],
                                "conflicting_place": other.get("place_key"),
                            },
                        }
                    )

    # 2. Check booked legs crossing planned city stop entry/exit boundaries
    booked_legs = [l for l in legs if l.get("mode") != "gap"]
    for leg in booked_legs:
        leg_title = leg.get("title") or f'{leg.get("from")} -> {leg.get("to")}'
        dep_iso, arr_iso = leg.get("dep"), leg.get("arr")
        dep_dt, arr_dt = parse_iso(dep_iso), parse_iso(arr_iso)

        from_stop = _closest_stop_for_place(stops, leg.get("from", ""), dep_dt)
        if from_stop and dep_dt:
            stop_end = parse_iso(from_stop.get("depart_at"), end_of_day=True)
            locked = bool(from_stop.get("locked"))
            if stop_end and dep_dt > stop_end:
                proposals.append(
                    {
                        "proposal_type": "stop_extend_end",
                        "severity": "warning" if locked else "info",
                        "summary": (
                            f'Leg "{leg_title}" departs {from_stop["name"]} ({dep_iso}) '
                            f'after planned exit ({from_stop.get("depart_at")}).'
                        ),
                        "payload": {
                            "auto_applicable": not locked,
                            "stop_id": from_stop["id"],
                            "place_key": from_stop["place_key"],
                            "field": "depart_at",
                            "old_value": from_stop.get("depart_at"),
                            "new_value": dep_iso,
                            "locked": locked,
                            "source_booking": {"kind": "leg", "id": leg.get("id"), "title": leg_title},
                        },
                    }
                )

        to_stop = _closest_stop_for_place(stops, leg.get("to", ""), arr_dt)
        if to_stop and arr_dt:
            stop_start = parse_iso(to_stop.get("arrive_at"))
            locked = bool(to_stop.get("locked"))
            if stop_start and arr_dt < stop_start:
                proposals.append(
                    {
                        "proposal_type": "stop_extend_start",
                        "severity": "warning" if locked else "info",
                        "summary": (
                            f'Leg "{leg_title}" arrives in {to_stop["name"]} ({arr_iso}) '
                            f'before planned entry ({to_stop.get("arrive_at")}).'
                        ),
                        "payload": {
                            "auto_applicable": not locked,
                            "stop_id": to_stop["id"],
                            "place_key": to_stop["place_key"],
                            "field": "arrive_at",
                            "old_value": to_stop.get("arrive_at"),
                            "new_value": arr_iso,
                            "locked": locked,
                            "source_booking": {"kind": "leg", "id": leg.get("id"), "title": leg_title},
                        },
                    }
                )

    # 3. Check overlapping legs
    timed_legs = sorted(
        [(parse_iso(l.get("dep")), parse_iso(l.get("arr")), l) for l in booked_legs],
        key=lambda x: x[0] or datetime.min.replace(tzinfo=timezone.utc),
    )
    for i in range(1, len(timed_legs)):
        _, prev_arr, prev_leg = timed_legs[i - 1]
        cur_dep, _, cur_leg = timed_legs[i]
        if prev_arr and cur_dep and cur_dep < prev_arr:
            proposals.append(
                {
                    "proposal_type": "overlap_conflict",
                    "severity": "conflict",
                    "summary": (
                        f'Leg "{cur_leg.get("title") or cur_leg.get("id")}" departs ({cur_leg.get("dep")}) '
                        f'before previous leg "{prev_leg.get("title") or prev_leg.get("id")}" arrives ({prev_leg.get("arr")}).'
                    ),
                    "payload": {
                        "auto_applicable": False,
                        "kind": "leg",
                        "first_id": prev_leg.get("id"),
                        "second_id": cur_leg.get("id"),
                    },
                }
            )

    # 4. Check overlapping stays
    timed_stays = sorted(
        [(parse_iso(s.get("in")), parse_iso(s.get("out")), s) for s in stays],
        key=lambda x: x[0] or datetime.min.replace(tzinfo=timezone.utc),
    )
    for i in range(1, len(timed_stays)):
        _, prev_out, prev_s = timed_stays[i - 1]
        cur_in, _, cur_s = timed_stays[i]
        if prev_out and cur_in and cur_in < prev_out:
            proposals.append(
                {
                    "proposal_type": "overlap_conflict",
                    "severity": "conflict" if prev_s.get("place") != cur_s.get("place") else "warning",
                    "summary": (
                        f'Stay "{cur_s.get("name")}" checks in ({cur_s.get("in")}) '
                        f'before "{prev_s.get("name")}" checks out ({prev_s.get("out")}).'
                    ),
                    "payload": {
                        "auto_applicable": False,
                        "kind": "stay",
                        "first_id": prev_s.get("id"),
                        "second_id": cur_s.get("id"),
                    },
                }
            )

    return proposals


def persist_reconciliation_proposals(
    conn: sqlite3.Connection,
    trip_id: str,
    candidates: list[dict[str, Any]],
    *,
    email_id: str | None = None,
    auto_apply_unlocked: bool = False,
) -> list[dict[str, Any]]:
    """Save new proposals (deduplicating against open pending ones) and optionally auto-apply unlocked stop shifts."""
    now = utc_now()
    existing_keys = {
        (row["proposal_type"], row["summary"])
        for row in conn.execute(
            "SELECT proposal_type, summary FROM trip_proposals WHERE trip_id = ? AND status = 'pending'",
            (trip_id,),
        ).fetchall()
    }
    created: list[dict[str, Any]] = []

    with conn:
        for cand in candidates:
            key = (cand["proposal_type"], cand["summary"])
            if key in existing_keys:
                continue
            payload = cand.get("payload") or {}
            status = "pending"
            resolved_at = None

            if (
                auto_apply_unlocked
                and payload.get("auto_applicable")
                and cand["proposal_type"] in ("stop_extend_start", "stop_extend_end")
                and payload.get("stop_id")
                and payload.get("field") in ("arrive_at", "depart_at")
            ):
                col = payload["field"]
                conn.execute(
                    f"UPDATE trip_stops SET {col} = ?, updated_at = ? WHERE id = ? AND trip_id = ? AND locked = 0",
                    (payload["new_value"], now, payload["stop_id"], trip_id),
                )
                status = "auto_applied"
                resolved_at = now

            pid = new_id()
            conn.execute(
                """
                INSERT INTO trip_proposals (
                    id, trip_id, email_id, proposal_type, severity, status,
                    summary, payload_json, created_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    trip_id,
                    email_id,
                    cand["proposal_type"],
                    cand.get("severity", "info"),
                    status,
                    cand["summary"],
                    json.dumps(payload),
                    now,
                    resolved_at,
                ),
            )
            existing_keys.add(key)
            created.append(
                {
                    "id": pid,
                    "trip_id": trip_id,
                    "proposal_type": cand["proposal_type"],
                    "severity": cand.get("severity", "info"),
                    "status": status,
                    "summary": cand["summary"],
                    "payload": payload,
                    "created_at": now,
                    "resolved_at": resolved_at,
                }
            )
        if any(p["status"] == "auto_applied" for p in created):
            bump_trip_version(conn, trip_id, now=now)

    return created


def apply_proposal(
    conn: sqlite3.Connection,
    *,
    trip: dict[str, Any],
    proposal: dict[str, Any],
    user_id: str,
) -> dict[str, Any]:
    """Approve and apply a pending proposal to the trip (stops or normalized booking tables)."""
    now = utc_now()
    payload = json.loads(proposal["payload_json"] or "{}")
    ptype = proposal["proposal_type"]
    trip_id = trip["id"]

    with conn:
        if ptype in ("stop_extend_start", "stop_extend_end"):
            col = payload.get("field")
            if col in ("arrive_at", "depart_at") and payload.get("stop_id"):
                conn.execute(
                    f"UPDATE trip_stops SET {col} = ?, updated_at = ? WHERE id = ? AND trip_id = ?",
                    (payload.get("new_value"), now, payload["stop_id"], trip_id),
                )
                bump_trip_version(conn, trip_id, now=now)
        elif ptype == "stop_insert":
            max_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) FROM trip_stops WHERE trip_id = ? AND deleted_at IS NULL",
                (trip_id,),
            ).fetchone()[0]
            conn.execute(
                """
                INSERT INTO trip_stops (
                    id, trip_id, place_key, name, region, country_code, lat, lon, utc_offset,
                    arrive_at, depart_at, sort_order, source, locked, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'booking', 0, '', ?, ?)
                """,
                (
                    new_id(),
                    trip_id,
                    payload.get("place_key", "stop"),
                    payload.get("name", "Stop"),
                    payload.get("region", ""),
                    payload.get("country_code", ""),
                    payload.get("lat"),
                    payload.get("lon"),
                    payload.get("utc_offset"),
                    payload.get("arrive_at"),
                    payload.get("depart_at"),
                    max_order + 1,
                    now,
                    now,
                ),
            )
            bump_trip_version(conn, trip_id, now=now)
        elif ptype == "booking_import":
            email_id = proposal.get("email_id")
            for pk, pval in (payload.get("places") or {}).items():
                if isinstance(pval, dict):
                    ensure_place(conn, trip_id, str(pk), pval, now=now)
            for leg in payload.get("legs") or []:
                if isinstance(leg, dict):
                    insert_leg(conn, trip_id, leg, source_email_id=email_id, now=now)
            for stay in payload.get("stays") or []:
                if isinstance(stay, dict):
                    insert_stay(conn, trip_id, stay, source_email_id=email_id, now=now)
            for ev in payload.get("events") or []:
                if isinstance(ev, dict):
                    insert_event(conn, trip_id, ev, source_email_id=email_id, now=now)

            bump_trip_version(conn, trip_id, now=now)
            if email_id:
                conn.execute(
                    "UPDATE inbound_emails SET review_status = 'applied', trip_id = ? WHERE id = ?",
                    (trip_id, email_id),
                )

        conn.execute(
            """
            UPDATE trip_proposals
            SET status = 'approved', resolved_at = ?, resolved_by = ?
            WHERE id = ?
            """,
            (now, user_id, proposal["id"]),
        )

    updated = row_to_dict(conn.execute("SELECT * FROM trip_proposals WHERE id = ?", (proposal["id"],)).fetchone())
    assert updated is not None
    return updated


def build_viewer_config(
    conn: sqlite3.Connection,
    trip_row: dict[str, Any],
    stops: list[dict[str, Any]],
) -> dict[str, Any]:
    """Return a tripv viewer-compatible config, synthesizing gap legs if a trip only has city stops."""
    cfg = assemble_trip_config(conn, trip_row, include_deleted=True)
    places = dict(cfg.get("places") or {})
    legs = list(cfg.get("legs") or [])

    # Ensure every planned stop exists in `places`
    for stop in stops:
        pk = stop["place_key"]
        if pk not in places:
            places[pk] = {
                "n": stop["name"],
                "r": stop.get("region") or "",
                "cc": stop.get("country_code") or "",
                "lat": stop["lat"] if stop.get("lat") is not None else 0.0,
                "lon": stop["lon"] if stop.get("lon") is not None else 0.0,
                "off": stop["utc_offset"] if stop.get("utc_offset") is not None else 0,
            }

    active_legs = [l for l in legs if not l.get("deleted")]
    # If there are no bookings/legs yet but we have >= 2 city stops, synthesize dashed gap legs
    # so the existing viewer can immediately visualize the planned route!
    if not active_legs and len(stops) >= 2:
        ordered = sorted(stops, key=lambda s: (s.get("sort_order", 0), s.get("arrive_at") or ""))
        for i in range(len(ordered) - 1):
            a, b = ordered[i], ordered[i + 1]
            dep = _ensure_iso_dt(a.get("depart_at") or a.get("arrive_at"), a.get("utc_offset") or 0, default_hour=10)
            arr = _ensure_iso_dt(b.get("arrive_at") or b.get("depart_at"), b.get("utc_offset") or 0, default_hour=14)
            if dep and arr:
                legs.append(
                    {
                        "id": f"GAP{i + 1}",
                        "mode": "gap",
                        "from": a["place_key"],
                        "to": b["place_key"],
                        "dep": dep,
                        "arr": arr,
                        "title": f'{a["name"]} → {b["name"]} (planned)',
                        "op": "Unbooked city-to-city plan",
                    }
                )

    cfg["places"] = places
    cfg["legs"] = legs
    return cfg


def _offset_str(minutes: int) -> str:
    sign = "-" if minutes < 0 else "+"
    a = abs(int(minutes))
    return f"{sign}{a // 60:02d}:{a % 60:02d}"


def _ensure_iso_dt(val: str | None, utc_offset_min: int, *, default_hour: int = 12) -> str | None:
    if not val:
        return None
    s = val.strip()
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return f"{s}T{default_hour:02d}:00:00{_offset_str(utc_offset_min)}"
    return s


def load_active_stops(conn: sqlite3.Connection, trip_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT * FROM trip_stops
        WHERE trip_id = ? AND deleted_at IS NULL
        ORDER BY sort_order ASC, arrive_at ASC
        """,
        (trip_id,),
    ).fetchall()
    return rows_to_dicts(rows)
