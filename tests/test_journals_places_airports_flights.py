"""Tests for Markdown journals, saved places + photos, OurAirports ingestion, and FlightAware tracking."""

from __future__ import annotations

import base64

from server.db import connect
from server.services.airports import ingest_airports_csv_text
from server.services.flights import FlightStatusRecord


def test_journals_markdown_and_saved_places_with_photos(client, auth_headers):
    trip = client.post("/api/v1/trips", headers=auth_headers, json={"title": "Tokyo Eats"}).get_json()["trip"]
    tid = trip["id"]

    # Upsert daily Markdown journal
    j = client.put(
        f"/api/v1/trips/{tid}/journals/2026-09-07",
        headers=auth_headers,
        json={
            "title": "Tsukiji & Ginza",
            "place_key": "tyo",
            "mood": "energized",
            "tags": ["food", "walking"],
            "body_md": "## Morning\n\nHad amazing tamagoyaki at Tsukiji.",
        },
    )
    assert j.status_code == 201
    entry_id = j.get_json()["entry"]["id"]

    # Export as .md file with frontmatter
    md = client.get(f"/api/v1/trips/{tid}/journals/2026-09-07.md", headers=auth_headers)
    assert md.status_code == 200
    assert md.mimetype == "text/markdown"
    assert b"date: 2026-09-07" in md.data
    assert b"Had amazing tamagoyaki" in md.data

    # Create a saved place (restaurant) linked to the trip
    sp = client.post(
        "/api/v1/saved-places",
        headers=auth_headers,
        json={
            "trip_id": tid,
            "place_key": "tyo",
            "name": "Sushi Dai",
            "category": "restaurant",
            "address": "Toyosu Market, Tokyo",
            "lat": 35.6455,
            "lon": 139.7845,
            "rating": 5.0,
            "visited": True,
            "notes_md": "Worth the 5am queue. Order the seasonal omakase.",
            "tags": ["sushi", "must-visit"],
        },
    )
    assert sp.status_code == 201
    place_id = sp.get_json()["saved_place"]["id"]

    # Upload a photo attached to the saved place (and one to the journal)
    fake_jpg = base64.b64encode(b"\xff\xd8\xff\xe0fakejpeg").decode("ascii")
    att = client.post(
        "/api/v1/attachments",
        headers=auth_headers,
        json={
            "trip_id": tid,
            "entity_type": "saved_place",
            "entity_id": place_id,
            "filename": "otoro.jpg",
            "content_type": "image/jpeg",
            "data_base64": fake_jpg,
            "kind": "photo",
            "caption": "Best piece of the morning",
        },
    )
    assert att.status_code == 201
    att_id = att.get_json()["attachment"]["id"]

    # Fetching saved place includes its attached photos
    fetched = client.get(f"/api/v1/saved-places/{place_id}", headers=auth_headers).get_json()["saved_place"]
    assert len(fetched["attachments"]) == 1
    assert fetched["attachments"][0]["id"] == att_id

    # Download photo bytes
    dl = client.get(f"/api/v1/attachments/{att_id}/download", headers=auth_headers)
    assert dl.status_code == 200
    assert dl.data.startswith(b"\xff\xd8\xff\xe0")

    # Search saved places
    found = client.get("/api/v1/saved-places?q=omakase", headers=auth_headers).get_json()["saved_places"]
    assert len(found) == 1 and found[0]["name"] == "Sushi Dai"
    assert entry_id


def test_ourairports_ingestion_and_lookup(settings, client):
    sample_csv = (
        "id,ident,type,name,latitude_deg,longitude_deg,elevation_ft,continent,iso_country,iso_region,municipality,scheduled_service,icao_code,iata_code,gps_code,local_code\n"
        "3875,KSEA,large_airport,Seattle-Tacoma International Airport,47.449001,-122.308998,433,NA,US,US-WA,Seattle,yes,KSEA,SEA,KSEA,SEA\n"
        "5226,RJAA,large_airport,Narita International Airport,35.764702,140.386002,141,AS,JP,JP-12,Tokyo,yes,RJAA,NRT,RJAA,\n"
        "9999,SMALL1,small_airport,Tiny Field,40.0,-100.0,1000,NA,US,US-NE,Nowhere,no,,,SMALL1,\n"
    )
    conn = connect(settings.db_path)
    try:
        stats = ingest_airports_csv_text(conn, sample_csv)
    finally:
        conn.close()
    assert stats["upserted"] == 3

    sea = client.get("/api/v1/airports/sea")
    assert sea.status_code == 200
    assert sea.get_json()["airport"]["name"] == "Seattle-Tacoma International Airport"

    nrt = client.get("/api/v1/airports/RJAA")
    assert nrt.status_code == 200
    assert nrt.get_json()["airport"]["iata_code"] == "NRT"

    search = client.get("/api/v1/airports?q=Tokyo").get_json()["airports"]
    assert len(search) == 1 and search[0]["iata_code"] == "NRT"


class _FakeFlightAwareProvider:
    name = "flightaware"
    configured = True

    def __init__(self):
        self.gate = "S12"
        self.delay = 0
        self.calls = 0

    def fetch_flight(self, ident: str, flight_date: str) -> FlightStatusRecord:
        self.calls += 1
        return FlightStatusRecord(
            flight_ident=ident,
            flight_date=flight_date,
            provider=self.name,
            provider_flight_id=f"{ident}-12345",
            origin_iata="SEA",
            destination_iata="NRT",
            status="Delayed" if self.delay else "Scheduled",
            scheduled_out="2026-09-05T17:45:00Z",
            estimated_out="2026-09-05T18:15:00Z" if self.delay else "2026-09-05T17:45:00Z",
            terminal_origin="S",
            gate_origin=self.gate,
            terminal_destination="1",
            gate_destination="34",
            baggage_claim="B4",
            aircraft_type="B789",
            registration="N801EX",
            departure_delay_sec=self.delay,
        )


def test_flightaware_tracking_cache_and_change_detection(app, client, auth_headers):
    fake = _FakeFlightAwareProvider()
    app.config["FLIGHT_PROVIDER"] = fake

    trip = client.post("/api/v1/trips", headers=auth_headers, json={"title": "Flight Test"}).get_json()["trip"]

    # First fetch hits provider and stores in SQLite
    r1 = client.get(f"/api/v1/flights/EX810?date=2026-09-05&trip_id={trip['id']}&leg_id=L1", headers=auth_headers)
    assert r1.status_code == 200
    b1 = r1.get_json()
    assert b1["cached"] is False
    assert b1["flight"]["gate_origin"] == "S12"
    assert b1["flight"]["baggage_claim"] == "B4"
    assert fake.calls == 1

    # Second fetch without refresh=1 hits SQLite cache
    r2 = client.get("/api/v1/flights/EX810?date=2026-09-05", headers=auth_headers)
    assert r2.status_code == 200
    assert r2.get_json()["cached"] is True
    assert fake.calls == 1

    # Simulate gate change & 30-min delay on refresh=1 -> returns structured changes diff!
    fake.gate = "S15"
    fake.delay = 1800
    r3 = client.get("/api/v1/flights/EX810?date=2026-09-05&refresh=1", headers=auth_headers)
    assert r3.status_code == 200
    b3 = r3.get_json()
    assert b3["cached"] is False
    changed_fields = {c["field"]: (c["from"], c["to"]) for c in b3["changes"]}
    assert changed_fields["gate_origin"] == ("S12", "S15")
    assert changed_fields["status"] == ("Scheduled", "Delayed")

    # Trip flight list returns tracked flights
    tf = client.get(f"/api/v1/trips/{trip['id']}/flights", headers=auth_headers).get_json()["flights"]
    assert len(tf) == 1 and tf[0]["gate_origin"] == "S15"
