"""Tests for trip sharing (public links with redaction + user-to-user permissions)."""

from __future__ import annotations

from tests.conftest import register_user


def test_share_link_and_privacy_redaction(client, auth_headers):
    trip = client.post(
        "/api/v1/trips",
        headers=auth_headers,
        json={
            "title": "Secret Codes Trip",
            "config": {
                "places": {"tyo": {"n": "Tokyo", "cc": "JP", "lat": 35.6762, "lon": 139.6503, "off": 540}},
                "legs": [],
                "stays": [
                    {
                        "id": "S1",
                        "place": "tyo",
                        "name": "Shinjuku Hotel",
                        "in": "2026-09-06T15:00:00+09:00",
                        "out": "2026-09-10T11:00:00+09:00",
                        "conf": "SECRET99",
                        "phone": "+81 3-5555-0100",
                        "det": "Door PIN: 4321",
                    }
                ],
                "events": [],
            },
        },
    ).get_json()["trip"]

    share_resp = client.post(
        f"/api/v1/trips/{trip['id']}/shares",
        headers=auth_headers,
        json={"role": "viewer", "redact_private": True, "label": "Family"},
    )
    assert share_resp.status_code == 201
    share = share_resp.get_json()["share"]
    token = share["share_token"]
    assert token

    # Unauthenticated read works and strips sensitive fields
    pub = client.get(f"/api/v1/shared/{token}")
    assert pub.status_code == 200
    stay = pub.get_json()["trip"]["config"]["stays"][0]
    assert stay["name"] == "Shinjuku Hotel"
    assert "conf" not in stay
    assert "phone" not in stay
    assert "det" not in stay

    # Revoking kills access
    rev = client.delete(f"/api/v1/trips/{trip['id']}/shares/{share['id']}", headers=auth_headers)
    assert rev.status_code == 200
    assert client.get(f"/api/v1/shared/{token}").status_code == 404


def test_user_to_user_sharing_roles(client, auth_headers):
    bob = register_user(client, email="bob@example.com", password="password123", name="Bob")
    bob_headers = {"Authorization": f"Bearer {bob['token']}"}

    trip = client.post("/api/v1/trips", headers=auth_headers, json={"title": "Shared Trip"}).get_json()["trip"]
    tid = trip["id"]

    # Bob cannot see it yet
    assert client.get(f"/api/v1/trips/{tid}", headers=bob_headers).status_code == 404

    # Share as viewer
    s = client.post(
        f"/api/v1/trips/{tid}/shares",
        headers=auth_headers,
        json={"email": "bob@example.com", "role": "viewer"},
    )
    assert s.status_code == 201

    # Bob can read and sees it in his list, but cannot edit
    assert client.get(f"/api/v1/trips/{tid}", headers=bob_headers).status_code == 200
    bob_trips = client.get("/api/v1/trips", headers=bob_headers).get_json()["trips"]
    assert len(bob_trips) == 1 and bob_trips[0]["role"] == "viewer"
    assert client.put(f"/api/v1/trips/{tid}", headers=bob_headers, json={"title": "Hacked"}).status_code == 403

    # Upgrade Bob to editor
    client.post(
        f"/api/v1/trips/{tid}/shares",
        headers=auth_headers,
        json={"email": "bob@example.com", "role": "editor"},
    )
    upd = client.put(f"/api/v1/trips/{tid}", headers=bob_headers, json={"title": "Updated by Bob"})
    assert upd.status_code == 200
    assert upd.get_json()["trip"]["title"] == "Updated by Bob"
