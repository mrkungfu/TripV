"""Tests for auth, static serving, trip sync (ETag/version/delta), and city-only trips."""

from __future__ import annotations


def test_health_and_static_serving(client):
    h = client.get("/api/v1/health")
    assert h.status_code == 200
    data = h.get_json()
    assert data["status"] == "ok"
    assert data["dedicated_parsers"] == []

    idx = client.get("/")
    assert idx.status_code == 200
    assert b"html" in idx.data.lower()


def test_auth_lifecycle(client, auth_user, auth_headers):
    me = client.get("/api/v1/auth/me", headers=auth_headers)
    assert me.status_code == 200
    u = me.get_json()["user"]
    assert u["email"] == "alice@example.com"
    assert u["inbound_email"].startswith("trips+")
    assert u["inbound_email"].endswith("@trips.test.local")

    # Login creates a second device token
    login = client.post(
        "/api/v1/auth/login",
        json={"email": "alice@example.com", "password": "password123", "device_name": "iPhone"},
    )
    assert login.status_code == 200
    tok2 = login.get_json()["token"]

    # Logout revokes only the current token
    out = client.post("/api/v1/auth/logout", headers=auth_headers)
    assert out.status_code == 200
    assert client.get("/api/v1/auth/me", headers=auth_headers).status_code == 401
    assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tok2}"}).status_code == 200


def test_trip_sync_optimistic_concurrency_and_delta(client, auth_headers):
    create = client.post(
        "/api/v1/trips",
        headers=auth_headers,
        json={
            "title": "Japan 2026",
            "config": {
                "places": {
                    "sea": {"n": "Seattle", "cc": "USA", "lat": 47.6062, "lon": -122.3321, "off": -420},
                    "tyo": {"n": "Tokyo", "cc": "Japan", "lat": 35.6762, "lon": 139.6503, "off": 540},
                },
                "legs": [
                    {
                        "id": "L1",
                        "mode": "flight",
                        "from": "sea",
                        "to": "tyo",
                        "dep": "2026-09-05T10:45:00-07:00",
                        "arr": "2026-09-06T13:10:00+09:00",
                        "title": "SEA → NRT",
                    }
                ],
                "stays": [],
                "events": [],
            },
        },
    )
    assert create.status_code == 201
    trip = create.get_json()["trip"]
    tid = trip["id"]
    etag1 = trip["etag"]
    assert trip["version"] == 1
    assert trip["start_date"] == "2026-09-05"
    assert trip["end_date"] == "2026-09-06"

    # ETag 304 Not Modified
    r304 = client.get(f"/api/v1/trips/{tid}", headers={**auth_headers, "If-None-Match": f'"{etag1}"'})
    assert r304.status_code == 304

    # Valid update increments version
    upd = client.put(
        f"/api/v1/trips/{tid}",
        headers=auth_headers,
        json={"title": "Japan Autumn 2026", "base_version": 1, "config": trip["config"]},
    )
    assert upd.status_code == 200
    assert upd.get_json()["trip"]["version"] == 2

    # Stale update gets 409 Conflict
    stale = client.put(
        f"/api/v1/trips/{tid}",
        headers=auth_headers,
        json={"title": "Stale write", "base_version": 1, "config": trip["config"]},
    )
    assert stale.status_code == 409
    assert stale.get_json()["current_version"] == 2

    # Soft delete shows up as tombstone when include_deleted=1
    d = client.delete(f"/api/v1/trips/{tid}", headers=auth_headers)
    assert d.status_code == 200
    listed_active = client.get("/api/v1/trips", headers=auth_headers).get_json()["trips"]
    assert listed_active == []
    listed_all = client.get("/api/v1/trips?include_deleted=1", headers=auth_headers).get_json()["trips"]
    assert len(listed_all) == 1
    assert listed_all[0]["deleted_at"] is not None


def test_city_only_trip_without_bookings_generates_viewer_config(client, auth_headers):
    create = client.post(
        "/api/v1/trips",
        headers=auth_headers,
        json={
            "title": "Unbooked Europe Idea",
            "stops": [
                {
                    "place_key": "par",
                    "name": "Paris",
                    "country_code": "FR",
                    "lat": 48.8566,
                    "lon": 2.3522,
                    "utc_offset": 120,
                    "arrive_at": "2026-07-01",
                    "depart_at": "2026-07-05",
                },
                {
                    "place_key": "rom",
                    "name": "Rome",
                    "country_code": "IT",
                    "lat": 41.9028,
                    "lon": 12.4964,
                    "utc_offset": 120,
                    "arrive_at": "2026-07-05",
                    "depart_at": "2026-07-10",
                },
            ],
        },
    )
    assert create.status_code == 201
    trip = create.get_json()["trip"]
    assert trip["config"]["legs"] == []
    assert len(trip["stops"]) == 2
    assert trip["start_date"] == "2026-07-01"
    assert trip["end_date"] == "2026-07-10"

    # Viewer config synthesizes a gap leg so index.html can render the route immediately
    vc = client.get(f"/api/v1/trips/{trip['id']}/viewer-config", headers=auth_headers)
    assert vc.status_code == 200
    cfg = vc.get_json()
    assert "par" in cfg["places"] and "rom" in cfg["places"]
    assert len(cfg["legs"]) == 1
    assert cfg["legs"][0]["mode"] == "gap"
    assert cfg["legs"][0]["from"] == "par"
    assert cfg["legs"][0]["to"] == "rom"


def test_normalized_tables_roundtrip_and_granular_crud(client, auth_headers):
    """Verify places, legs, stays, and events live in normalized SQLite tables and round-trip cleanly."""
    sabbatical_sample = {
        "title": "Sabbatical!",
        "places": {
            "phx": {"n": "Phoenix", "r": "", "cc": "USA", "lat": 33.4342, "lon": -112.0116, "off": -420},
            "saw": {"n": "Istanbul", "r": "", "cc": "Türkiye", "lat": 40.8986, "lon": 29.3092, "off": 180},
            "ankara": {"n": "Ankara", "r": "", "cc": "Türkiye", "lat": 39.93, "lon": 32.86, "off": 180},
            "vienna": {"n": "Vienna", "r": "", "cc": "Austria", "lat": 48.2082, "lon": 16.3738, "off": 120},
        },
        "legs": [
            {
                "mode": "flight",
                "from": "saw",
                "to": "vienna",
                "dep": "2026-10-16T11:30:00+03:00",
                "arr": "2026-10-16T12:50:00+02:00",
                "title": "IST → VIE",
                "op": "TK 1885 (Turkish Airlines)",
                "conf": "UJ4KC5",
            },
            {
                "mode": "train",
                "from": "saw",
                "to": "ankara",
                "dep": "2026-10-06T13:05:00+03:00",
                "arr": "2026-10-06T17:34:00+03:00",
                "title": "Söğütlüçeşme → Ankara Gar",
                "op": "TCDD 81012",
                "conf": "S26H8BDNL",
                "seat": "5A, 5B",
            },
        ],
        "stays": [
            {
                "place": "saw",
                "name": "Marmara Guesthouse",
                "in": "2026-10-01T13:00:00+03:00",
                "out": "2026-10-06T11:00:00+03:00",
                "addr": "Akbiyik Cad. Terbiyik Sok. No:15 Sultanahmet, Fatih, Istanbul, 34437, Turkey",
                "det": "PIN Code: 7408",
            }
        ],
        "events": [
            {
                "kind": "activity",
                "place": "saw",
                "title": "Two Markets, Two Continents",
                "start": "2026-10-03T09:30:00+03:00",
                "end": "2026-10-03T16:00:00+03:00",
                "det": "Meet at Galata Bridge kiosk",
            },
            {
                "kind": "activity",
                "place": "ankara",
                "title": "Drop luggage at station lockers",
                "start": "2026-10-06T17:45:00+03:00",
            },
        ],
    }

    created = client.post("/api/v1/trips", headers=auth_headers, json={"config": sabbatical_sample})
    assert created.status_code == 201
    trip = created.get_json()["trip"]
    tid = trip["id"]

    # Round-trip UI config matches input structure
    cfg = trip["config"]
    assert set(cfg["places"].keys()) == {"phx", "saw", "ankara", "vienna"}
    assert len(cfg["legs"]) == 2
    assert len(cfg["stays"]) == 1
    assert len(cfg["events"]) == 2
    assert "end" not in cfg["events"][1]

    # Normalized table endpoints expose structured columns (auto-extracted flight_number, airports, pin_code!)
    legs = client.get(f"/api/v1/trips/{tid}/legs", headers=auth_headers).get_json()["legs"]
    tk_leg = next(l for l in legs if l["mode"] == "flight")
    assert tk_leg["flight_number"] == "TK1885"
    assert tk_leg["dep_airport"] == "IST"
    assert tk_leg["arr_airport"] == "VIE"
    assert tk_leg["from_place_key"] == "saw"

    stays = client.get(f"/api/v1/trips/{tid}/stays", headers=auth_headers).get_json()["stays"]
    assert stays[0]["pin_code"] == "7408"

    # Granular PATCH on a single stay bumps trip version
    patch_stay = client.patch(
        f"/api/v1/trips/{tid}/stays/{stays[0]['id']}",
        headers=auth_headers,
        json={"conf": "BK-998877", "phone": "+90 212-555-0101"},
    )
    assert patch_stay.status_code == 200
    assert patch_stay.get_json()["trip_version"] == 2

    # Granular POST + soft DELETE on an event preserves deleted flag in assembled config
    ev_new = client.post(
        f"/api/v1/trips/{tid}/events",
        headers=auth_headers,
        json={"kind": "activity", "place": "vienna", "title": "Coffeehouse", "start": "2026-10-16T15:00:00+02:00"},
    )
    assert ev_new.status_code == 201
    ev_id = ev_new.get_json()["event"]["id"]

    ev_del = client.delete(f"/api/v1/trips/{tid}/events/{ev_id}", headers=auth_headers)
    assert ev_del.status_code == 200

    # Active events list excludes soft-deleted; full UI config preserves deleted: true for undo
    active_events = client.get(f"/api/v1/trips/{tid}/events", headers=auth_headers).get_json()["events"]
    assert len(active_events) == 2
    full_cfg = client.get(f"/api/v1/trips/{tid}", headers=auth_headers).get_json()["trip"]["config"]
    assert len(full_cfg["events"]) == 3
    assert full_cfg["events"][2]["deleted"] is True
    assert full_cfg["stays"][0]["conf"] == "BK-998877"

