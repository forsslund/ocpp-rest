"""All SQL in one place (SQLite). Rows are plain dicts with Python values
(db.py converts timestamps, booleans and JSON at the boundary); the REST
layer serialises them directly, so column names match the API shapes in
openapi.yaml where they overlap.
"""
from __future__ import annotations

from datetime import datetime

from .db import Database

_UNSET = object()


class Store:
    def __init__(self, db: Database):
        self.db = db

    # --- charge points ------------------------------------------------------

    async def get_chargepoint(self, cp_id: str) -> dict | None:
        return await self.db.fetchone("SELECT * FROM chargepoints WHERE id = ?", (cp_id,))

    async def list_chargepoints(self, claimed: bool | None = None) -> list[dict]:
        if claimed is None:
            return await self.db.fetch("SELECT * FROM chargepoints ORDER BY id")
        return await self.db.fetch(
            "SELECT * FROM chargepoints WHERE claimed = ? ORDER BY id", (claimed,))

    async def count_unclaimed(self) -> int:
        row = await self.db.fetchone("SELECT count(*) AS n FROM chargepoints WHERE NOT claimed")
        return int(row["n"])

    async def upsert_chargepoint(self, cp_id: str, now: datetime, *, name=_UNSET,
                                 allowed=_UNSET, auth_key_hash=_UNSET) -> dict:
        """Insert or update from PUT /chargers/{id}; fields left unset keep
        their stored value. A PUT is the claim: claimed is always set.
        Setting auth_key_hash drops a pending key."""
        return await self.db.fetchone(
            """
            INSERT INTO chargepoints (id, name, allowed, claimed, auth_key_hash, created_at, updated_at)
            VALUES (:id, :name, :allowed, 1, :hash, :now, :now)
            ON CONFLICT (id) DO UPDATE SET
              name          = CASE WHEN :set_name    THEN excluded.name          ELSE chargepoints.name END,
              allowed       = CASE WHEN :set_allowed THEN excluded.allowed       ELSE chargepoints.allowed END,
              auth_key_hash = CASE WHEN :set_hash    THEN excluded.auth_key_hash ELSE chargepoints.auth_key_hash END,
              auth_key_pending_hash = CASE WHEN :set_hash THEN NULL ELSE chargepoints.auth_key_pending_hash END,
              auth_key_pending_at   = CASE WHEN :set_hash THEN NULL ELSE chargepoints.auth_key_pending_at END,
              claimed       = 1,
              updated_at    = excluded.updated_at
            RETURNING *
            """,
            {"id": cp_id, "now": now,
             "name": None if name is _UNSET else name, "set_name": name is not _UNSET,
             "allowed": True if allowed is _UNSET else bool(allowed), "set_allowed": allowed is not _UNSET,
             "hash": None if auth_key_hash is _UNSET else auth_key_hash,
             "set_hash": auth_key_hash is not _UNSET})

    # Pending keys. Every write names the pending hash it acts on, so a
    # write meant for one key never touches another; True = a row changed.

    async def set_pending_auth_key(self, cp_id: str, key_hash: str, now: datetime) -> bool:
        """Only when no other key is pending."""
        return await self.db.execute(
            "UPDATE chargepoints SET auth_key_pending_hash = ?, auth_key_pending_at = ?, updated_at = ? "
            "WHERE id = ? AND auth_key_pending_hash IS NULL", (key_hash, now, now, cp_id)) > 0

    async def drop_pending_auth_key(self, cp_id: str, key_hash: str, now: datetime) -> bool:
        return await self.db.execute(
            "UPDATE chargepoints SET auth_key_pending_hash = NULL, auth_key_pending_at = NULL, updated_at = ? "
            "WHERE id = ? AND auth_key_pending_hash = ?", (now, cp_id, key_hash)) > 0

    async def activate_pending_auth_key(self, cp_id: str, key_hash: str, now: datetime) -> bool:
        return await self.db.execute(
            "UPDATE chargepoints SET auth_key_hash = auth_key_pending_hash, auth_key_pending_hash = NULL, "
            "auth_key_pending_at = NULL, updated_at = ? WHERE id = ? AND auth_key_pending_hash = ?",
            (now, cp_id, key_hash)) > 0

    async def release_auth_keys(self, cp_id: str, key_hash: str, now: datetime) -> bool:
        """Drop the pending key and the key in force."""
        return await self.db.execute(
            "UPDATE chargepoints SET auth_key_hash = NULL, auth_key_pending_hash = NULL, "
            "auth_key_pending_at = NULL, updated_at = ? WHERE id = ? AND auth_key_pending_hash = ?",
            (now, cp_id, key_hash)) > 0

    async def stale_pending_auth_keys(self, older_than: datetime) -> list[dict]:
        return await self.db.fetch(
            "SELECT id, auth_key_pending_hash, auth_key_pending_at FROM chargepoints "
            "WHERE auth_key_pending_hash IS NOT NULL AND auth_key_pending_at < ?", (older_than,))

    async def admit_unknown_chargepoint(self, cp_id: str, remote_address, now: datetime) -> dict:
        """Open admission: the row an unknown box gets when it first connects."""
        return await self.db.fetchone(
            """
            INSERT INTO chargepoints (id, allowed, claimed, remote_address, first_seen_at,
                                           last_seen_at, created_at, updated_at)
            VALUES (?, 1, 0, ?, ?, ?, ?, ?)
            ON CONFLICT (id) DO UPDATE SET updated_at = excluded.updated_at
            RETURNING *
            """,
            (cp_id, remote_address, now, now, now, now))

    async def delete_chargepoint(self, cp_id: str) -> bool:
        await self.db.execute("DELETE FROM connectors WHERE chargepoint_id = ?", (cp_id,))
        return await self.db.execute("DELETE FROM chargepoints WHERE id = ?", (cp_id,)) > 0

    async def save_chargepoint_boot(self, cp_id: str, boot: dict | None, capabilities: dict | None,
                                    now: datetime) -> None:
        await self.db.execute(
            "UPDATE chargepoints SET boot = COALESCE(?, boot), "
            "capabilities = COALESCE(?, capabilities), last_seen_at = ?, updated_at = ? WHERE id = ?",
            (None if boot is None else boot,
             None if capabilities is None else capabilities, now, now, cp_id))

    async def mark_connected(self, cp_id: str, remote_address, now: datetime) -> None:
        """On every handshake: where the box came from, and when we first heard
        from it (rows created by PUT have no first_seen_at until they connect)."""
        await self.db.execute(
            "UPDATE chargepoints SET remote_address = COALESCE(?, remote_address), "
            "first_seen_at = COALESCE(first_seen_at, ?), last_seen_at = ? WHERE id = ?",
            (remote_address, now, now, cp_id))

    async def touch_chargepoint(self, cp_id: str, now: datetime) -> None:
        await self.db.execute("UPDATE chargepoints SET last_seen_at = ? WHERE id = ?",
                              (now, cp_id))

    # --- connectors (last StatusNotification, survives the connection) -----

    async def save_connector_status(self, cp_id: str, connector_id: int, *, status, error_code,
                                    info, vendor_error_code, now: datetime) -> None:
        await self.db.execute(
            """
            INSERT INTO connectors (chargepoint_id, connector_id, status, error_code, info,
                                         vendor_error_code, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (chargepoint_id, connector_id) DO UPDATE SET
              status = excluded.status, error_code = excluded.error_code, info = excluded.info,
              vendor_error_code = excluded.vendor_error_code, updated_at = excluded.updated_at
            """,
            (cp_id, connector_id, status, error_code, info, vendor_error_code, now))

    # Connectors set Inoperative by the gateway itself and not yet Operative
    # again (Gateway.tend_connectors). Kept when the charge point is deleted:
    # the box still holds the setting if it comes back.

    async def owe_operative(self, cp_id: str, connector_id: int, now: datetime) -> None:
        await self.db.execute(
            "INSERT OR IGNORE INTO operative_owed (chargepoint_id, connector_id, created_at) "
            "VALUES (?, ?, ?)", (cp_id, connector_id, now))

    async def settle_operative(self, cp_id: str, connector_id: int | None = None) -> None:
        """None = every connector of the box."""
        await self.db.execute(
            "DELETE FROM operative_owed WHERE chargepoint_id = ? AND (? IS NULL OR connector_id = ?)",
            (cp_id, connector_id, connector_id))

    async def list_operative_owed(self, cp_id: str | None = None) -> list[dict]:
        return await self.db.fetch(
            "SELECT * FROM operative_owed WHERE ? IS NULL OR chargepoint_id = ? "
            "ORDER BY chargepoint_id, connector_id", (cp_id, cp_id))

    async def list_connectors(self, cp_id: str) -> list[dict]:
        return await self.db.fetch(
            "SELECT * FROM connectors WHERE chargepoint_id = ? ORDER BY connector_id", (cp_id,))

    # --- transactions -------------------------------------------------------

    async def allocate_transaction_id(self) -> int:
        row = await self.db.fetchone(
            "UPDATE transaction_counter SET next_id = next_id + 1 RETURNING next_id - 1 AS id")
        return int(row["id"])

    async def bump_transaction_id(self, seen: int) -> None:
        """An id a box showed us: make sure we never hand it out."""
        await self.db.execute(
            "UPDATE transaction_counter SET next_id = MAX(next_id, ? + 1)", (int(seen),))

    async def peek_next_transaction_id(self) -> int:
        row = await self.db.fetchone("SELECT next_id FROM transaction_counter")
        return int(row["next_id"])

    async def insert_transaction(self, cp_id: str, tx_id: int, *, connector_id, id_tag,
                                 meter_start_wh, started_at, learned: bool, authorized,
                                 last_meter_wh=None, last_meter_ts=None, now: datetime) -> dict:
        return await self.db.fetchone(
            """
            INSERT INTO transactions (chargepoint_id, id, connector_id, id_tag, meter_start_wh,
                                           started_at, learned, authorized, last_meter_wh,
                                           last_meter_ts, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING *
            """,
            (cp_id, tx_id, connector_id, id_tag, meter_start_wh, started_at, learned, authorized,
             last_meter_wh, last_meter_ts, now))

    async def get_transaction(self, cp_id: str, tx_id: int) -> dict | None:
        return await self.db.fetchone(
            "SELECT * FROM transactions WHERE chargepoint_id = ? AND id = ?", (cp_id, tx_id))

    async def find_transactions(self, tx_id: int, cp_id: str | None = None) -> list[dict]:
        if cp_id:
            return await self.db.fetch(
                "SELECT * FROM transactions WHERE id = ? AND chargepoint_id = ?", (tx_id, cp_id))
        return await self.db.fetch(
            "SELECT * FROM transactions WHERE id = ? ORDER BY created_at DESC", (tx_id,))

    async def active_transaction(self, cp_id: str, connector_id: int) -> dict | None:
        return await self.db.fetchone(
            "SELECT * FROM transactions WHERE chargepoint_id = ? AND connector_id = ? "
            "AND stopped_at IS NULL ORDER BY id DESC LIMIT 1", (cp_id, connector_id))

    async def active_transactions(self, cp_id: str | None = None) -> list[dict]:
        if cp_id is None:
            return await self.db.fetch(
                "SELECT * FROM transactions WHERE stopped_at IS NULL ORDER BY chargepoint_id, id")
        return await self.db.fetch(
            "SELECT * FROM transactions WHERE chargepoint_id = ? AND stopped_at IS NULL ORDER BY id",
            (cp_id,))

    async def list_transactions(self, cp_id: str | None = None, limit: int = 200) -> list[dict]:
        if cp_id is None:
            return await self.db.fetch(
                "SELECT * FROM transactions ORDER BY created_at DESC LIMIT ?", (limit,))
        return await self.db.fetch(
            "SELECT * FROM transactions WHERE chargepoint_id = ? ORDER BY created_at DESC LIMIT ?",
            (cp_id, limit))

    async def stop_transaction(self, cp_id: str, tx_id: int, *, meter_stop_wh, stopped_at,
                               reason, connector_id=_UNSET) -> dict | None:
        return await self.db.fetchone(
            """
            UPDATE transactions
               SET meter_stop_wh = :stop, stopped_at = :at, stop_reason = :reason,
                   connector_id = CASE WHEN :set_conn THEN :conn ELSE connector_id END,
                   last_meter_wh = COALESCE(:stop, last_meter_wh),
                   last_meter_ts = COALESCE(:at, last_meter_ts)
             WHERE chargepoint_id = :cp AND id = :id
            RETURNING *
            """,
            {"stop": meter_stop_wh, "at": stopped_at, "reason": reason, "cp": cp_id, "id": tx_id,
             "set_conn": connector_id is not _UNSET,
             "conn": None if connector_id is _UNSET else connector_id})

    async def update_transaction_meter(self, cp_id: str, tx_id: int, wh, ts) -> None:
        await self.db.execute(
            "UPDATE transactions SET last_meter_wh = COALESCE(?, last_meter_wh), "
            "last_meter_ts = COALESCE(?, last_meter_ts) WHERE chargepoint_id = ? AND id = ?",
            (wh, ts, cp_id, tx_id))

    # --- desired limits -----------------------------------------------------

    async def get_desired(self, cp_id: str, connector_id: int) -> dict | None:
        return await self.db.fetchone(
            "SELECT * FROM desired_limits WHERE chargepoint_id = ? AND connector_id = ?",
            (cp_id, connector_id))

    async def list_desired(self, cp_id: str) -> list[dict]:
        return await self.db.fetch(
            "SELECT * FROM desired_limits WHERE chargepoint_id = ?", (cp_id,))

    async def set_desired(self, cp_id: str, connector_id: int, *, amps, phases, ttl_s, expires_at,
                          set_by, reason, now: datetime) -> dict:
        return await self.db.fetchone(
            """
            INSERT INTO desired_limits (chargepoint_id, connector_id, amps, phases, ttl_s,
                                             expires_at, set_by, reason, set_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (chargepoint_id, connector_id) DO UPDATE SET
              amps = excluded.amps, phases = excluded.phases, ttl_s = excluded.ttl_s,
              expires_at = excluded.expires_at, set_by = excluded.set_by,
              reason = excluded.reason, set_at = excluded.set_at
            RETURNING *
            """,
            (cp_id, connector_id, amps, phases, ttl_s, expires_at, set_by, reason, now))

    async def delete_desired(self, cp_id: str, connector_id: int) -> dict | None:
        return await self.db.fetchone(
            "DELETE FROM desired_limits WHERE chargepoint_id = ? AND connector_id = ? RETURNING *",
            (cp_id, connector_id))

    async def expired_desired(self, now: datetime) -> list[dict]:
        return await self.db.fetch(
            "SELECT * FROM desired_limits WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (now,))

    # --- issued limits ------------------------------------------------------

    async def get_issued(self, cp_id: str, connector_id: int) -> dict | None:
        return await self.db.fetchone(
            "SELECT * FROM issued_limits WHERE chargepoint_id = ? AND connector_id = ?",
            (cp_id, connector_id))

    async def list_issued(self, cp_id: str) -> list[dict]:
        return await self.db.fetch(
            "SELECT * FROM issued_limits WHERE chargepoint_id = ?", (cp_id,))

    async def set_issued(self, cp_id: str, connector_id: int, *, amps, phases, transaction_id,
                         profile_id, stack_level, sent_at, changed_at, box_status,
                         safety_window_s, reason) -> dict:
        return await self.db.fetchone(
            """
            INSERT INTO issued_limits (chargepoint_id, connector_id, amps, phases, transaction_id,
                                            profile_id, stack_level, sent_at, changed_at, box_status,
                                            safety_window_s, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (chargepoint_id, connector_id) DO UPDATE SET
              amps = excluded.amps, phases = excluded.phases, transaction_id = excluded.transaction_id,
              profile_id = excluded.profile_id, stack_level = excluded.stack_level,
              sent_at = excluded.sent_at, changed_at = excluded.changed_at,
              box_status = excluded.box_status, safety_window_s = excluded.safety_window_s,
              reason = excluded.reason
            RETURNING *
            """,
            (cp_id, connector_id, amps, phases, transaction_id, profile_id, stack_level, sent_at,
             changed_at, box_status, safety_window_s, reason))

    async def delete_issued(self, cp_id: str, connector_id: int) -> None:
        await self.db.execute(
            "DELETE FROM issued_limits WHERE chargepoint_id = ? AND connector_id = ?",
            (cp_id, connector_id))

    # --- authorizations -----------------------------------------------------

    async def get_authorization(self, id_tag: str) -> dict | None:
        return await self.db.fetchone("SELECT * FROM authorizations WHERE id_tag = ?", (id_tag,))

    async def list_authorizations(self) -> list[dict]:
        return await self.db.fetch("SELECT * FROM authorizations ORDER BY id_tag")

    async def upsert_authorization(self, id_tag: str, *, expires_at, chargepoint_ids, parent_id_tag,
                                   note, now: datetime) -> dict:
        return await self.db.fetchone(
            """
            INSERT INTO authorizations (id_tag, expires_at, chargepoint_ids, parent_id_tag, note,
                                             created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (id_tag) DO UPDATE SET
              expires_at = excluded.expires_at, chargepoint_ids = excluded.chargepoint_ids,
              parent_id_tag = excluded.parent_id_tag, note = excluded.note, updated_at = excluded.updated_at
            RETURNING *
            """,
            (id_tag, expires_at, chargepoint_ids, parent_id_tag, note, now, now))

    async def delete_authorization(self, id_tag: str) -> bool:
        return await self.db.execute("DELETE FROM authorizations WHERE id_tag = ?", (id_tag,)) > 0

    # --- events -------------------------------------------------------------

    async def insert_event(self, ts: datetime, cp_id, connector_id, transaction_id, event: str,
                           data: dict) -> int:
        row = await self.db.fetchone(
            "INSERT INTO events (ts, chargepoint_id, connector_id, transaction_id, event, data) "
            "VALUES (?, ?, ?, ?, ?, ?) RETURNING seq",
            (ts, cp_id, connector_id, transaction_id, event, data))
        return int(row["seq"])

    async def events_since(self, since: int, limit: int, cp_id: str | None = None,
                           event: str | None = None) -> list[dict]:
        sql = "SELECT * FROM events WHERE seq > ?"
        params: list = [since]
        if cp_id:
            sql += " AND chargepoint_id = ?"
            params.append(cp_id)
        if event:
            sql += " AND event = ?"
            params.append(event)
        sql += " ORDER BY seq LIMIT ?"
        params.append(limit)
        return await self.db.fetch(sql, params)

    async def has_event(self, event: str, cp_id: str, transaction_id: int) -> bool:
        return await self.db.fetchone(
            "SELECT 1 AS found FROM events WHERE event = ? AND chargepoint_id = ? AND transaction_id = ? "
            "LIMIT 1", (event, cp_id, transaction_id)) is not None

    async def latest_seq(self) -> int:
        row = await self.db.fetchone("SELECT COALESCE(MAX(seq), 0) AS seq FROM events")
        return int(row["seq"])

    async def get_event(self, seq: int) -> dict | None:
        return await self.db.fetchone("SELECT * FROM events WHERE seq = ?", (seq,))
