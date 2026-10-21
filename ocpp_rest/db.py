"""SQLite access: one connection, one thread, and the migration runner.

ocpp-rest is one process with one writer (architecture §4.3), so the database
is a single SQLite file in WAL mode. Every statement runs on one dedicated
worker thread, which keeps blocking I/O off the event loop and serialises
all access without locks of our own. WAL lets `sqlite3` on the command line
(or a backup tool such as litestream) read while the gateway writes.

Plain SQL files in `migrations/000N_name.sql`, applied in order, each exactly
once, recorded in `schema_version`. No ORM.

SQLite has no timestamp, boolean or JSON types, so this module converts at
the boundary: parameters (datetime -> ISO text in UTC, bool -> 0/1,
dict/list -> JSON text) and result columns by name (`_DT_COLS`, `_BOOL_COLS`,
`_JSON_COLS`). The store therefore sees the same Python values it got from
Postgres before v0.3.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from .util import json_dumps

log = logging.getLogger("ocpp-rest.db")

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

_DT_COLS = frozenset({
    "ts", "created_at", "updated_at", "last_seen_at", "first_seen_at", "started_at", "stopped_at",
    "last_meter_ts", "expires_at", "set_at", "sent_at", "changed_at", "applied_at",
    "auth_key_pending_at"})
_BOOL_COLS = frozenset({"allowed", "claimed", "learned", "authorized"})
_JSON_COLS = frozenset({"boot", "capabilities", "data", "chargepoint_ids"})


def to_db_time(dt: datetime) -> str:
    """One fixed text form, so timestamps sort and compare as strings."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _param(value):
    if isinstance(value, datetime):
        return to_db_time(value)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (dict, list, tuple)):
        return json_dumps(value)
    return value


def _params(params):
    if params is None:
        return ()
    if isinstance(params, dict):
        return {k: _param(v) for k, v in params.items()}
    return tuple(_param(v) for v in params)


def _column(name: str, value):
    if value is None:
        return None
    if name in _DT_COLS and isinstance(value, str):
        return datetime.fromisoformat(value)
    if name in _BOOL_COLS:
        return bool(value)
    if name in _JSON_COLS and isinstance(value, str):
        return json.loads(value)
    return value


def _row_factory(cursor: sqlite3.Cursor, row: tuple) -> dict:
    return {d[0]: _column(d[0], v) for d, v in zip(cursor.description, row)}


class Database:
    def __init__(self, path: str):
        self.path = path
        self._conn: sqlite3.Connection | None = None
        self._executor: ThreadPoolExecutor | None = None

    # --- lifecycle ----------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        if self.path != ":memory:":
            Path(self.path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: autocommit; every statement is its own
        # transaction unless the SQL says BEGIN (the migration runner does).
        conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=15)
        conn.row_factory = _row_factory
        conn.execute("PRAGMA journal_mode=WAL")
        # FULL, not the usual NORMAL: with NORMAL a power cut can lose the
        # last commits, and a consumer that already read those event seqs
        # would then see the numbers reused for different events -- and skip
        # them, since consumers are idempotent on seq. Same for transaction
        # ids. The write rate (a few rows per OCPP message) makes the extra
        # fsync cheap.
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    async def _run(self, fn, *args):
        if self._executor is None:
            raise RuntimeError("database is not open")
        return await asyncio.get_running_loop().run_in_executor(self._executor, fn, *args)

    async def open(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sqlite")
        self._conn = await self._run(self._connect)

    async def close(self) -> None:
        if self._executor is None:
            return
        if self._conn is not None:
            await self._run(self._conn.close)
            self._conn = None
        self._executor.shutdown(wait=True)
        self._executor = None

    # --- queries ------------------------------------------------------------

    def _execute_sync(self, sql: str, params) -> int:
        return self._conn.execute(sql, _params(params)).rowcount

    def _fetch_sync(self, sql: str, params) -> list[dict]:
        return self._conn.execute(sql, _params(params)).fetchall()

    def _fetchone_sync(self, sql: str, params) -> dict | None:
        cur = self._conn.execute(sql, _params(params))
        row = cur.fetchone()
        # Exhaust the cursor so an INSERT/UPDATE ... RETURNING is complete
        # (and committed) before we return.
        cur.fetchall()
        return row

    async def execute(self, sql: str, params=None) -> int:
        return await self._run(self._execute_sync, sql, params)

    async def fetch(self, sql: str, params=None) -> list[dict]:
        return await self._run(self._fetch_sync, sql, params)

    async def fetchone(self, sql: str, params=None) -> dict | None:
        return await self._run(self._fetchone_sync, sql, params)

    async def ping(self) -> bool:
        try:
            row = await self.fetchone("SELECT 1 AS ok")
            return bool(row and row["ok"] == 1)
        except Exception as e:  # noqa: BLE001 -- health check must never raise
            log.warning("database ping failed: %s", e)
            return False

    # --- migrations ---------------------------------------------------------

    def _migrate_sync(self) -> list[str]:
        conn = self._conn
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version ("
            " version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)")
        done = {r["version"] for r in conn.execute("SELECT version FROM schema_version").fetchall()}
        applied: list[str] = []
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            version = int(path.name.split("_", 1)[0])
            if version in done:
                continue
            log.info("applying migration %s", path.name)
            # One transaction per file. BEGIN IMMEDIATE takes the write lock
            # up front; INSERT OR IGNORE makes a (theoretical) second process
            # racing us harmless, since every statement is IF NOT EXISTS.
            now = to_db_time(datetime.now(timezone.utc))
            try:
                conn.executescript(
                    "BEGIN IMMEDIATE;\n" + path.read_text() + "\n;"
                    f"INSERT OR IGNORE INTO schema_version (version, name, applied_at) "
                    f"VALUES ({version}, '{path.stem}', '{now}');\nCOMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            applied.append(path.stem)
        return applied

    async def migrate(self) -> list[str]:
        """Apply pending migration files."""
        return await self._run(self._migrate_sync)
