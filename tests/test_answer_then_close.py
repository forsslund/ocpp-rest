"""A box that answers a call and closes at once has answered: the call
returns its answer, not "connection closed". Aura does this after a key
rotation, and any box after Reset.

Two ways the answer was lost: the gateway was handling one of the box's own
messages, its reply failed on the closed socket and the read loop ended with
the answer unread; and, with the answer read, the connection was declared
gone while the `ocpp` library was still checking it."""
from __future__ import annotations

import asyncio
import json
import time

import pytest
from websockets.asyncio.client import connect

from .conftest import Api, wait_event, wait_for
from .test_call_on_close import CALL_TIMEOUT_S, PROMPT_S

# What the REST caller asks for, and what the box is sent and answers.
CALLS = {
    "rotate": ("/chargers/SIM-Z/auth/rotate", None, "ChangeConfiguration", {"status": "Accepted"}),
    "Reset": ("/chargers/SIM-Z/ocpp/Reset", {"type": "Soft"}, "Reset", {"status": "Accepted"}),
    "GetConfiguration": ("/chargers/SIM-Z/ocpp/GetConfiguration", {}, "GetConfiguration",
                         {"configurationKey": []}),
}


async def answer_and_close(svc, api, name: str, busy_with_box_message: bool, pause_s: float = 0):
    """A hand-driven box takes one call, answers it and closes. With
    `busy_with_box_message` the gateway is in the middle of the box's
    Heartbeat when the answer and the close arrive. Returns the REST answer
    and how long it took from the box's answer."""
    path, body, action, answer = CALLS[name]
    st, _ = await api.put("/chargers/SIM-Z", {"name": "SIM-Z"})
    assert st == 200
    handling, release = asyncio.Event(), asyncio.Event()
    touch = svc.gw.touch

    async def held_touch(cp_id):        # the gateway's Heartbeat handler stops here
        handling.set()
        await release.wait()
        await touch(cp_id)

    async with connect(f"{svc.ocpp_url()}/SIM-Z", subprotocols=["ocpp1.6"]) as box:
        await wait_for(lambda: "SIM-Z" in svc.gw.connections)
        rest = asyncio.create_task(api.post(path, body))
        _, call_id, got_action, _ = json.loads(await box.recv())
        assert got_action == action
        if busy_with_box_message:
            svc.gw.touch = held_touch
            await box.send(json.dumps([2, "hb-1", "Heartbeat", {}]))
            await handling.wait()
        await box.send(json.dumps([3, call_id, answer]))
        t0 = time.monotonic()
        if pause_s:
            await asyncio.sleep(pause_s)
        closing = asyncio.create_task(box.close())
        if busy_with_box_message:
            # Let the gateway's socket see the answer and the close, then let
            # the handler go on: its Heartbeat.conf has nowhere to go.
            await asyncio.sleep(0.1)
            release.set()
        st, r = await rest
        await closing
        return st, r, time.monotonic() - t0


@pytest.mark.parametrize("busy_with_box_message", [True, False], ids=["busy", "idle"])
@pytest.mark.parametrize("name", list(CALLS))
async def test_answer_just_before_the_close_is_the_answer(service_factory, name, busy_with_box_message):
    svc = await service_factory(call_timeout_s=CALL_TIMEOUT_S, capabilities_delay_s=30)
    api = await Api(svc.rest_url).open()
    try:
        st, r, took = await answer_and_close(svc, api, name, busy_with_box_message)
        assert st == 200, r
        assert took < PROMPT_S
        if name == "rotate":
            # The box took the key; it becomes active when the box uses it.
            assert r["box_status"] == "Accepted" and r["auth_key_status"] == "pending"
            ev = await wait_event(api, "auth_key", chargepoint_id="SIM-Z")
            assert ev["data"] == {"change": "pending", "box_status": "Accepted"}
        else:
            assert r["result"] == ({"status": "Accepted"} if name == "Reset" else
                                   {"configuration_key": [], "unknown_key": None})
        await wait_event(api, "disconnected", chargepoint_id="SIM-Z")
        failed = [e for e in await api.events(event="command", chargepoint_id="SIM-Z")
                  if "error" in e["data"]["result"]]
        assert failed == []
    finally:
        await api.close()


async def test_box_message_behind_a_failed_reply_is_not_handled(service_factory):
    """What the box sent after the message whose reply failed is read for
    answers only. A StartTransaction the gateway cannot answer would open a
    transaction the box never hears the id of."""
    svc = await service_factory(call_timeout_s=CALL_TIMEOUT_S, capabilities_delay_s=30)
    api = await Api(svc.rest_url).open()
    try:
        st, _ = await api.put("/chargers/SIM-Z", {"name": "SIM-Z"})
        assert st == 200
        handling, release = asyncio.Event(), asyncio.Event()
        touch = svc.gw.touch

        async def held_touch(cp_id):
            handling.set()
            await release.wait()
            await touch(cp_id)

        async with connect(f"{svc.ocpp_url()}/SIM-Z", subprotocols=["ocpp1.6"]) as box:
            await wait_for(lambda: "SIM-Z" in svc.gw.connections)
            svc.gw.touch = held_touch
            await box.send(json.dumps([2, "hb-1", "Heartbeat", {}]))
            await handling.wait()
            await box.send(json.dumps([2, "st-1", "StartTransaction", {
                "connectorId": 1, "idTag": "SIM-TAG", "meterStart": 0,
                "timestamp": "2026-11-25T12:00:00Z"}]))
            closing = asyncio.create_task(box.close())
            await asyncio.sleep(0.1)
            release.set()
            await closing
        await wait_event(api, "disconnected", chargepoint_id="SIM-Z")
        assert await api.events(event="session_start", chargepoint_id="SIM-Z") == []
    finally:
        await api.close()
