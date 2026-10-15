"""Test plumbing.

Tests run against the local `cpms_test` database (override with
OCPP_TEST_DATABASE_URL). The `ocpp` schema is dropped once per session and
recreated by the service's own migration runner; tables are truncated before
every test. Every server binds port 0 -- never the fixed dev ports.
"""
from __future__ import annotations

import asyncio
import inspect
import os
import time

import aiohttp
import psycopg
import pytest

from ocpp_rest.app import Service
from ocpp_rest.config import Settings
from tools.simbox import SimBoxConfig, SimBoxRunner

TEST_DB = os.environ.get("OCPP_TEST_DATABASE_URL", "postgresql:///cpms_test")
TABLES = ("chargepoints", "connectors", "transactions", "desired_limits", "issued_limits",
          "authorizations", "events", "wire_log")


@pytest.fixture(scope="session", autouse=True)
def fresh_schema():
    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS ocpp CASCADE")
    yield


def reset_tables() -> None:
    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        exists = conn.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_schema = 'ocpp' AND table_name = 'events'"
        ).fetchone()
        if exists:
            conn.execute("TRUNCATE " + ", ".join(f"ocpp.{t}" for t in TABLES) + " RESTART IDENTITY")
            conn.execute("UPDATE ocpp.transaction_counter SET next_id = 1")


@pytest.fixture(autouse=True)
def clean_db():
    reset_tables()
    yield


def make_settings(**overrides) -> Settings:
    s = Settings(
        database_url=TEST_DB,
        ocpp_host="127.0.0.1", ocpp_ports=[0],
        rest_host="127.0.0.1", rest_port=0,
        heartbeat_interval_s=1,          # responsive threshold = 2 s
        call_timeout_s=5,
        capabilities_delay_s=0.3,
        expiry_check_interval_s=0.2,
        refresh_interval_s=0,            # refresh loop off unless a test turns it on
    )
    for k, v in overrides.items():
        if not hasattr(s, k):
            raise AttributeError(k)
        setattr(s, k, v)
    s.validate()
    return s


async def wait_for(predicate, timeout: float = 5.0, interval: float = 0.05, msg: str = ""):
    """Poll a sync or async predicate until truthy; return its value."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if inspect.isawaitable(last):
            last = await last
        if last:
            return last
        await asyncio.sleep(interval)
    raise AssertionError(f"timed out after {timeout}s waiting for {msg or getattr(predicate, '__name__', 'condition')}")


class Api:
    def __init__(self, base: str, key: str | None = None):
        self.base = base
        self.key = key
        self.session: aiohttp.ClientSession | None = None

    async def open(self):
        self.session = aiohttp.ClientSession()
        return self

    async def close(self):
        if self.session:
            await self.session.close()

    async def call(self, method: str, path: str, json=None, headers=None, key=...):
        h = dict(headers or {})
        k = self.key if key is ... else key
        if k:
            h["Authorization"] = f"Bearer {k}"
        async with self.session.request(method, self.base + path, json=json, headers=h) as r:
            if r.content_type == "application/json":
                return r.status, await r.json()
            return r.status, await r.text()

    async def get(self, path, **kw):
        return await self.call("GET", path, **kw)

    async def post(self, path, json=None, **kw):
        return await self.call("POST", path, json=json, **kw)

    async def put(self, path, json=None, **kw):
        return await self.call("PUT", path, json=json, **kw)

    async def delete(self, path, **kw):
        return await self.call("DELETE", path, **kw)

    async def events(self, since: int = 0, **query) -> list[dict]:
        q = "&".join(f"{k}={v}" for k, v in query.items())
        st, body = await self.get(f"/events?since={since}&limit=5000" + (f"&{q}" if q else ""))
        assert st == 200, body
        return body["events"]

    async def charger(self, cp_id: str) -> dict:
        st, body = await self.get(f"/chargers/{cp_id}")
        assert st == 200, body
        return body


def charger_pred(api: "Api", cp_id: str, fn):
    """Predicate for wait_for: fetch the charger, apply fn, return the charger when truthy."""
    async def pred():
        ch = await api.charger(cp_id)
        return ch if fn(ch) else None
    pred.__name__ = f"charger {cp_id} condition"
    return pred


def connector(charger: dict, n: int) -> dict:
    for c in charger["connectors"]:
        if c["connector"] == n:
            return c
    raise AssertionError(f"connector {n} not in {charger['connectors']}")


async def wait_event(api: Api, event: str, timeout: float = 5.0, **match) -> dict:
    """Wait for an event of `event` type whose top-level fields (chargepoint_id,
    connector_id, transaction_id) and/or `data` entries match."""
    def matches(e):
        for k, v in match.items():
            if k in ("chargepoint_id", "connector_id", "transaction_id"):
                if e.get(k) != v:
                    return False
            elif e["data"].get(k) != v:
                return False
        return True

    async def find():
        for e in await api.events(event=event):
            if matches(e):
                return e
        return None

    return await wait_for(find, timeout=timeout, msg=f"event {event} {match}")


@pytest.fixture
async def service_factory():
    started: list[Service] = []

    async def factory(**overrides) -> Service:
        svc = Service(make_settings(**overrides))
        await svc.start()
        started.append(svc)
        return svc

    yield factory
    for svc in reversed(started):
        await svc.stop()


@pytest.fixture
async def service(service_factory) -> Service:
    return await service_factory()


@pytest.fixture
async def api(service):
    a = await Api(service.rest_url, service.settings.api_key).open()
    yield a
    await a.close()


@pytest.fixture
async def simbox_factory():
    boxes: list[SimBoxRunner] = []

    async def factory(svc: Service, cp_id: str = "SIM-A", admit: bool = True,
                      server_auth_key: str | None = None, wait: bool = True, **cfg) -> SimBoxRunner:
        if admit:
            body = {"name": cp_id, "allowed": True}
            if server_auth_key:
                body["auth_key"] = server_auth_key
            headers = {"Authorization": f"Bearer {svc.settings.api_key}"} if svc.settings.api_key else {}
            async with aiohttp.ClientSession() as s:
                async with s.put(f"{svc.rest_url}/chargers/{cp_id}", json=body, headers=headers) as r:
                    assert r.status == 200, await r.text()
        c = SimBoxConfig(cp_id=cp_id, url=svc.ocpp_url(), ctl_port=0,
                         meter_interval=cfg.pop("meter_interval", 0.25),
                         reconnect_delay=cfg.pop("reconnect_delay", 0.3),
                         finishing_delay=cfg.pop("finishing_delay", 0.2), **cfg)
        box = await SimBoxRunner(c).start()
        boxes.append(box)
        if wait:
            await wait_for(lambda: box.connected or box.last_handshake_status not in (None, 101),
                           msg=f"{cp_id} handshake")
        return box

    yield factory
    for box in reversed(boxes):
        await box.stop()


@pytest.fixture
async def simbox(service, simbox_factory) -> SimBoxRunner:
    box = await simbox_factory(service)
    assert box.connected
    return box
