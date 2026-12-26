"""What the web client relies on: lossless full-config saves, safe retries, conflicts, and cookie sessions."""

from __future__ import annotations

import sqlite3
import uuid

from server.db import MIGRATIONS_DIR, connect, init_db

CONFIG = {
    "title": "Japan",
    "places": {
        "sea": {"n": "Seattle", "r": "", "cc": "USA", "lat": 47.6, "lon": -122.3, "off": -420, "c": "#fff", "x-note": 1},
        "tyo": {"n": "Tokyo", "r": "", "cc": "Japan", "lat": 35.7, "lon": 139.7, "off": 540},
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
            "op": "EX 810",
        }
    ],
    "stays": [
        {
            "id": "S1",
            "place": "tyo",
            "name": "Garden Hotel",
            "in": "2026-09-06T15:00:00+09:00",
            "out": "2026-09-10T11:00:00+09:00",
        }
    ],
    "events": [],
    "focus": ["tyo"],
    "calendarOffset": 540,
    "myExtra": {"a": 1},
}


def _create(client, headers, **body):
    resp = client.post("/api/v1/trips", headers=headers, json={"config": CONFIG, **body})
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["trip"]


def _save(client, headers, trip, cfg, **body):
    resp = client.put(
        f"/api/v1/trips/{trip['id']}",
        headers=headers,
        json={"config": cfg, "base_version": trip["version"], **body},
    )
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["trip"]


def test_config_round_trips_exactly(client, auth_headers):
    trip = _create(client, auth_headers)
    assert trip["config"] == CONFIG
    assert _save(client, auth_headers, trip, CONFIG)["config"] == CONFIG


def test_config_keeps_its_key_order(client, auth_headers):
    config = _create(client, auth_headers)["config"]
    assert list(config) == list(CONFIG)
    assert list(config["places"]) == ["sea", "tyo"]
    assert list(config["places"]["sea"]) == list(CONFIG["places"]["sea"])
    assert list(config["legs"][0]) == list(CONFIG["legs"][0])

    # "zzz" sorts last but was put first
    cfg = {**CONFIG, "places": {"zzz": {**CONFIG["places"]["tyo"], "n": "Z"}, **CONFIG["places"]}}
    saved = client.post("/api/v1/trips", headers=auth_headers, json={"config": cfg}).get_json()["trip"]
    assert list(saved["config"]["places"]) == ["zzz", "sea", "tyo"]


def test_full_save_keeps_server_only_data(client, app, auth_headers):
    trip = _create(client, auth_headers)
    base = f"/api/v1/trips/{trip['id']}"
    leg = client.get(f"{base}/legs", headers=auth_headers).get_json()["legs"][0]
    stay = client.get(f"{base}/stays", headers=auth_headers).get_json()["stays"][0]
    client.patch(f"{base}/legs/{leg['id']}", headers=auth_headers, json={"depGate": "N7", "depTerminal": "S"})
    client.patch(f"{base}/stays/{stay['id']}", headers=auth_headers, json={"pinCode": "4321", "googlePlaceId": "gp1"})
    conn = connect(app.config["SETTINGS"].db_path)
    with conn:
        conn.execute(
            "INSERT INTO flight_tracking (id, trip_id, leg_id, flight_ident, flight_date, updated_at) "
            "VALUES ('ft', ?, ?, 'EX810', '2026-09-05', 'now')",
            (trip["id"], leg["id"]),
        )

    trip = client.get(base, headers=auth_headers).get_json()["trip"]
    cfg = trip["config"]
    cfg["legs"][0]["seat"] = "32K"
    cfg["stays"][0]["det"] = "Late check-in"
    trip = _save(client, auth_headers, trip, cfg)

    leg2 = client.get(f"{base}/legs", headers=auth_headers).get_json()["legs"][0]
    stay2 = client.get(f"{base}/stays", headers=auth_headers).get_json()["stays"][0]
    assert (leg2["id"], leg2["seat"], leg2["dep_gate"], leg2["dep_terminal"]) == (leg["id"], "32K", "N7", "S")
    assert leg2["created_at"] == leg["created_at"]
    assert (stay2["id"], stay2["pin_code"], stay2["google_place_id"]) == (stay["id"], "4321", "gp1")
    assert conn.execute("SELECT leg_id FROM flight_tracking").fetchone()[0] == leg["id"]
    conn.close()

    # a different flight can't keep the old flight's gate
    cfg = trip["config"]
    cfg["legs"][0]["op"] = "EX 999"
    _save(client, auth_headers, trip, cfg)
    leg3 = client.get(f"{base}/legs", headers=auth_headers).get_json()["legs"][0]
    assert (leg3["flight_number"], leg3["dep_gate"]) == ("EX999", None)


def test_full_save_clears_what_was_removed(client, auth_headers):
    trip = _create(client, auth_headers)
    cfg = {k: v for k, v in CONFIG.items() if k not in ("focus", "calendarOffset", "myExtra")}
    cfg["places"] = {**CONFIG["places"], "sea": {k: v for k, v in CONFIG["places"]["sea"].items() if k != "c"}}
    cfg["stays"] = []
    assert _save(client, auth_headers, trip, cfg)["config"] == cfg


def test_undoing_a_delete_only_needs_the_flag_cleared(client, auth_headers):
    trip = _create(client, auth_headers)
    cfg = trip["config"]
    cfg["stays"][0].update(deleted=True, deletedAt="2026-08-01T00:00:00.000Z")
    trip = _save(client, auth_headers, trip, cfg)
    assert trip["config"]["stays"][0]["deleted"] is True
    cfg = trip["config"]
    del cfg["stays"][0]["deleted"]
    assert "deleted" not in _save(client, auth_headers, trip, cfg)["config"]["stays"][0]


def test_items_without_ids_get_the_viewers_default_ids(client, auth_headers):
    ev = {"kind": "note", "place": "tyo", "title": "n", "start": "2026-09-07T10:00:00+09:00"}
    cfg = {**CONFIG, "events": [ev, {**ev, "id": "E1"}, {**ev, "id": "E1"}]}
    trip = client.post("/api/v1/trips", headers=auth_headers, json={"config": cfg}).get_json()["trip"]
    ids = [e["id"] for e in trip["config"]["events"]]
    assert ids[1] == "E1" and len(set(ids)) == 3

    # an item added through the API never reuses an id that is already on the trip
    added = client.post(f"/api/v1/trips/{trip['id']}/events", headers=auth_headers, json={**ev, "id": "E1"})
    assert added.get_json()["event"]["client_id"] not in ids


def test_create_can_be_retried_with_a_client_id(client, auth_headers):
    tid = str(uuid.uuid4())
    assert _create(client, auth_headers, id=tid, name="My Japan")["id"] == tid
    again = client.post("/api/v1/trips", headers=auth_headers, json={"id": tid, "config": CONFIG})
    assert again.status_code == 200
    trips = client.get("/api/v1/trips", headers=auth_headers).get_json()["trips"]
    assert [(t["id"], t["name"], t["title"]) for t in trips] == [(tid, "My Japan", "Japan")]

    bob = client.post("/api/v1/auth/register", json={"email": "bob@example.com", "password": "password123"})
    bob_headers = {"Authorization": f"Bearer {bob.get_json()['token']}"}
    stolen = client.post("/api/v1/trips", headers=bob_headers, json={"id": tid, "config": CONFIG})
    assert stolen.status_code == 409 and "trip" not in stolen.get_json()
    assert client.post("/api/v1/trips", headers=auth_headers, json={"id": "x", "config": CONFIG}).status_code == 400


def test_conflict_returns_the_current_trip(client, auth_headers):
    trip = _create(client, auth_headers)
    _save(client, auth_headers, trip, {**CONFIG, "title": "Newer"})
    stale = client.put(f"/api/v1/trips/{trip['id']}", headers=auth_headers, json={"config": CONFIG, "base_version": 1})
    assert stale.status_code == 409
    assert stale.get_json()["trip"]["version"] == 2
    assert stale.get_json()["trip"]["config"]["title"] == "Newer"


def test_bad_item_is_a_400_and_changes_nothing(client, auth_headers):
    trip = _create(client, auth_headers)
    bad = {**CONFIG, "legs": [{**CONFIG["legs"][0], "mode": "rocket"}]}
    resp = client.put(f"/api/v1/trips/{trip['id']}", headers=auth_headers, json={"config": bad})
    assert resp.status_code == 400 and "rocket" in resp.get_json()["message"]
    now = client.get(f"/api/v1/trips/{trip['id']}", headers=auth_headers).get_json()["trip"]
    assert (now["version"], now["config"]) == (1, CONFIG)


def test_stop_changes_bump_the_version(client, auth_headers):
    trip = _create(client, auth_headers)
    client.post(f"/api/v1/trips/{trip['id']}/stops", headers=auth_headers, json={"name": "Kyoto"})
    now = client.get(f"/api/v1/trips/{trip['id']}", headers=auth_headers).get_json()["trip"]
    assert now["version"] == 2 and now["etag"] != trip["etag"]


def test_delta_sync_includes_changes_from_the_same_second(client, auth_headers):
    trip = _create(client, auth_headers)
    listed = client.get(f"/api/v1/trips?since={trip['updated_at']}", headers=auth_headers).get_json()["trips"]
    assert [t["id"] for t in listed] == [trip["id"]]


def test_cookie_session(client):
    assert client.get("/api/v1/auth/session").get_json() == {"user": None}
    reg = client.post(
        "/api/v1/auth/register", json={"email": "web@example.com", "password": "password123", "session": True}
    )
    assert reg.status_code == 201 and "token" not in reg.get_json()
    cookie = reg.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie

    assert client.get("/api/v1/auth/session").get_json()["user"]["email"] == "web@example.com"
    assert client.post("/api/v1/trips", json={"config": CONFIG}).status_code == 201
    for site in ("cross-site", "same-site"):
        forged = client.post("/api/v1/trips", json={"config": CONFIG}, headers={"Sec-Fetch-Site": site})
        assert forged.status_code == 401

    assert client.post("/api/v1/auth/logout").status_code == 200
    assert client.get("/api/v1/auth/session").get_json() == {"user": None}


def test_migration_gives_existing_items_client_ids(tmp_path, monkeypatch):
    old = tmp_path / "old"
    old.mkdir()
    for f in sorted(MIGRATIONS_DIR.glob("00[12]_*.sql")):
        (old / f.name).write_text(f.read_text())
    db = tmp_path / "t.sqlite3"
    with monkeypatch.context() as m:
        m.setattr("server.db.MIGRATIONS_DIR", old)
        init_db(db)
    conn: sqlite3.Connection = connect(db)
    with conn:
        conn.execute("INSERT INTO users VALUES ('u','a@b.c','','x','tok','n','n',0)")
        conn.execute("INSERT INTO trips (id,owner_id,title,etag,created_at,updated_at) VALUES ('t','u','T','e','n','n')")
        conn.execute("INSERT INTO trip_places (id,trip_id,place_key,name,created_at,updated_at) VALUES ('p','t','a','A','n','n')")
        for rid, cid, order in (("r1", None, 0), ("r2", "L7", 1), ("r3", None, 2)):
            conn.execute(
                "INSERT INTO trip_legs (id,trip_id,client_id,from_place_key,to_place_key,dep_at,arr_at,sort_order,created_at,updated_at)"
                " VALUES (?,'t',?,'a','a','d','a',?,'n','n')",
                (rid, cid, order),
            )
    assert init_db(db) == ["003_client_sync.sql"]
    assert [r[0] for r in conn.execute("SELECT client_id FROM trip_legs ORDER BY sort_order")] == ["L1", "L7", "L3"]
    conn.close()
