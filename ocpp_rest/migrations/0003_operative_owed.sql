-- Connectors the gateway itself is taking out of service for a moment to
-- release a hung remote start (Inoperative, then Operative). The row is
-- written before Inoperative is sent and removed when the box has taken
-- Operative, so an interruption in between is made good later, also after a
-- restart: the box may keep Inoperative for good.
CREATE TABLE IF NOT EXISTS operative_owed (
    chargepoint_id  TEXT    NOT NULL,
    connector_id    INTEGER NOT NULL,
    created_at      TEXT    NOT NULL,
    PRIMARY KEY (chargepoint_id, connector_id)
);
