"""Flight status providers: FlightAware AeroAPI v4 + future adsb.lol live tracking interface."""

from __future__ import annotations

import json
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from server.db import new_id, row_to_dict, utc_now


class FlightProviderError(RuntimeError):
    pass


@dataclass
class FlightStatusRecord:
    flight_ident: str
    flight_date: str
    provider: str
    provider_flight_id: str | None = None
    origin_iata: str | None = None
    destination_iata: str | None = None
    status: str | None = None
    scheduled_out: str | None = None
    estimated_out: str | None = None
    actual_out: str | None = None
    scheduled_in: str | None = None
    estimated_in: str | None = None
    actual_in: str | None = None
    terminal_origin: str | None = None
    gate_origin: str | None = None
    terminal_destination: str | None = None
    gate_destination: str | None = None
    baggage_claim: str | None = None
    aircraft_type: str | None = None
    registration: str | None = None
    departure_delay_sec: int | None = None
    arrival_delay_sec: int | None = None
    cancelled: bool = False
    diverted: bool = False
    raw: dict[str, Any] | None = None


class FlightStatusProvider(ABC):
    name: str = "base"

    @property
    @abstractmethod
    def configured(self) -> bool:
        ...

    @abstractmethod
    def fetch_flight(self, ident: str, flight_date: str) -> FlightStatusRecord | None:
        """Fetch status for a flight number (e.g. 'DL1070' or 'DAL1070') on YYYY-MM-DD."""


class FlightAwareAeroAPIProvider(FlightStatusProvider):
    """FlightAware AeroAPI v4 provider (scheduled/actual out/in, terminals, gates, baggage claim)."""

    name = "flightaware"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://aeroapi.flightaware.com/aeroapi",
        timeout_sec: int = 20,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout_sec = timeout_sec

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def fetch_flight(self, ident: str, flight_date: str) -> FlightStatusRecord | None:
        if not self.configured:
            raise FlightProviderError("FLIGHTAWARE_API_KEY is not configured.")

        clean_ident = "".join(ident.split()).upper()
        # Query a +/- 1 day UTC window around flight_date to avoid timezone boundary misses
        dt = datetime.strptime(flight_date, "%Y-%m-%d")
        start_iso = (dt - timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")
        end_iso = (dt + timedelta(days=2)).strftime("%Y-%m-%dT00:00:00Z")

        qs = urllib.parse.urlencode({"start": start_iso, "end": end_iso})
        url = f"{self.base_url}/flights/{urllib.parse.quote(clean_ident)}?{qs}"
        req = urllib.request.Request(
            url,
            headers={
                "x-apikey": self.api_key,
                "Accept": "application/json",
                "User-Agent": "tripv-server/0.1",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:400]
            raise FlightProviderError(f"FlightAware AeroAPI HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            raise FlightProviderError(f"FlightAware network error: {exc.reason}") from exc

        flights = data.get("flights") or []
        if not flights:
            return None

        # Prefer the flight whose scheduled_out starts with flight_date; otherwise first match
        chosen = flights[0]
        for fl in flights:
            sched = str(fl.get("scheduled_out") or fl.get("scheduled_off") or "")
            if sched.startswith(flight_date):
                chosen = fl
                break

        origin = chosen.get("origin") or {}
        dest = chosen.get("destination") or {}
        return FlightStatusRecord(
            flight_ident=clean_ident,
            flight_date=flight_date,
            provider=self.name,
            provider_flight_id=chosen.get("fa_flight_id"),
            origin_iata=origin.get("code_iata") or origin.get("code"),
            destination_iata=dest.get("code_iata") or dest.get("code"),
            status=chosen.get("status"),
            scheduled_out=chosen.get("scheduled_out"),
            estimated_out=chosen.get("estimated_out"),
            actual_out=chosen.get("actual_out"),
            scheduled_in=chosen.get("scheduled_in"),
            estimated_in=chosen.get("estimated_in"),
            actual_in=chosen.get("actual_in"),
            terminal_origin=chosen.get("terminal_origin"),
            gate_origin=chosen.get("gate_origin"),
            terminal_destination=chosen.get("terminal_destination"),
            gate_destination=chosen.get("gate_destination"),
            baggage_claim=chosen.get("baggage_claim"),
            aircraft_type=chosen.get("aircraft_type"),
            registration=chosen.get("registration"),
            departure_delay_sec=chosen.get("departure_delay"),
            arrival_delay_sec=chosen.get("arrival_delay"),
            cancelled=bool(chosen.get("cancelled", False)),
            diverted=bool(chosen.get("diverted", False)),
            raw=chosen,
        )


class AdsbLolLiveTracker:
    """Placeholder client for future live aircraft position lookups via adsb.lol API v2.

    Endpoint reference: ``https://api.adsb.lol/v2/reg/{registration}`` or ``/v2/callsign/{callsign}``.
    """

    base_url = "https://api.adsb.lol/v2"

    def fetch_by_registration(self, registration: str, *, timeout_sec: int = 10) -> dict[str, Any] | None:
        reg = registration.strip().upper()
        if not reg:
            return None
        url = f"{self.base_url}/reg/{urllib.parse.quote(reg)}"
        req = urllib.request.Request(url, headers={"User-Agent": "tripv-server/0.1"})
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            raise FlightProviderError(f"adsb.lol lookup failed: {exc}") from exc
        ac = data.get("ac") or []
        return ac[0] if ac else None


def upsert_flight_tracking(
    conn: sqlite3.Connection,
    record: FlightStatusRecord,
    *,
    trip_id: str | None = None,
    leg_id: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Persist flight status and return ``(saved_row, detected_changes)``."""
    now = utc_now()
    existing = row_to_dict(
        conn.execute(
            """
            SELECT * FROM flight_tracking
            WHERE flight_ident = ? AND flight_date = ? AND provider = ?
            """,
            (record.flight_ident, record.flight_date, record.provider),
        ).fetchone()
    )

    watched_fields = [
        ("status", record.status),
        ("estimated_out", record.estimated_out),
        ("actual_out", record.actual_out),
        ("estimated_in", record.estimated_in),
        ("actual_in", record.actual_in),
        ("terminal_origin", record.terminal_origin),
        ("gate_origin", record.gate_origin),
        ("terminal_destination", record.terminal_destination),
        ("gate_destination", record.gate_destination),
        ("baggage_claim", record.baggage_claim),
        ("cancelled", int(record.cancelled)),
        ("diverted", int(record.diverted)),
    ]
    changes: list[dict[str, Any]] = []
    if existing:
        for field_name, new_val in watched_fields:
            old_val = existing.get(field_name)
            if old_val != new_val and (old_val is not None or new_val is not None):
                changes.append({"field": field_name, "from": old_val, "to": new_val})

    row_id = existing["id"] if existing else new_id()
    with conn:
        conn.execute(
            """
            INSERT INTO flight_tracking (
                id, trip_id, leg_id, flight_ident, flight_date, provider, provider_flight_id,
                origin_iata, destination_iata, status,
                scheduled_out, estimated_out, actual_out,
                scheduled_in, estimated_in, actual_in,
                terminal_origin, gate_origin, terminal_destination, gate_destination,
                baggage_claim, aircraft_type, registration,
                departure_delay_sec, arrival_delay_sec, cancelled, diverted,
                raw_json, last_checked_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(flight_ident, flight_date, provider) DO UPDATE SET
                trip_id = COALESCE(excluded.trip_id, flight_tracking.trip_id),
                leg_id = COALESCE(excluded.leg_id, flight_tracking.leg_id),
                provider_flight_id = excluded.provider_flight_id,
                origin_iata = excluded.origin_iata,
                destination_iata = excluded.destination_iata,
                status = excluded.status,
                scheduled_out = excluded.scheduled_out,
                estimated_out = excluded.estimated_out,
                actual_out = excluded.actual_out,
                scheduled_in = excluded.scheduled_in,
                estimated_in = excluded.estimated_in,
                actual_in = excluded.actual_in,
                terminal_origin = excluded.terminal_origin,
                gate_origin = excluded.gate_origin,
                terminal_destination = excluded.terminal_destination,
                gate_destination = excluded.gate_destination,
                baggage_claim = excluded.baggage_claim,
                aircraft_type = excluded.aircraft_type,
                registration = excluded.registration,
                departure_delay_sec = excluded.departure_delay_sec,
                arrival_delay_sec = excluded.arrival_delay_sec,
                cancelled = excluded.cancelled,
                diverted = excluded.diverted,
                raw_json = excluded.raw_json,
                last_checked_at = excluded.last_checked_at,
                updated_at = excluded.updated_at
            """,
            (
                row_id,
                trip_id,
                leg_id,
                record.flight_ident,
                record.flight_date,
                record.provider,
                record.provider_flight_id,
                record.origin_iata,
                record.destination_iata,
                record.status,
                record.scheduled_out,
                record.estimated_out,
                record.actual_out,
                record.scheduled_in,
                record.estimated_in,
                record.actual_in,
                record.terminal_origin,
                record.gate_origin,
                record.terminal_destination,
                record.gate_destination,
                record.baggage_claim,
                record.aircraft_type,
                record.registration,
                record.departure_delay_sec,
                record.arrival_delay_sec,
                int(record.cancelled),
                int(record.diverted),
                json.dumps(record.raw) if record.raw is not None else None,
                now,
                now,
            ),
        )

    saved = row_to_dict(conn.execute("SELECT * FROM flight_tracking WHERE id = ?", (row_id,)).fetchone())
    assert saved is not None
    return saved, changes
