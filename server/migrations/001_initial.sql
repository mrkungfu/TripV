-- Initial SQLite schema for tripv server (no ORM, raw sqlite3)

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    inbound_token TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_tokens (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL DEFAULT '',
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    expires_at TEXT,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_api_tokens_user ON api_tokens(user_id);

CREATE TABLE IF NOT EXISTS trips (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    slug TEXT,
    title TEXT NOT NULL,
    start_date TEXT,
    end_date TEXT,
    calendar_offset INTEGER,
    focus_json TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}',
    version INTEGER NOT NULL DEFAULT 1,
    etag TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_trips_owner ON trips(owner_id, updated_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_trips_owner_slug
    ON trips(owner_id, slug) WHERE slug IS NOT NULL AND deleted_at IS NULL;

-- ============================================================
-- Core normalized trip entities (places, legs, stays, events)
-- ============================================================

-- Places referenced by legs, stays, events, and stops (maps to UI `places[place_key]`).
CREATE TABLE IF NOT EXISTS trip_places (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    place_key TEXT NOT NULL,
    name TEXT NOT NULL,
    region TEXT NOT NULL DEFAULT '',
    country_code TEXT NOT NULL DEFAULT '',
    lat REAL NOT NULL DEFAULT 0.0,
    lon REAL NOT NULL DEFAULT 0.0,
    utc_offset INTEGER NOT NULL DEFAULT 0,
    color TEXT,
    label_json TEXT,
    google_place_id TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (trip_id, place_key)
);
CREATE INDEX IF NOT EXISTS idx_trip_places_trip ON trip_places(trip_id, sort_order);

-- City-level trip skeleton so trips can be planned before any bookings exist.
CREATE TABLE IF NOT EXISTS trip_stops (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    place_key TEXT NOT NULL,
    name TEXT NOT NULL,
    region TEXT NOT NULL DEFAULT '',
    country_code TEXT NOT NULL DEFAULT '',
    lat REAL,
    lon REAL,
    utc_offset INTEGER,
    arrive_at TEXT,
    depart_at TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'manual',
    locked INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_trip_stops_trip ON trip_stops(trip_id, sort_order);

-- All inbound forwarded emails are preserved for quick reference and future parser development.
CREATE TABLE IF NOT EXISTS inbound_emails (
    id TEXT PRIMARY KEY,
    user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
    trip_id TEXT REFERENCES trips(id) ON DELETE SET NULL,
    message_id TEXT,
    sha256 TEXT NOT NULL,
    from_addr TEXT NOT NULL DEFAULT '',
    to_addr TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    email_date TEXT,
    sender_domain TEXT NOT NULL DEFAULT '',
    raw_path TEXT NOT NULL,
    headers_json TEXT NOT NULL DEFAULT '{}',
    text_body TEXT NOT NULL DEFAULT '',
    html_body TEXT NOT NULL DEFAULT '',
    parse_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (parse_status IN ('pending', 'parsed', 'failed', 'no_booking')),
    parse_method TEXT NOT NULL DEFAULT '',
    parser_name TEXT NOT NULL DEFAULT '',
    needs_dedicated_parser INTEGER NOT NULL DEFAULT 0,
    confidence REAL,
    extracted_json TEXT,
    error_message TEXT,
    review_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (review_status IN ('pending', 'applied', 'needs_review', 'ignored')),
    received_at TEXT NOT NULL,
    parsed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_inbound_emails_user ON inbound_emails(user_id, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_inbound_emails_flagged
    ON inbound_emails(needs_dedicated_parser, sender_domain, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_inbound_emails_sha ON inbound_emails(user_id, sha256);

-- Transport / travel legs: flights, buses, cars/transfers, trains, ferries, and unbooked gaps.
CREATE TABLE IF NOT EXISTS trip_legs (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    client_id TEXT,
    mode TEXT NOT NULL DEFAULT 'flight'
        CHECK (mode IN ('flight', 'bus', 'car', 'train', 'ferry', 'gap')),
    from_place_key TEXT NOT NULL,
    to_place_key TEXT NOT NULL,
    dep_at TEXT NOT NULL,
    arr_at TEXT NOT NULL,
    orig_dep_at TEXT,
    orig_arr_at TEXT,
    title TEXT NOT NULL DEFAULT '',
    operator TEXT NOT NULL DEFAULT '',
    flight_number TEXT,
    dep_airport TEXT,
    arr_airport TEXT,
    dep_terminal TEXT,
    dep_gate TEXT,
    arr_terminal TEXT,
    arr_gate TEXT,
    baggage_claim TEXT,
    confirmation TEXT NOT NULL DEFAULT '',
    seat TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    dep_addr TEXT NOT NULL DEFAULT '',
    arr_addr TEXT NOT NULL DEFAULT '',
    warn TEXT NOT NULL DEFAULT '',
    details TEXT NOT NULL DEFAULT '',
    source_email_id TEXT REFERENCES inbound_emails(id) ON DELETE SET NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    extra_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    FOREIGN KEY (trip_id, from_place_key) REFERENCES trip_places(trip_id, place_key) ON UPDATE CASCADE,
    FOREIGN KEY (trip_id, to_place_key) REFERENCES trip_places(trip_id, place_key) ON UPDATE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_trip_legs_trip ON trip_legs(trip_id, sort_order);
CREATE INDEX IF NOT EXISTS idx_trip_legs_dep ON trip_legs(trip_id, dep_at);
CREATE INDEX IF NOT EXISTS idx_trip_legs_flight ON trip_legs(mode, flight_number, dep_at);

-- Lodging / stays: hotels, Airbnbs, guesthouses, ryokans, apartments.
CREATE TABLE IF NOT EXISTS trip_stays (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    client_id TEXT,
    place_key TEXT NOT NULL,
    name TEXT NOT NULL,
    check_in_at TEXT NOT NULL,
    check_out_at TEXT NOT NULL,
    address TEXT NOT NULL DEFAULT '',
    lat REAL,
    lon REAL,
    google_place_id TEXT,
    phone TEXT NOT NULL DEFAULT '',
    confirmation TEXT NOT NULL DEFAULT '',
    pin_code TEXT NOT NULL DEFAULT '',
    warn TEXT NOT NULL DEFAULT '',
    details TEXT NOT NULL DEFAULT '',
    source_email_id TEXT REFERENCES inbound_emails(id) ON DELETE SET NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    extra_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    FOREIGN KEY (trip_id, place_key) REFERENCES trip_places(trip_id, place_key) ON UPDATE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_trip_stays_trip ON trip_stays(trip_id, sort_order);
CREATE INDEX IF NOT EXISTS idx_trip_stays_dates ON trip_stays(trip_id, check_in_at, check_out_at);

-- Activities, tours, tickets, dining reservations, notes, and gapnotes.
CREATE TABLE IF NOT EXISTS trip_events (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    client_id TEXT,
    kind TEXT NOT NULL DEFAULT 'activity'
        CHECK (kind IN ('activity', 'note', 'gapnote')),
    place_key TEXT NOT NULL,
    title TEXT NOT NULL,
    start_at TEXT NOT NULL,
    end_at TEXT,
    utc_offset INTEGER,
    address TEXT NOT NULL DEFAULT '',
    lat REAL,
    lon REAL,
    google_place_id TEXT,
    phone TEXT NOT NULL DEFAULT '',
    confirmation TEXT NOT NULL DEFAULT '',
    warn TEXT NOT NULL DEFAULT '',
    details TEXT NOT NULL DEFAULT '',
    source_email_id TEXT REFERENCES inbound_emails(id) ON DELETE SET NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    extra_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT,
    FOREIGN KEY (trip_id, place_key) REFERENCES trip_places(trip_id, place_key) ON UPDATE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_trip_events_trip ON trip_events(trip_id, sort_order);
CREATE INDEX IF NOT EXISTS idx_trip_events_start ON trip_events(trip_id, start_at);

-- ============================================================
-- Sharing, reconciliation proposals, attachments, journals, saved places
-- ============================================================

CREATE TABLE IF NOT EXISTS trip_shares (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    shared_with_user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
    share_token TEXT UNIQUE,
    role TEXT NOT NULL DEFAULT 'viewer' CHECK (role IN ('viewer', 'editor')),
    redact_private INTEGER NOT NULL DEFAULT 0,
    label TEXT NOT NULL DEFAULT '',
    expires_at TEXT,
    created_by TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_trip_shares_trip ON trip_shares(trip_id);
CREATE INDEX IF NOT EXISTS idx_trip_shares_user ON trip_shares(shared_with_user_id);

-- Reconciliation alerts and proposed trip updates (e.g. bookings crossing city stop dates).
CREATE TABLE IF NOT EXISTS trip_proposals (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    email_id TEXT REFERENCES inbound_emails(id) ON DELETE SET NULL,
    proposal_type TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'info' CHECK (severity IN ('info', 'warning', 'conflict')),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'dismissed', 'auto_applied')),
    summary TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolved_by TEXT REFERENCES users(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_trip_proposals_trip ON trip_proposals(trip_id, status, created_at DESC);

-- Email attachments, boarding passes, QR/barcodes, and photos for legs/stays/events/journals/saved places.
CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
    trip_id TEXT REFERENCES trips(id) ON DELETE SET NULL,
    email_id TEXT REFERENCES inbound_emails(id) ON DELETE SET NULL,
    entity_type TEXT,
    entity_id TEXT,
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'file',
    barcode_format TEXT,
    barcode_payload TEXT,
    caption TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_attachments_trip ON attachments(trip_id);
CREATE INDEX IF NOT EXISTS idx_attachments_email ON attachments(email_id);
CREATE INDEX IF NOT EXISTS idx_attachments_entity ON attachments(entity_type, entity_id);

-- Daily trip journals stored as Markdown.
CREATE TABLE IF NOT EXISTS journal_entries (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    author_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    entry_date TEXT NOT NULL,
    place_key TEXT,
    title TEXT NOT NULL DEFAULT '',
    body_md TEXT NOT NULL DEFAULT '',
    mood TEXT,
    tags_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_journal_unique_day
    ON journal_entries(trip_id, entry_date) WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_journal_trip_date ON journal_entries(trip_id, entry_date);

-- Saved places (restaurants, sights, cafes, memorable spots) with Markdown notes & linked photos.
CREATE TABLE IF NOT EXISTS saved_places (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    trip_id TEXT REFERENCES trips(id) ON DELETE SET NULL,
    place_key TEXT,
    name TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'sight',
    address TEXT NOT NULL DEFAULT '',
    lat REAL,
    lon REAL,
    google_place_id TEXT,
    url TEXT NOT NULL DEFAULT '',
    phone TEXT NOT NULL DEFAULT '',
    rating REAL,
    visited INTEGER NOT NULL DEFAULT 0,
    visited_at TEXT,
    notes_md TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_saved_places_user ON saved_places(user_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_saved_places_trip ON saved_places(trip_id, place_key);

-- ============================================================
-- Reference & external provider cache tables
-- ============================================================

-- OurAirports catalog ingested from CSV (updatable via cron / CLI).
CREATE TABLE IF NOT EXISTS airports (
    ident TEXT PRIMARY KEY,
    iata_code TEXT,
    icao_code TEXT,
    gps_code TEXT,
    local_code TEXT,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    latitude_deg REAL,
    longitude_deg REAL,
    elevation_ft INTEGER,
    continent TEXT,
    iso_country TEXT,
    iso_region TEXT,
    municipality TEXT,
    scheduled_service TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_airports_iata ON airports(iata_code);
CREATE INDEX IF NOT EXISTS idx_airports_icao ON airports(icao_code);
CREATE INDEX IF NOT EXISTS idx_airports_municipality ON airports(municipality);

-- Cached flight status from FlightAware AeroAPI (and future adsb.lol enrichment).
CREATE TABLE IF NOT EXISTS flight_tracking (
    id TEXT PRIMARY KEY,
    trip_id TEXT REFERENCES trips(id) ON DELETE CASCADE,
    leg_id TEXT REFERENCES trip_legs(id) ON DELETE SET NULL,
    flight_ident TEXT NOT NULL,
    flight_date TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'flightaware',
    provider_flight_id TEXT,
    origin_iata TEXT,
    destination_iata TEXT,
    status TEXT,
    scheduled_out TEXT,
    estimated_out TEXT,
    actual_out TEXT,
    scheduled_in TEXT,
    estimated_in TEXT,
    actual_in TEXT,
    terminal_origin TEXT,
    gate_origin TEXT,
    terminal_destination TEXT,
    gate_destination TEXT,
    baggage_claim TEXT,
    aircraft_type TEXT,
    registration TEXT,
    departure_delay_sec INTEGER,
    arrival_delay_sec INTEGER,
    cancelled INTEGER NOT NULL DEFAULT 0,
    diverted INTEGER NOT NULL DEFAULT 0,
    raw_json TEXT,
    last_checked_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_flight_tracking_key
    ON flight_tracking(flight_ident, flight_date, provider);
CREATE INDEX IF NOT EXISTS idx_flight_tracking_trip ON flight_tracking(trip_id, leg_id);

-- Local cache for Google Geocoding / Places / Time Zone responses.
CREATE TABLE IF NOT EXISTS geocode_cache (
    cache_key TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    query TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT
);
