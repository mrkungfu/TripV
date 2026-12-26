"""Tests for what the add form looks up: flights as itinerary legs, airports as cities, and city search."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from server.db import connect
from server.services.airports import ingest_airports_csv_text
from server.services.flights import FlightAwareAeroAPIProvider
from server.services.geocoding import GeocodingError

_AIRPORTS = (
    "id,ident,type,name,latitude_deg,longitude_deg,elevation_ft,continent,iso_country,iso_region,municipality,scheduled_service,icao_code,iata_code,gps_code,local_code\n"
    "1,KSEA,large_airport,Seattle-Tacoma International Airport,47.449,-122.309,433,NA,US,US-WA,Seattle,yes,KSEA,SEA,KSEA,SEA\n"
    "2,RJAA,large_airport,Narita International Airport,35.7647,140.386,141,AS,JP,JP-12,Narita,yes,RJAA,NRT,RJAA,\n"
    "3,LFPG,large_airport,Charles de Gaulle International Airport,49.0127,2.55,392,EU,FR,FR-IDF,\"Paris (Roissy-en-France, Val-d'Oise)\",yes,LFPG,CDG,LFPG,\n"
    "4,XSEA,small_airport,Seattle Seaplane Strip,47.6,-122.3,0,NA,US,US-WA,Seattle,no,,,,\n"
)

_CITIES = {
    "seattle": ("Seattle", "Washington", "United States", "US", 47.6062, -122.3321, ["locality"]),
    "tokyo": ("Tokyo", "Tokyo", "Japan", "JP", 35.6762, 139.6503, ["administrative_area_level_1"]),
    "paris": ("Paris", "Texas", "United States", "US", 33.66, -95.55, ["locality"]),  # the wrong Paris
    "starbucks": ("Seattle", "Washington", "United States", "US", 47.61, -122.34, ["cafe", "establishment"]),
}


class _FakeGeo:
    def geocode(self, conn: Any, q: str) -> dict[str, Any]:
        hit = _CITIES.get(q.split(",")[0].lower())
        if not hit:
            return {"status": "ZERO_RESULTS", "results": []}
        name, region, country, code, lat, lon, types = hit
        return {
            "status": "OK",
            "results": [
                {"formatted_address": f"{name}, {country}", "lat": lat, "lon": lon, "city": name,
                 "region": region, "country": country, "country_code": code, "types": types}
            ],
        }  # fmt: skip

    def timezone_for_coords(self, conn: Any, *, lat: float, lon: float, timestamp: int | None = None) -> dict[str, Any]:
        zone = "America/Los_Angeles" if lon < -100 else "Asia/Tokyo" if lon > 100 else "Europe/Paris"
        return {"time_zone_id": zone}


class _NoGeo:
    def geocode(self, conn: Any, q: str) -> dict[str, Any]:
        raise GeocodingError("GOOGLE_MAPS_API_KEY is not configured.")

    def timezone_for_coords(self, conn: Any, **_: Any) -> dict[str, Any]:
        raise GeocodingError("GOOGLE_MAPS_API_KEY is not configured.")


@pytest.fixture()
def catalog(app, settings):
    conn = connect(settings.db_path)
    try:
        ingest_airports_csv_text(conn, _AIRPORTS)
    finally:
        conn.close()
    app.config["GEO_SERVICE"] = _FakeGeo()


def test_city_search_gives_offset_on_the_day_and_skips_businesses(catalog, client, auth_headers):
    summer = client.get("/api/v1/geo/cities?q=Seattle&at=2026-07-01T10:00", headers=auth_headers).get_json()["cities"]
    winter = client.get("/api/v1/geo/cities?q=Seattle&at=2026-12-01", headers=auth_headers).get_json()["cities"]
    assert (summer[0]["name"], summer[0]["country_code"], summer[0]["utc_offset"]) == ("Seattle", "US", -420)
    assert winter[0]["utc_offset"] == -480
    assert client.get("/api/v1/geo/cities?q=Starbucks", headers=auth_headers).get_json()["cities"] == []

    assert client.get("/api/v1/geo/cities?q=Seattle").status_code == 401
    assert client.get("/api/v1/geo/cities?q=Seattle&at=soon", headers=auth_headers).status_code == 400


def test_airport_resolves_to_the_city_it_serves(app, catalog, client, auth_headers):
    nrt = client.get("/api/v1/geo/airport/nrt?at=2026-09-06", headers=auth_headers).get_json()["airport"]
    assert nrt["code"] == "NRT" and nrt["utc_offset"] == 540
    assert (nrt["city"]["name"], nrt["city"]["lat"]) == ("Tokyo", 35.6762)

    # a namesake on another continent is ignored in favour of the airport's own position
    cdg = client.get("/api/v1/geo/airport/CDG", headers=auth_headers).get_json()["airport"]
    assert (cdg["city"]["name"], cdg["city"]["country_code"], cdg["city"]["lat"]) == ("Paris", "FR", 49.0127)

    app.config["GEO_SERVICE"] = _NoGeo()
    plain = client.get("/api/v1/geo/airport/SEA", headers=auth_headers).get_json()["airport"]
    assert plain["city"]["name"] == "Seattle" and plain["utc_offset"] is None
    assert client.get("/api/v1/geo/airport/ZZZ", headers=auth_headers).status_code == 404


def test_airport_search_can_skip_airfields_without_airlines(catalog, client):
    every = client.get("/api/v1/airports?q=seattle").get_json()["airports"]
    airline = client.get("/api/v1/airports?q=seattle&scheduled=1").get_json()["airports"]
    assert len(every) == 2 and [a["iata_code"] for a in airline] == ["SEA"]
    assert client.get("/api/v1/airports/CDG").get_json()["airport"]["city"] == "Paris"


def _flightaware(monkeypatch: pytest.MonkeyPatch, replies: dict[str, dict[str, Any]], **kwargs: Any):
    prov = FlightAwareAeroAPIProvider(api_key="k", **kwargs)
    calls: list[tuple[str, dict[str, str]]] = []

    def fake_get(path: str, **params: str) -> dict[str, Any]:
        calls.append((path, params))
        return next((v for k, v in replies.items() if path.startswith(k)), {})

    monkeypatch.setattr(prov, "_get", fake_get)
    return prov, calls


def _scheduled(out: str, arr: str) -> dict[str, Any]:
    return {
        "ident": "EXA810", "scheduled_out": out, "scheduled_in": arr, "origin": "KSEA", "origin_iata": "SEA",
        "destination": "RJAA", "destination_iata": "NRT", "aircraft_type": "B789",
    }  # fmt: skip


def test_flightaware_future_dates_use_schedules_and_local_dates(monkeypatch):
    day = (datetime.now(timezone.utc) + timedelta(days=90)).date()
    d = [(day + timedelta(days=n)).isoformat() for n in range(3)]
    # an evening departure in Seattle is already the next day in UTC
    rows = [_scheduled(f"{d[0]}T03:00:00Z", f"{d[0]}T13:00:00Z"), _scheduled(f"{d[1]}T03:00:00Z", f"{d[1]}T13:00:00Z")]
    prov, calls = _flightaware(
        monkeypatch, {"/schedules/": {"scheduled": rows}}, airport_zone=lambda code: "America/Los_Angeles"
    )

    rec = prov.fetch_flight("EX 810", d[0])

    assert [path.split("/")[1] for path, _ in calls] == ["schedules"]  # /flights rejects dates this far ahead
    assert calls[0][1] == {"airline": "EX", "flight_number": "810"}
    assert rec is not None and rec.scheduled_out == f"{d[1]}T03:00:00Z"
    assert (rec.origin_iata, rec.destination_iata, rec.status) == ("SEA", "NRT", "Scheduled")


def test_flightaware_near_dates_stay_inside_the_live_window(monkeypatch):
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    live = {"scheduled_out": f"{today}T12:00:00Z", "origin": {"code_iata": "SEA", "timezone": "UTC"}, "status": "En Route"}
    prov, calls = _flightaware(monkeypatch, {"/flights/": {"flights": [live]}})

    rec = prov.fetch_flight("EX810", today)

    assert rec is not None and rec.status == "En Route" and len(calls) == 1
    assert datetime.fromisoformat(calls[0][1]["end"]) <= now + timedelta(days=2)


def test_flight_number_becomes_an_itinerary_leg(app, catalog, client, auth_headers, monkeypatch):
    prov, _ = _flightaware(
        monkeypatch,
        {"/": {"scheduled": [_scheduled("2027-01-09T01:45:00Z", "2027-01-09T12:10:00Z")]}},
        airport_zone=lambda code: "America/Los_Angeles",
    )
    app.config["FLIGHT_PROVIDERS"] = {"flightaware": prov}

    url = "/api/v1/flights/EX810?date=2027-01-08"
    assert "itinerary" not in client.get(url, headers=auth_headers).get_json()
    it = client.get(url + "&itinerary=1", headers=auth_headers).get_json()["itinerary"]

    assert it["number"] == "EX 810"
    assert it["dep"] == "2027-01-08T17:45:00-08:00"  # local time, winter offset
    assert it["arr"] == "2027-01-09T21:10:00+09:00"
    assert (it["origin"]["city"]["name"], it["destination"]["city"]["name"]) == ("Seattle", "Tokyo")
