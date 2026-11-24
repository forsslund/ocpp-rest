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
ROOT_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT_DIR / "web"

# Readable without the bearer key. The docs page, its assets and the spec
# are static files with nothing secret in them (the spec is the published
# contract), and all of them are GET only.
DOCS_ASSETS = {     # path: (file under web/, content type)
    "/docs/swagger-ui-bundle.js": ("vendor/swagger-ui-bundle.js", "text/javascript; charset=utf-8"),
    "/docs/swagger-ui.css": ("vendor/swagger-ui.css", "text/css; charset=utf-8"),
    "/docs/swagger-initializer.js": ("swagger-initializer.js", "text/javascript; charset=utf-8"),
}
PUBLIC_PATHS = ("/health", "/", "/docs", *DOCS_ASSETS, "/openapi.yaml")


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


def make_app(gw: Gateway, sim=None) -> web.Application:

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

    def static(path: Path, content_type: str):
        """A handler that serves one file from the checkout, so what is
        served is what this version shipped with."""
        async def handler(request):
            if not path.exists():
                raise web.HTTPNotFound()
            return web.FileResponse(path, headers={
                "Content-Type": content_type,
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-cache",        # revalidate: a deploy changes the files
            })
        return handler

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

    async def rotate_auth_key(request):
        return respond(await gw.rotate_auth_key(request.match_info["id"], caller=caller(request)))

    async def admission(request):
        return respond(gw.admission_json())

    async def admission_open(request):
        body = await read_body(request)
        if "for_s" not in body:
            raise GatewayError('body must contain "for_s" (seconds)')
        return respond(await gw.open_admission(body["for_s"], caller=caller(request)))

    async def admission_close(request):
        return respond(await gw.close_admission(caller=caller(request)))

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
    # The contract and a rendering of it (Swagger UI, vendored: no CDN).
    r.add_get("/openapi.yaml", static(ROOT_DIR / "openapi.yaml", "application/yaml; charset=utf-8"))
    r.add_get("/docs", static(WEB_DIR / "docs.html", "text/html; charset=utf-8"))
    for path, (file, content_type) in DOCS_ASSETS.items():
        r.add_get(path, static(WEB_DIR / file, content_type))
    r.add_get("/admission", admission)
    r.add_post("/admission/open", admission_open)
    r.add_post("/admission/close", admission_close)
    r.add_get("/chargers", chargers)
    r.add_get("/chargers/{id}", charger)
    r.add_put("/chargers/{id}", put_charger)
    r.add_delete("/chargers/{id}", delete_charger)
    r.add_post("/chargers/{id}/auth/rotate", rotate_auth_key)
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
    if sim is not None:
        add_sim_routes(app, sim)
    return app


def add_sim_routes(app: web.Application, sim) -> None:
    """The driver's side of `--sim` mode (ocpp_rest/sim.py). Only mounted
    when the gateway runs a scenario; the consumer uses the ordinary API
    for everything else."""

    def box_for(request):
        box = sim.boxes.get(request.match_info["id"])
        if box is None:
            raise GatewayError(f"no simulated box {request.match_info['id']}", 404)
        return box

    def sim_connector(request, box) -> int:
        n = connector_id(request)
        if n not in box.connectors:
            raise GatewayError(f"{box.cfg.cp_id} has no connector {n}")
        return n

    def car_args(body: dict) -> dict:
        out = {}
        if body.get("max_amps") is not None:
            try:
                out["max_amps"] = float(body["max_amps"])
            except (TypeError, ValueError):
                raise GatewayError("max_amps must be a number")
            if out["max_amps"] <= 0:
                raise GatewayError("max_amps must be positive")
        if body.get("phases") is not None:
            if body["phases"] not in (1, 3):
                raise GatewayError("phases must be 1 or 3")
            out["phases"] = body["phases"]
        if "full_after_wh" in body:
            v = body["full_after_wh"]
            if v is not None and (not isinstance(v, (int, float)) or v < 0):
                raise GatewayError("full_after_wh must be a number >= 0 or null")
            out["full_after_wh"] = v
        return out

    async def sim_list(request):
        return respond({"boxes": [b.state() for b in sim.boxes.values()]})

    async def sim_one(request):
        return respond(box_for(request).state())

    async def sim_plug(request):
        box = box_for(request)
        n = sim_connector(request, box)
        body = await read_body(request)
        car = car_args(body)
        if car:
            box.set_car(n, **car)
        return respond(await box.plug(n, body.get("id_tag") or None))

    async def sim_unplug(request):
        box = box_for(request)
        return respond(await box.unplug(sim_connector(request, box)))

    async def sim_car(request):
        box = box_for(request)
        n = sim_connector(request, box)
        return respond(box.set_car(n, **car_args(await read_body(request))))

    async def sim_drop(request):
        box = box_for(request)
        mode = (await read_body(request)).get("mode", "silent")
        if mode not in ("silent", "close"):
            raise GatewayError("mode must be silent or close")
        await box.drop_link(mode)
        return respond({"id": box.cfg.cp_id, "link": box.link})

    async def sim_restore(request):
        box = box_for(request)
        await box.restore_link()
        return respond({"id": box.cfg.cp_id, "link": box.link})

    r = app.router
    r.add_get("/sim", sim_list)
    r.add_get("/sim/{id}", sim_one)
    r.add_post("/sim/{id}/connectors/{n}/plug", sim_plug)
    r.add_post("/sim/{id}/connectors/{n}/unplug", sim_unplug)
    r.add_post("/sim/{id}/connectors/{n}/car", sim_car)
    r.add_post("/sim/{id}/drop-link", sim_drop)
    r.add_post("/sim/{id}/restore-link", sim_restore)
