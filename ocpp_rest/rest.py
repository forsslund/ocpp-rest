"""The REST API (ARCHITECTURE §4.3). aiohttp, same event loop as the OCPP
server. Errors are `{"error": "..."}` with 4xx/5xx; a CALLERROR from the box
is 502 with the box's error text.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from aiohttp import web

from . import __version__
from .auth import bearer_ok
from .gateway import Gateway, GatewayError
from .util import json_dumps, parse_ts

log = logging.getLogger("ocpp-rest.rest")
WEB_DIR = Path(__file__).resolve().parent.parent / "web"

PUBLIC_PATHS = ("/health", "/")


def respond(data, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, dumps=json_dumps)


def json_error(message: str, status: int) -> web.Response:
    return respond({"error": message}, status)


async def read_body(request: web.Request) -> dict:
    text = await request.text()
    if not text.strip():
        return {}
    try:
        body = json.loads(text)
    except json.JSONDecodeError as e:
        raise GatewayError(f"invalid JSON: {e}")
    if not isinstance(body, dict):
        raise GatewayError("JSON body must be an object")
    return body


def connector_id(request: web.Request) -> int:
    try:
        n = int(request.match_info["n"])
    except ValueError:
        raise GatewayError("connector must be an integer")
    if n < 1:
        raise GatewayError("connector 0 is the box itself -- use 1..N")
    return n


def int_query(request: web.Request, name: str, default: int, lo: int | None = None,
              hi: int | None = None) -> int:
    raw = request.query.get(name)
    if raw is None or raw == "":
        return default
    try:
        v = int(raw)
    except ValueError:
        raise GatewayError(f"{name} must be an integer")
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def caller(request: web.Request) -> str:
    return request.headers.get("X-Caller") or "rest"


def make_app(gw: Gateway) -> web.Application:

    @web.middleware
    async def errors(request, handler):
        try:
            return await handler(request)
        except GatewayError as e:
            return json_error(str(e), e.status)
        except web.HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("unhandled error in %s %s", request.method, request.path)
            return json_error(f"{type(e).__name__}: {e}", 500)

    @web.middleware
    async def auth(request, handler):
        if gw.settings.api_key and request.path not in PUBLIC_PATHS:
            if not bearer_ok(request.headers.get("Authorization"), gw.settings.api_key):
                return json_error("unauthorized", 401)
        idem = request.headers.get("Idempotency-Key")
        if idem:
            # Accepted and logged, not enforced in v0.2 (ARCHITECTURE §6.1).
            log.info("%s %s Idempotency-Key=%s", request.method, request.path, idem)
        return await handler(request)

    app = web.Application(middlewares=[errors, auth])

    async def index(request):
        page = WEB_DIR / "index.html"
        if not page.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(page)

    async def health(request):
        db_ok = await gw.store.db.ping()
        return respond({"ok": db_ok, "version": __version__,
                        "chargers_connected": len(gw.connections), "db_ok": db_ok,
                        "started_at": gw.started_at}, 200 if db_ok else 503)

    async def chargers(request):
        claimed = None
        raw = (request.query.get("claimed") or "").strip().lower()
        if raw:
            claimed = raw in ("1", "true", "yes")
        return respond({"chargers": await gw.chargers_snapshot(claimed)})

    async def charger(request):
        return respond(await gw.one_charger_snapshot(request.match_info["id"]))

    async def put_charger(request):
        body = await read_body(request)
        return respond(await gw.put_chargepoint(request.match_info["id"], body))

    async def delete_charger(request):
        await gw.delete_chargepoint(request.match_info["id"])
        return respond({"deleted": request.match_info["id"]})

    async def start(request):
        body = await read_body(request)
        r = await gw.remote_start(request.match_info["id"], connector_id(request),
                                  id_tag=body.get("id_tag") or "OCPP-REST",
                                  amps=body.get("amps"), phases=body.get("phases"),
                                  ttl_s=body.get("ttl_s"), caller=caller(request))
        return respond(r)

    async def stop(request):
        return respond(await gw.remote_stop(request.match_info["id"], connector_id(request),
                                            caller=caller(request)))

    async def limit(request):
        body = await read_body(request)
        if "amps" not in body:
            raise GatewayError('body must contain "amps"')
        r = await gw.set_limit(request.match_info["id"], connector_id(request), body["amps"],
                               body.get("phases", gw.settings.default_phases), ttl_s=body.get("ttl_s"),
                               reason=body.get("reason"), set_by=body.get("set_by") or caller(request))
        return respond(r)

    async def clear_limit(request):
        return respond(await gw.clear_limit(request.match_info["id"], connector_id(request)))

    async def unlock(request):
        return respond(await gw.unlock(request.match_info["id"], connector_id(request),
                                       caller=caller(request)))

    async def raw(request):
        body = await read_body(request)
        r = await gw.raw(request.match_info["id"], request.match_info["action"], body,
                         caller=caller(request))
        return respond({"result": r})

    async def transactions(request):
        cp_id = request.query.get("chargepoint_id") or None
        active = (request.query.get("active") or "").lower() in ("1", "true", "yes")
        if active:
            rows = await gw.store.active_transactions(cp_id)
        else:
            rows = await gw.store.list_transactions(cp_id, int_query(request, "limit", 200, 1, 5000))
        return respond({"transactions": rows})

    async def transaction(request):
        try:
            tx_id = int(request.match_info["tx_id"])
        except ValueError:
            raise GatewayError("transaction id must be an integer")
        rows = await gw.store.find_transactions(tx_id, request.query.get("chargepoint_id") or None)
        if not rows:
            raise GatewayError(f"unknown transaction {tx_id}", 404)
        out = dict(rows[0])
        if len(rows) > 1:
            # Only possible for ids learned from boxes (ours are globally unique).
            out["also_on"] = [r["chargepoint_id"] for r in rows[1:]]
        return respond(out)

    async def put_authorization(request):
        body = await read_body(request)
        return respond(await gw.put_authorization(request.match_info["id_tag"], body))

    async def delete_authorization(request):
        if not await gw.store.delete_authorization(request.match_info["id_tag"]):
            raise GatewayError("unknown id_tag", 404)
        return respond({"deleted": request.match_info["id_tag"]})

    async def authorizations(request):
        return respond({"authorizations": await gw.store.list_authorizations()})

    async def events(request):
        since = int_query(request, "since", 0, 0)
        limit = int_query(request, "limit", 500, 1, 5000)
        rows = await gw.store.events_since(since, limit, request.query.get("chargepoint_id") or None,
                                           request.query.get("event") or None)
        return respond({"events": rows, "latest_seq": await gw.store.latest_seq()})

    async def event(request):
        try:
            seq = int(request.match_info["seq"])
        except ValueError:
            raise GatewayError("seq must be an integer")
        row = await gw.store.get_event(seq)
        if row is None:
            raise GatewayError(f"no event {seq}", 404)
        return respond(row)

    async def wire(request):
        since_ts = None
        if request.query.get("since_ts"):
            # An unencoded "+00:00" arrives as " 00:00"; be kind to curl users.
            since_ts = parse_ts(request.query["since_ts"].strip().replace(" ", "+"))
            if since_ts is None:
                raise GatewayError("since_ts must be ISO 8601")
        rows = await asyncio.to_thread(gw.wire.read, request.query.get("chargepoint_id") or None,
                                       since_ts, int_query(request, "limit", 500, 1, 5000))
        return respond({"wire": rows})

    r = app.router
    r.add_get("/", index)
    r.add_get("/health", health)
    r.add_get("/chargers", chargers)
    r.add_get("/chargers/{id}", charger)
    r.add_put("/chargers/{id}", put_charger)
    r.add_delete("/chargers/{id}", delete_charger)
    r.add_post("/chargers/{id}/connectors/{n}/start", start)
    r.add_post("/chargers/{id}/connectors/{n}/stop", stop)
    r.add_put("/chargers/{id}/connectors/{n}/limit", limit)
    r.add_delete("/chargers/{id}/connectors/{n}/limit", clear_limit)
    r.add_post("/chargers/{id}/connectors/{n}/unlock", unlock)
    r.add_post("/chargers/{id}/ocpp/{action}", raw)
    r.add_get("/transactions", transactions)
    r.add_get("/transactions/{tx_id}", transaction)
    r.add_put("/authorizations/{id_tag}", put_authorization)
    r.add_delete("/authorizations/{id_tag}", delete_authorization)
    r.add_get("/authorizations", authorizations)
    r.add_get("/events", events)
    r.add_get("/events/{seq}", event)
    r.add_get("/wire", wire)
    return app
