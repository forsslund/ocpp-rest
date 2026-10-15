-- ocpp-rest v0.2 initial schema. Owner: ocpp-rest (ARCHITECTURE.md §2).
-- Applied idempotently at startup; recorded in ocpp.schema_version by the runner.

CREATE SCHEMA IF NOT EXISTS ocpp;

-- Admission (§4.2). boot/capabilities/last_seen_at are convenience columns so
-- GET /chargers can describe a box that is not connected right now.
CREATE TABLE IF NOT EXISTS ocpp.chargepoints (
    id             text PRIMARY KEY,
    name           text,
    allowed        boolean     NOT NULL DEFAULT true,
    auth_key_hash  text,
    boot           jsonb,
    capabilities   jsonb,
    last_seen_at   timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);

-- Persistent, monotonically increasing transaction ids (§4.1 guarantee 4).
-- A single-row counter rather than a sequence so that "bump to at least the
-- id a box just showed us" and "allocate the next" are both atomic UPDATEs.
CREATE TABLE IF NOT EXISTS ocpp.transaction_counter (
    singleton  boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    next_id    integer NOT NULL
);
INSERT INTO ocpp.transaction_counter (singleton, next_id) VALUES (true, 1)
    ON CONFLICT DO NOTHING;

-- Transactions (§4.5). connector_id is NULL when a StopTransaction arrives for
-- a transaction we never saw start nor meter (the box knows, we do not).
CREATE TABLE IF NOT EXISTS ocpp.transactions (
    chargepoint_id  text        NOT NULL,
    id              integer     NOT NULL,
    connector_id    integer,
    id_tag          text,
    meter_start_wh  bigint,
    started_at      timestamptz,
    meter_stop_wh   bigint,
    stopped_at      timestamptz,
    stop_reason     text,
    learned         boolean     NOT NULL DEFAULT false,
    authorized      boolean,
    last_meter_wh   bigint,
    last_meter_ts   timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (chargepoint_id, id)
);
CREATE INDEX IF NOT EXISTS transactions_active_idx
    ON ocpp.transactions (chargepoint_id, connector_id) WHERE stopped_at IS NULL;
CREATE INDEX IF NOT EXISTS transactions_id_idx ON ocpp.transactions (id);

-- What each connector *should* run at, with a TTL (§4.1 guarantee 2).
CREATE TABLE IF NOT EXISTS ocpp.desired_limits (
    chargepoint_id  text             NOT NULL,
    connector_id    integer          NOT NULL,
    amps            double precision NOT NULL,
    phases          integer          NOT NULL,
    ttl_s           integer,
    expires_at      timestamptz,
    set_by          text,
    reason          text,
    set_at          timestamptz      NOT NULL DEFAULT now(),
    PRIMARY KEY (chargepoint_id, connector_id)
);

-- What we actually sent the box last (it cannot be asked:
-- GetCompositeSchedule -> NotSupported on Aura).
CREATE TABLE IF NOT EXISTS ocpp.issued_limits (
    chargepoint_id   text             NOT NULL,
    connector_id     integer          NOT NULL,
    amps             double precision NOT NULL,
    phases           integer          NOT NULL,
    transaction_id   integer,
    profile_id       integer,
    stack_level      integer,
    sent_at          timestamptz      NOT NULL,
    changed_at       timestamptz      NOT NULL,
    box_status       text,
    safety_window_s  integer,
    reason           text,
    PRIMARY KEY (chargepoint_id, connector_id)
);

-- Authorizations pushed by core (§4.3). chargepoint_ids NULL = valid everywhere.
CREATE TABLE IF NOT EXISTS ocpp.authorizations (
    id_tag           text PRIMARY KEY,
    expires_at       timestamptz,
    chargepoint_ids  text[],
    parent_id_tag    text,
    note             text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);

-- The primary integration contract (§4.6). Append-only.
CREATE TABLE IF NOT EXISTS ocpp.events (
    seq             bigserial   PRIMARY KEY,
    ts              timestamptz NOT NULL DEFAULT now(),
    chargepoint_id  text,
    connector_id    integer,
    transaction_id  integer,
    event           text        NOT NULL,
    data            jsonb       NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS events_cp_seq_idx ON ocpp.events (chargepoint_id, seq);

-- Raw protocol traffic, both directions, as received/sent (PRD §3.2).
CREATE TABLE IF NOT EXISTS ocpp.wire_log (
    id              bigserial   PRIMARY KEY,
    ts              timestamptz NOT NULL DEFAULT now(),
    chargepoint_id  text        NOT NULL,
    direction       text        NOT NULL CHECK (direction IN ('in', 'out')),
    message         text        NOT NULL
);
CREATE INDEX IF NOT EXISTS wire_log_cp_ts_idx ON ocpp.wire_log (chargepoint_id, ts);
CREATE INDEX IF NOT EXISTS wire_log_ts_idx ON ocpp.wire_log (ts);
