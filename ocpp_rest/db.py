"""Postgres access: a psycopg async pool and the migration runner.

Plain SQL files in `migrations/000N_name.sql`, applied in order, each exactly
once, recorded in `ocpp.schema_version`. No ORM. Every table is qualified
`ocpp.` in the SQL *and* the connection sets `search_path=ocpp,public`.
"""
from __future__ import annotations

import logging
from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

log = logging.getLogger("ocpp-rest.db")

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


class Database:
    def __init__(self, url: str, max_size: int = 8):
        self.url = url
        self.pool = AsyncConnectionPool(
            url, min_size=1, max_size=max_size, open=False, timeout=15,
            kwargs={"row_factory": dict_row, "autocommit": True,
                    "options": "-c search_path=ocpp,public -c TimeZone=UTC"},
        )

    async def open(self) -> None:
        await self.pool.open(wait=True)

    async def close(self) -> None:
        await self.pool.close()

    async def execute(self, sql: str, params=None) -> int:
        async with self.pool.connection() as conn:
            cur = await conn.execute(sql, params)
            return cur.rowcount

    async def fetch(self, sql: str, params=None) -> list[dict]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(sql, params)
            return await cur.fetchall()

    async def fetchone(self, sql: str, params=None) -> dict | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(sql, params)
            return await cur.fetchone()

    async def ping(self) -> bool:
        try:
            row = await self.fetchone("SELECT 1 AS ok")
            return bool(row and row["ok"] == 1)
        except Exception as e:  # noqa: BLE001 -- health check must never raise
            log.warning("database ping failed: %s", e)
            return False

    async def migrate(self) -> list[str]:
        """Apply pending migration files. Safe to run concurrently (advisory lock)."""
        applied_now: list[str] = []
        async with self.pool.connection() as conn:
            await conn.execute("CREATE SCHEMA IF NOT EXISTS ocpp")
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS ocpp.schema_version ("
                " version integer PRIMARY KEY, name text NOT NULL,"
                " applied_at timestamptz NOT NULL DEFAULT now())")
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext('ocpp.schema_version'))")
                cur = await conn.execute("SELECT version FROM ocpp.schema_version")
                done = {r["version"] for r in await cur.fetchall()}
                for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
                    version = int(path.name.split("_", 1)[0])
                    if version in done:
                        continue
                    log.info("applying migration %s", path.name)
                    await conn.execute(path.read_text())
                    await conn.execute(
                        "INSERT INTO ocpp.schema_version (version, name) VALUES (%s, %s)",
                        (version, path.stem))
                    applied_now.append(path.stem)
        return applied_now
