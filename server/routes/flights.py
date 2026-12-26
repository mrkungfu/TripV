"""Flight status tracking, provider settings, and usage/limit endpoints (/api/v1/flights/...)."""

from __future__ import annotations

import re

from flask import Blueprint, current_app, g, jsonify, request

from server.auth import get_trip_access, require_admin, require_auth
from server.db import get_db, rows_to_dicts
from server.routes.geo import geo_service
from server.services.airports import lookup_airport
from server.services.flights import (
    VALID_FLIGHT_PROVIDERS,
    FlightSettingsValidationError,
    build_flight_providers,
    get_flight_settings,
    get_flight_usage_report,
    lookup_flight_status,
    reset_flight_settings,
    update_flight_settings,
)
from server.services.travel import flight_itinerary, zone_at

bp = Blueprint("flights", __name__, url_prefix="/api/v1")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")


def _get_providers():
    s = current_app.config["SETTINGS"]
    custom_single = current_app.config.get("FLIGHT_PROVIDER")
    custom_map = current_app.config.get("FLIGHT_PROVIDERS")
    return build_flight_providers(
        s,
        custom_provider=custom_single,
        custom_providers=custom_map,
        airport_zone=_airport_zone,
    )


def _airport_zone(code: str) -> str | None:
    conn = get_db()
    airport = lookup_airport(conn, code)
    if not airport or airport["latitude_deg"] is None:
        return None
    return zone_at(conn, geo_service(), airport["latitude_deg"], airport["longitude_deg"])


def _settings_response_payload(conn, settings) -> dict:
    fcfg = get_flight_settings(conn, settings)
    providers = _get_providers()
    enriched_providers = {}
    for pname in VALID_FLIGHT_PROVIDERS:
        prov = providers.get(pname)
        enriched_providers[pname] = {
            **fcfg["providers"][pname],
            "configured": bool(prov and prov.configured),
        }
    return {
        "settings": {
            **fcfg,
            "providers": enriched_providers,
        }
    }


@bp.get("/flights/settings")
@require_admin
def get_flights_settings():
    """Return effective flight provider routing, override, and limit settings (admin/dev)."""
    conn = get_db()
    settings = current_app.config["SETTINGS"]
    return jsonify(_settings_response_payload(conn, settings))


@bp.route("/flights/settings", methods=["PUT", "PATCH"])
@require_admin
def update_flights_settings():
    """Update default flight provider, dev/admin global override, or usage limits."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "invalid_payload", "message": "JSON object body is required."}), 400

    conn = get_db()
    settings = current_app.config["SETTINGS"]
    try:
        update_flight_settings(conn, settings, body, updated_by=g.current_user["id"])
    except FlightSettingsValidationError as exc:
        return jsonify({"error": "invalid_settings", "message": str(exc)}), 400

    return jsonify(_settings_response_payload(conn, settings))


@bp.delete("/flights/settings")
@require_admin
def reset_flights_settings():
    """Reset persisted runtime flight settings back to environment (.env) defaults."""
    conn = get_db()
    settings = current_app.config["SETTINGS"]
    reset_flight_settings(conn, settings)
    return jsonify(_settings_response_payload(conn, settings))


@bp.get("/flights/usage")
@require_admin
def get_flights_usage():
    """Return FlightAware & AeroDataBox usage, remaining quotas, and estimated costs (admin/dev)."""
    date_arg = (request.args.get("date") or "").strip() or None
    month_arg = (request.args.get("month") or "").strip() or None
    if date_arg and not _DATE_RE.match(date_arg):
        return jsonify({"error": "invalid_date", "message": "Query param 'date' must be YYYY-MM-DD."}), 400
    if month_arg and not _MONTH_RE.match(month_arg):
        return jsonify({"error": "invalid_month", "message": "Query param 'month' must be YYYY-MM."}), 400

    recent_raw = request.args.get("recent_limit", "20")
    try:
        recent_limit = int(recent_raw)
    except ValueError:
        return jsonify({"error": "invalid_limit", "message": "'recent_limit' must be an integer."}), 400

    conn = get_db()
    settings = current_app.config["SETTINGS"]
    providers = _get_providers()
    report = get_flight_usage_report(
        conn,
        settings,
        providers,
        date_str=date_arg,
        month_str=month_arg,
        recent_limit=recent_limit,
    )
    return jsonify(report)


@bp.get("/flights/<ident>")
@require_auth
def get_flight_status(ident: str):
    """Fetch cached or live flight status (times, gates, terminals, baggage claim).

    ``itinerary=1`` adds what a new trip leg needs: local times, both airports and their cities.
    """
    flight_date = (request.args.get("date") or "").strip()
    if not _DATE_RE.match(flight_date):
        return jsonify({"error": "invalid_date", "message": "Query param 'date' (YYYY-MM-DD) is required."}), 400

    refresh = request.args.get("refresh", "0").lower() in ("1", "true", "yes")
    force = request.args.get("force", "0").lower() in ("1", "true", "yes")
    requested_provider = (request.args.get("provider") or "").strip().lower() or None

    if requested_provider is not None:
        if not g.current_user.get("is_admin"):
            return (
                jsonify(
                    {
                        "error": "admin_required",
                        "message": "Per-request flight provider override requires admin privileges.",
                    }
                ),
                403,
            )
        if requested_provider not in VALID_FLIGHT_PROVIDERS:
            return (
                jsonify(
                    {
                        "error": "invalid_provider",
                        "message": f"Unknown provider '{requested_provider}'. Valid providers: {', '.join(VALID_FLIGHT_PROVIDERS)}.",
                    }
                ),
                400,
            )

    if force and not g.current_user.get("is_admin"):
        return (
            jsonify(
                {
                    "error": "admin_required",
                    "message": "Forcing refresh past cooldown requires admin privileges.",
                }
            ),
            403,
        )

    trip_id = request.args.get("trip_id")
    leg_id = request.args.get("leg_id")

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

    settings = current_app.config["SETTINGS"]
    custom_single = current_app.config.get("FLIGHT_PROVIDER")
    providers = _get_providers()
    fallback_default = (
        custom_single.name
        if (custom_single is not None and custom_single.name not in VALID_FLIGHT_PROVIDERS)
        else None
    )

    payload, status_code = lookup_flight_status(
        conn,
        settings,
        ident=ident,
        flight_date=flight_date,
        refresh=refresh,
        force=force,
        requested_provider=requested_provider,
        user_id=g.current_user["id"],
        trip_id=trip_id,
        leg_id=resolved_leg_id,
        providers=providers,
        fallback_default_provider=fallback_default,
    )
    if status_code == 200 and request.args.get("itinerary", "0").lower() in ("1", "true", "yes"):
        payload["itinerary"] = flight_itinerary(conn, geo_service(), payload["flight"]["id"])
    return jsonify(payload), status_code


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
