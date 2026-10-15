"""All SQL in one place. Rows are plain dicts (psycopg dict_row); the REST
layer serialises them directly, so column names match the API shapes in
ARCHITECTURE §4.4-4.6 where they overlap.
"""
from __future__ import annotations

from datetime import datetime

from psycopg.types.json import Jsonb

from .db import Database
from .util import json_dumps

_UNSET = object()


def _jsonb(value):
    return Jsonb(value, dumps=json_dumps)


class Store:
    def __init__(self, db: Database):
        self.db = db

    # --- charge points ------------------------------------------------------

    async def get_chargepoint(self, cp_id: str) -> dict | None:
        return await self.db.fetchone("SELECT * FROM ocpp.chargepoints WHERE id = %s", (cp_id,))

    async def list_chargepoints(self, claimed: bool | None = None) -> list[dict]:
        if claimed is None:
            return await self.db.fetch("SELECT * FROM ocpp.chargepoints ORDER BY id")
        return await self.db.fetch(
            "SELECT * FROM ocpp.chargepoints WHERE claimed = %s ORDER BY id", (claimed,))

    async def count_unclaimed(self) -> int:
        row = await self.db.fetchone("SELECT count(*) AS n FROM ocpp.chargepoints WHERE NOT claimed")
        return int(row["n"])

    async def upsert_chargepoint(self, cp_id: str, now: datetime, *, name=_UNSET,
                                 allowed=_UNSET, auth_key_hash=_UNSET) -> dict:
        """Insert or update from PUT /chargers/{id}; fields left unset keep
        their stored value. A PUT is the claim (§4.2): claimed is always set."""
        return await self.db.fetchone(
            """
            INSERT INTO ocpp.chargepoints (id, name, allowed, claimed, auth_key_hash, created_at, updated_at)
            VALUES (%(id)s, %(name)s, %(allowed)s, true, %(hash)s, %(now)s, %(now)s)
            ON CONFLICT (id) DO UPDATE SET
              name          = CASE WHEN %(set_name)s    THEN EXCLUDED.name          ELSE ocpp.chargepoints.name END,
              allowed       = CASE WHEN %(set_allowed)s THEN EXCLUDED.allowed       ELSE ocpp.chargepoints.allowed END,
              auth_key_hash = CASE WHEN %(set_hash)s    THEN EXCLUDED.auth_key_hash ELSE ocpp.chargepoints.auth_key_hash END,
              claimed       = true,
              updated_at    = EXCLUDED.updated_at
            RETURNING *
            """,
            {"id": cp_id, "now": now,
             "name": None if name is _UNSET else name, "set_name": name is not _UNSET,
             "allowed": True if allowed is _UNSET else bool(allowed), "set_allowed": allowed is not _UNSET,
             "hash": None if auth_key_hash is _UNSET else auth_key_hash,
             "set_hash": auth_key_hash is not _UNSET})

    async def admit_unknown_chargepoint(self, cp_id: str, remote_address, now: datetime) -> dict:
        """Open admission: the row an unknown box gets when it first connects."""
        return await self.db.fetchone(
            """
            INSERT INTO ocpp.chargepoints (id, allowed, claimed, remote_address, first_seen_at,
                                           last_seen_at, created_at, updated_at)
            VALUES (%s, true, false, %s, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET updated_at = EXCLUDED.updated_at
            RETURNING *
            """,
            (cp_id, remote_address, now, now, now, now))

    async def delete_chargepoint(self, cp_id: str) -> bool:
        await self.db.execute("DELETE FROM ocpp.connectors WHERE chargepoint_id = %s", (cp_id,))
        return await self.db.execute("DELETE FROM ocpp.chargepoints WHERE id = %s", (cp_id,)) > 0

    async def save_chargepoint_boot(self, cp_id: str, boot: dict | None, capabilities: dict | None,
                                    now: datetime) -> None:
        await self.db.execute(
            "UPDATE ocpp.chargepoints SET boot = COALESCE(%s, boot), "
            "capabilities = COALESCE(%s, capabilities), last_seen_at = %s, updated_at = %s WHERE id = %s",
            (None if boot is None else _jsonb(boot),
             None if capabilities is None else _jsonb(capabilities), now, now, cp_id))

    async def mark_connected(self, cp_id: str, remote_address, now: datetime) -> None:
        """On every handshake: where the box came from, and when we first heard
        from it (rows created by PUT have no first_seen_at until they connect)."""
        await self.db.execute(
            "UPDATE ocpp.chargepoints SET remote_address = COALESCE(%s, remote_address), "
            "first_seen_at = COALESCE(first_seen_at, %s), last_seen_at = %s WHERE id = %s",
            (remote_address, now, now, cp_id))

    async def touch_chargepoint(self, cp_id: str, now: datetime) -> None:
        await self.db.execute("UPDATE ocpp.chargepoints SET last_seen_at = %s WHERE id = %s",
                              (now, cp_id))

    # --- connectors (last StatusNotification, survives the connection) -----

    async def save_connector_status(self, cp_id: str, connector_id: int, *, status, error_code,
                                    info, vendor_error_code, now: datetime) -> None:
        await self.db.execute(
            """
            INSERT INTO ocpp.connectors (chargepoint_id, connector_id, status, error_code, info,
                                         vendor_error_code, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (chargepoint_id, connector_id) DO UPDATE SET
              status = EXCLUDED.status, error_code = EXCLUDED.error_code, info = EXCLUDED.info,
              vendor_error_code = EXCLUDED.vendor_error_code, updated_at = EXCLUDED.updated_at
            """,
            (cp_id, connector_id, status, error_code, info, vendor_error_code, now))

    async def list_connectors(self, cp_id: str) -> list[dict]:
        return await self.db.fetch(
            "SELECT * FROM ocpp.connectors WHERE chargepoint_id = %s ORDER BY connector_id", (cp_id,))

    # --- transactions -------------------------------------------------------

    async def allocate_transaction_id(self) -> int:
        row = await self.db.fetchone(
            "UPDATE ocpp.transaction_counter SET next_id = next_id + 1 RETURNING next_id - 1 AS id")
        return int(row["id"])

    async def bump_transaction_id(self, seen: int) -> None:
        """An id a box showed us: make sure we never hand it out."""
        await self.db.execute(
            "UPDATE ocpp.transaction_counter SET next_id = GREATEST(next_id, %s + 1)", (int(seen),))

    async def peek_next_transaction_id(self) -> int:
        row = await self.db.fetchone("SELECT next_id FROM ocpp.transaction_counter")
        return int(row["next_id"])

    async def insert_transaction(self, cp_id: str, tx_id: int, *, connector_id, id_tag,
                                 meter_start_wh, started_at, learned: bool, authorized,
                                 last_meter_wh=None, last_meter_ts=None, now: datetime) -> dict:
        return await self.db.fetchone(
            """
            INSERT INTO ocpp.transactions (chargepoint_id, id, connector_id, id_tag, meter_start_wh,
                                           started_at, learned, authorized, last_meter_wh,
                                           last_meter_ts, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (cp_id, tx_id, connector_id, id_tag, meter_start_wh, started_at, learned, authorized,
             last_meter_wh, last_meter_ts, now))

    async def get_transaction(self, cp_id: str, tx_id: int) -> dict | None:
        return await self.db.fetchone(
            "SELECT * FROM ocpp.transactions WHERE chargepoint_id = %s AND id = %s", (cp_id, tx_id))

    async def find_transactions(self, tx_id: int, cp_id: str | None = None) -> list[dict]:
        if cp_id:
            return await self.db.fetch(
                "SELECT * FROM ocpp.transactions WHERE id = %s AND chargepoint_id = %s", (tx_id, cp_id))
        return await self.db.fetch(
            "SELECT * FROM ocpp.transactions WHERE id = %s ORDER BY created_at DESC", (tx_id,))

    async def active_transaction(self, cp_id: str, connector_id: int) -> dict | None:
        return await self.db.fetchone(
            "SELECT * FROM ocpp.transactions WHERE chargepoint_id = %s AND connector_id = %s "
            "AND stopped_at IS NULL ORDER BY id DESC LIMIT 1", (cp_id, connector_id))

    async def active_transactions(self, cp_id: str | None = None) -> list[dict]:
        if cp_id is None:
            return await self.db.fetch(
                "SELECT * FROM ocpp.transactions WHERE stopped_at IS NULL ORDER BY chargepoint_id, id")
        return await self.db.fetch(
            "SELECT * FROM ocpp.transactions WHERE chargepoint_id = %s AND stopped_at IS NULL ORDER BY id",
            (cp_id,))

    async def list_transactions(self, cp_id: str | None = None, limit: int = 200) -> list[dict]:
        if cp_id is None:
            return await self.db.fetch(
                "SELECT * FROM ocpp.transactions ORDER BY created_at DESC LIMIT %s", (limit,))
        return await self.db.fetch(
            "SELECT * FROM ocpp.transactions WHERE chargepoint_id = %s ORDER BY created_at DESC LIMIT %s",
            (cp_id, limit))

    async def stop_transaction(self, cp_id: str, tx_id: int, *, meter_stop_wh, stopped_at,
                               reason, connector_id=_UNSET) -> dict | None:
        return await self.db.fetchone(
            """
            UPDATE ocpp.transactions
               SET meter_stop_wh = %(stop)s, stopped_at = %(at)s, stop_reason = %(reason)s,
                   connector_id = CASE WHEN %(set_conn)s THEN %(conn)s ELSE connector_id END,
                   last_meter_wh = COALESCE(%(stop)s, last_meter_wh),
                   last_meter_ts = COALESCE(%(at)s, last_meter_ts)
             WHERE chargepoint_id = %(cp)s AND id = %(id)s
            RETURNING *
            """,
            {"stop": meter_stop_wh, "at": stopped_at, "reason": reason, "cp": cp_id, "id": tx_id,
             "set_conn": connector_id is not _UNSET,
             "conn": None if connector_id is _UNSET else connector_id})

    async def update_transaction_meter(self, cp_id: str, tx_id: int, wh, ts) -> None:
        await self.db.execute(
            "UPDATE ocpp.transactions SET last_meter_wh = COALESCE(%s, last_meter_wh), "
            "last_meter_ts = COALESCE(%s, last_meter_ts) WHERE chargepoint_id = %s AND id = %s",
            (wh, ts, cp_id, tx_id))

    # --- desired limits -----------------------------------------------------

    async def get_desired(self, cp_id: str, connector_id: int) -> dict | None:
        return await self.db.fetchone(
            "SELECT * FROM ocpp.desired_limits WHERE chargepoint_id = %s AND connector_id = %s",
            (cp_id, connector_id))

    async def list_desired(self, cp_id: str) -> list[dict]:
        return await self.db.fetch(
            "SELECT * FROM ocpp.desired_limits WHERE chargepoint_id = %s", (cp_id,))

    async def set_desired(self, cp_id: str, connector_id: int, *, amps, phases, ttl_s, expires_at,
                          set_by, reason, now: datetime) -> dict:
        return await self.db.fetchone(
            """
            INSERT INTO ocpp.desired_limits (chargepoint_id, connector_id, amps, phases, ttl_s,
                                             expires_at, set_by, reason, set_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (chargepoint_id, connector_id) DO UPDATE SET
              amps = EXCLUDED.amps, phases = EXCLUDED.phases, ttl_s = EXCLUDED.ttl_s,
              expires_at = EXCLUDED.expires_at, set_by = EXCLUDED.set_by,
              reason = EXCLUDED.reason, set_at = EXCLUDED.set_at
            RETURNING *
            """,
            (cp_id, connector_id, amps, phases, ttl_s, expires_at, set_by, reason, now))

    async def delete_desired(self, cp_id: str, connector_id: int) -> dict | None:
        return await self.db.fetchone(
            "DELETE FROM ocpp.desired_limits WHERE chargepoint_id = %s AND connector_id = %s RETURNING *",
            (cp_id, connector_id))

    async def expired_desired(self, now: datetime) -> list[dict]:
        return await self.db.fetch(
            "SELECT * FROM ocpp.desired_limits WHERE expires_at IS NOT NULL AND expires_at <= %s",
            (now,))

    # --- issued limits ------------------------------------------------------

    async def get_issued(self, cp_id: str, connector_id: int) -> dict | None:
        return await self.db.fetchone(
            "SELECT * FROM ocpp.issued_limits WHERE chargepoint_id = %s AND connector_id = %s",
            (cp_id, connector_id))

    async def list_issued(self, cp_id: str) -> list[dict]:
        return await self.db.fetch(
            "SELECT * FROM ocpp.issued_limits WHERE chargepoint_id = %s", (cp_id,))

    async def set_issued(self, cp_id: str, connector_id: int, *, amps, phases, transaction_id,
                         profile_id, stack_level, sent_at, changed_at, box_status,
                         safety_window_s, reason) -> dict:
        return await self.db.fetchone(
            """
            INSERT INTO ocpp.issued_limits (chargepoint_id, connector_id, amps, phases, transaction_id,
                                            profile_id, stack_level, sent_at, changed_at, box_status,
                                            safety_window_s, reason)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (chargepoint_id, connector_id) DO UPDATE SET
              amps = EXCLUDED.amps, phases = EXCLUDED.phases, transaction_id = EXCLUDED.transaction_id,
              profile_id = EXCLUDED.profile_id, stack_level = EXCLUDED.stack_level,
              sent_at = EXCLUDED.sent_at, changed_at = EXCLUDED.changed_at,
              box_status = EXCLUDED.box_status, safety_window_s = EXCLUDED.safety_window_s,
              reason = EXCLUDED.reason
            RETURNING *
            """,
            (cp_id, connector_id, amps, phases, transaction_id, profile_id, stack_level, sent_at,
             changed_at, box_status, safety_window_s, reason))

    async def delete_issued(self, cp_id: str, connector_id: int) -> None:
        await self.db.execute(
            "DELETE FROM ocpp.issued_limits WHERE chargepoint_id = %s AND connector_id = %s",
            (cp_id, connector_id))

    # --- authorizations -----------------------------------------------------

    async def get_authorization(self, id_tag: str) -> dict | None:
        return await self.db.fetchone("SELECT * FROM ocpp.authorizations WHERE id_tag = %s", (id_tag,))

    async def list_authorizations(self) -> list[dict]:
        return await self.db.fetch("SELECT * FROM ocpp.authorizations ORDER BY id_tag")

    async def upsert_authorization(self, id_tag: str, *, expires_at, chargepoint_ids, parent_id_tag,
                                   note, now: datetime) -> dict:
        return await self.db.fetchone(
            """
            INSERT INTO ocpp.authorizations (id_tag, expires_at, chargepoint_ids, parent_id_tag, note,
                                             created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (id_tag) DO UPDATE SET
              expires_at = EXCLUDED.expires_at, chargepoint_ids = EXCLUDED.chargepoint_ids,
              parent_id_tag = EXCLUDED.parent_id_tag, note = EXCLUDED.note, updated_at = EXCLUDED.updated_at
            RETURNING *
            """,
            (id_tag, expires_at, chargepoint_ids, parent_id_tag, note, now, now))

    async def delete_authorization(self, id_tag: str) -> bool:
        return await self.db.execute("DELETE FROM ocpp.authorizations WHERE id_tag = %s", (id_tag,)) > 0

    # --- events -------------------------------------------------------------

    async def insert_event(self, ts: datetime, cp_id, connector_id, transaction_id, event: str,
                           data: dict) -> int:
        row = await self.db.fetchone(
            "INSERT INTO ocpp.events (ts, chargepoint_id, connector_id, transaction_id, event, data) "
            "VALUES (%s, %s, %s, %s, %s, %s) RETURNING seq",
            (ts, cp_id, connector_id, transaction_id, event, _jsonb(data)))
        return int(row["seq"])

    async def events_since(self, since: int, limit: int, cp_id: str | None = None,
                           event: str | None = None) -> list[dict]:
        sql = "SELECT * FROM ocpp.events WHERE seq > %s"
        params: list = [since]
        if cp_id:
            sql += " AND chargepoint_id = %s"
            params.append(cp_id)
        if event:
            sql += " AND event = %s"
            params.append(event)
        sql += " ORDER BY seq LIMIT %s"
        params.append(limit)
        return await self.db.fetch(sql, params)

    async def latest_seq(self) -> int:
        row = await self.db.fetchone("SELECT COALESCE(MAX(seq), 0) AS seq FROM ocpp.events")
        return int(row["seq"])

    async def get_event(self, seq: int) -> dict | None:
        return await self.db.fetchone("SELECT * FROM ocpp.events WHERE seq = %s", (seq,))

    # --- wire log -----------------------------------------------------------

    async def insert_wire(self, ts: datetime, cp_id: str, direction: str, message: str) -> None:
        await self.db.execute(
            "INSERT INTO ocpp.wire_log (ts, chargepoint_id, direction, message) VALUES (%s, %s, %s, %s)",
            (ts, cp_id, direction, message))

    async def wire(self, cp_id: str | None, since_ts: datetime | None, limit: int) -> list[dict]:
        sql = "SELECT * FROM ocpp.wire_log WHERE true"
        params: list = []
        if cp_id:
            sql += " AND chargepoint_id = %s"
            params.append(cp_id)
        if since_ts:
            sql += " AND ts > %s"
            params.append(since_ts)
        sql += " ORDER BY id LIMIT %s"
        params.append(limit)
        return await self.db.fetch(sql, params)

    async def prune_wire(self, before: datetime) -> int:
        return await self.db.execute("DELETE FROM ocpp.wire_log WHERE ts < %s", (before,))
