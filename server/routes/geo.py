"""Location / address / POI / timezone lookup endpoints (/api/v1/geo/...) backed by Google APIs + SQLite cache."""

from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request

from server.auth import require_auth
from server.db import get_db
from server.services.geocoding import GeocodingError, GoogleGeoService

bp = Blueprint("geo", __name__, url_prefix="/api/v1/geo")


def _geo_service() -> GoogleGeoService:
    custom = current_app.config.get("GEO_SERVICE")
    if custom is not None:
        return custom
    return GoogleGeoService(api_key=current_app.config["SETTINGS"].google_maps_api_key)


@bp.get("/geocode")
@require_auth
def geocode():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"error": "missing_query", "message": "Query param 'q' is required."}), 400
    try:
        res = _geo_service().geocode(get_db(), q)
    except GeocodingError as exc:
        code = 503 if "not configured" in str(exc) else 502
        return jsonify({"error": "geo_error", "message": str(exc)}), code
    return jsonify(res)


@bp.get("/places")
@require_auth
def search_places():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"error": "missing_query", "message": "Query param 'q' is required."}), 400
    lat = float(request.args["lat"]) if request.args.get("lat") else None
    lon = float(request.args["lon"]) if request.args.get("lon") else None
    try:
        res = _geo_service().search_places(get_db(), q, lat=lat, lon=lon)
    except GeocodingError as exc:
        code = 503 if "not configured" in str(exc) else 502
        return jsonify({"error": "geo_error", "message": str(exc)}), code
    return jsonify(res)


@bp.get("/timezone")
@require_auth
def lookup_timezone():
    try:
        lat = float(request.args["lat"])
        lon = float(request.args["lon"])
    except (KeyError, ValueError):
        return jsonify({"error": "invalid_coords", "message": "Numeric 'lat' and 'lon' query params are required."}), 400
    ts = int(request.args["timestamp"]) if request.args.get("timestamp") else None
    try:
        res = _geo_service().timezone_for_coords(get_db(), lat=lat, lon=lon, timestamp=ts)
    except GeocodingError as exc:
        code = 503 if "not configured" in str(exc) else 502
        return jsonify({"error": "geo_error", "message": str(exc)}), code
    return jsonify(res)
