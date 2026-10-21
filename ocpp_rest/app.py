"""The running service: database, gateway, REST server and one OCPP websocket
listener per port, all in one asyncio loop. `Service` is what `main` runs and
what the tests start on random ports.
"""
from __future__ import annotations

import http
import logging
import weakref
from urllib.parse import unquote

from aiohttp import web
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from .chargepoint import ChargePoint
from .config import Settings
from .db import Database
from .gateway import Gateway
from .rest import make_app
from .sim import Sim, load_scenario
from .store import Store

log = logging.getLogger("ocpp-rest")


def cp_id_from_path(path: str) -> str:
    """'/OCPP16/SIM-AURA-6' -> 'SIM-AURA-6'. The box appends its own id to
    the configured endpoint (underlag §3)."""
    p = (path or "").split("?", 1)[0].rstrip("/")
    return unquote(p.rsplit("/", 1)[-1]) if p else ""


def client_address(peer: str | None, headers, trusted: frozenset[str]) -> str | None:
    """The box's address: the peer, or -- behind a trusted proxy -- the last
    address the proxy appended to X-Forwarded-For."""
    if peer in trusted:
        forwarded = [a.strip() for a in (headers.get("X-Forwarded-For") or "").split(",") if a.strip()]
        if forwarded:
            return forwarded[-1]
    return peer


class Service:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.db = Database(settings.database_path)
        self.store = Store(self.db)
        self.gw = Gateway(settings, self.store)
        self.sim = None
        if settings.sim_scenario:
            self.sim = Sim(load_scenario(settings.sim_scenario))
            # All simulated boxes connect from 127.0.0.1; they must not
            # use up the per-address budget for new ids.
            self.gw.rate_limit_exempt = self.sim.ids
        self.runner: web.AppRunner | None = None
        self._untrusted_forwarders: set[str] = set()
        # What admission learnt about a handshake, for the connection it becomes.
        self._admitted: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self.servers = []
        self.rest_port: int | None = None
        self.ocpp_ports: list[int] = []

    # --- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        await self.db.open()
        applied = await self.db.migrate()
        if applied:
            log.info("migrations applied: %s", ", ".join(applied))
        await self.gw.close_lost_window()
        self.runner = web.AppRunner(make_app(self.gw, self.sim), access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, self.settings.rest_host, self.settings.rest_port)
        await site.start()
        self.rest_port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001 -- port 0 in tests
        for port in self.settings.ocpp_ports:
            server = await serve(
                self._on_connect, self.settings.ocpp_host, port,
                subprotocols=["ocpp1.6"],
                ping_interval=None,          # OCPP has its own heartbeat; ws pings upset some boxes
                process_request=self._process_request,
                max_size=2 ** 20,
            )
            self.servers.append(server)
            actual = server.sockets[0].getsockname()[1]
            self.ocpp_ports.append(actual)
            log.info("OCPP listening on ws://%s:%s/OCPP16/<id>", self.settings.ocpp_host, actual)
        log.info("REST on http://%s:%s/", self.settings.rest_host, self.rest_port)
        await self.gw.start_background()
        if self.sim is not None:
            await self.sim.start(self.ocpp_url())

    async def stop(self) -> None:
        if self.sim is not None:
            await self.sim.stop()
        await self.gw.stop_background()
        for server in self.servers:
            server.close(close_connections=True)
        for server in self.servers:
            try:
                await server.wait_closed()
            except Exception:  # noqa: BLE001
                pass
        self.servers.clear()
        if self.runner is not None:
            await self.runner.cleanup()
        await self.db.close()

    @property
    def rest_url(self) -> str:
        host = self.settings.rest_host if self.settings.rest_host != "0.0.0.0" else "127.0.0.1"
        return f"http://{host}:{self.rest_port}"

    def ocpp_url(self, index: int = 0) -> str:
        host = self.settings.ocpp_host if self.settings.ocpp_host != "0.0.0.0" else "127.0.0.1"
        return f"ws://{host}:{self.ocpp_ports[index]}/OCPP16"

    # --- websocket side -----------------------------------------------------

    def _remote(self, connection, request) -> str | None:
        peer = connection.remote_address[0] if connection.remote_address else None
        if (peer not in self.settings.trusted_proxies and request.headers.get("X-Forwarded-For")
                and peer not in self._untrusted_forwarders and len(self._untrusted_forwarders) < 16):
            # Behind a proxy that is not in TRUSTED_PROXIES every box has the
            # proxy's address: the per-address limit counts them as one, and
            # the supersede alarm cannot see two parties alternate.
            self._untrusted_forwarders.add(peer)
            log.warning("ignored X-Forwarded-For from untrusted peer %s (not in TRUSTED_PROXIES)", peer)
        return client_address(peer, request.headers, self.settings.trusted_proxies)

    async def _process_request(self, connection, request):
        # A plain HTTP request is not a charge point: internet scanners probe
        # every public host for /.env, /login, ... Refuse before admission so
        # they create no rows, no events and use none of the per-address budget.
        if (request.headers.get("Upgrade") or "").lower() != "websocket":
            return connection.respond(http.HTTPStatus.UPGRADE_REQUIRED, "websocket upgrade required\n")
        path = request.path
        cp_id = cp_id_from_path(path)
        remote = self._remote(connection, request)
        result: dict = {}
        try:
            decision = await self.gw.admit(cp_id, remote, path, request.headers.get("Authorization"), result)
        except Exception:  # noqa: BLE001
            log.exception("admission check failed for %s", cp_id)
            decision = (500, "internal error")
        if decision is None:
            self._admitted[connection] = result
            return None
        status, text = decision
        response = connection.respond(http.HTTPStatus(status), text + "\n")
        if status == 401:
            response.headers["WWW-Authenticate"] = 'Basic realm="ocpp-rest", charset="UTF-8"'
        return response

    async def _on_connect(self, connection) -> None:
        cp_id = cp_id_from_path(connection.request.path)
        remote = self._remote(connection, connection.request)
        log.info("=== %s connected (path=%s, from %s)", cp_id, connection.request.path, remote or "?")
        cp = ChargePoint(cp_id, connection, self.gw)
        cp.remote_address = remote
        cp.key_ok = bool(self._admitted.pop(connection, {}).get("key_ok"))
        await self.gw.register(cp)
        self.gw.spawn(cp.ensure_capabilities(), name=f"ensure_caps:{cp_id}")
        reason = "closed"
        try:
            await cp.start()
        except ConnectionClosed as e:
            reason = str(e)
            log.info("=== %s disconnected (%s)", cp_id, e)
        except Exception as e:  # noqa: BLE001
            reason = f"{type(e).__name__}: {e}"
            log.exception("=== %s: handler crashed", cp_id)
        finally:
            await self.gw.unregister(cp, reason)
