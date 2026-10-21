-- A key the gateway has given the box (POST /chargers/{id}/auth/rotate) and
-- the box has not yet used. Admission accepts it besides auth_key_hash; the
-- first handshake that uses it makes it the key. Not used within
-- AUTH_KEY_CONFIRM_S: both are dropped and the box is admitted on its id.
ALTER TABLE chargepoints ADD COLUMN auth_key_pending_hash TEXT;
ALTER TABLE chargepoints ADD COLUMN auth_key_pending_at TEXT;
