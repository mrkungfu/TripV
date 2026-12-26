"""Airport lookup & search backed by local OurAirports SQLite catalog (/api/v1/airports/...)."""

from __future__ import annotations

from flask import Blueprint, jsonify, request

from server.db import get_db
from server.services.airports import lookup_airport, search_airports
from server.services.travel import city_served

bp = Blueprint("airports", __name__, url_prefix="/api/v1/airports")


@bp.get("")
def search():
    q = (request.args.get("q") or "").strip()
    limit = int(request.args.get("limit", "20"))
    conn = get_db()
    if not q:
        count = conn.execute("SELECT COUNT(*) FROM airports").fetchone()[0]
        return jsonify({"airports": [], "total_catalog_count": count})
    scheduled = request.args.get("scheduled", "0").lower() in ("1", "true", "yes")
    found = search_airports(conn, q, limit=limit, scheduled_only=scheduled)
    return jsonify({"airports": [{**a, "city": city_served(a)} for a in found]})


@bp.get("/<code>")
def get_by_code(code: str):
    conn = get_db()
    airport = lookup_airport(conn, code)
    if not airport:
        return jsonify({"error": "not_found", "message": f"Airport '{code}' not found in local catalog."}), 404
    return jsonify({"airport": {**airport, "city": city_served(airport)}})
