"""Tests for AeroDataBox RapidAPI provider, usage/limit tracking, cost controls, and default/override settings."""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from server.app import create_app
from server.auth import create_user, issue_api_token
from server.cli import main as cli_main
from server.config import Settings
from server.db import connect
from server.services.flights import (
    AeroDataBoxRapidAPIProvider,
    FlightProviderError,
    FlightStatusRecord,
    ProviderCallMeta,
)


class _StubProvider:
    def __init__(
        self,
        name: str,
        *,
        configured: bool = True,
        gate: str = "A1",
        status: str = "Scheduled",
        fail_status_code: int | None = None,
        return_none: bool = False,
        rl_limit: int | None = None,
        rl_remaining: int | None = None,
    ) -> None:
        self.name = name
        self.configured = configured
        self.gate = gate
        self.status = status
        self.fail_status_code = fail_status_code
        self.return_none = return_none
        self.rl_limit = rl_limit
        self.rl_remaining = rl_remaining
        self.calls = 0
        self.last_call_meta: ProviderCallMeta | None = None

    def fetch_flight(self, ident: str, flight_date: str) -> FlightStatusRecord | None:
        self.calls += 1
        if self.fail_status_code is not None:
            self.last_call_meta = ProviderCallMeta(
                http_status=self.fail_status_code,
                units=1,
                ratelimit_limit=self.rl_limit,
                ratelimit_remaining=self.rl_remaining,
            )
            raise FlightProviderError(
                f"{self.name} HTTP {self.fail_status_code}",
                status_code=self.fail_status_code,
                ratelimit_limit=self.rl_limit,
                ratelimit_remaining=self.rl_remaining,
            )
        if self.return_none:
            self.last_call_meta = ProviderCallMeta(
                http_status=204,
                units=1,
                ratelimit_limit=self.rl_limit,
                ratelimit_remaining=self.rl_remaining,
            )
            return None
        self.last_call_meta = ProviderCallMeta(
            http_status=200,
            units=1,
            ratelimit_limit=self.rl_limit,
            ratelimit_remaining=self.rl_remaining,
        )
        return FlightStatusRecord(
            flight_ident=ident,
            flight_date=flight_date,
            provider=self.name,
            provider_flight_id=f"{self.name}-{ident}-{flight_date}",
            origin_iata="SEA",
            destination_iata="NRT",
            status=self.status,
            scheduled_out=f"{flight_date}T17:45:00Z",
            estimated_out=f"{flight_date}T17:45:00Z",
            terminal_origin="S",
            gate_origin=self.gate,
            terminal_destination="1",
            gate_destination="34",
            baggage_claim="B4",
            aircraft_type="Boeing 787-9",
            registration="N801EX",
            departure_delay_sec=0,
        )


def _create_admin_headers(settings: Settings, email: str = "admin@example.com") -> dict[str, str]:
    conn = connect(settings.db_path)
    try:
        user = create_user(conn, email=email, password="password123", display_name="Admin", is_admin=True)
        token, _ = issue_api_token(conn, user_id=user["id"], name="admin-pytest")
    finally:
        conn.close()
    return {"Authorization": f"Bearer {token}"}


class _FakeHTTPResponse:
    def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._body = body
        self.status = status
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


def test_aerodatabox_provider_parsing_headers_204_and_errors(monkeypatch: pytest.MonkeyPatch):
    captured: dict[str, Any] = {}

    sample_payload = [
        {
            "number": "KL 1395",
            "codeshareStatus": "IsCodeshared",
            "status": "Expected",
            "departure": {
                "airport": {"iata": "AMS", "icao": "EHAM"},
                "scheduledTime": {"utc": "2026-09-05 08:00Z", "local": "2026-09-05 10:00+02:00"},
            },
            "arrival": {
                "airport": {"iata": "PRG", "icao": "LKPR"},
                "scheduledTime": {"utc": "2026-09-05 09:30Z", "local": "2026-09-05 11:30+02:00"},
            },
        },
        {
            "number": "KL 1395",
            "callSign": "KLM1395",
            "codeshareStatus": "IsOperator",
            "status": "Departed",
            "departure": {
                "airport": {"iata": "AMS", "icao": "EHAM"},
                "scheduledTime": {"utc": "2026-09-05 08:00Z", "local": "2026-09-05 10:00+02:00"},
                "revisedTime": {"utc": "2026-09-05 08:25Z", "local": "2026-09-05 10:25+02:00"},
                "terminal": "2",
                "gate": "C14",
            },
            "arrival": {
                "airport": {"iata": "PRG", "icao": "LKPR"},
                "scheduledTime": {"utc": "2026-09-05 09:30Z", "local": "2026-09-05 11:30+02:00"},
                "revisedTime": {"utc": "2026-09-05 09:50Z", "local": "2026-09-05 11:50+02:00"},
                "terminal": "2",
                "gate": "C4",
                "baggageBelt": "B7",
            },
            "aircraft": {"reg": "PH-BXO", "model": "Boeing 737-900"},
        },
    ]

    def fake_urlopen(req, timeout=20):
        captured["url"] = req.full_url
        captured["headers"] = dict(req.header_items())
        return _FakeHTTPResponse(
            json.dumps(sample_payload).encode("utf-8"),
            status=200,
            headers={
                "x-ratelimit-requests-limit": "600",
                "x-ratelimit-requests-remaining": "599",
            },
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)

    prov = AeroDataBoxRapidAPIProvider(rapidapi_key="test-rapid-key")
    rec = prov.fetch_flight("kl 1395", "2026-09-05")
    assert rec is not None
    assert "/flights/number/KL1395/2026-09-05?" in captured["url"]
    assert "withFlightPlan=false" in captured["url"]
    assert "withAircraftImage=false" in captured["url"]
    assert "withLocation=false" in captured["url"]
    hdrs = {k.lower(): v for k, v in captured["headers"].items()}
    assert hdrs["x-rapidapi-key"] == "test-rapid-key"
    assert hdrs["x-rapidapi-host"] == "aerodatabox.p.rapidapi.com"

    # Preferred IsOperator entry and normalized timestamps + computed delays
    assert rec.provider == "aerodatabox"
    assert rec.origin_iata == "AMS"
    assert rec.destination_iata == "PRG"
    assert rec.status == "Departed"
    assert rec.scheduled_out == "2026-09-05T08:00:00Z"
    assert rec.estimated_out == "2026-09-05T08:25:00Z"
    assert rec.actual_out == "2026-09-05T08:25:00Z"
    assert rec.scheduled_in == "2026-09-05T09:30:00Z"
    assert rec.estimated_in == "2026-09-05T09:50:00Z"
    assert rec.actual_in is None  # not yet Arrived
    assert rec.departure_delay_sec == 1500
    assert rec.arrival_delay_sec == 1200
    assert rec.terminal_origin == "2"
    assert rec.gate_origin == "C14"
    assert rec.terminal_destination == "2"
    assert rec.gate_destination == "C4"
    assert rec.baggage_claim == "B7"
    assert rec.aircraft_type == "Boeing 737-900"
    assert rec.registration == "PH-BXO"
    assert rec.cancelled is False
    assert rec.diverted is False
    assert prov.last_call_meta is not None
    assert prov.last_call_meta.http_status == 200
    assert prov.last_call_meta.ratelimit_limit == 600
    assert prov.last_call_meta.ratelimit_remaining == 599

    # HTTP 204 No Content -> returns None cleanly
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=20: _FakeHTTPResponse(b"", status=204, headers={"x-ratelimit-requests-remaining": "598"}),
    )
    assert prov.fetch_flight("XX9999", "2026-09-05") is None
    assert prov.last_call_meta is not None
    assert prov.last_call_meta.http_status == 204
    assert prov.last_call_meta.ratelimit_remaining == 598

    # Cancelled flight status sets cancelled=True
    cancelled_payload = [
        {
            "number": "KL 1395",
            "status": "Canceled",
            "departure": {"airport": {"iata": "AMS"}},
            "arrival": {"airport": {"iata": "PRG"}},
        }
    ]
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=20: _FakeHTTPResponse(json.dumps(cancelled_payload).encode("utf-8"), status=200),
    )
    rec_c = prov.fetch_flight("KL1395", "2026-09-05")
    assert rec_c is not None and rec_c.cancelled is True

    # HTTP 429 error propagates status_code and rate-limit headers
    def raise_429(req, timeout=20):
        raise urllib.error.HTTPError(
            req.full_url,
            429,
            "Too Many Requests",
            hdrs={"x-ratelimit-requests-limit": "600", "x-ratelimit-requests-remaining": "0"},
            fp=io.BytesIO(b'{"message":"quota exceeded"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", raise_429)
    with pytest.raises(FlightProviderError) as exc_info:
        prov.fetch_flight("KL1395", "2026-09-05")
    assert exc_info.value.status_code == 429
    assert exc_info.value.ratelimit_remaining == 0


def test_default_provider_overrides_and_admin_permissions(app, settings, client, auth_headers):
    fa = _StubProvider("flightaware", gate="FA1")
    adb = _StubProvider("aerodatabox", gate="ADB9", rl_limit=500, rl_remaining=499)
    app.config["FLIGHT_PROVIDERS"] = {"flightaware": fa, "aerodatabox": adb}

    admin_headers = _create_admin_headers(settings)

    # Regular user cannot view/update settings, view usage, or pass ?provider / ?force
    assert client.get("/api/v1/flights/settings", headers=auth_headers).status_code == 403
    assert client.put("/api/v1/flights/settings", headers=auth_headers, json={"default_provider": "aerodatabox"}).status_code == 403
    assert client.get("/api/v1/flights/usage", headers=auth_headers).status_code == 403
    assert client.get("/api/v1/flights/EX810?date=2026-09-05&provider=aerodatabox", headers=auth_headers).status_code == 403
    assert client.get("/api/v1/flights/EX810?date=2026-09-05&refresh=1&force=1", headers=auth_headers).status_code == 403

    # Admin sees is_admin=True in /auth/me
    me_admin = client.get("/api/v1/auth/me", headers=admin_headers).get_json()["user"]
    assert me_admin["is_admin"] is True

    # Admin changes default provider to aerodatabox
    upd = client.put(
        "/api/v1/flights/settings",
        headers=admin_headers,
        json={"default_provider": "aerodatabox"},
    )
    assert upd.status_code == 200
    s_data = upd.get_json()["settings"]
    assert s_data["default_provider"] == "aerodatabox"
    assert s_data["provider_override"] is None
    assert s_data["effective_provider"] == "aerodatabox"

    # Health endpoint reflects active default
    health = client.get("/api/v1/health").get_json()
    assert health["flight_provider"]["default"] == "aerodatabox"
    assert health["flight_provider"]["effective"] == "aerodatabox"

    # Normal user now uses aerodatabox by default
    r1 = client.get("/api/v1/flights/KL1395?date=2026-09-05", headers=auth_headers)
    assert r1.status_code == 200
    b1 = r1.get_json()
    assert b1["provider"] == "aerodatabox"
    assert b1["provider_source"] == "default"
    assert b1["flight"]["gate_origin"] == "ADB9"
    assert adb.calls == 1 and fa.calls == 0

    # Admin per-request override (?provider=flightaware) hits flightaware explicitly
    r2 = client.get("/api/v1/flights/KL1395?date=2026-09-05&provider=flightaware", headers=admin_headers)
    assert r2.status_code == 200
    b2 = r2.get_json()
    assert b2["provider"] == "flightaware"
    assert b2["provider_source"] == "request_override"
    assert b2["flight"]["gate_origin"] == "FA1"
    assert fa.calls == 1

    # Admin sets global provider_override = flightaware -> affects all users
    ov = client.patch(
        "/api/v1/flights/settings",
        headers=admin_headers,
        json={"provider_override": "flightaware"},
    )
    assert ov.status_code == 200
    assert ov.get_json()["settings"]["effective_provider"] == "flightaware"

    r3 = client.get("/api/v1/flights/DL1070?date=2026-09-06", headers=auth_headers)
    assert r3.status_code == 200
    assert r3.get_json()["provider"] == "flightaware"
    assert r3.get_json()["provider_source"] == "global_override"
    assert fa.calls == 2 and adb.calls == 1

    # Clear global override -> reverts to default_provider (aerodatabox)
    clr = client.patch(
        "/api/v1/flights/settings",
        headers=admin_headers,
        json={"provider_override": None},
    )
    assert clr.status_code == 200
    assert clr.get_json()["settings"]["provider_override"] is None
    assert clr.get_json()["settings"]["effective_provider"] == "aerodatabox"

    # Reset settings back to .env defaults (flightaware)
    rst = client.delete("/api/v1/flights/settings", headers=admin_headers)
    assert rst.status_code == 200
    assert rst.get_json()["settings"]["default_provider"] == "flightaware"

    # Validation errors return 400
    bad = client.put("/api/v1/flights/settings", headers=admin_headers, json={"default_provider": "unknown"})
    assert bad.status_code == 400
    bad_lim = client.put(
        "/api/v1/flights/settings",
        headers=admin_headers,
        json={"providers": {"aerodatabox": {"daily_limit": -5}}},
    )
    assert bad_lim.status_code == 400


def test_usage_tracking_limits_fallback_and_cost_controls(app, settings, client, auth_headers):
    fa = _StubProvider("flightaware", gate="FA2")
    adb = _StubProvider("aerodatabox", gate="ADB2", rl_limit=200, rl_remaining=199)
    app.config["FLIGHT_PROVIDERS"] = {"flightaware": fa, "aerodatabox": adb}

    admin_headers = _create_admin_headers(settings)

    # Configure aerodatabox as default with daily_limit=1, flightaware with monthly_limit=1
    cfg_resp = client.put(
        "/api/v1/flights/settings",
        headers=admin_headers,
        json={
            "default_provider": "aerodatabox",
            "fallback_on_limit": True,
            "min_refresh_interval_sec": 300,
            "providers": {
                "aerodatabox": {"daily_limit": 1, "monthly_limit": 10, "cost_per_call_usd": 0.001},
                "flightaware": {"daily_limit": 5, "monthly_limit": 1, "cost_per_call_usd": 0.01},
            },
        },
    )
    assert cfg_resp.status_code == 200

    # 1st lookup uses aerodatabox (1/1 daily used)
    r1 = client.get("/api/v1/flights/EX100?date=2026-09-05", headers=auth_headers)
    assert r1.status_code == 200
    assert r1.get_json()["provider"] == "aerodatabox"
    assert adb.calls == 1 and fa.calls == 0

    # Refreshing EX100 immediately is throttled by min_refresh_interval_sec (saves API calls!)
    r_throttled = client.get("/api/v1/flights/EX100?date=2026-09-05&refresh=1", headers=auth_headers)
    assert r_throttled.status_code == 200
    b_th = r_throttled.get_json()
    assert b_th["cached"] is True
    assert b_th["throttled"] is True
    assert b_th["retry_after_sec"] > 0
    assert adb.calls == 1 and fa.calls == 0

    # 2nd distinct flight hits aerodatabox daily limit (1/1) -> automatically falls back to flightaware!
    r2 = client.get("/api/v1/flights/EX200?date=2026-09-05", headers=auth_headers)
    assert r2.status_code == 200
    b2 = r2.get_json()
    assert b2["provider"] == "flightaware"
    assert b2["fallback_from"] == "aerodatabox"
    assert adb.calls == 1 and fa.calls == 1

    # 3rd distinct flight: both aerodatabox (daily) and flightaware (monthly) are at limit -> 429!
    r3 = client.get("/api/v1/flights/EX300?date=2026-09-05", headers=auth_headers)
    assert r3.status_code == 429
    b3 = r3.get_json()
    assert b3["error"] == "provider_limit_exceeded"
    reasons = {item["provider"]: item["reason"] for item in b3["limits"]}
    assert reasons["aerodatabox"] == "daily_limit_reached"
    assert reasons["flightaware"] == "monthly_limit_reached"

    # Admin forcing refresh on already-cached EX100 when over limit returns 429 + cached_flight
    r_force = client.get("/api/v1/flights/EX100?date=2026-09-05&refresh=1&force=1", headers=admin_headers)
    assert r_force.status_code == 429
    assert r_force.get_json()["cached_flight"]["flight_ident"] == "EX100"

    # Explicit override (?provider=aerodatabox) never silently falls back even if flightaware has quota
    client.patch(
        "/api/v1/flights/settings",
        headers=admin_headers,
        json={"providers": {"flightaware": {"monthly_limit": 10}}},
    )
    r_ov_blocked = client.get(
        "/api/v1/flights/EX400?date=2026-09-05&provider=aerodatabox",
        headers=admin_headers,
    )
    assert r_ov_blocked.status_code == 429
    assert len(r_ov_blocked.get_json()["limits"]) == 1
    assert r_ov_blocked.get_json()["limits"][0]["provider"] == "aerodatabox"
    assert fa.calls == 1

    # Cross-provider cache hit: EX200 was cached via flightaware, default is aerodatabox -> still returns cached!
    r_cross = client.get("/api/v1/flights/EX200?date=2026-09-05", headers=auth_headers)
    assert r_cross.status_code == 200
    assert r_cross.get_json()["cached"] is True
    assert r_cross.get_json()["provider"] == "flightaware"

    # Usage endpoint reports accurate counts, remaining quotas, costs, and RapidAPI rate-limit headers
    usage = client.get("/api/v1/flights/usage", headers=admin_headers).get_json()
    adb_u = usage["providers"]["aerodatabox"]
    fa_u = usage["providers"]["flightaware"]

    assert adb_u["today"]["billable_calls"] == 1
    assert adb_u["today"]["units"] == 1
    assert adb_u["today"]["limit"] == 1
    assert adb_u["today"]["remaining"] == 0
    assert adb_u["today"]["limit_reached"] is True
    assert adb_u["today"]["rate_limited"] >= 2
    assert adb_u["today"]["estimated_cost_usd"] == pytest.approx(0.001)
    assert adb_u["last_ratelimit"]["limit"] == 200
    assert adb_u["last_ratelimit"]["remaining"] == 199

    assert fa_u["today"]["billable_calls"] == 1
    assert fa_u["month"]["billable_calls"] == 1
    assert fa_u["today"]["estimated_cost_usd"] == pytest.approx(0.01)

    assert usage["totals"]["today_units"] == 2
    assert usage["totals"]["today_estimated_cost_usd"] == pytest.approx(0.011)
    assert len(usage["recent"]) >= 4


def test_upstream_429_triggers_fallback_and_admin_emails_env(tmp_path: Path):
    data_dir = tmp_path / "data"
    cfg = Settings(
        root_dir=Path(__file__).resolve().parent.parent,
        data_dir=data_dir,
        db_path=data_dir / "test.sqlite3",
        secret_key="test-secret",
        host="127.0.0.1",
        port=5000,
        debug=False,
        inbound_email_secret="s",
        inbound_email_domain="trips.test.local",
        openrouter_api_key="",
        openrouter_model="google/gemini-2.5-flash",
        openrouter_base_url="https://openrouter.ai/api/v1",
        google_maps_api_key="",
        flightaware_api_key="",
        flightaware_base_url="https://aeroapi.flightaware.com/aeroapi",
        ourairports_csv_url="",
        flight_provider_default="aerodatabox",
        admin_emails=("boss@example.com",),
    )
    app = create_app(cfg)
    app.config["TESTING"] = True
    adb_429 = _StubProvider("aerodatabox", fail_status_code=429, rl_limit=100, rl_remaining=0)
    fa_ok = _StubProvider("flightaware", gate="B12")
    app.config["FLIGHT_PROVIDERS"] = {"aerodatabox": adb_429, "flightaware": fa_ok}
    client = app.test_client()

    # Registering boss@example.com automatically grants admin via TRIPV_ADMIN_EMAILS
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": "boss@example.com", "password": "password123", "display_name": "Boss"},
    ).get_json()
    assert reg["user"]["is_admin"] is True
    headers = {"Authorization": f"Bearer {reg['token']}"}

    # Upstream 429 on aerodatabox falls back to flightaware
    resp = client.get("/api/v1/flights/UA100?date=2026-09-05", headers=headers)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["provider"] == "flightaware"
    assert body["fallback_from"] == "aerodatabox"
    assert body["flight"]["gate_origin"] == "B12"

    # Admin can inspect usage showing aerodatabox upstream rate_limited + flightaware success
    usage = client.get("/api/v1/flights/usage", headers=headers).get_json()
    assert usage["providers"]["aerodatabox"]["today"]["rate_limited"] == 1
    assert usage["providers"]["aerodatabox"]["today"]["billable_calls"] == 0
    assert usage["providers"]["flightaware"]["today"]["billable_calls"] == 1


def test_cli_admin_and_flight_settings_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    db_path = tmp_path / "cli.sqlite3"
    monkeypatch.setenv("TRIPV_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TRIPV_DB_PATH", str(db_path))

    assert cli_main(["init-db"]) == 0
    capsys.readouterr()

    # Create admin user via CLI
    assert (
        cli_main(
            [
                "create-user",
                "--email",
                "cli-admin@example.com",
                "--password",
                "password123",
                "--admin",
            ]
        )
        == 0
    )
    created = json.loads(capsys.readouterr().out)
    assert created["is_admin"] is True

    # Revoke admin via set-admin
    assert cli_main(["set-admin", "--email", "cli-admin@example.com", "--revoke"]) == 0
    revoked = json.loads(capsys.readouterr().out)
    assert revoked["is_admin"] is False

    # Update flight settings via CLI
    assert (
        cli_main(
            [
                "flight-settings",
                "--default",
                "aerodatabox",
                "--override",
                "flightaware",
                "--aerodatabox-daily-limit",
                "50",
                "--flightaware-monthly-limit",
                "100",
                "--min-refresh-sec",
                "180",
            ]
        )
        == 0
    )
    fs = json.loads(capsys.readouterr().out)
    assert fs["default_provider"] == "aerodatabox"
    assert fs["provider_override"] == "flightaware"
    assert fs["effective_provider"] == "flightaware"
    assert fs["min_refresh_interval_sec"] == 180
    assert fs["providers"]["aerodatabox"]["daily_limit"] == 50
    assert fs["providers"]["flightaware"]["monthly_limit"] == 100

    # Clear override via CLI
    assert cli_main(["flight-settings", "--override", "none"]) == 0
    fs2 = json.loads(capsys.readouterr().out)
    assert fs2["provider_override"] is None
    assert fs2["effective_provider"] == "aerodatabox"

    # Usage command prints JSON report for both providers
    assert cli_main(["flight-usage"]) == 0
    usage = json.loads(capsys.readouterr().out)
    assert "flightaware" in usage["providers"]
    assert "aerodatabox" in usage["providers"]
    assert usage["effective_provider"] == "aerodatabox"
