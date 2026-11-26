"""Configuration loaded from environment variables and an optional local .env file."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path | None = None) -> None:
    """Minimal .env loader (no external dependency required).

    Does not overwrite variables already set in ``os.environ``.
    """
    env_path = path or (ROOT_DIR / ".env")
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class Settings:
    root_dir: Path
    data_dir: Path
    db_path: Path
    secret_key: str
    host: str
    port: int
    debug: bool

    # Inbound email
    inbound_email_secret: str
    inbound_email_domain: str

    # External providers
    openrouter_api_key: str
    openrouter_model: str
    openrouter_base_url: str

    google_maps_api_key: str

    flightaware_api_key: str
    flightaware_base_url: str

    ourairports_csv_url: str

    # AeroDataBox via RapidAPI
    aerodatabox_rapidapi_key: str = ""
    aerodatabox_rapidapi_host: str = "aerodatabox.p.rapidapi.com"
    aerodatabox_base_url: str = "https://aerodatabox.p.rapidapi.com"

    # Flight provider routing, limits & cost controls (0 = unlimited)
    flight_provider_default: str = "flightaware"
    flight_provider_override: str = ""
    flight_provider_fallback_on_limit: bool = True
    flight_min_refresh_interval_sec: int = 0

    flightaware_daily_limit: int = 0
    flightaware_monthly_limit: int = 0
    flightaware_cost_per_call_usd: float = 0.005

    aerodatabox_daily_limit: int = 0
    aerodatabox_monthly_limit: int = 0
    aerodatabox_cost_per_call_usd: float = 0.0005

    # Admin / dev user emails (lowercase)
    admin_emails: tuple[str, ...] = ()

    @property
    def emails_dir(self) -> Path:
        return self.data_dir / "emails"

    @property
    def blobs_dir(self) -> Path:
        return self.data_dir / "blobs"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.emails_dir.mkdir(parents=True, exist_ok=True)
        self.blobs_dir.mkdir(parents=True, exist_ok=True)


def load_settings(overrides: dict[str, str] | None = None) -> Settings:
    load_dotenv()
    env = dict(os.environ)
    if overrides:
        env.update(overrides)

    def _resolve(p: str) -> Path:
        path = Path(p)
        return path if path.is_absolute() else (ROOT_DIR / path)

    data_dir = _resolve(env.get("TRIPV_DATA_DIR", "data"))
    db_raw = env.get("TRIPV_DB_PATH")
    db_path = _resolve(db_raw) if db_raw else (data_dir / "tripv.sqlite3")

    return Settings(
        root_dir=ROOT_DIR,
        data_dir=data_dir,
        db_path=db_path,
        secret_key=env.get("TRIPV_SECRET_KEY", "dev-change-me-in-production"),
        host=env.get("TRIPV_HOST", "127.0.0.1"),
        port=int(env.get("TRIPV_PORT", "5000")),
        debug=env.get("TRIPV_DEBUG", "1").lower() in ("1", "true", "yes"),
        inbound_email_secret=env.get("INBOUND_EMAIL_SECRET", ""),
        inbound_email_domain=env.get("INBOUND_EMAIL_DOMAIN", "trips.example.com"),
        openrouter_api_key=env.get("OPENROUTER_API_KEY", ""),
        openrouter_model=env.get("OPENROUTER_MODEL", "google/gemini-2.5-flash"),
        openrouter_base_url=env.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/"),
        google_maps_api_key=env.get("GOOGLE_MAPS_API_KEY", ""),
        flightaware_api_key=env.get("FLIGHTAWARE_API_KEY", ""),
        flightaware_base_url=env.get(
            "FLIGHTAWARE_BASE_URL", "https://aeroapi.flightaware.com/aeroapi"
        ).rstrip("/"),
        ourairports_csv_url=env.get(
            "OURAIRPORTS_CSV_URL",
            "https://raw.githubusercontent.com/davidmegginson/ourairports-data/main/airports.csv",
        ),
        aerodatabox_rapidapi_key=env.get("AERODATABOX_RAPIDAPI_KEY", ""),
        aerodatabox_rapidapi_host=env.get("AERODATABOX_RAPIDAPI_HOST", "aerodatabox.p.rapidapi.com").strip(),
        aerodatabox_base_url=env.get("AERODATABOX_BASE_URL", "https://aerodatabox.p.rapidapi.com").rstrip("/"),
        flight_provider_default=env.get("FLIGHT_PROVIDER_DEFAULT", "flightaware").strip().lower() or "flightaware",
        flight_provider_override=env.get("FLIGHT_PROVIDER_OVERRIDE", "").strip().lower(),
        flight_provider_fallback_on_limit=env.get("FLIGHT_PROVIDER_FALLBACK_ON_LIMIT", "1").lower()
        in ("1", "true", "yes"),
        flight_min_refresh_interval_sec=max(0, int(env.get("FLIGHT_MIN_REFRESH_INTERVAL_SEC", "0") or "0")),
        flightaware_daily_limit=max(0, int(env.get("FLIGHTAWARE_DAILY_LIMIT", "0") or "0")),
        flightaware_monthly_limit=max(0, int(env.get("FLIGHTAWARE_MONTHLY_LIMIT", "0") or "0")),
        flightaware_cost_per_call_usd=max(0.0, float(env.get("FLIGHTAWARE_COST_PER_CALL_USD", "0.005") or "0.005")),
        aerodatabox_daily_limit=max(0, int(env.get("AERODATABOX_DAILY_LIMIT", "0") or "0")),
        aerodatabox_monthly_limit=max(0, int(env.get("AERODATABOX_MONTHLY_LIMIT", "0") or "0")),
        aerodatabox_cost_per_call_usd=max(0.0, float(env.get("AERODATABOX_COST_PER_CALL_USD", "0.0005") or "0.0005")),
        admin_emails=tuple(
            e.strip().lower() for e in env.get("TRIPV_ADMIN_EMAILS", "").split(",") if e.strip()
        ),
    )
