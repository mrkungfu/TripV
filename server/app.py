"""Flask application factory for the tripv backend + static frontend dev server."""

from __future__ import annotations

from flask import Flask, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException

from server.config import Settings, load_settings
from server.db import close_db, get_db, init_db
from server.parsers import DEFAULT_REGISTRY
from server.services.flights import get_flight_settings
from server.routes import (
    airports,
    attachments,
    auth,
    emails,
    flights,
    geo,
    journals,
    saved_places,
    shares,
    trips,
)


def create_app(settings: Settings | None = None) -> Flask:
    cfg = settings or load_settings()
    cfg.ensure_dirs()
    init_db(cfg.db_path)

    app = Flask(__name__, static_folder=None)
    # Key order matters to the client: a place's default colour comes from its position in "places",
    # and people read and edit the config as JSON.
    app.json.sort_keys = False
    app.config["SETTINGS"] = cfg
    app.config["SECRET_KEY"] = cfg.secret_key
    app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024  # 32 MB max upload / raw email
    app.config["PARSER_REGISTRY"] = DEFAULT_REGISTRY

    app.teardown_appcontext(close_db)

    # Register API blueprints
    app.register_blueprint(auth.bp)
    app.register_blueprint(trips.bp)
    app.register_blueprint(shares.bp)
    app.register_blueprint(emails.bp)
    app.register_blueprint(attachments.bp)
    app.register_blueprint(journals.bp)
    app.register_blueprint(saved_places.bp)
    app.register_blueprint(airports.bp)
    app.register_blueprint(flights.bp)
    app.register_blueprint(geo.bp)

    @app.get("/api/v1/health")
    def health():
        conn = get_db()
        airport_count = conn.execute("SELECT COUNT(*) FROM airports").fetchone()[0]
        registry = app.config.get("PARSER_REGISTRY") or DEFAULT_REGISTRY
        flight_cfg = get_flight_settings(conn, cfg)
        return jsonify(
            {
                "status": "ok",
                "database": str(cfg.db_path.name),
                "airports_loaded": airport_count,
                "dedicated_parsers": [p.name for p in registry.parsers],
                "integrations": {
                    "openrouter": bool(cfg.openrouter_api_key),
                    "google_maps": bool(cfg.google_maps_api_key),
                    "flightaware": bool(cfg.flightaware_api_key),
                    "aerodatabox": bool(cfg.aerodatabox_rapidapi_key),
                    "inbound_email_secret": bool(cfg.inbound_email_secret),
                },
                "flight_provider": {
                    "default": flight_cfg["default_provider"],
                    "override": flight_cfg["provider_override"],
                    "effective": flight_cfg["effective_provider"],
                },
            }
        )

    # Serve the existing static frontend directly from the dev server
    root = cfg.root_dir

    @app.get("/")
    def serve_index():
        return send_from_directory(root, "index.html")

    @app.get("/index.html")
    def serve_index_explicit():
        return send_from_directory(root, "index.html")

    @app.get("/editor.html")
    def serve_editor():
        return send_from_directory(root, "editor.html")

    @app.get("/js/<path:filename>")
    def serve_js(filename: str):
        return send_from_directory(root / "js", filename)

    @app.errorhandler(HTTPException)
    def handle_http_exception(exc: HTTPException):
        if request.path.startswith("/api/"):
            return jsonify({"error": exc.name.lower().replace(" ", "_"), "message": exc.description}), exc.code
        return exc

    return app
