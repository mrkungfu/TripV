"""Pytest fixtures for isolated Flask + SQLite testing."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.app import create_app
from server.config import Settings


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    return Settings(
        root_dir=Path(__file__).resolve().parent.parent,
        data_dir=data_dir,
        db_path=data_dir / "test.sqlite3",
        secret_key="test-secret",
        host="127.0.0.1",
        port=5000,
        debug=False,
        inbound_email_secret="test-inbound-secret",
        inbound_email_domain="trips.test.local",
        openrouter_api_key="",
        openrouter_model="google/gemini-2.5-flash",
        openrouter_base_url="https://openrouter.ai/api/v1",
        google_maps_api_key="",
        flightaware_api_key="",
        flightaware_base_url="https://aeroapi.flightaware.com/aeroapi",
        ourairports_csv_url="",
    )


@pytest.fixture()
def app(settings: Settings):
    app = create_app(settings)
    app.config["TESTING"] = True
    return app


@pytest.fixture()
def client(app):
    return app.test_client()


def register_user(client, email: str = "alice@example.com", password: str = "password123", name: str = "Alice") -> dict[str, Any]:
    resp = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": password, "display_name": name, "device_name": "pytest"},
    )
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


@pytest.fixture()
def auth_user(client) -> dict[str, Any]:
    return register_user(client)


@pytest.fixture()
def auth_headers(auth_user: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {auth_user['token']}"}
