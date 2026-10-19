"""The SQLite store on its own: type round-trips, the event sequence, and
what survives a restart."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from ocpp_rest.db import Database
from ocpp_rest.store import Store

from .conftest import make_settings

T0 = datetime(2026, 10, 19, 12, 0, 0, tzinfo=timezone.utc)


async def open_store(path: str) -> Store:
    db = Database(path)
    await db.open()
    await db.migrate()
    return Store(db)


async def test_types_round_trip():
    store = await open_store(make_settings().database_path)
    try:
        row = await store.upsert_chargepoint("SIM-1", T0, name="one", allowed=True)
        assert row["claimed"] is True and row["allowed"] is True and row["created_at"] == T0
        await store.save_chargepoint_boot("SIM-1", {"charge_point_model": "AURA"}, {"NumberOfConnectors": "2"}, T0)
        row = await store.get_chargepoint("SIM-1")
        assert row["boot"] == {"charge_point_model": "AURA"} and row["capabilities"]["NumberOfConnectors"] == "2"
        # COALESCE keeps what was there when a later write has no boot
        await store.save_chargepoint_boot("SIM-1", None, {"NumberOfConnectors": "1"}, T0)
        assert (await store.get_chargepoint("SIM-1"))["boot"] == {"charge_point_model": "AURA"}

        a = await store.upsert_authorization("TAG", expires_at=T0, chargepoint_ids=["SIM-1"],
                                             parent_id_tag=None, note=None, now=T0)
        assert a["chargepoint_ids"] == ["SIM-1"] and a["expires_at"] == T0
        a = await store.upsert_authorization("TAG", expires_at=None, chargepoint_ids=None,
                                             parent_id_tag=None, note=None, now=T0)
        assert a["chargepoint_ids"] is None

        # timestamps compare as text in SQL: expiry works across sub-second values
        await store.set_desired("SIM-1", 1, amps=16.0, phases=3, ttl_s=1, expires_at=T0 + timedelta(microseconds=1),
                                set_by="t", reason=None, now=T0)
        assert await store.expired_desired(T0) == []
        assert [d["connector_id"] for d in await store.expired_desired(T0 + timedelta(seconds=1))] == [1]

        tx = await store.insert_transaction("SIM-1", 1, connector_id=1, id_tag="T", meter_start_wh=10,
                                            started_at=T0, learned=False, authorized=True, now=T0)
        assert tx["learned"] is False and tx["authorized"] is True and tx["started_at"] == T0
        # a non-UTC timestamp is stored as UTC
        local = datetime(2026, 10, 19, 14, 0, 0, tzinfo=timezone(timedelta(hours=2)))
        tx = await store.stop_transaction("SIM-1", 1, meter_stop_wh=20, stopped_at=local, reason="Local")
        assert tx["stopped_at"] == T0 and tx["stopped_at"].utcoffset() == timedelta(0)
        assert tx["connector_id"] == 1
    finally:
        await store.db.close()


async def test_event_sequence_is_gap_free_and_survives_restart():
    path = make_settings().database_path
    store = await open_store(path)
    try:
        rows = await store.db.fetch("PRAGMA journal_mode")
        assert rows[0]["journal_mode"] == "wal"
        # concurrent emitters still get one contiguous, ordered sequence
        seqs = await asyncio.gather(*[
            store.insert_event(T0, "SIM-1", None, None, "connected", {"remote_address": str(i)})
            for i in range(50)])
        assert sorted(seqs) == list(range(1, 51))
        events = await store.events_since(0, 5000)
        assert [e["seq"] for e in events] == list(range(1, 51))
        assert events[0]["ts"] == T0 and isinstance(events[0]["data"], dict)
        assert await store.allocate_transaction_id() == 1
        await store.bump_transaction_id(41)
        assert await store.allocate_transaction_id() == 42
    finally:
        await store.db.close()

    store = await open_store(path)          # a restart: same file, migrations already applied
    try:
        assert await store.db.migrate() == []
        assert await store.latest_seq() == 50
        assert await store.insert_event(T0, None, None, None, "error", {"where": "x", "message": "y"}) == 51
        assert await store.allocate_transaction_id() == 43       # never reused
    finally:
        await store.db.close()
