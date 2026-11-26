"""Flight status tracking endpoints (/api/v1/flights/...) backed by FlightAware AeroAPI."""

from __future__ import annotations

import json
import re

from flask import Blueprint, current_app, g, jsonify, request

from server.auth import get_trip_access, require_auth
from server.db import get_db, row_to_dict, rows_to_dicts
from server.services.flights import (
    FlightAwareAeroAPIProvider,
    FlightProviderError,
    upsert_flight_tracking,
)

bp = Blueprint("flights", __name__, url_prefix="/api/v1")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _get_provider():
    custom = current_app.config.get("FLIGHT_PROVIDER")
    if custom is not None:
        return custom
    s = current_app.config["SETTINGS"]
    return FlightAwareAeroAPIProvider(api_key=s.flightaware_api_key, base_url=s.flightaware_base_url)


@bp.get("/flights/<ident>")
@require_auth
def get_flight_status(ident: str):
    """Fetch cached or live flight status (times, gates, terminals, baggage claim)."""
    flight_date = (request.args.get("date") or "").strip()
    if not _DATE_RE.match(flight_date):
        return jsonify({"error": "invalid_date", "message": "Query param 'date' (YYYY-MM-DD) is required."}), 400

    refresh = request.args.get("refresh", "0").lower() in ("1", "true", "yes")
    trip_id = request.args.get("trip_id")
    leg_id = request.args.get("leg_id")
    clean_ident = "".join(ident.split()).upper()

    conn = get_db()
    resolved_leg_id: str | None = None
    if trip_id:
        _, role = get_trip_access(conn, trip_id, g.current_user["id"])
        if not role:
            return jsonify({"error": "not_found", "message": "Trip not found."}), 404
        if leg_id:
            leg_row = conn.execute(
                "SELECT id FROM trip_legs WHERE trip_id = ? AND (id = ? OR client_id = ?) LIMIT 1",
                (trip_id, leg_id, leg_id),
            ).fetchone()
            resolved_leg_id = leg_row["id"] if leg_row else None

    provider = _get_provider()
    cached = row_to_dict(
        conn.execute(
            "SELECT * FROM flight_tracking WHERE flight_ident = ? AND flight_date = ? AND provider = ?",
            (clean_ident, flight_date, provider.name),
        ).fetchone()
    )
    if cached and not refresh:
        cached.pop("raw_json", None)
        return jsonify({"flight": cached, "cached": True, "changes": []})

    if not provider.configured:
        if cached:
            cached.pop("raw_json", None)
            return jsonify({"flight": cached, "cached": True, "changes": []})
        return (
            jsonify(
                {
                    "error": "provider_unconfigured",
                    "message": "FLIGHTAWARE_API_KEY is not configured.",
                }
            ),
            503,
        )

    try:
        rec = provider.fetch_flight(clean_ident, flight_date)
    except FlightProviderError as exc:
        return jsonify({"error": "provider_error", "message": str(exc)}), 502

    if rec is None:
        return jsonify({"error": "not_found", "message": f"No flight found for {clean_ident} on {flight_date}."}), 404

    saved, changes = upsert_flight_tracking(conn, rec, trip_id=trip_id, leg_id=resolved_leg_id)
    saved.pop("raw_json", None)
    return jsonify({"flight": saved, "cached": False, "changes": changes})


@bp.get("/trips/<trip_id>/flights")
@require_auth
def list_trip_flights(trip_id: str):
    conn = get_db()
    trip, role = get_trip_access(conn, trip_id, g.current_user["id"])
    if not trip or not role:
        return jsonify({"error": "not_found", "message": "Trip not found."}), 404

    rows = conn.execute(
        """
        SELECT id, trip_id, leg_id, flight_ident, flight_date, provider, provider_flight_id,
               origin_iata, destination_iata, status,
               scheduled_out, estimated_out, actual_out,
               scheduled_in, estimated_in, actual_in,
               terminal_origin, gate_origin, terminal_destination, gate_destination,
               baggage_claim, aircraft_type, registration,
               departure_delay_sec, arrival_delay_sec, cancelled, diverted,
               last_checked_at, updated_at
        FROM flight_tracking
        WHERE trip_id = ?
        ORDER BY flight_date ASC, scheduled_out ASC
        """,
        (trip_id,),
    ).fetchall()
    return jsonify({"flights": rows_to_dicts(rows)})
