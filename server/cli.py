"""Command-line interface for running and administering the tripv server."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path

from server.app import create_app
from server.auth import create_user, issue_api_token, set_user_admin
from server.config import load_settings
from server.db import connect, init_db
from server.services.airports import sync_airports
from server.services.email_pipeline import ingest_raw_email, reparse_saved_email
from server.services.flights import (
    PROVIDER_AERODATABOX,
    PROVIDER_FLIGHTAWARE,
    VALID_FLIGHT_PROVIDERS,
    FlightSettingsValidationError,
    build_flight_providers,
    get_flight_settings,
    get_flight_usage_report,
    reset_flight_settings,
    update_flight_settings,
)


def cmd_serve(args: argparse.Namespace) -> int:
    settings = load_settings()
    app = create_app(settings)
    host = args.host or settings.host
    port = args.port or settings.port
    debug = settings.debug if args.debug is None else args.debug
    app.run(host=host, port=port, debug=debug)
    return 0


def cmd_init_db(_args: argparse.Namespace) -> int:
    settings = load_settings()
    settings.ensure_dirs()
    applied = init_db(settings.db_path)
    print(f"Database ready at {settings.db_path} (applied migrations: {applied or 'none'})")
    return 0


def cmd_create_user(args: argparse.Namespace) -> int:
    settings = load_settings()
    settings.ensure_dirs()
    init_db(settings.db_path)
    password = args.password or getpass.getpass("Password (min 8 chars): ")
    if len(password) < 8:
        print("Error: password must be at least 8 characters.", file=sys.stderr)
        return 1

    conn = connect(settings.db_path)
    try:
        user = create_user(
            conn,
            email=args.email,
            password=password,
            display_name=args.name or "",
            is_admin=bool(args.admin),
        )
        raw_token, _ = issue_api_token(conn, user_id=user["id"], name=args.device_name)
    finally:
        conn.close()

    print(
        json.dumps(
            {
                "user_id": user["id"],
                "email": user["email"],
                "is_admin": user["is_admin"],
                "inbound_email": f"trips+{user['inbound_token']}@{settings.inbound_email_domain}",
                "token": raw_token,
            },
            indent=2,
        )
    )
    return 0


def cmd_set_admin(args: argparse.Namespace) -> int:
    settings = load_settings()
    settings.ensure_dirs()
    init_db(settings.db_path)
    conn = connect(settings.db_path)
    try:
        user = set_user_admin(conn, email=args.email, is_admin=not args.revoke)
    finally:
        conn.close()
    if not user:
        print(f"Error: user '{args.email}' not found.", file=sys.stderr)
        return 1
    print(json.dumps({"user_id": user["id"], "email": user["email"], "is_admin": user["is_admin"]}, indent=2))
    return 0


def cmd_flight_settings(args: argparse.Namespace) -> int:
    settings = load_settings()
    settings.ensure_dirs()
    init_db(settings.db_path)
    conn = connect(settings.db_path)
    try:
        if args.reset:
            result = reset_flight_settings(conn, settings)
        else:
            updates: dict = {}
            if args.default is not None:
                updates["default_provider"] = args.default
            if args.override is not None:
                updates["provider_override"] = None if args.override.lower() in ("none", "clear", "") else args.override
            if args.fallback is not None:
                updates["fallback_on_limit"] = bool(args.fallback)
            if args.min_refresh_sec is not None:
                updates["min_refresh_interval_sec"] = args.min_refresh_sec

            prov_updates: dict = {}
            for pname, prefix in ((PROVIDER_FLIGHTAWARE, "flightaware"), (PROVIDER_AERODATABOX, "aerodatabox")):
                entry: dict = {}
                daily = getattr(args, f"{prefix}_daily_limit", None)
                monthly = getattr(args, f"{prefix}_monthly_limit", None)
                enabled = getattr(args, f"{prefix}_enabled", None)
                cost = getattr(args, f"{prefix}_cost", None)
                if daily is not None:
                    entry["daily_limit"] = daily
                if monthly is not None:
                    entry["monthly_limit"] = monthly
                if enabled is not None:
                    entry["enabled"] = enabled
                if cost is not None:
                    entry["cost_per_call_usd"] = cost
                if entry:
                    prov_updates[pname] = entry
            if prov_updates:
                updates["providers"] = prov_updates

            if updates:
                try:
                    result = update_flight_settings(conn, settings, updates)
                except FlightSettingsValidationError as exc:
                    print(f"Error: {exc}", file=sys.stderr)
                    return 1
            else:
                result = get_flight_settings(conn, settings)
    finally:
        conn.close()

    print(json.dumps(result, indent=2))
    return 0


def cmd_flight_usage(args: argparse.Namespace) -> int:
    settings = load_settings()
    settings.ensure_dirs()
    init_db(settings.db_path)
    conn = connect(settings.db_path)
    try:
        providers = build_flight_providers(settings)
        report = get_flight_usage_report(
            conn,
            settings,
            providers,
            date_str=args.date,
            month_str=args.month,
            recent_limit=args.recent,
        )
    finally:
        conn.close()
    print(json.dumps(report, indent=2))
    return 0


def cmd_sync_airports(args: argparse.Namespace) -> int:
    settings = load_settings()
    settings.ensure_dirs()
    init_db(settings.db_path)
    source = args.source or settings.ourairports_csv_url
    conn = connect(settings.db_path)
    try:
        stats = sync_airports(conn, source=source, only_with_iata=args.only_iata)
    finally:
        conn.close()
    print(f"Synced airports from {source}: {stats['upserted']} upserted, {stats['skipped']} skipped.")
    return 0


def cmd_ingest_eml(args: argparse.Namespace) -> int:
    settings = load_settings()
    settings.ensure_dirs()
    init_db(settings.db_path)
    eml_path = Path(args.eml_file)
    if not eml_path.is_file():
        print(f"Error: file not found: {eml_path}", file=sys.stderr)
        return 1

    conn = connect(settings.db_path)
    try:
        user_id = None
        if args.user_email:
            row = conn.execute("SELECT id FROM users WHERE email = ?", (args.user_email.lower(),)).fetchone()
            if not row:
                print(f"Error: user '{args.user_email}' not found.", file=sys.stderr)
                return 1
            user_id = row["id"]

        res = ingest_raw_email(
            conn,
            settings,
            eml_path.read_bytes(),
            user_id=user_id,
            trip_id=args.trip_id,
            allow_duplicate=args.allow_duplicate,
        )
    finally:
        conn.close()

    email_row = res["email"]
    print(
        json.dumps(
            {
                "duplicate": res["duplicate"],
                "email_id": email_row["id"],
                "subject": email_row["subject"],
                "sender_domain": email_row["sender_domain"],
                "parse_status": email_row["parse_status"],
                "parse_method": email_row["parse_method"],
                "needs_dedicated_parser": bool(email_row["needs_dedicated_parser"]),
                "trip_id": email_row["trip_id"],
                "attachments_saved": len(res["attachments"]),
                "proposals_created": len(res["proposals"]),
                "error_message": email_row["error_message"],
            },
            indent=2,
        )
    )
    return 0


def cmd_reparse_emails(args: argparse.Namespace) -> int:
    settings = load_settings()
    settings.ensure_dirs()
    init_db(settings.db_path)
    conn = connect(settings.db_path)
    try:
        clauses = ["1=1"]
        params: list = []
        if args.only_flagged:
            clauses.append("needs_dedicated_parser = 1")
        if args.domain:
            clauses.append("sender_domain = ?")
            params.append(args.domain.lower())
        rows = conn.execute(
            f"SELECT id FROM inbound_emails WHERE {' AND '.join(clauses)} ORDER BY received_at ASC",
            params,
        ).fetchall()
        for r in rows:
            updated = reparse_saved_email(conn, settings, r["id"])
            print(
                f"{updated['id']} | {updated['sender_domain']} | {updated['parse_status']} "
                f"| {updated['parse_method']} | flagged={updated['needs_dedicated_parser']}"
            )
    finally:
        conn.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tripv-server", description="tripv Flask + SQLite backend CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Run the Flask development server")
    p_serve.add_argument("--host", default=None)
    p_serve.add_argument("--port", type=int, default=None)
    p_serve.add_argument("--debug", action=argparse.BooleanOptionalAction, default=None)
    p_serve.set_defaults(func=cmd_serve)

    p_init = sub.add_parser("init-db", help="Initialize or migrate the SQLite database")
    p_init.set_defaults(func=cmd_init_db)

    p_user = sub.add_parser("create-user", help="Create a user and print an initial Bearer API token")
    p_user.add_argument("--email", required=True)
    p_user.add_argument("--password", default=None)
    p_user.add_argument("--name", default="")
    p_user.add_argument("--device-name", default="cli")
    p_user.add_argument("--admin", action="store_true", default=False, help="Grant admin/dev privileges")
    p_user.set_defaults(func=cmd_create_user)

    p_adm = sub.add_parser("set-admin", help="Grant or revoke admin/dev privileges for an existing user")
    p_adm.add_argument("--email", required=True)
    p_adm.add_argument("--revoke", action="store_true", default=False)
    p_adm.set_defaults(func=cmd_set_admin)

    p_fs = sub.add_parser("flight-settings", help="View or update flight status provider settings & limits")
    p_fs.add_argument("--default", choices=VALID_FLIGHT_PROVIDERS, default=None, help="Set default flight provider")
    p_fs.add_argument(
        "--override",
        choices=[*VALID_FLIGHT_PROVIDERS, "none"],
        default=None,
        help="Set global dev/admin provider override (or 'none' to clear)",
    )
    p_fs.add_argument("--fallback", action=argparse.BooleanOptionalAction, default=None, help="Enable/disable fallback on limit")
    p_fs.add_argument("--min-refresh-sec", type=int, default=None, help="Minimum seconds between live refreshes")
    p_fs.add_argument("--flightaware-daily-limit", type=int, default=None)
    p_fs.add_argument("--flightaware-monthly-limit", type=int, default=None)
    p_fs.add_argument("--flightaware-enabled", action=argparse.BooleanOptionalAction, default=None)
    p_fs.add_argument("--flightaware-cost", type=float, default=None)
    p_fs.add_argument("--aerodatabox-daily-limit", type=int, default=None)
    p_fs.add_argument("--aerodatabox-monthly-limit", type=int, default=None)
    p_fs.add_argument("--aerodatabox-enabled", action=argparse.BooleanOptionalAction, default=None)
    p_fs.add_argument("--aerodatabox-cost", type=float, default=None)
    p_fs.add_argument("--reset", action="store_true", default=False, help="Reset runtime settings to .env defaults")
    p_fs.set_defaults(func=cmd_flight_settings)

    p_fu = sub.add_parser("flight-usage", help="Show FlightAware & AeroDataBox usage, limits, and estimated costs")
    p_fu.add_argument("--date", default=None, help="UTC date YYYY-MM-DD (default: today)")
    p_fu.add_argument("--month", default=None, help="UTC month YYYY-MM (default: current month)")
    p_fu.add_argument("--recent", type=int, default=10, help="Number of recent call log entries to include")
    p_fu.set_defaults(func=cmd_flight_usage)

    p_ap = sub.add_parser("sync-airports", help="Ingest/update OurAirports CSV into SQLite")
    p_ap.add_argument("--source", default=None, help="CSV URL or local file path (defaults to OurAirports GitHub)")
    p_ap.add_argument("--only-iata", action="store_true", help="Only store airports that have an IATA code")
    p_ap.set_defaults(func=cmd_sync_airports)

    p_eml = sub.add_parser("ingest-eml", help="Ingest a local .eml file through the email pipeline")
    p_eml.add_argument("eml_file", help="Path to raw RFC 822 .eml file")
    p_eml.add_argument("--user-email", default=None)
    p_eml.add_argument("--trip-id", default=None)
    p_eml.add_argument("--allow-duplicate", action="store_true")
    p_eml.set_defaults(func=cmd_ingest_eml)

    p_rep = sub.add_parser("reparse-emails", help="Re-run parsers on saved raw emails")
    p_rep.add_argument("--domain", default=None, help="Filter by sender domain (e.g. delta.com)")
    p_rep.add_argument("--only-flagged", action="store_true", default=False)
    p_rep.set_defaults(func=cmd_reparse_emails)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
