"""OurAirports CSV ingestion into SQLite + airport lookup helpers."""

from __future__ import annotations

import csv
import io
import sqlite3
import urllib.request
from pathlib import Path
from typing import Any

from server.db import row_to_dict, rows_to_dicts, utc_now

DEFAULT_OURAIRPORTS_URL = (
    "https://raw.githubusercontent.com/davidmegginson/ourairports-data/main/airports.csv"
)


def _to_float(val: str | None) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except ValueError:
        return None


def _to_int(val: str | None) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(float(val))
    except ValueError:
        return None


def ingest_airports_csv_text(
    conn: sqlite3.Connection,
    csv_text: str,
    *,
    only_with_iata: bool = False,
) -> dict[str, int]:
    """Atomically upsert OurAirports CSV rows into the ``airports`` table."""
    now = utc_now()
    reader = csv.DictReader(io.StringIO(csv_text))
    batch: list[tuple[Any, ...]] = []
    skipped = 0

    for row in reader:
        ident = (row.get("ident") or "").strip()
        if not ident:
            skipped += 1
            continue
        iata = (row.get("iata_code") or "").strip().upper() or None
        if only_with_iata and not iata:
            skipped += 1
            continue
        icao = (row.get("icao_code") or "").strip().upper() or None
        gps = (row.get("gps_code") or "").strip().upper() or None
        local = (row.get("local_code") or "").strip().upper() or None
        batch.append(
            (
                ident,
                iata,
                icao,
                gps,
                local,
                (row.get("name") or ident).strip(),
                (row.get("type") or "unknown").strip(),
                _to_float(row.get("latitude_deg")),
                _to_float(row.get("longitude_deg")),
                _to_int(row.get("elevation_ft")),
                (row.get("continent") or "").strip() or None,
                (row.get("iso_country") or "").strip().upper() or None,
                (row.get("iso_region") or "").strip() or None,
                (row.get("municipality") or "").strip() or None,
                (row.get("scheduled_service") or "").strip().lower() or None,
                now,
            )
        )

    with conn:
        conn.executemany(
            """
            INSERT INTO airports (
                ident, iata_code, icao_code, gps_code, local_code,
                name, type, latitude_deg, longitude_deg, elevation_ft,
                continent, iso_country, iso_region, municipality, scheduled_service, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ident) DO UPDATE SET
                iata_code = excluded.iata_code,
                icao_code = excluded.icao_code,
                gps_code = excluded.gps_code,
                local_code = excluded.local_code,
                name = excluded.name,
                type = excluded.type,
                latitude_deg = excluded.latitude_deg,
                longitude_deg = excluded.longitude_deg,
                elevation_ft = excluded.elevation_ft,
                continent = excluded.continent,
                iso_country = excluded.iso_country,
                iso_region = excluded.iso_region,
                municipality = excluded.municipality,
                scheduled_service = excluded.scheduled_service,
                updated_at = excluded.updated_at
            """,
            batch,
        )

    return {"upserted": len(batch), "skipped": skipped}


def sync_airports(
    conn: sqlite3.Connection,
    *,
    source: str = DEFAULT_OURAIRPORTS_URL,
    only_with_iata: bool = False,
    timeout_sec: int = 60,
) -> dict[str, int]:
    """Fetch OurAirports ``airports.csv`` from a URL or local file path and ingest into SQLite."""
    path = Path(source)
    if path.is_file():
        csv_text = path.read_text(encoding="utf-8")
    else:
        req = urllib.request.Request(source, headers={"User-Agent": "tripv-server/0.1"})
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            csv_text = resp.read().decode("utf-8", errors="replace")
    return ingest_airports_csv_text(conn, csv_text, only_with_iata=only_with_iata)


def lookup_airport(conn: sqlite3.Connection, code: str) -> dict[str, Any] | None:
    """Lookup an airport by IATA, ICAO, or ident code (case-insensitive)."""
    c = (code or "").strip().upper()
    if not c:
        return None
    row = conn.execute(
        """
        SELECT * FROM airports
        WHERE iata_code = ? OR icao_code = ? OR ident = ?
        ORDER BY
            CASE WHEN iata_code = ? THEN 0 WHEN icao_code = ? THEN 1 ELSE 2 END,
            CASE type
                WHEN 'large_airport' THEN 0
                WHEN 'medium_airport' THEN 1
                WHEN 'small_airport' THEN 2
                ELSE 3
            END
        LIMIT 1
        """,
        (c, c, c, c, c),
    ).fetchone()
    return row_to_dict(row)


def search_airports(
    conn: sqlite3.Connection, query: str, limit: int = 20, *, scheduled_only: bool = False
) -> list[dict[str, Any]]:
    """Search by code, name or city; ``scheduled_only`` leaves out airfields without airline service."""
    q = (query or "").strip()
    if not q:
        return []
    q_up = q.upper()
    like = f"%{q}%"
    only = "AND iata_code IS NOT NULL AND scheduled_service = 'yes'" if scheduled_only else ""
    rows = conn.execute(
        f"""
        SELECT * FROM airports
        WHERE (iata_code = ?
           OR icao_code = ?
           OR name LIKE ? COLLATE NOCASE
           OR municipality LIKE ? COLLATE NOCASE) {only}
        ORDER BY
            CASE WHEN iata_code = ? THEN 0 WHEN icao_code = ? THEN 1 ELSE 2 END,
            CASE type
                WHEN 'large_airport' THEN 0
                WHEN 'medium_airport' THEN 1
                WHEN 'small_airport' THEN 2
                ELSE 3
            END,
            name ASC
        LIMIT ?
        """,
        (q_up, q_up, like, like, q_up, q_up, max(1, min(limit, 100))),
    ).fetchall()
    return rows_to_dicts(rows)
