-- Flight provider settings, admin role, and provider usage / cost tracking.

ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0;

-- Persistent runtime settings (overrides .env defaults without restarting the server).
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT REFERENCES users(id) ON DELETE SET NULL
);

-- Per-call audit & quota ledger for external flight status providers (FlightAware, AeroDataBox).
CREATE TABLE IF NOT EXISTS flight_provider_usage (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
    trip_id TEXT REFERENCES trips(id) ON DELETE SET NULL,
    flight_ident TEXT NOT NULL,
    flight_date TEXT NOT NULL,
    outcome TEXT NOT NULL
        CHECK (outcome IN ('success', 'not_found', 'error', 'rate_limited')),
    billable INTEGER NOT NULL DEFAULT 1,
    units INTEGER NOT NULL DEFAULT 1,
    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
    http_status INTEGER,
    override_used INTEGER NOT NULL DEFAULT 0,
    fallback_from TEXT,
    error_message TEXT,
    ratelimit_limit INTEGER,
    ratelimit_remaining INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fpu_provider_created
    ON flight_provider_usage(provider, created_at);
CREATE INDEX IF NOT EXISTS idx_fpu_created
    ON flight_provider_usage(created_at DESC);
