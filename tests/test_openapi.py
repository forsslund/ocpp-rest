"""openapi.yaml against the code: the spec is valid OpenAPI 3.1, it lists
exactly the routes the app registers (the /sim ones marked as sim-only),
exactly the public paths and event types the code has, its examples match
its own schemas, and real responses from an in-process gateway match it.

The README's API and event-log sections stay the contract; this keeps the
machine-readable description of them from drifting away from the code."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from jsonschema import Draft202012Validator
from openapi_spec_validator import validate as validate_openapi

from ocpp_rest import __version__
from ocpp_rest.events import EVENT_FIELDS
from ocpp_rest.rest import PUBLIC_PATHS, make_app

from .conftest import Api, wait_event, wait_for

SPEC_PATH = Path(__file__).resolve().parent.parent / "openapi.yaml"
SPEC = yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))
METHODS = ("get", "put", "post", "delete", "patch", "options", "head", "trace")


def app_routes(sim: bool) -> set[tuple[str, str]]:
    """(METHOD, path) of every route the app registers. make_app touches
    neither the gateway nor the sim until a request comes in."""
    app = make_app(SimpleNamespace(), object() if sim else None)
    return {(r.method, r.resource.canonical) for r in app.router.routes()
            if r.method != "HEAD"}           # aiohttp adds HEAD to every GET


def spec_operations(pred=lambda op: True) -> set[tuple[str, str]]:
    return {(m.upper(), path) for path, item in SPEC["paths"].items()
            for m in METHODS if m in item and pred(item[m])}


def resolve(obj: dict) -> dict:
    while "$ref" in obj:
        node = SPEC
        for part in obj["$ref"].removeprefix("#/").split("/"):
            node = node[part]
        obj = node
    return obj


def validator(schema: dict) -> Draft202012Validator:
    # The schema sits in a document that also holds the components, so the
    # spec's own "#/components/schemas/..." references resolve.
    return Draft202012Validator({**schema, "components": SPEC["components"]})


def assert_valid(schema: dict, instance, where: str) -> None:
    errors = sorted(validator(schema).iter_errors(instance), key=lambda e: list(e.absolute_path))
    assert not errors, f"{where}: " + "; ".join(
        f"{'/'.join(map(str, e.absolute_path))}: {e.message[:300]}" for e in errors[:5])


def response_schema(method: str, path: str, status: int) -> dict:
    responses = SPEC["paths"][path][method.lower()]["responses"]
    assert str(status) in responses, f"{method} {path}: status {status} not in the spec"
    return resolve(responses[str(status)])["content"]["application/json"]["schema"]


# --- the document -----------------------------------------------------------

def test_spec_is_valid_openapi_31():
    assert SPEC["openapi"].startswith("3.1.")
    validate_openapi(SPEC)
    assert SPEC["info"]["version"] == __version__


def test_every_route_is_in_the_spec_and_back():
    routes, ops = app_routes(sim=True), spec_operations()
    assert not routes - ops, f"routes missing from openapi.yaml: {sorted(routes - ops)}"
    assert not ops - routes, f"operations in openapi.yaml that the app lacks: {sorted(ops - routes)}"


def test_sim_routes_are_marked_sim_only():
    sim_only = app_routes(sim=True) - app_routes(sim=False)
    assert sim_only and all(path.startswith("/sim") for _, path in sim_only)
    assert spec_operations(lambda op: op.get("x-sim-only") is True) == sim_only


def test_public_paths_are_the_ones_without_security():
    assert SPEC["security"] == [{"bearerAuth": []}]
    public = spec_operations(lambda op: op.get("security") == [])
    assert {path for _, path in public} == set(PUBLIC_PATHS)
    assert all(method == "GET" for method, _ in public)


def test_event_types_and_fields_match_events_py():
    schemas = SPEC["components"]["schemas"]
    assert set(schemas["EventType"]["enum"]) == set(EVENT_FIELDS)
    event = schemas["Event"]
    assert set(event["discriminator"]["mapping"]) == set(EVENT_FIELDS)
    assert {v["$ref"] for v in event["oneOf"]} == set(event["discriminator"]["mapping"].values())
    for name, ref in event["discriminator"]["mapping"].items():
        variant = resolve({"$ref": ref})
        envelope, own = variant["allOf"]
        assert envelope == {"$ref": "#/components/schemas/EventEnvelope"}
        assert own["properties"]["event"] == {"const": name}
        data = own["properties"]["data"]
        fields = set(EVENT_FIELDS[name])
        assert set(data["required"]) == fields, name
        assert set(data["properties"]) == fields, name


def _examples():
    """(where, schema, example) for every example in the document."""
    for path, item in SPEC["paths"].items():
        for m in METHODS:
            op = item.get(m)
            if op is None:
                continue
            bodies = [("request", op.get("requestBody", {}))]
            bodies += [(status, resolve(r)) for status, r in op["responses"].items()]
            for label, body in bodies:
                for media_type, media in body.get("content", {}).items():
                    if "schema" not in media:
                        continue
                    where = f"{m.upper()} {path} {label} {media_type}"
                    if "example" in media:
                        yield where, media["schema"], media["example"]
                    for key, ex in media.get("examples", {}).items():
                        yield f"{where} [{key}]", media["schema"], ex["value"]
    for name, schema in SPEC["components"]["schemas"].items():
        if "example" in schema:
            yield f"components/schemas/{name}", schema, schema["example"]


def test_examples_match_their_schemas():
    examples = list(_examples())
    assert len(examples) > 30
    for where, schema, example in examples:
        assert_valid(schema, example, where)


# --- real responses ---------------------------------------------------------

class Checked:
    """Api calls whose responses are validated against the spec."""

    def __init__(self, api: Api):
        self.api = api

    async def call(self, method: str, url: str, template: str, body=None, expect: int = 200):
        status, data = await self.api.call(method, url, json=body)
        assert status == expect, (method, url, status, data)
        assert_valid(response_schema(method, template, status), data, f"{method} {url} -> {status}")
        return data


async def test_real_responses_match_the_spec(service, api, simbox_factory):
    box = await simbox_factory(service, cp_id="SIM-OAS")
    c = Checked(api)
    one = "/chargers/{id}/connectors/{n}"
    await c.call("PUT", "/authorizations/LABB", "/authorizations/{id_tag}", {"chargepoint_ids": ["SIM-OAS"]})
    await c.call("POST", "/chargers/SIM-OAS/connectors/1/start", one + "/start",
                 {"id_tag": "LABB", "amps": 16, "phases": 3, "ttl_s": 0})
    start = await wait_event(api, "session_start", chargepoint_id="SIM-OAS")
    tx = start["transaction_id"]
    await wait_event(api, "limit_sent", transaction_id=tx)
    await wait_event(api, "meter_values", transaction_id=tx)
    await c.call("PUT", "/chargers/SIM-OAS/connectors/1/limit", one + "/limit", {"amps": 10, "phases": 1})
    await c.call("PUT", "/chargers/SIM-OAS/connectors/1/limit", one + "/limit", {"amps": 10, "phases": 1})
    await c.call("PUT", "/chargers/SIM-OAS/connectors/2/limit", one + "/limit", {"amps": 0, "ttl_s": 60})
    await c.call("DELETE", "/chargers/SIM-OAS/connectors/1/limit", one + "/limit")
    await c.call("POST", "/chargers/SIM-OAS/ocpp/GetConfiguration", "/chargers/{id}/ocpp/{action}",
                 {"key": ["ChargeProfileMaxStackLevel"]})
    await wait_for(lambda: box.connectors[1].last_currents and max(box.connectors[1].last_currents) > 1,
                   msg="current flowing")
    await c.call("GET", "/chargers", "/chargers")
    await c.call("GET", "/chargers?claimed=false", "/chargers")
    await c.call("GET", "/chargers/SIM-OAS", "/chargers/{id}")
    await c.call("GET", "/transactions?active=true", "/transactions")
    await c.call("GET", f"/transactions/{tx}", "/transactions/{tx_id}")
    await c.call("POST", "/chargers/SIM-OAS/connectors/1/stop", one + "/stop")
    await wait_event(api, "session_end", transaction_id=tx, inferred=False)
    await c.call("POST", "/chargers/SIM-OAS/connectors/1/stop", one + "/stop", expect=409)
    await c.call("POST", "/chargers/SIM-OAS/connectors/1/unlock", one + "/unlock")
    await c.call("POST", "/chargers/SIM-OAS/auth/rotate", "/chargers/{id}/auth/rotate")
    await wait_event(api, "auth_key", chargepoint_id="SIM-OAS", change="active")
    await c.call("PUT", "/chargers/SIM-OAS", "/chargers/{id}", {"name": "OAS", "auth_key": None})
    await c.call("GET", "/transactions", "/transactions")
    await c.call("GET", "/authorizations", "/authorizations")
    await c.call("GET", "/health", "/health")
    await c.call("GET", "/admission", "/admission")
    await c.call("POST", "/admission/close", "/admission/close")
    await c.call("POST", "/admission/open", "/admission/open", {"for_s": 60}, expect=409)
    await c.call("GET", "/wire?limit=50", "/wire")
    await c.call("GET", "/events/1", "/events/{seq}")
    page = await c.call("GET", "/events?since=0&limit=5000", "/events")
    seen = {e["event"] for e in page["events"]}
    assert {"connected", "boot", "status_change", "authorize", "session_start", "meter_values",
            "limit_sent", "session_end", "command", "auth_key", "disconnected"} <= seen, seen
    # Errors.
    await c.call("GET", "/chargers/SIM-NONE", "/chargers/{id}", expect=404)
    await c.call("GET", "/events/99999", "/events/{seq}", expect=404)
    await c.call("PUT", "/chargers/SIM-OAS/connectors/0/limit", one + "/limit", {"amps": 6}, expect=400)
    await c.call("PUT", "/chargers/SIM-OAS/connectors/1/limit", one + "/limit", {"amps": 3}, expect=400)
    await c.call("DELETE", "/authorizations/NOBODY", "/authorizations/{id_tag}", expect=404)
    await c.call("DELETE", "/chargers/SIM-OAS", "/chargers/{id}")


async def test_closed_admission_window_matches_the_spec(service_factory):
    svc = await service_factory(admission="closed")
    api = await Api(svc.rest_url).open()
    try:
        c = Checked(api)
        await c.call("POST", "/admission/open", "/admission/open", {"for_s": 60})
        await c.call("GET", "/admission", "/admission")
        await c.call("POST", "/admission/open", "/admission/open", {"for_s": 0}, expect=400)
        await c.call("POST", "/admission/close", "/admission/close")
        page = await c.call("GET", "/events?event=admission", "/events")
        assert [e["data"]["change"] for e in page["events"]] == ["opened", "closed"]
    finally:
        await api.close()


async def test_bearer_key_matches_the_spec(service_factory):
    svc = await service_factory(api_key="secret-for-tests")
    api = await Api(svc.rest_url).open()
    try:
        c = Checked(api)
        await c.call("GET", "/chargers", "/chargers", expect=401)
        await c.call("GET", "/health", "/health")              # public
        assert (await api.get("/", key=None))[0] == 200          # public, HTML
        api.key = "secret-for-tests"
        await c.call("GET", "/chargers", "/chargers")
    finally:
        await api.close()


async def test_sim_responses_match_the_spec(tmp_path, service_factory):
    scenario = tmp_path / "scenario.yaml"
    scenario.write_text(yaml.safe_dump({"boxes": [
        {"id": "SIM-OAS-1", "connectors": 2, "meter_interval": 0.25, "reconnect_delay": 0.3}]}))
    svc = await service_factory(sim_scenario=str(scenario))
    api = await Api(svc.rest_url).open()
    try:
        c = Checked(api)
        await wait_for(lambda: svc.sim.boxes["SIM-OAS-1"].connected, msg="sim box connected")
        one = "/sim/{id}/connectors/{n}"
        await c.call("GET", "/sim", "/sim")
        await c.call("POST", "/sim/SIM-OAS-1/connectors/1/plug", one + "/plug", {"max_amps": 16, "phases": 1})
        await c.call("POST", "/sim/SIM-OAS-1/connectors/1/car", one + "/car", {"full_after_wh": None})
        await c.call("POST", "/sim/SIM-OAS-1/connectors/1/unplug", one + "/unplug")
        await c.call("POST", "/sim/SIM-OAS-1/drop-link", "/sim/{id}/drop-link", {"mode": "silent"})
        await c.call("POST", "/sim/SIM-OAS-1/restore-link", "/sim/{id}/restore-link")
        await c.call("GET", "/sim/SIM-OAS-1", "/sim/{id}")
        await c.call("GET", "/sim/SIM-NONE", "/sim/{id}", expect=404)
        await c.call("POST", "/sim/SIM-OAS-1/connectors/3/plug", one + "/plug", {}, expect=400)
        await c.call("POST", "/sim/SIM-OAS-1/connectors/1/car", one + "/car", {"phases": 2}, expect=400)
    finally:
        await api.close()


@pytest.mark.parametrize("path", ["/sim", "/nope"])
async def test_unmatched_paths_are_plain_text_404(service, api, path):
    status, body = await api.get(path)
    assert status == 404 and body == "404: Not Found"
