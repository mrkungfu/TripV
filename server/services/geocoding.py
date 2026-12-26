"""Google Maps Platform (Geocoding, Places Text Search, Time Zone) client with SQLite caching."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

from server.db import utc_now


class GeocodingError(RuntimeError):
    pass


class GoogleGeoService:
    """Thin stdlib HTTP client for Google Geocoding / Places (New) / Time Zone APIs."""

    def __init__(self, *, api_key: str, timeout_sec: int = 15) -> None:
        self.api_key = api_key
        self.timeout_sec = timeout_sec

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def _cache_get(self, conn: sqlite3.Connection, cache_key: str) -> dict[str, Any] | None:
        now = utc_now()
        row = conn.execute(
            """
            SELECT response_json FROM geocode_cache
            WHERE cache_key = ? AND (expires_at IS NULL OR expires_at > ?)
            """,
            (cache_key, now),
        ).fetchone()
        if not row:
            return None
        return json.loads(row["response_json"])

    def _cache_set(
        self,
        conn: sqlite3.Connection,
        *,
        cache_key: str,
        provider: str,
        query: str,
        payload: dict[str, Any],
        ttl_days: int = 30,
    ) -> None:
        now = utc_now()
        expires = (
            (datetime.now(timezone.utc) + timedelta(days=ttl_days))
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        with conn:
            conn.execute(
                """
                INSERT INTO geocode_cache (cache_key, provider, query, response_json, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    response_json = excluded.response_json,
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at
                """,
                (cache_key, provider, query, json.dumps(payload), now, expires),
            )

    def _make_key(self, kind: str, query: str) -> str:
        digest = hashlib.sha256(f"{kind}:{query.strip().lower()}".encode("utf-8")).hexdigest()
        return f"google:{kind}:{digest}"

    def geocode(self, conn: sqlite3.Connection, address: str) -> dict[str, Any]:
        """Resolve an address or city name to coordinates & normalized address components."""
        cache_key = self._make_key("geocode", address)
        cached = self._cache_get(conn, cache_key)
        if cached is not None:
            return {"cached": True, **cached}

        if not self.configured:
            raise GeocodingError("GOOGLE_MAPS_API_KEY is not configured.")

        qs = urllib.parse.urlencode({"address": address, "key": self.api_key})
        url = f"https://maps.googleapis.com/maps/api/geocode/json?{qs}"
        data = _http_get_json(url, timeout=self.timeout_sec)

        results = []
        for item in data.get("results", []):
            loc = item.get("geometry", {}).get("location", {})
            comps = {t: c.get("long_name") for c in item.get("address_components", []) for t in c.get("types", [])}
            short_comps = {
                t: c.get("short_name") for c in item.get("address_components", []) for t in c.get("types", [])
            }
            results.append(
                {
                    "formatted_address": item.get("formatted_address", ""),
                    "place_id": item.get("place_id"),
                    "lat": loc.get("lat"),
                    "lon": loc.get("lng"),
                    "city": comps.get("locality") or comps.get("postal_town") or comps.get("administrative_area_level_1"),
                    "region": comps.get("administrative_area_level_1") or "",
                    "country": comps.get("country") or "",
                    "country_code": short_comps.get("country") or "",
                    "types": item.get("types", []),
                }
            )

        out = {"status": data.get("status", "UNKNOWN"), "results": results}
        if data.get("status") in ("OK", "ZERO_RESULTS"):
            self._cache_set(conn, cache_key=cache_key, provider="google_geocode", query=address, payload=out)
        return {"cached": False, **out}

    def search_places(
        self,
        conn: sqlite3.Connection,
        query: str,
        *,
        lat: float | None = None,
        lon: float | None = None,
    ) -> dict[str, Any]:
        """Search POIs/restaurants/hotels using Google Places API (New) Text Search."""
        bias_key = f"{query}|{lat:.3f},{lon:.3f}" if (lat is not None and lon is not None) else query
        cache_key = self._make_key("places", bias_key)
        cached = self._cache_get(conn, cache_key)
        if cached is not None:
            return {"cached": True, **cached}

        if not self.configured:
            raise GeocodingError("GOOGLE_MAPS_API_KEY is not configured.")

        body: dict[str, Any] = {"textQuery": query, "maxResultCount": 8}
        if lat is not None and lon is not None:
            body["locationBias"] = {
                "circle": {"center": {"latitude": lat, "longitude": lon}, "radius": 25000.0}
            }

        req = urllib.request.Request(
            "https://places.googleapis.com/v1/places:searchText",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Goog-Api-Key": self.api_key,
                "X-Goog-FieldMask": (
                    "places.id,places.displayName,places.formattedAddress,places.location,"
                    "places.nationalPhoneNumber,places.internationalPhoneNumber,places.websiteUri,"
                    "places.primaryType,places.rating,places.addressComponents"
                ),
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise GeocodingError(f"Google Places HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:300]}") from exc
        except urllib.error.URLError as exc:
            raise GeocodingError(f"Google Places network error: {exc.reason}") from exc

        places = []
        for p in data.get("places", []):
            loc = p.get("location", {})
            comps = {t: c for c in p.get("addressComponents", []) for t in c.get("types", [])}
            city = comps.get("locality") or comps.get("postal_town") or comps.get("administrative_area_level_1") or {}
            name = city.get("longText", "")
            if comps.get("administrative_area_level_1", {}).get("longText") == "Tokyo" and name.endswith(" City"):
                name = "Tokyo"  # its wards ("Shinjuku City") come back as cities of their own
            places.append(
                {
                    "google_place_id": p.get("id"),
                    "name": (p.get("displayName") or {}).get("text", ""),
                    "address": p.get("formattedAddress", ""),
                    "lat": loc.get("latitude"),
                    "lon": loc.get("longitude"),
                    "phone": p.get("internationalPhoneNumber") or p.get("nationalPhoneNumber") or "",
                    "url": p.get("websiteUri", ""),
                    "primary_type": p.get("primaryType", ""),
                    "rating": p.get("rating"),
                    "city": name,
                    "country_code": comps.get("country", {}).get("shortText", ""),
                }
            )
        out = {"places": places}
        self._cache_set(conn, cache_key=cache_key, provider="google_places", query=bias_key, payload=out, ttl_days=14)
        return {"cached": False, **out}

    def timezone_for_coords(
        self,
        conn: sqlite3.Connection,
        *,
        lat: float,
        lon: float,
        timestamp: int | None = None,
    ) -> dict[str, Any]:
        """Resolve IANA timezone & UTC offset in minutes for coordinates at a timestamp."""
        ts = int(timestamp if timestamp is not None else time.time())
        # Bucket timestamp to day for cache hits
        day_bucket = ts - (ts % 86400)
        q = f"{lat:.4f},{lon:.4f}@{day_bucket}"
        cache_key = self._make_key("timezone", q)
        cached = self._cache_get(conn, cache_key)
        if cached is not None:
            return {"cached": True, **cached}

        if not self.configured:
            raise GeocodingError("GOOGLE_MAPS_API_KEY is not configured.")

        qs = urllib.parse.urlencode({"location": f"{lat},{lon}", "timestamp": ts, "key": self.api_key})
        url = f"https://maps.googleapis.com/maps/api/timezone/json?{qs}"
        data = _http_get_json(url, timeout=self.timeout_sec)

        raw_off = int(data.get("rawOffset", 0) or 0)
        dst_off = int(data.get("dstOffset", 0) or 0)
        out = {
            "status": data.get("status", "UNKNOWN"),
            "time_zone_id": data.get("timeZoneId"),
            "time_zone_name": data.get("timeZoneName"),
            "utc_offset_minutes": (raw_off + dst_off) // 60,
            "raw_offset_sec": raw_off,
            "dst_offset_sec": dst_off,
        }
        if data.get("status") == "OK":
            self._cache_set(conn, cache_key=cache_key, provider="google_timezone", query=q, payload=out, ttl_days=90)
        return {"cached": False, **out}


def _http_get_json(url: str, *, timeout: int = 15) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": "tripv-server/0.1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise GeocodingError(f"Google API HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:300]}") from exc
    except urllib.error.URLError as exc:
        raise GeocodingError(f"Google API network error: {exc.reason}") from exc
