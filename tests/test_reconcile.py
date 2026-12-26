"""Tests for city-stop vs booking reconciliation (boundary crossings, locks, mismatches, approval)."""

from __future__ import annotations


def test_reconcile_crossing_boundaries_and_conflicts(client, auth_headers):
    # Start a city-only trip with Tokyo (unlocked) and Kyoto (locked)
    trip = client.post(
        "/api/v1/trips",
        headers=auth_headers,
        json={
            "title": "Japan Stops First",
            "stops": [
                {
                    "place_key": "tyo",
                    "name": "Tokyo",
                    "lat": 35.6762,
                    "lon": 139.6503,
                    "utc_offset": 540,
                    "arrive_at": "2026-09-06T12:00:00+09:00",
                    "depart_at": "2026-09-10T12:00:00+09:00",
                    "locked": False,
                },
                {
                    "place_key": "kyo",
                    "name": "Kyoto",
                    "lat": 35.0116,
                    "lon": 135.7681,
                    "utc_offset": 540,
                    "arrive_at": "2026-09-10T15:00:00+09:00",
                    "depart_at": "2026-09-14T11:00:00+09:00",
                    "locked": True,
                },
            ],
        },
    ).get_json()["trip"]
    tid = trip["id"]

    # Add bookings that:
    # 1) Extend Tokyo end time (stay checks out Sep 11 — crosses Tokyo depart_at AND overlaps Kyoto!)
    # 2) Extend Kyoto end time (stay checks out Sep 15 — Kyoto is locked so must be warning/manual!)
    cfg = {
        "title": "Japan Stops First",
        "places": {
            "tyo": {"n": "Tokyo", "cc": "Japan", "lat": 35.6762, "lon": 139.6503, "off": 540},
            "kyo": {"n": "Kyoto", "cc": "Japan", "lat": 35.0116, "lon": 135.7681, "off": 540},
        },
        "legs": [],
        "stays": [
            {
                "id": "S1",
                "place": "tyo",
                "name": "Shinjuku Hotel",
                "in": "2026-09-06T15:00:00+09:00",
                "out": "2026-09-11T11:00:00+09:00",
            },
            {
                "id": "S2",
                "place": "kyo",
                "name": "Kyoto Machiya",
                "in": "2026-09-11T15:00:00+09:00",
                "out": "2026-09-15T11:00:00+09:00",
            },
        ],
        "events": [],
    }
    upd = client.put(
        f"/api/v1/trips/{tid}",
        headers=auth_headers,
        json={"config": cfg, "reconcile": True, "auto_apply_unlocked": True},
    )
    assert upd.status_code == 200
    body = upd.get_json()
    proposals = body["new_proposals"]

    types = {(p["proposal_type"], p["status"], p["severity"]) for p in proposals}
    # Unlocked Tokyo depart_at auto-applied!
    assert ("stop_extend_end", "auto_applied", "info") in types
    # Locked Kyoto depart_at flagged pending warning!
    assert ("stop_extend_end", "pending", "warning") in types
    # Tokyo stay crossing into Kyoto dates flagged as location_mismatch conflict!
    assert ("location_mismatch", "pending", "conflict") in types

    stops_by_key = {s["place_key"]: s for s in body["trip"]["stops"]}
    assert stops_by_key["tyo"]["depart_at"] == "2026-09-11T11:00:00+09:00"
    assert stops_by_key["kyo"]["depart_at"] == "2026-09-14T11:00:00+09:00"  # still locked!

    # Manually approve Kyoto stop_extend_end proposal
    kyo_prop = next(
        p for p in proposals if p["proposal_type"] == "stop_extend_end" and p["status"] == "pending"
    )
    res = client.post(
        f"/api/v1/trips/{tid}/proposals/{kyo_prop['id']}/resolve",
        headers=auth_headers,
        json={"action": "approve"},
    )
    assert res.status_code == 200
    assert res.get_json()["proposal"]["status"] == "approved"

    stops_after = {s["place_key"]: s for s in client.get(f"/api/v1/trips/{tid}/stops", headers=auth_headers).get_json()["stops"]}
    assert stops_after["kyo"]["depart_at"] == "2026-09-15T11:00:00+09:00"
