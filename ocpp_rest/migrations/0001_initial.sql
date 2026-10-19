-- ocpp-rest schema, SQLite (architecture §4.3). Fresh start in v0.3: the
-- Postgres-era lab databases are not migrated.
--
-- Conventions, enforced by ocpp_rest/db.py rather than by SQLite:
--   * timestamps are TEXT, ISO 8601 in UTC with microseconds
--     ('2026-08-26T09:09:15.901677+00:00'), so they sort and compare as text;
--   * booleans are INTEGER 0/1;
--   * json columns (boot, capabilities, data, chargepoint_ids) are TEXT holding JSON.
-- The runner wraps this file in one transaction and records it in schema_version.

-- Admission (§4.2). boot/capabilities/last_seen_at are convenience columns so
-- GET /chargers can describe a box that is not connected right now.
-- claimed: false for a box that connected on its own (open admission), true
-- once somebody PUT it. remote_address/first_seen_at: "first seen 12:03 from
-- 130.195.x.x" for an offline box.
CREATE TABLE IF NOT EXISTS chargepoints (
    id             TEXT PRIMARY KEY,
    name           TEXT,
    allowed        INTEGER NOT NULL DEFAULT 1,
    claimed        INTEGER NOT NULL DEFAULT 0,
    auth_key_hash  TEXT,
    boot           TEXT,
    capabilities   TEXT,
    remote_address TEXT,
    first_seen_at  TEXT,
    last_seen_at   TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

-- Last StatusNotification per connector (0 = the box itself), so
-- GET /chargers/{id} can list the connectors of a box that is offline.
CREATE TABLE IF NOT EXISTS connectors (
    chargepoint_id     TEXT    NOT NULL,
    connector_id       INTEGER NOT NULL,
    status             TEXT,
    error_code         TEXT,
    info               TEXT,
    vendor_error_code  TEXT,
    updated_at         TEXT    NOT NULL,
    PRIMARY KEY (chargepoint_id, connector_id)
);

-- Persistent, monotonically increasing transaction ids (§4.1 guarantee 4).
-- A single-row counter so that "bump to at least the id a box just showed
-- us" and "allocate the next" are both one atomic UPDATE.
CREATE TABLE IF NOT EXISTS transaction_counter (
    singleton  INTEGER PRIMARY KEY CHECK (singleton = 1),
    next_id    INTEGER NOT NULL
);
INSERT OR IGNORE INTO transaction_counter (singleton, next_id) VALUES (1, 1);

-- Transactions (§4.5). connector_id is NULL when a StopTransaction arrives for
-- a transaction we never saw start nor meter (the box knows, we do not).
CREATE TABLE IF NOT EXISTS transactions (
    chargepoint_id  TEXT    NOT NULL,
    id              INTEGER NOT NULL,
    connector_id    INTEGER,
    id_tag          TEXT,
    meter_start_wh  INTEGER,
    started_at      TEXT,
    meter_stop_wh   INTEGER,
    stopped_at      TEXT,
    stop_reason     TEXT,
    learned         INTEGER NOT NULL DEFAULT 0,
    authorized      INTEGER,
    last_meter_wh   INTEGER,
    last_meter_ts   TEXT,
    created_at      TEXT    NOT NULL,
    PRIMARY KEY (chargepoint_id, id)
);
CREATE INDEX IF NOT EXISTS transactions_active_idx
    ON transactions (chargepoint_id, connector_id) WHERE stopped_at IS NULL;
CREATE INDEX IF NOT EXISTS transactions_id_idx ON transactions (id);

-- What each connector *should* run at, with a TTL (§4.1 guarantee 2).
CREATE TABLE IF NOT EXISTS desired_limits (
    chargepoint_id  TEXT    NOT NULL,
    connector_id    INTEGER NOT NULL,
    amps            REAL    NOT NULL,
    phases          INTEGER NOT NULL,
    ttl_s           INTEGER,
    expires_at      TEXT,
    set_by          TEXT,
    reason          TEXT,
    set_at          TEXT    NOT NULL,
    PRIMARY KEY (chargepoint_id, connector_id)
);

-- What we actually sent the box last (it cannot be asked:
-- GetCompositeSchedule -> NotSupported on Aura).
CREATE TABLE IF NOT EXISTS issued_limits (
    chargepoint_id   TEXT    NOT NULL,
    connector_id     INTEGER NOT NULL,
    amps             REAL    NOT NULL,
    phases           INTEGER NOT NULL,
    transaction_id   INTEGER,
    profile_id       INTEGER,
    stack_level      INTEGER,
    sent_at          TEXT    NOT NULL,
    changed_at       TEXT    NOT NULL,
    box_status       TEXT,
    safety_window_s  INTEGER,
    reason           TEXT,
    PRIMARY KEY (chargepoint_id, connector_id)
);

-- Authorizations pushed by core (§4.3). chargepoint_ids NULL = valid
-- everywhere, else a JSON list of ids.
CREATE TABLE IF NOT EXISTS authorizations (
    id_tag           TEXT PRIMARY KEY,
    expires_at       TEXT,
    chargepoint_ids  TEXT,
    parent_id_tag    TEXT,
    note             TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

-- The primary integration contract (§4.6). Append-only. AUTOINCREMENT so a
-- seq is never reused, even if rows were ever deleted by hand; with one
-- writer and autocommit inserts the sequence is also gap-free.
CREATE TABLE IF NOT EXISTS events (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              TEXT    NOT NULL,
    chargepoint_id  TEXT,
    connector_id    INTEGER,
    transaction_id  INTEGER,
    event           TEXT    NOT NULL,
    data            TEXT    NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS events_cp_seq_idx ON events (chargepoint_id, seq);
CREATE INDEX IF NOT EXISTS events_event_seq_idx ON events (event, seq);

-- Raw protocol traffic, both directions, as received/sent (PRD §3.2).
CREATE TABLE IF NOT EXISTS wire_log (
    id              INTEGER PRIMARY KEY,
    ts              TEXT NOT NULL,
    chargepoint_id  TEXT NOT NULL,
    direction       TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    message         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS wire_log_cp_ts_idx ON wire_log (chargepoint_id, ts);
CREATE INDEX IF NOT EXISTS wire_log_ts_idx ON wire_log (ts);
