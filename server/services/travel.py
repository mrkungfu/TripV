"""Turn airports, city names and flight numbers into what the itinerary needs: a city with
map coordinates and the UTC offset in force there on the day of travel."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from math import asin, cos, radians, sin, sqrt
from typing import Any
from zoneinfo import ZoneInfo

from server.services.airports import lookup_airport
from server.services.geocoding import GeocodingError, GoogleGeoService

# The city an airport serves, where OurAirports lists the suburb or village it stands in.
_CITY_SERVED = {
    "ATH": "Athens", "AVV": "Melbourne", "BGY": "Milan", "BRU": "Brussels", "BSL": "Basel", "BVA": "Paris",
    "CGN": "Cologne", "CRL": "Brussels", "CVG": "Cincinnati", "DFW": "Dallas", "DPS": "Denpasar",
    "EDI": "Edinburgh", "HHN": "Frankfurt", "IAD": "Washington", "KUL": "Kuala Lumpur", "KUT": "Kutaisi",
    "LIN": "Milan", "LTN": "London", "MXP": "Milan", "NGO": "Nagoya", "NRT": "Tokyo", "OTP": "Bucharest",
    "SAW": "Istanbul", "TPE": "Taipei", "TRF": "Oslo", "VCE": "Venice", "WMI": "Warsaw",
}

_SETTLEMENT_TYPES = {
    "locality", "postal_town", "colloquial_area", "sublocality", "neighborhood", "archipelago", "island",
    "natural_feature", "country", "administrative_area_level_1", "administrative_area_level_2",
    "administrative_area_level_3",
}  # fmt: skip

# A time zone's name doesn't depend on the date, so always asking about the same one keeps it cached.
_ZONE_LOOKUP_TIMESTAMP = 1767225600


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    a = (
        sin(radians(lat2 - lat1) / 2) ** 2
        + cos(radians(lat1)) * cos(radians(lat2)) * sin(radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * 6371 * asin(min(1.0, sqrt(a)))


def city_served(airport: dict[str, Any]) -> str:
    """The city name for an airport row: ``Paris (Roissy-en-France, Val-d'Oise)`` -> ``Paris``."""
    known = _CITY_SERVED.get(airport.get("iata_code") or "")
    return known or re.split(r"[(,/]", airport.get("municipality") or "")[0].strip() or airport["name"]


def parse_moment(value: str | None) -> datetime | None:
    """An ISO date or datetime; a bare date means noon. Without an offset it is local time at the place."""
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    return dt.replace(hour=12) if len(value) == 10 else dt


def _zone(name: str | None) -> ZoneInfo | None:
    try:
        return ZoneInfo(name) if name else None
    except (KeyError, OSError, ValueError):  # ZoneInfoNotFoundError is a KeyError
        return None


def zone_at(conn: sqlite3.Connection, geo: GoogleGeoService, lat: float, lon: float) -> str | None:
    """IANA time zone at a point, or None when Google can't be asked."""
    try:
        return geo.timezone_for_coords(conn, lat=lat, lon=lon, timestamp=_ZONE_LOOKUP_TIMESTAMP)["time_zone_id"]
    except GeocodingError:
        return None


def utc_offset(zone_name: str | None, at: datetime | None) -> int | None:
    """Minutes from UTC in a zone at a moment (now, if none is given)."""
    zone = _zone(zone_name)
    if zone is None:
        return None
    moment = at or datetime.now(timezone.utc)
    local = moment.replace(tzinfo=zone) if moment.tzinfo is None else moment.astimezone(zone)
    offset = local.utcoffset()
    return int(offset.total_seconds() // 60) if offset is not None else None


def find_cities(
    conn: sqlite3.Connection, geo: GoogleGeoService, query: str, *, at: datetime | None = None
) -> list[dict[str, Any]]:
    """Cities, towns and regions matching a name. Raises GeocodingError when Google can't be asked."""
    found = geo.geocode(conn, query)
    if found.get("status") not in ("OK", "ZERO_RESULTS"):
        raise GeocodingError(f"Google Geocoding answered {found.get('status')}.")
    out = []
    for r in found["results"]:
        types = set(r.get("types") or [])
        if not types & _SETTLEMENT_TYPES or r.get("lat") is None:
            continue
        exact = types & {"locality", "postal_town"}
        zone = zone_at(conn, geo, r["lat"], r["lon"])
        out.append(
            {
                "name": (exact and r.get("city")) or r["formatted_address"].split(",")[0].strip(),
                "region": r.get("region") or "",
                "country": r.get("country") or "",
                "country_code": r.get("country_code") or "",
                "lat": r["lat"],
                "lon": r["lon"],
                "time_zone": zone,
                "utc_offset": utc_offset(zone, at),
            }
        )
    return out


def describe_airport(
    conn: sqlite3.Connection,
    geo: GoogleGeoService,
    code: str,
    *,
    at: datetime | None = None,
    zone_hint: str | None = None,
) -> dict[str, Any] | None:
    """An airport plus the city it serves. Without Google the city sits at the airport's coordinates."""
    row = lookup_airport(conn, code)
    if not row or row["latitude_deg"] is None or row["longitude_deg"] is None:
        return None
    lat, lon, country = row["latitude_deg"], row["longitude_deg"], row["iso_country"] or ""
    zone = zone_hint if _zone(zone_hint) else zone_at(conn, geo, lat, lon)
    offset = utc_offset(zone, at)
    name = city_served(row)
    city = {
        "name": name, "region": "", "country": "", "country_code": country,
        "lat": lat, "lon": lon, "time_zone": zone, "utc_offset": offset,
    }  # fmt: skip
    try:
        for hit in geo.geocode(conn, f"{name}, {country}")["results"]:
            # a namesake elsewhere is worse than the airport's own coordinates
            if hit.get("lat") is not None and distance_km(lat, lon, hit["lat"], hit["lon"]) < 120:
                city.update({k: hit.get(k) or "" for k in ("region", "country")}, lat=hit["lat"], lon=hit["lon"])
                break
    except GeocodingError:
        pass
    return {
        "code": row["iata_code"] or row["icao_code"] or row["ident"],
        "name": row["name"],
        "lat": lat,
        "lon": lon,
        "time_zone": zone,
        "utc_offset": offset,
        "city": city,
    }


def _provider_zone(raw: dict[str, Any], *keys: str) -> str | None:
    """The airport time zone a flight provider sent along: FlightAware ``timezone``, AeroDataBox ``timeZone``."""
    for key in keys:
        node = raw.get(key)
        if isinstance(node, dict):
            node = node.get("airport") if isinstance(node.get("airport"), dict) else node
            if node.get("timezone") or node.get("timeZone"):
                return node.get("timezone") or node.get("timeZone")
    return None


def flight_itinerary(conn: sqlite3.Connection, geo: GoogleGeoService, flight_row_id: str) -> dict[str, Any]:
    """A tracked flight as an itinerary leg: local scheduled times, both airports and their cities."""
    row = conn.execute("SELECT * FROM flight_tracking WHERE id = ?", (flight_row_id,)).fetchone()
    raw = json.loads(row["raw_json"] or "{}")

    def end(code: str | None, iso: str | None, *keys: str) -> tuple[dict[str, Any] | None, str | None]:
        at = parse_moment(iso)
        if at is not None and at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        airport = describe_airport(conn, geo, code, at=at, zone_hint=_provider_zone(raw, *keys)) if code else None
        if at is not None and airport and airport["utc_offset"] is not None:
            at = at.astimezone(timezone(timedelta(minutes=airport["utc_offset"])))
        return airport, at.isoformat(timespec="seconds") if at else None

    origin, dep = end(row["origin_iata"], row["scheduled_out"] or row["estimated_out"], "origin", "departure")
    destination, arr = end(row["destination_iata"], row["scheduled_in"] or row["estimated_in"], "destination", "arrival")
    airline = raw.get("airline")
    ident = re.match(r"^([A-Z]{3}|[A-Z0-9]{2})(\d.*)$", row["flight_ident"])
    return {
        "number": f"{ident[1]} {ident[2]}" if ident else row["flight_ident"],
        "airline": (airline.get("name") if isinstance(airline, dict) else None) or "",
        "origin": origin,
        "destination": destination,
        "dep": dep,
        "arr": arr,
        "terminal_origin": row["terminal_origin"],
        "terminal_destination": row["terminal_destination"],
        "aircraft": row["aircraft_type"] or "",
        "cancelled": bool(row["cancelled"]),
    }
