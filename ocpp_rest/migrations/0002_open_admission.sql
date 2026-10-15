-- Open admission + claiming (ARCHITECTURE §4.2, rewritten 2026-09-01).
-- Field experience: the first question is always "has my box even tried to
-- connect?", so unknown boxes are admitted and observed, and claimed later.

-- Rows that exist before this migration were created by PUT /chargers/{id},
-- i.e. somebody configured them on purpose: they count as claimed. Adding the
-- column with DEFAULT true backfills them; new rows then default to false.
ALTER TABLE ocpp.chargepoints ADD COLUMN IF NOT EXISTS claimed boolean NOT NULL DEFAULT true;
ALTER TABLE ocpp.chargepoints ALTER COLUMN claimed SET DEFAULT false;

-- Last known peer address and the moment we first heard from the box, so a
-- consumer can show "first seen 12:03 from 130.195.x.x" for an offline box.
ALTER TABLE ocpp.chargepoints ADD COLUMN IF NOT EXISTS remote_address text;
ALTER TABLE ocpp.chargepoints ADD COLUMN IF NOT EXISTS first_seen_at timestamptz;

-- Last StatusNotification per connector (0 = the box itself), so
-- GET /chargers/{id} can list the connectors of a box that is offline.
CREATE TABLE IF NOT EXISTS ocpp.connectors (
    chargepoint_id     text        NOT NULL,
    connector_id       integer     NOT NULL,
    status             text,
    error_code         text,
    info               text,
    vendor_error_code  text,
    updated_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (chargepoint_id, connector_id)
);
