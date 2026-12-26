"""Flight status providers (FlightAware AeroAPI v4 + AeroDataBox via RapidAPI),
usage & limit tracking, runtime provider routing/overrides, and future adsb.lol live tracking.
"""

from __future__ import annotations

import json
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from server.config import Settings
from server.db import new_id, row_to_dict, rows_to_dicts, utc_now

PROVIDER_FLIGHTAWARE = "flightaware"
PROVIDER_AERODATABOX = "aerodatabox"
VALID_FLIGHT_PROVIDERS = (PROVIDER_FLIGHTAWARE, PROVIDER_AERODATABOX)
FLIGHT_SETTINGS_KEY = "flight_settings"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
_ADB_SHORT_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(Z|[+-]\d{2}:?\d{2})$")
_ADB_FULL_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2}(?:\.\d+)?)(Z|[+-]\d{2}:?\d{2})$")

_DESIGNATOR_RE = re.compile(r"^([A-Z]{3}|[A-Z][A-Z0-9]|[0-9][A-Z])(\d{1,4})$")

_ADB_DEPARTED_STATUSES = {"departed", "enroute", "approaching", "arrived", "diverted"}
_ADB_ARRIVED_STATUSES = {"arrived"}
_ADB_CANCELLED_STATUSES = {"canceled", "cancelled", "canceleduncertain"}


class FlightProviderError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        ratelimit_limit: int | None = None,
        ratelimit_remaining: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.ratelimit_limit = ratelimit_limit
        self.ratelimit_remaining = ratelimit_remaining


class FlightSettingsValidationError(ValueError):
    pass


@dataclass
class ProviderCallMeta:
    http_status: int | None = None
    units: int = 1
    ratelimit_limit: int | None = None
    ratelimit_remaining: int | None = None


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
    last_call_meta: ProviderCallMeta | None = None

    @property
    @abstractmethod
    def configured(self) -> bool:
        ...

    @abstractmethod
    def fetch_flight(self, ident: str, flight_date: str) -> FlightStatusRecord | None:
        """Fetch status for a flight number (e.g. 'DL1070' or 'DAL1070') on YYYY-MM-DD."""


def _parse_int_header(headers: Any, *names: str) -> int | None:
    if not headers:
        return None
    for name in names:
        raw = headers.get(name)
        if raw is not None:
            try:
                return int(str(raw).strip())
            except ValueError:
                continue
    return None


def _extract_ratelimit_headers(headers: Any) -> tuple[int | None, int | None]:
    limit = _parse_int_header(
        headers,
        "x-ratelimit-api-units-limit",
        "x-ratelimit-requests-limit",
        "x-ratelimit-limit",
    )
    remaining = _parse_int_header(
        headers,
        "x-ratelimit-api-units-remaining",
        "x-ratelimit-requests-remaining",
        "x-ratelimit-remaining",
    )
    return limit, remaining


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _iso_z(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_aerodatabox_time(value: Any) -> str | None:
    """Normalize AeroDataBox DateTimeContract ({utc, local}) or timestamp string to ISO-8601."""
    if isinstance(value, dict):
        raw = value.get("utc") or value.get("local")
    elif isinstance(value, str):
        raw = value
    else:
        return None
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    m = _ADB_SHORT_TS_RE.match(s)
    if m:
        tz = m.group(3)
        if tz != "Z" and ":" not in tz:
            tz = f"{tz[:3]}:{tz[3:]}"
        return f"{m.group(1)}T{m.group(2)}:00{tz}"
    m = _ADB_FULL_TS_RE.match(s)
    if m:
        tz = m.group(3)
        if tz != "Z" and ":" not in tz:
            tz = f"{tz[:3]}:{tz[3:]}"
        return f"{m.group(1)}T{m.group(2)}{tz}"
    return s.replace(" ", "T", 1)


def _compute_delay_sec(scheduled: str | None, effective: str | None) -> int | None:
    dt_sched = _parse_iso_datetime(scheduled)
    dt_eff = _parse_iso_datetime(effective)
    if dt_sched is None or dt_eff is None:
        return None
    return int((dt_eff - dt_sched).total_seconds())


class FlightAwareAeroAPIProvider(FlightStatusProvider):
    """FlightAware AeroAPI v4 provider (scheduled/actual out/in, terminals, gates, baggage claim)."""

    name = PROVIDER_FLIGHTAWARE

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://aeroapi.flightaware.com/aeroapi",
        timeout_sec: int = 20,
        airport_zone: Callable[[str], str | None] | None = None,
    ) -> None:
        self.api_key = api_key
        self.airport_zone = airport_zone
        self.base_url = base_url.rstrip("/")
        self.timeout_sec = timeout_sec
        self.last_call_meta: ProviderCallMeta | None = None

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def _get(self, path: str, **params: str) -> dict[str, Any]:
        """One billed AeroAPI request; a lookup that needs two counts both units."""
        units = (self.last_call_meta.units if self.last_call_meta else 0) + 1
        req = urllib.request.Request(
            f"{self.base_url}{path}?{urllib.parse.urlencode(params)}",
            headers={
                "x-apikey": self.api_key,
                "Accept": "application/json",
                "User-Agent": "tripv-server/0.1",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                rl_limit, rl_rem = _extract_ratelimit_headers(resp.headers)
                self.last_call_meta = ProviderCallMeta(
                    http_status=getattr(resp, "status", 200),
                    units=units,
                    ratelimit_limit=rl_limit,
                    ratelimit_remaining=rl_rem,
                )
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:400]
            rl_limit, rl_rem = _extract_ratelimit_headers(exc.headers)
            self.last_call_meta = ProviderCallMeta(
                http_status=exc.code,
                units=units,
                ratelimit_limit=rl_limit,
                ratelimit_remaining=rl_rem,
            )
            raise FlightProviderError(
                f"FlightAware AeroAPI HTTP {exc.code}: {body}",
                status_code=exc.code,
                ratelimit_limit=rl_limit,
                ratelimit_remaining=rl_rem,
            ) from exc
        except urllib.error.URLError as exc:
            raise FlightProviderError(f"FlightAware network error: {exc.reason}") from exc

    def _pick_by_local_date(self, flights: list[dict[str, Any]], flight_date: str) -> dict[str, Any] | None:
        """The flight leaving on ``flight_date`` by the clock at its origin (AeroAPI times are UTC)."""
        for fl in flights:
            out = _parse_iso_datetime(fl.get("scheduled_out") or fl.get("scheduled_off"))
            if out is None:
                continue
            origin = fl.get("origin") or {}
            zone = origin.get("timezone")
            code = origin.get("code_iata") or origin.get("code")
            if not zone and code and self.airport_zone:
                zone = self.airport_zone(code)
            try:
                local = out.astimezone(ZoneInfo(zone)) if zone else out
            except (KeyError, OSError, ValueError):
                local = out
            if local.strftime("%Y-%m-%d") == flight_date:
                return fl
        return None

    def fetch_flight(self, ident: str, flight_date: str) -> FlightStatusRecord | None:
        if not self.configured:
            raise FlightProviderError("FLIGHTAWARE_API_KEY is not configured.")

        self.last_call_meta = None
        clean_ident = "".join(ident.split()).upper()
        day = datetime.strptime(flight_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)

        # /flights knows gates and delays but only from 10 days ago to 2 days ahead;
        # /schedules has the published timetable from 3 months ago to a year ahead.
        chosen = None
        start = max(day - timedelta(days=1), now - timedelta(days=9, hours=23))
        end = min(day + timedelta(days=2), now + timedelta(days=1, hours=23))
        if start < end and day < now + timedelta(days=2):
            data = self._get(f"/flights/{urllib.parse.quote(clean_ident)}", start=_iso_z(start), end=_iso_z(end))
            chosen = self._pick_by_local_date(data.get("flights") or [], flight_date)
        m = _DESIGNATOR_RE.match(clean_ident)
        if chosen is None and m:
            data = self._get(
                f"/schedules/{(day - timedelta(days=1)):%Y-%m-%d}/{(day + timedelta(days=2)):%Y-%m-%d}",
                airline=m.group(1),
                flight_number=m.group(2),
            )
            rows = [
                {
                    **row,
                    "status": "Scheduled",
                    "origin": {"code": row.get("origin"), "code_iata": row.get("origin_iata")},
                    "destination": {"code": row.get("destination"), "code_iata": row.get("destination_iata")},
                }
                for row in data.get("scheduled") or []
            ]
            chosen = self._pick_by_local_date(rows, flight_date)
        if chosen is None:
            return None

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


class AeroDataBoxRapidAPIProvider(FlightStatusProvider):
    """AeroDataBox flight status provider via RapidAPI (lower-cost alternate to FlightAware)."""

    name = PROVIDER_AERODATABOX

    def __init__(
        self,
        *,
        rapidapi_key: str,
        rapidapi_host: str = "aerodatabox.p.rapidapi.com",
        base_url: str = "https://aerodatabox.p.rapidapi.com",
        timeout_sec: int = 20,
    ) -> None:
        self.rapidapi_key = rapidapi_key
        self.rapidapi_host = rapidapi_host.strip() or "aerodatabox.p.rapidapi.com"
        self.base_url = base_url.rstrip("/")
        self.timeout_sec = timeout_sec
        self.last_call_meta: ProviderCallMeta | None = None

    @property
    def configured(self) -> bool:
        return bool(self.rapidapi_key)

    @staticmethod
    def _movement_date_matches(movement: dict[str, Any], flight_date: str) -> bool:
        sched = movement.get("scheduledTime")
        if isinstance(sched, dict):
            local = str(sched.get("local") or "")
            utc = str(sched.get("utc") or "")
            return local.startswith(flight_date) or utc.startswith(flight_date)
        for key in ("scheduledTimeLocal", "scheduledTimeUtc"):
            if str(movement.get(key) or "").startswith(flight_date):
                return True
        return False

    def _choose_flight(self, flights: list[dict[str, Any]], flight_date: str) -> dict[str, Any]:
        # Prefer operating carrier matching departure date, then any flight matching departure date
        def local_date(fl: dict[str, Any]) -> str:
            dep = fl.get("departure") or {}
            sched = dep.get("scheduledTime")
            return str((sched.get("local") if isinstance(sched, dict) else dep.get("scheduledTimeLocal")) or "")[:10]

        # An evening departure is already the next day in UTC, so the local date decides when it is known
        date_matches = [fl for fl in flights if local_date(fl) == flight_date] or [
            fl for fl in flights if self._movement_date_matches(fl.get("departure") or {}, flight_date)
        ]
        if date_matches:
            for fl in date_matches:
                if str(fl.get("codeshareStatus") or "").lower() == "isoperator":
                    return fl
            return date_matches[0]
        for fl in flights:
            if str(fl.get("codeshareStatus") or "").lower() == "isoperator":
                return fl
        return flights[0]

    def fetch_flight(self, ident: str, flight_date: str) -> FlightStatusRecord | None:
        if not self.configured:
            raise FlightProviderError("AERODATABOX_RAPIDAPI_KEY is not configured.")

        self.last_call_meta = None
        clean_ident = "".join(ident.split()).upper()
        # Explicitly disable optional paid/x2-billed add-ons (withFlightPlan, withAircraftImage, withLocation)
        qs = urllib.parse.urlencode(
            {
                "dateLocalRole": "Both",
                "withAircraftImage": "false",
                "withLocation": "false",
                "withFlightPlan": "false",
            }
        )
        url = (
            f"{self.base_url}/flights/number/"
            f"{urllib.parse.quote(clean_ident)}/{urllib.parse.quote(flight_date)}?{qs}"
        )
        req = urllib.request.Request(
            url,
            headers={
                "x-rapidapi-key": self.rapidapi_key,
                "x-rapidapi-host": self.rapidapi_host,
                "Accept": "application/json",
                "User-Agent": "tripv-server/0.1",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                status = getattr(resp, "status", 200)
                rl_limit, rl_rem = _extract_ratelimit_headers(resp.headers)
                self.last_call_meta = ProviderCallMeta(
                    http_status=status,
                    units=1,
                    ratelimit_limit=rl_limit,
                    ratelimit_remaining=rl_rem,
                )
                raw_bytes = resp.read()
                if status == 204 or not raw_bytes.strip():
                    return None
                data = json.loads(raw_bytes.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:400]
            rl_limit, rl_rem = _extract_ratelimit_headers(exc.headers)
            self.last_call_meta = ProviderCallMeta(
                http_status=exc.code,
                units=1,
                ratelimit_limit=rl_limit,
                ratelimit_remaining=rl_rem,
            )
            raise FlightProviderError(
                f"AeroDataBox RapidAPI HTTP {exc.code}: {body}",
                status_code=exc.code,
                ratelimit_limit=rl_limit,
                ratelimit_remaining=rl_rem,
            ) from exc
        except urllib.error.URLError as exc:
            raise FlightProviderError(f"AeroDataBox network error: {exc.reason}") from exc

        if isinstance(data, dict):
            flights = [data] if data else []
        elif isinstance(data, list):
            flights = [fl for fl in data if isinstance(fl, dict)]
        else:
            flights = []

        if not flights:
            return None

        chosen = self._choose_flight(flights, flight_date)
        dep = chosen.get("departure") or {}
        arr = chosen.get("arrival") or {}
        dep_airport = dep.get("airport") or {}
        arr_airport = arr.get("airport") or {}
        aircraft = chosen.get("aircraft") or {}

        status_raw = chosen.get("status")
        status_str = str(status_raw) if status_raw is not None else None
        status_low = (status_str or "").strip().lower()

        scheduled_out = _normalize_aerodatabox_time(
            dep.get("scheduledTime") or dep.get("scheduledTimeUtc") or dep.get("scheduledTimeLocal")
        )
        revised_out = _normalize_aerodatabox_time(dep.get("revisedTime") or dep.get("predictedTime"))
        runway_out = _normalize_aerodatabox_time(dep.get("runwayTime"))
        legacy_actual_out = _normalize_aerodatabox_time(dep.get("actualTimeUtc") or dep.get("actualTimeLocal"))

        estimated_out = revised_out or legacy_actual_out
        if legacy_actual_out:
            actual_out = legacy_actual_out
        elif status_low in _ADB_DEPARTED_STATUSES:
            actual_out = revised_out or runway_out
        else:
            actual_out = None

        scheduled_in = _normalize_aerodatabox_time(
            arr.get("scheduledTime") or arr.get("scheduledTimeUtc") or arr.get("scheduledTimeLocal")
        )
        revised_in = _normalize_aerodatabox_time(arr.get("revisedTime") or arr.get("predictedTime"))
        runway_in = _normalize_aerodatabox_time(arr.get("runwayTime"))
        legacy_actual_in = _normalize_aerodatabox_time(arr.get("actualTimeUtc") or arr.get("actualTimeLocal"))

        estimated_in = revised_in or legacy_actual_in
        if legacy_actual_in:
            actual_in = legacy_actual_in
        elif status_low in _ADB_ARRIVED_STATUSES:
            actual_in = revised_in or runway_in
        else:
            actual_in = None

        origin_iata = dep_airport.get("iata") or dep_airport.get("icao")
        destination_iata = arr_airport.get("iata") or arr_airport.get("icao")

        number_clean = "".join(str(chosen.get("number") or clean_ident).split()).upper()
        provider_flight_id = f"{number_clean}:{origin_iata or ''}:{destination_iata or ''}:{scheduled_out or flight_date}"

        return FlightStatusRecord(
            flight_ident=clean_ident,
            flight_date=flight_date,
            provider=self.name,
            provider_flight_id=provider_flight_id,
            origin_iata=origin_iata,
            destination_iata=destination_iata,
            status=status_str,
            scheduled_out=scheduled_out,
            estimated_out=estimated_out,
            actual_out=actual_out,
            scheduled_in=scheduled_in,
            estimated_in=estimated_in,
            actual_in=actual_in,
            terminal_origin=dep.get("terminal"),
            gate_origin=dep.get("gate"),
            terminal_destination=arr.get("terminal"),
            gate_destination=arr.get("gate"),
            baggage_claim=arr.get("baggageBelt"),
            aircraft_type=aircraft.get("model"),
            registration=aircraft.get("reg"),
            departure_delay_sec=_compute_delay_sec(scheduled_out, actual_out or estimated_out),
            arrival_delay_sec=_compute_delay_sec(scheduled_in, actual_in or estimated_in),
            cancelled=status_low in _ADB_CANCELLED_STATUSES,
            diverted=status_low == "diverted",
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


# ============================================================
# Runtime settings (default provider, global override, limits)
# ============================================================


def _env_flight_settings(settings: Settings) -> dict[str, Any]:
    default_prov = settings.flight_provider_default
    if default_prov not in VALID_FLIGHT_PROVIDERS:
        default_prov = PROVIDER_FLIGHTAWARE

    override_raw = (settings.flight_provider_override or "").strip().lower()
    override_prov = override_raw if override_raw in VALID_FLIGHT_PROVIDERS else None

    return {
        "default_provider": default_prov,
        "provider_override": override_prov,
        "fallback_on_limit": bool(settings.flight_provider_fallback_on_limit),
        "min_refresh_interval_sec": max(0, int(settings.flight_min_refresh_interval_sec)),
        "providers": {
            PROVIDER_FLIGHTAWARE: {
                "enabled": True,
                "daily_limit": max(0, int(settings.flightaware_daily_limit)),
                "monthly_limit": max(0, int(settings.flightaware_monthly_limit)),
                "cost_per_call_usd": max(0.0, float(settings.flightaware_cost_per_call_usd)),
            },
            PROVIDER_AERODATABOX: {
                "enabled": True,
                "daily_limit": max(0, int(settings.aerodatabox_daily_limit)),
                "monthly_limit": max(0, int(settings.aerodatabox_monthly_limit)),
                "cost_per_call_usd": max(0.0, float(settings.aerodatabox_cost_per_call_usd)),
            },
        },
        "updated_at": None,
        "updated_by": None,
    }


def _load_stored_flight_settings(conn: sqlite3.Connection) -> tuple[dict[str, Any], str | None, str | None]:
    row = conn.execute(
        "SELECT value_json, updated_at, updated_by FROM app_settings WHERE key = ?",
        (FLIGHT_SETTINGS_KEY,),
    ).fetchone()
    if not row:
        return {}, None, None
    try:
        parsed = json.loads(row["value_json"])
    except json.JSONDecodeError:
        parsed = {}
    return (parsed if isinstance(parsed, dict) else {}), row["updated_at"], row["updated_by"]


def get_flight_settings(conn: sqlite3.Connection, settings: Settings) -> dict[str, Any]:
    """Return effective flight provider settings (env defaults merged with persisted DB overrides)."""
    merged = _env_flight_settings(settings)
    stored, updated_at, updated_by = _load_stored_flight_settings(conn)

    if "default_provider" in stored and stored["default_provider"] in VALID_FLIGHT_PROVIDERS:
        merged["default_provider"] = stored["default_provider"]
    if "provider_override" in stored:
        ov = stored["provider_override"]
        merged["provider_override"] = ov if ov in VALID_FLIGHT_PROVIDERS else None
    if "fallback_on_limit" in stored:
        merged["fallback_on_limit"] = bool(stored["fallback_on_limit"])
    if "min_refresh_interval_sec" in stored:
        merged["min_refresh_interval_sec"] = max(0, int(stored["min_refresh_interval_sec"]))

    stored_providers = stored.get("providers")
    if isinstance(stored_providers, dict):
        for pname in VALID_FLIGHT_PROVIDERS:
            p_override = stored_providers.get(pname)
            if not isinstance(p_override, dict):
                continue
            target = merged["providers"][pname]
            if "enabled" in p_override:
                target["enabled"] = bool(p_override["enabled"])
            if "daily_limit" in p_override:
                target["daily_limit"] = max(0, int(p_override["daily_limit"] or 0))
            if "monthly_limit" in p_override:
                target["monthly_limit"] = max(0, int(p_override["monthly_limit"] or 0))
            if "cost_per_call_usd" in p_override:
                target["cost_per_call_usd"] = max(0.0, float(p_override["cost_per_call_usd"]))

    merged["effective_provider"] = merged["provider_override"] or merged["default_provider"]
    merged["updated_at"] = updated_at
    merged["updated_by"] = updated_by
    return merged


def _coerce_non_neg_int(value: Any, field_name: str) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        raise FlightSettingsValidationError(f"'{field_name}' must be a non-negative integer.")
    try:
        num = int(value)
    except (TypeError, ValueError) as exc:
        raise FlightSettingsValidationError(f"'{field_name}' must be a non-negative integer.") from exc
    if num < 0:
        raise FlightSettingsValidationError(f"'{field_name}' must be >= 0.")
    return num


def _coerce_non_neg_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise FlightSettingsValidationError(f"'{field_name}' must be a non-negative number.")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise FlightSettingsValidationError(f"'{field_name}' must be a non-negative number.") from exc
    if num < 0:
        raise FlightSettingsValidationError(f"'{field_name}' must be >= 0.")
    return num


def update_flight_settings(
    conn: sqlite3.Connection,
    settings: Settings,
    updates: dict[str, Any],
    *,
    updated_by: str | None = None,
) -> dict[str, Any]:
    """Validate and persist runtime flight provider settings to ``app_settings``."""
    if not isinstance(updates, dict):
        raise FlightSettingsValidationError("Settings payload must be a JSON object.")

    stored, _, _ = _load_stored_flight_settings(conn)
    new_stored = dict(stored)

    if "default_provider" in updates:
        val = str(updates["default_provider"] or "").strip().lower()
        if val not in VALID_FLIGHT_PROVIDERS:
            raise FlightSettingsValidationError(
                f"default_provider must be one of: {', '.join(VALID_FLIGHT_PROVIDERS)}."
            )
        new_stored["default_provider"] = val

    if "provider_override" in updates:
        raw_ov = updates["provider_override"]
        if raw_ov is None or str(raw_ov).strip() == "" or str(raw_ov).strip().lower() == "none":
            new_stored["provider_override"] = None
        else:
            val = str(raw_ov).strip().lower()
            if val not in VALID_FLIGHT_PROVIDERS:
                raise FlightSettingsValidationError(
                    f"provider_override must be null or one of: {', '.join(VALID_FLIGHT_PROVIDERS)}."
                )
            new_stored["provider_override"] = val

    if "fallback_on_limit" in updates:
        if not isinstance(updates["fallback_on_limit"], bool):
            raise FlightSettingsValidationError("'fallback_on_limit' must be a boolean.")
        new_stored["fallback_on_limit"] = updates["fallback_on_limit"]

    if "min_refresh_interval_sec" in updates:
        new_stored["min_refresh_interval_sec"] = _coerce_non_neg_int(
            updates["min_refresh_interval_sec"], "min_refresh_interval_sec"
        )

    if "providers" in updates:
        prov_updates = updates["providers"]
        if not isinstance(prov_updates, dict):
            raise FlightSettingsValidationError("'providers' must be an object keyed by provider name.")
        stored_provs = dict(new_stored.get("providers") or {})
        for pname, pval in prov_updates.items():
            if pname not in VALID_FLIGHT_PROVIDERS:
                raise FlightSettingsValidationError(
                    f"Unknown provider '{pname}'. Valid providers: {', '.join(VALID_FLIGHT_PROVIDERS)}."
                )
            if not isinstance(pval, dict):
                raise FlightSettingsValidationError(f"Settings for provider '{pname}' must be an object.")
            entry = dict(stored_provs.get(pname) or {})
            if "enabled" in pval:
                if not isinstance(pval["enabled"], bool):
                    raise FlightSettingsValidationError(f"'providers.{pname}.enabled' must be a boolean.")
                entry["enabled"] = pval["enabled"]
            if "daily_limit" in pval:
                entry["daily_limit"] = _coerce_non_neg_int(pval["daily_limit"], f"providers.{pname}.daily_limit")
            if "monthly_limit" in pval:
                entry["monthly_limit"] = _coerce_non_neg_int(pval["monthly_limit"], f"providers.{pname}.monthly_limit")
            if "cost_per_call_usd" in pval:
                entry["cost_per_call_usd"] = _coerce_non_neg_float(
                    pval["cost_per_call_usd"], f"providers.{pname}.cost_per_call_usd"
                )
            stored_provs[pname] = entry
        new_stored["providers"] = stored_provs

    now = utc_now()
    with conn:
        conn.execute(
            """
            INSERT INTO app_settings (key, value_json, updated_at, updated_by)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at,
                updated_by = excluded.updated_by
            """,
            (FLIGHT_SETTINGS_KEY, json.dumps(new_stored), now, updated_by),
        )
    return get_flight_settings(conn, settings)


def reset_flight_settings(conn: sqlite3.Connection, settings: Settings) -> dict[str, Any]:
    """Clear persisted runtime flight settings so environment defaults take effect."""
    with conn:
        conn.execute("DELETE FROM app_settings WHERE key = ?", (FLIGHT_SETTINGS_KEY,))
    return get_flight_settings(conn, settings)


# ============================================================
# Usage & quota limit tracking
# ============================================================


def _day_bounds(date_str: str) -> tuple[str, str]:
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    nxt = dt + timedelta(days=1)
    return (
        dt.strftime("%Y-%m-%dT00:00:00Z"),
        nxt.strftime("%Y-%m-%dT00:00:00Z"),
    )


def _month_bounds(month_str: str) -> tuple[str, str]:
    year, month = (int(x) for x in month_str.split("-", 1))
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    if month == 12:
        nxt = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        nxt = datetime(year, month + 1, 1, tzinfo=timezone.utc)
    return (
        start.strftime("%Y-%m-%dT00:00:00Z"),
        nxt.strftime("%Y-%m-%dT00:00:00Z"),
    )


def record_flight_provider_usage(
    conn: sqlite3.Connection,
    *,
    provider: str,
    flight_ident: str,
    flight_date: str,
    outcome: str,
    billable: bool,
    units: int = 1,
    estimated_cost_usd: float = 0.0,
    user_id: str | None = None,
    trip_id: str | None = None,
    http_status: int | None = None,
    override_used: bool = False,
    fallback_from: str | None = None,
    error_message: str | None = None,
    ratelimit_limit: int | None = None,
    ratelimit_remaining: int | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    row_id = new_id()
    ts = created_at or utc_now()
    eff_units = max(0, int(units)) if billable else 0
    eff_cost = round(float(estimated_cost_usd) * eff_units, 6) if billable else 0.0
    with conn:
        conn.execute(
            """
            INSERT INTO flight_provider_usage (
                id, provider, user_id, trip_id, flight_ident, flight_date,
                outcome, billable, units, estimated_cost_usd, http_status,
                override_used, fallback_from, error_message,
                ratelimit_limit, ratelimit_remaining, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row_id,
                provider,
                user_id,
                trip_id,
                flight_ident,
                flight_date,
                outcome,
                int(billable),
                eff_units,
                eff_cost,
                http_status,
                int(override_used),
                fallback_from,
                (error_message[:400] if error_message else None),
                ratelimit_limit,
                ratelimit_remaining,
                ts,
            ),
        )
    saved = row_to_dict(conn.execute("SELECT * FROM flight_provider_usage WHERE id = ?", (row_id,)).fetchone())
    assert saved is not None
    return saved


def _aggregate_usage(
    conn: sqlite3.Connection,
    provider: str,
    *,
    start_iso: str | None = None,
    end_iso: str | None = None,
) -> dict[str, Any]:
    clauses = ["provider = ?"]
    params: list[Any] = [provider]
    if start_iso is not None:
        clauses.append("created_at >= ?")
        params.append(start_iso)
    if end_iso is not None:
        clauses.append("created_at < ?")
        params.append(end_iso)

    row = conn.execute(
        f"""
        SELECT
            COALESCE(SUM(CASE WHEN billable = 1 THEN 1 ELSE 0 END), 0) AS billable_calls,
            COALESCE(SUM(CASE WHEN billable = 1 THEN units ELSE 0 END), 0) AS units,
            COALESCE(SUM(CASE WHEN billable = 1 THEN estimated_cost_usd ELSE 0.0 END), 0.0) AS estimated_cost_usd,
            COALESCE(SUM(CASE WHEN outcome = 'error' THEN 1 ELSE 0 END), 0) AS errors,
            COALESCE(SUM(CASE WHEN outcome = 'rate_limited' THEN 1 ELSE 0 END), 0) AS rate_limited,
            COALESCE(SUM(CASE WHEN outcome = 'not_found' THEN 1 ELSE 0 END), 0) AS not_found,
            COALESCE(SUM(CASE WHEN outcome = 'success' THEN 1 ELSE 0 END), 0) AS successes
        FROM flight_provider_usage
        WHERE {' AND '.join(clauses)}
        """,
        params,
    ).fetchone()
    return {
        "billable_calls": int(row["billable_calls"]),
        "units": int(row["units"]),
        "estimated_cost_usd": round(float(row["estimated_cost_usd"]), 6),
        "successes": int(row["successes"]),
        "not_found": int(row["not_found"]),
        "errors": int(row["errors"]),
        "rate_limited": int(row["rate_limited"]),
    }


def _window_with_limit(agg: dict[str, Any], limit: int) -> dict[str, Any]:
    eff_limit = limit if limit > 0 else None
    remaining = max(0, eff_limit - agg["units"]) if eff_limit is not None else None
    limit_reached = bool(eff_limit is not None and agg["units"] >= eff_limit)
    return {
        **agg,
        "limit": eff_limit,
        "remaining": remaining,
        "limit_reached": limit_reached,
    }


def check_provider_limits(
    conn: sqlite3.Connection,
    provider: str,
    provider_cfg: dict[str, Any],
    *,
    now_iso: str | None = None,
) -> dict[str, Any]:
    ts = now_iso or utc_now()
    date_str = ts[:10]
    month_str = ts[:7]

    day_start, day_end = _day_bounds(date_str)
    month_start, month_end = _month_bounds(month_str)

    day_agg = _window_with_limit(
        _aggregate_usage(conn, provider, start_iso=day_start, end_iso=day_end),
        int(provider_cfg.get("daily_limit") or 0),
    )
    month_agg = _window_with_limit(
        _aggregate_usage(conn, provider, start_iso=month_start, end_iso=month_end),
        int(provider_cfg.get("monthly_limit") or 0),
    )

    reason: str | None = None
    if day_agg["limit_reached"]:
        reason = "daily_limit_reached"
    elif month_agg["limit_reached"]:
        reason = "monthly_limit_reached"

    return {
        "provider": provider,
        "allowed": reason is None,
        "reason": reason,
        "today": day_agg,
        "month": month_agg,
    }


def get_flight_usage_report(
    conn: sqlite3.Connection,
    settings: Settings,
    providers: dict[str, FlightStatusProvider],
    *,
    date_str: str | None = None,
    month_str: str | None = None,
    recent_limit: int = 20,
) -> dict[str, Any]:
    now_iso = utc_now()
    eff_date = date_str if (date_str and _DATE_RE.match(date_str)) else now_iso[:10]
    eff_month = month_str if (month_str and _MONTH_RE.match(month_str)) else eff_date[:7]

    day_start, day_end = _day_bounds(eff_date)
    month_start, month_end = _month_bounds(eff_month)
    fcfg = get_flight_settings(conn, settings)

    provider_reports: dict[str, Any] = {}
    today_units_total = 0
    today_cost_total = 0.0
    month_units_total = 0
    month_cost_total = 0.0

    for pname in VALID_FLIGHT_PROVIDERS:
        p_cfg = fcfg["providers"][pname]
        p_obj = providers.get(pname)
        today_w = _window_with_limit(
            _aggregate_usage(conn, pname, start_iso=day_start, end_iso=day_end),
            int(p_cfg["daily_limit"]),
        )
        month_w = _window_with_limit(
            _aggregate_usage(conn, pname, start_iso=month_start, end_iso=month_end),
            int(p_cfg["monthly_limit"]),
        )
        all_time = _aggregate_usage(conn, pname)

        rl_row = conn.execute(
            """
            SELECT ratelimit_limit, ratelimit_remaining, created_at
            FROM flight_provider_usage
            WHERE provider = ? AND (ratelimit_limit IS NOT NULL OR ratelimit_remaining IS NOT NULL)
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (pname,),
        ).fetchone()

        today_units_total += today_w["units"]
        today_cost_total += today_w["estimated_cost_usd"]
        month_units_total += month_w["units"]
        month_cost_total += month_w["estimated_cost_usd"]

        provider_reports[pname] = {
            "configured": bool(p_obj and p_obj.configured),
            "enabled": bool(p_cfg["enabled"]),
            "cost_per_call_usd": p_cfg["cost_per_call_usd"],
            "today": today_w,
            "month": month_w,
            "all_time": {
                "billable_calls": all_time["billable_calls"],
                "units": all_time["units"],
                "estimated_cost_usd": all_time["estimated_cost_usd"],
            },
            "last_ratelimit": {
                "limit": rl_row["ratelimit_limit"] if rl_row else None,
                "remaining": rl_row["ratelimit_remaining"] if rl_row else None,
                "observed_at": rl_row["created_at"] if rl_row else None,
            },
        }

    clamped_limit = max(0, min(int(recent_limit), 100))
    recent_rows = (
        rows_to_dicts(
            conn.execute(
                """
                SELECT id, provider, user_id, trip_id, flight_ident, flight_date,
                       outcome, billable, units, estimated_cost_usd, http_status,
                       override_used, fallback_from, error_message,
                       ratelimit_limit, ratelimit_remaining, created_at
                FROM flight_provider_usage
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (clamped_limit,),
            ).fetchall()
        )
        if clamped_limit > 0
        else []
    )

    return {
        "date": eff_date,
        "month": eff_month,
        "default_provider": fcfg["default_provider"],
        "provider_override": fcfg["provider_override"],
        "effective_provider": fcfg["effective_provider"],
        "fallback_on_limit": fcfg["fallback_on_limit"],
        "min_refresh_interval_sec": fcfg["min_refresh_interval_sec"],
        "providers": provider_reports,
        "totals": {
            "today_units": today_units_total,
            "today_estimated_cost_usd": round(today_cost_total, 6),
            "month_units": month_units_total,
            "month_estimated_cost_usd": round(month_cost_total, 6),
        },
        "recent": recent_rows,
    }


# ============================================================
# Provider registry & cost-aware lookup orchestrator
# ============================================================


def build_flight_providers(
    settings: Settings,
    *,
    custom_provider: FlightStatusProvider | None = None,
    custom_providers: dict[str, FlightStatusProvider] | None = None,
    airport_zone: Callable[[str], str | None] | None = None,
) -> dict[str, FlightStatusProvider]:
    providers: dict[str, FlightStatusProvider] = {
        PROVIDER_FLIGHTAWARE: FlightAwareAeroAPIProvider(
            api_key=settings.flightaware_api_key,
            base_url=settings.flightaware_base_url,
            airport_zone=airport_zone,
        ),
        PROVIDER_AERODATABOX: AeroDataBoxRapidAPIProvider(
            rapidapi_key=settings.aerodatabox_rapidapi_key,
            rapidapi_host=settings.aerodatabox_rapidapi_host,
            base_url=settings.aerodatabox_base_url,
        ),
    }
    if custom_providers:
        for name, prov in custom_providers.items():
            providers[name] = prov
    if custom_provider is not None:
        providers[custom_provider.name] = custom_provider
    return providers


def _get_cached_flight(
    conn: sqlite3.Connection,
    clean_ident: str,
    flight_date: str,
    *,
    provider_name: str | None,
    allow_cross_provider: bool,
) -> dict[str, Any] | None:
    if provider_name:
        row = row_to_dict(
            conn.execute(
                "SELECT * FROM flight_tracking WHERE flight_ident = ? AND flight_date = ? AND provider = ?",
                (clean_ident, flight_date, provider_name),
            ).fetchone()
        )
        if row:
            return row
    if allow_cross_provider:
        return row_to_dict(
            conn.execute(
                """
                SELECT * FROM flight_tracking
                WHERE flight_ident = ? AND flight_date = ?
                ORDER BY COALESCE(last_checked_at, updated_at) DESC
                LIMIT 1
                """,
                (clean_ident, flight_date),
            ).fetchone()
        )
    return None


def _retry_after_seconds(cached: dict[str, Any], min_interval_sec: int, now_iso: str) -> int:
    if min_interval_sec <= 0:
        return 0
    checked_at = _parse_iso_datetime(cached.get("last_checked_at") or cached.get("updated_at"))
    now_dt = _parse_iso_datetime(now_iso)
    if checked_at is None or now_dt is None:
        return 0
    elapsed = (now_dt - checked_at).total_seconds()
    remaining = int(min_interval_sec - elapsed)
    return remaining if remaining > 0 else 0


def lookup_flight_status(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    ident: str,
    flight_date: str,
    refresh: bool = False,
    force: bool = False,
    requested_provider: str | None = None,
    user_id: str | None = None,
    trip_id: str | None = None,
    leg_id: str | None = None,
    providers: dict[str, FlightStatusProvider] | None = None,
    fallback_default_provider: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Fetch cached or live flight status across configured providers with usage tracking and limit enforcement."""
    clean_ident = "".join(ident.split()).upper()
    fcfg = get_flight_settings(conn, settings)
    prov_map = providers if providers is not None else build_flight_providers(settings)

    override_used = False
    if requested_provider:
        primary_name = requested_provider
        provider_source = "request_override"
        override_used = True
    elif fcfg["provider_override"]:
        primary_name = fcfg["provider_override"]
        provider_source = "global_override"
        override_used = True
    else:
        primary_name = fallback_default_provider or fcfg["default_provider"]
        provider_source = "default"

    cached = _get_cached_flight(
        conn,
        clean_ident,
        flight_date,
        provider_name=primary_name,
        allow_cross_provider=not override_used,
    )

    if cached and not refresh:
        cached.pop("raw_json", None)
        return (
            {
                "flight": cached,
                "cached": True,
                "changes": [],
                "provider": cached["provider"],
                "provider_source": provider_source,
            },
            200,
        )

    now_iso = utc_now()
    if cached and refresh and not force:
        retry_after = _retry_after_seconds(cached, fcfg["min_refresh_interval_sec"], now_iso)
        if retry_after > 0:
            cached.pop("raw_json", None)
            return (
                {
                    "flight": cached,
                    "cached": True,
                    "throttled": True,
                    "retry_after_sec": retry_after,
                    "changes": [],
                    "provider": cached["provider"],
                    "provider_source": provider_source,
                },
                200,
            )

    # Determine candidate providers in priority order.
    # Explicit overrides never silently fall back to the other provider.
    candidates = [primary_name]
    if not override_used and fcfg["fallback_on_limit"]:
        for pname in VALID_FLIGHT_PROVIDERS:
            if pname != primary_name and pname in prov_map:
                candidates.append(pname)

    limit_failures: list[dict[str, Any]] = []
    unconfigured_reasons: list[str] = []
    last_provider_error: FlightProviderError | None = None
    fallback_from: str | None = None

    for idx, pname in enumerate(candidates):
        prov = prov_map.get(pname)
        p_cfg = fcfg["providers"].get(
            pname,
            {"enabled": True, "daily_limit": 0, "monthly_limit": 0, "cost_per_call_usd": 0.0},
        )

        if idx > 0:
            fallback_from = primary_name

        if not p_cfg.get("enabled", True):
            unconfigured_reasons.append(f"Provider '{pname}' is disabled.")
            continue

        if prov is None or not prov.configured:
            env_hint = "FLIGHTAWARE_API_KEY" if pname == PROVIDER_FLIGHTAWARE else "AERODATABOX_RAPIDAPI_KEY"
            unconfigured_reasons.append(f"{env_hint} is not configured.")
            continue

        limit_check = check_provider_limits(conn, pname, p_cfg, now_iso=now_iso)
        if not limit_check["allowed"]:
            record_flight_provider_usage(
                conn,
                provider=pname,
                user_id=user_id,
                trip_id=trip_id,
                flight_ident=clean_ident,
                flight_date=flight_date,
                outcome="rate_limited",
                billable=False,
                units=0,
                estimated_cost_usd=0.0,
                override_used=override_used,
                fallback_from=fallback_from,
                error_message=f"Local quota limit exceeded ({limit_check['reason']}).",
            )
            limit_failures.append(limit_check)
            continue

        try:
            rec = prov.fetch_flight(clean_ident, flight_date)
        except FlightProviderError as exc:
            meta = getattr(prov, "last_call_meta", None)
            status_code = exc.status_code if exc.status_code is not None else (meta.http_status if meta else None)
            rl_limit = exc.ratelimit_limit if exc.ratelimit_limit is not None else (meta.ratelimit_limit if meta else None)
            rl_rem = exc.ratelimit_remaining if exc.ratelimit_remaining is not None else (meta.ratelimit_remaining if meta else None)
            is_upstream_rl = status_code == 429
            billable = bool(status_code is not None and status_code not in (401, 403, 429))
            record_flight_provider_usage(
                conn,
                provider=pname,
                user_id=user_id,
                trip_id=trip_id,
                flight_ident=clean_ident,
                flight_date=flight_date,
                outcome="rate_limited" if is_upstream_rl else "error",
                billable=billable,
                units=(meta.units if meta else 1) if billable else 0,
                estimated_cost_usd=p_cfg["cost_per_call_usd"],
                http_status=status_code,
                override_used=override_used,
                fallback_from=fallback_from,
                error_message=str(exc),
                ratelimit_limit=rl_limit,
                ratelimit_remaining=rl_rem,
            )
            if is_upstream_rl:
                limit_failures.append(
                    {
                        "provider": pname,
                        "allowed": False,
                        "reason": "upstream_rate_limited",
                        "http_status": 429,
                    }
                )
                continue
            last_provider_error = exc
            break

        meta = getattr(prov, "last_call_meta", None)
        units = meta.units if meta else 1
        record_flight_provider_usage(
            conn,
            provider=pname,
            user_id=user_id,
            trip_id=trip_id,
            flight_ident=clean_ident,
            flight_date=flight_date,
            outcome="success" if rec is not None else "not_found",
            billable=True,
            units=units,
            estimated_cost_usd=p_cfg["cost_per_call_usd"],
            http_status=meta.http_status if meta else (200 if rec is not None else 204),
            override_used=override_used,
            fallback_from=fallback_from,
            ratelimit_limit=meta.ratelimit_limit if meta else None,
            ratelimit_remaining=meta.ratelimit_remaining if meta else None,
        )

        if rec is None:
            return (
                {
                    "error": "not_found",
                    "message": f"No flight found for {clean_ident} on {flight_date}.",
                    "provider": pname,
                    "provider_source": provider_source,
                    "fallback_from": fallback_from,
                },
                404,
            )

        saved, changes = upsert_flight_tracking(conn, rec, trip_id=trip_id, leg_id=leg_id)
        saved.pop("raw_json", None)
        payload: dict[str, Any] = {
            "flight": saved,
            "cached": False,
            "changes": changes,
            "provider": saved["provider"],
            "provider_source": provider_source,
        }
        if fallback_from:
            payload["fallback_from"] = fallback_from
        return payload, 200

    if last_provider_error is not None:
        return (
            {
                "error": "provider_error",
                "message": str(last_provider_error),
                "provider": primary_name,
            },
            502,
        )

    if limit_failures:
        body: dict[str, Any] = {
            "error": "provider_limit_exceeded",
            "message": "Flight provider quota limit exceeded.",
            "provider": primary_name,
            "limits": limit_failures,
        }
        if cached:
            cached.pop("raw_json", None)
            body["cached_flight"] = cached
        return body, 429

    if cached:
        cached.pop("raw_json", None)
        return (
            {
                "flight": cached,
                "cached": True,
                "changes": [],
                "provider": cached["provider"],
                "provider_source": provider_source,
            },
            200,
        )

    return (
        {
            "error": "provider_unconfigured",
            "message": " ".join(unconfigured_reasons) or "No flight status provider is configured.",
        },
        503,
    )
