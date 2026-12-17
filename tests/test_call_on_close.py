"""A call to a box fails when its connection closes or is superseded, so the
per-box call lock is free for the box's next connection. Before, the dead
call held the lock until CALL_TIMEOUT and everything to the box queued
behind it."""
from __future__ import annotations

import asyncio
import time

from .conftest import Api, connector, wait_event, wait_for
from .test_e2e import start_and_wait

CALL_TIMEOUT_S = 8      # what a call queued behind a dead one would wait
PROMPT_S = 3            # "at once", with margin for a slow machine


async def mute_peer(svc, cp_id: str):
    """A websocket peer that finishes the handshake and then neither reads
    nor writes: a call to it stays unanswered, and so does a close frame
    (the half-open socket of docs/admission.md, "Superseded connections")."""
    host, port = svc.settings.ocpp_host, svc.ocpp_ports[0]
    reader, writer = await asyncio.open_connection(host, port)
    writer.write((f"GET /OCPP16/{cp_id} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                  "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                  "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n"
                  "Sec-WebSocket-Protocol: ocpp1.6\r\n\r\n").encode())
    assert b" 101 " in await reader.readuntil(b"\r\n\r\n")
    return writer


def call_pending(svc, cp_id: str):
    """True while the gateway has a call to the box unanswered."""
    return lambda: cp_id in svc.gw._call_locks and svc.gw._call_locks[cp_id].locked()


async def _pending_call_then(svc, api, simbox_factory, drop: bool):
    """A REST call hangs on a mute connection; the box comes back on a new
    one, after the old one closed (`drop`) or while it is still open. Returns
    the hanging call's answer and the first call's on the new connection."""
    st, _ = await api.put("/chargers/SIM-Z", {"name": "SIM-Z"})
    assert st == 200
    old = await mute_peer(svc, "SIM-Z")
    try:
        await wait_for(lambda: "SIM-Z" in svc.gw.connections)
        hanging = asyncio.create_task(api.post("/chargers/SIM-Z/ocpp/GetConfiguration", {}))
        await wait_for(call_pending(svc, "SIM-Z"))
        t0 = time.monotonic()
        if drop:
            old.close()
            await wait_event(api, "disconnected", chargepoint_id="SIM-Z")
        box = await simbox_factory(svc, cp_id="SIM-Z", admit=False)
        assert box.connected
        first = await api.post("/chargers/SIM-Z/ocpp/GetConfiguration", {})
        assert time.monotonic() - t0 < PROMPT_S, "the call on the new connection waited for the dead one"
        return await hanging, first
    finally:
        old.close()


async def test_call_pending_when_the_box_drops_does_not_delay_the_new_connection(
        service_factory, simbox_factory):
    svc = await service_factory(call_timeout_s=CALL_TIMEOUT_S, capabilities_delay_s=30)
    api = await Api(svc.rest_url).open()
    try:
        (st, body), (st2, body2) = await _pending_call_then(svc, api, simbox_factory, drop=True)
        assert st2 == 200 and body2["result"]["configuration_key"]
        assert st == 409 and "connection closed" in body["error"]
        failed = [e["data"] for e in await api.events(event="command", chargepoint_id="SIM-Z")
                  if "error" in e["data"]["result"]]
        assert [(c["action"], c["result"]["status"]) for c in failed] == [("GetConfiguration", 409)]
    finally:
        await api.close()


async def test_call_pending_on_a_superseded_connection_does_not_delay_the_new_one(
        service_factory, simbox_factory):
    svc = await service_factory(call_timeout_s=CALL_TIMEOUT_S, capabilities_delay_s=30)
    api = await Api(svc.rest_url).open()
    try:
        (st, body), (st2, body2) = await _pending_call_then(svc, api, simbox_factory, drop=False)
        assert st2 == 200 and body2["result"]["configuration_key"]
        assert st == 409 and "connection closed" in body["error"]
        await wait_event(api, "superseded", chargepoint_id="SIM-Z")
    finally:
        await api.close()


async def test_limit_in_flight_when_the_box_drops_is_recorded_as_failed_and_refreshed(
        service_factory, simbox_factory):
    svc = await service_factory(call_timeout_s=CALL_TIMEOUT_S)
    api = await Api(svc.rest_url).open()
    try:
        box = await simbox_factory(svc, cp_id="SIM-A")
        tx = await start_and_wait(api, box)
        c = box.connectors[1]
        await box.drop_link("silent")               # the box goes mute: the limit stays unanswered
        put = asyncio.create_task(api.put("/chargers/SIM-A/connectors/1/limit",
                                          {"amps": 10, "phases": 3, "ttl_s": 0}))
        await wait_for(call_pending(svc, "SIM-A"))
        t0 = time.monotonic()
        await box.drop_link("close")
        st, r = await put
        assert time.monotonic() - t0 < PROMPT_S
        # As after a timeout: sent, and the box's answer is an error.
        assert st == 200 and r["applied"] is True and r["box_status"].startswith("error: ")
        assert "connection closed" in r["box_status"]
        c1 = connector(await api.charger("SIM-A"), 1)
        assert c1["desired_limit"]["amps"] == 10
        assert c1["issued_limit"]["amps"] == 10 and c1["issued_limit"]["box_status"] == r["box_status"]
        sent = (await api.events(event="limit_sent", chargepoint_id="SIM-A"))[-1]
        assert sent["data"]["amps"] == 10 and sent["data"]["box_status"] == r["box_status"]
        assert box.effective_limit(c)["amps"] != 10                 # the box never got it

        # Back on a new connection, the dead-man refresh re-sends it: a
        # profile whose last send was not Accepted is always due.
        await box.restore_link()
        await wait_for(lambda: box.connected and svc.gw.connections.get("SIM-A") is not None)
        assert await svc.gw.refresh_profiles() == 1
        await wait_for(lambda: box.effective_limit(c)["amps"] == 10)
        sent = (await api.events(event="limit_sent", chargepoint_id="SIM-A"))[-1]
        assert sent["data"] | {"reason": "refresh", "box_status": "Accepted", "amps": 10} == sent["data"]
        assert sent["transaction_id"] == tx
        assert connector(await api.charger("SIM-A"), 1)["issued_limit"]["box_status"] == "Accepted"
    finally:
        await api.close()


async def test_rotation_in_flight_when_the_box_drops_leaves_the_key_pending(
        service_factory, simbox_factory):
    svc = await service_factory(call_timeout_s=CALL_TIMEOUT_S)
    api = await Api(svc.rest_url).open()
    try:
        box = await simbox_factory(svc, cp_id="SIM-A")
        await wait_event(api, "boot", chargepoint_id="SIM-A")      # the capability read is done
        await box.drop_link("silent")
        rotate = asyncio.create_task(api.post("/chargers/SIM-A/auth/rotate"))
        await wait_for(call_pending(svc, "SIM-A"))
        t0 = time.monotonic()
        await box.drop_link("close")
        st, body = await rotate
        assert time.monotonic() - t0 < PROMPT_S
        # As after a timeout: the box may hold the key, so it stays pending.
        assert st == 409 and "connection closed" in body["error"]
        assert (await api.charger("SIM-A"))["auth_key_status"] == "pending"
        (ev,) = await api.events(event="auth_key", chargepoint_id="SIM-A")
        assert ev["data"]["change"] == "pending" and ev["data"]["box_status"].startswith("error: ")
    finally:
        await api.close()
