"""A remote start the box never lets go of.

An Aura (fw 155) given a remote start on each connector, the second within
ConnectionTimeOut of the first, and no cable: the first stays in Preparing
for good. The simulated box has the same fault; the gateway releases the
connector with ChangeAvailability Inoperative, Operative. Here
ConnectionTimeOut is 1 s and the margin 0.4 s.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from ocpp_rest import gateway

from .conftest import Api, connector, wait_event, wait_for

CP = "SIM-H"
RELEASED = [(1, "Inoperative"), (1, "Operative")]


@pytest.fixture(autouse=True)
def short_gap(monkeypatch):
    monkeypatch.setattr(gateway, "RELEASE_GAP_S", 0.2)


@pytest.fixture
async def setup(service_factory, simbox_factory):
    """(service, box, api) with the box's capabilities read."""
    apis = []

    async def make(box_cfg=None, **settings):
        svc = await service_factory(**{"hung_start_margin_s": 0.4, **settings})
        box = await simbox_factory(svc, cp_id=CP, **{
            "auto_plug": False, "connection_timeout": 1, **(box_cfg or {})})
        api = await Api(svc.rest_url).open()
        apis.append(api)
        await wait_event(api, "boot", chargepoint_id=CP)
        return svc, box, api

    yield make
    for api in apis:
        await api.close()


async def start(api, n: int, expect: str = "Accepted") -> None:
    st, r = await api.post(f"/chargers/{CP}/connectors/{n}/start", {"id_tag": "LABB"})
    assert st == 200 and r["status"] == expect, r


async def status(api, n: int) -> str:
    return connector(await api.charger(CP), n)["status"]


async def wait_status(api, n: int, want: str, timeout: float = 5) -> None:
    async def there():
        return await status(api, n) == want
    await wait_for(there, timeout=timeout, msg=f"connector {n} {want}")


async def own_commands(api) -> list[dict]:
    return [e for e in await api.events(event="command") if e["data"]["caller"] == "ocpp-rest"]


async def hang(api, box) -> None:
    """Both connectors started, the first one hung."""
    await start(api, 1)
    await start(api, 2)
    await wait_status(api, 2, "Preparing")
    await wait_status(api, 2, "Available")
    assert box.connectors[1].status == "Preparing"


# --- the fault and its release ---------------------------------------------

async def test_simulated_box_has_the_fault(setup):
    _svc, box, api = await setup(hung_start_margin_s=0)           # the setting off: nothing helps it
    await hang(api, box)
    await asyncio.sleep(2)
    assert await status(api, 1) == "Preparing"
    assert box.availability_received == [] and await own_commands(api) == []


@pytest.mark.parametrize("raw", [False, True])
async def test_hung_connector_is_released(setup, raw):
    svc, box, api = await setup()
    if raw:                                                       # starts over /ocpp/ count too
        for n in (1, 2):
            st, r = await api.post(f"/chargers/{CP}/ocpp/RemoteStartTransaction",
                                   {"id_tag": "LABB", "connector_id": n})
            assert st == 200 and r["result"]["status"] == "Accepted"
    else:
        await hang(api, box)
    await wait_for(lambda: box.availability_received == RELEASED, msg="the release")
    await wait_status(api, 1, "Available")
    assert not box.connectors[1].inoperative
    own = await own_commands(api)
    assert [(e["connector_id"], e["data"]["action"], e["data"]["args"], e["data"]["result"]) for e in own] == [
        (1, "ChangeAvailability", {"connector_id": 1, "type": t}, {"status": "Accepted"})
        for t in ("Inoperative", "Operative")]
    changes = [e["data"]["new_status"] for e in await api.events(event="status_change") if e["connector_id"] == 1]
    assert changes == ["Available", "Preparing", "Unavailable", "Available"]
    assert await svc.store.list_operative_owed() == []
    await asyncio.sleep(1)                                        # once, and the connector works again
    assert box.availability_received == RELEASED
    await start(api, 1)
    await box.plug(1)
    await wait_event(api, "session_start", connector_id=1)


async def test_ordinary_timeout_triggers_nothing(setup):
    svc, box, api = await setup({"one_start_timer": False})
    await start(api, 1)
    await start(api, 2)
    await wait_status(api, 1, "Preparing")
    await wait_status(api, 1, "Available")
    await wait_status(api, 2, "Available")
    # Then a cable without a transaction, past the time of the old check.
    await box.plug(1)
    await asyncio.sleep(1)
    assert await status(api, 1) == "Preparing"
    assert box.availability_received == [] and svc.gw._starts == {}


async def test_late_cable_triggers_nothing(setup):
    svc, box, api = await setup()
    await start(api, 1)
    await asyncio.sleep(0.6)
    await box.plug(1)
    await wait_event(api, "session_start", connector_id=1)
    await asyncio.sleep(1.4)
    assert box.connectors[1].tx_id is not None
    assert box.availability_received == [] and svc.gw._starts == {}


async def test_release_waits_for_the_other_start(setup):
    _svc, box, api = await setup()
    await start(api, 1)
    await asyncio.sleep(0.8)
    await start(api, 2)                                           # may get its cable until 1.8 s
    second = time.monotonic()
    await asyncio.sleep(0.8)                                      # 1.6 s: the first ran out at 1.4 s
    assert box.availability_received == [] and await status(api, 1) == "Preparing"
    await wait_for(lambda: box.availability_received == RELEASED, interval=0.01, msg="the release")
    assert time.monotonic() - second >= 1.4
    await wait_status(api, 1, "Available")


async def test_release_follows_when_the_other_start_gets_its_cable(setup):
    _svc, box, api = await setup({"connection_timeout": 2})
    await start(api, 1)
    await asyncio.sleep(1.5)
    await start(api, 2)
    await box.plug(2)
    await wait_event(api, "session_start", connector_id=2)
    await wait_for(lambda: box.availability_received == RELEASED, timeout=1.8,   # not 2.4 s after the second
                   msg="the release")
    assert box.connectors[2].tx_id is not None


async def test_newer_start_replaces_the_check(setup):
    svc, box, api = await setup({"connection_timeout": 2}, hung_start_margin_s=0.6)
    await hang(api, box)                                          # about 2 s in; the check is due at 2.6 s
    await start(api, 1)                                           # a new driver, with a full timeout
    await asyncio.sleep(1.2)
    await box.plug(1)
    await wait_event(api, "session_start", connector_id=1)
    await asyncio.sleep(1)
    assert box.availability_received == [] and svc.gw._starts == {}


async def test_refused_start_keeps_the_earlier_check(setup):
    svc, box, api = await setup(hung_start_margin_s=1)
    await hang(api, box)
    box.connectors[1].inoperative = True                          # the box refuses, still showing Preparing
    await start(api, 1, expect="Rejected")
    box.connectors[1].inoperative = False
    await wait_for(lambda: box.availability_received == RELEASED, msg="the release")


async def test_cable_without_transaction_is_not_retried(setup):
    _svc, box, api = await setup(hung_start_margin_s=1)
    await hang(api, box)
    box.connectors[1].plugged = True
    await wait_for(lambda: box.availability_received == RELEASED, msg="the release")
    await wait_status(api, 1, "Preparing")                        # right: there is a cable in
    await asyncio.sleep(2.2)
    assert box.availability_received == RELEASED


# --- ConnectionTimeOut -------------------------------------------------------

async def test_connection_timeout_changed_since_boot(setup):
    _svc, box, api = await setup()
    st, r = await api.post(f"/chargers/{CP}/ocpp/ChangeConfiguration",
                           {"key": "ConnectionTimeOut", "value": "3"})
    assert st == 200 and r["result"]["status"] == "Accepted"
    assert (await api.charger(CP))["capabilities"]["ConnectionTimeOut"] == "1"    # what was read at boot
    await start(api, 1)
    await asyncio.sleep(2.3)                                      # well past 1 s + the margin
    assert box.availability_received == []
    await box.plug(1)                                             # a driver within the box's own time
    await wait_event(api, "session_start", connector_id=1)
    await asyncio.sleep(1.5)
    assert box.availability_received == []


@pytest.mark.parametrize("value", ["", "0", "soon"])
async def test_unknown_connection_timeout_does_nothing(setup, value):
    svc, box, api = await setup(hung_start_margin_s=1)
    await hang(api, box)
    box.config_overrides["ConnectionTimeOut"] = value
    await wait_for(lambda: svc.gw._starts == {}, msg="the check to give up")
    await asyncio.sleep(0.6)
    assert box.availability_received == [] and await status(api, 1) == "Preparing"


# --- never left Inoperative --------------------------------------------------

async def test_box_gone_between_the_calls(setup, monkeypatch):
    monkeypatch.setattr(gateway, "RELEASE_GAP_S", 0.6)
    svc, box, api = await setup()
    await hang(api, box)
    await wait_status(api, 1, "Unavailable")
    await box.drop_link("close")
    await asyncio.sleep(1)
    assert box.connectors[1].inoperative                          # it keeps the setting
    assert len(await svc.store.list_operative_owed(CP)) == 1
    await box.restore_link()
    await wait_for(lambda: box.availability_received == RELEASED, msg="Operative after the reconnect")
    await wait_status(api, 1, "Available")
    assert await svc.store.list_operative_owed() == []


@pytest.mark.parametrize("margin", [0.4, 0])                      # also with the setting turned off meanwhile
async def test_gateway_stopped_between_the_calls(setup, service_factory, monkeypatch, margin):
    monkeypatch.setattr(gateway, "RELEASE_GAP_S", 30)
    svc, box, api = await setup()
    await hang(api, box)
    await wait_status(api, 1, "Unavailable")
    await svc.stop()
    assert box.connectors[1].inoperative and box.availability_received == RELEASED[:1]
    svc2 = await service_factory(hung_start_margin_s=margin)      # the same database
    box.cfg.url = svc2.ocpp_url()
    await wait_for(lambda: box.availability_received == RELEASED, msg="Operative from the new gateway")
    await wait_for(lambda: box.connectors[1].status == "Available")
    assert not box.connectors[1].inoperative


async def test_answer_to_inoperative_lost(setup, monkeypatch):
    """The box took Inoperative, but its answer never came."""
    monkeypatch.setattr(gateway, "OPERATIVE_RETRY_S", 0.2)
    svc, box, api = await setup({"handler_delay": 0.3}, call_timeout_s=1)
    await hang(api, box)
    await wait_for(lambda: "ChangeAvailability" in box.received_calls, interval=0.01)
    await box.drop_link("silent")
    await wait_for(lambda: box.connectors[1].inoperative)
    async def failed():
        return [e for e in await own_commands(api) if e["data"]["result"].get("status") == 504]
    await wait_for(failed, msg="the timeout")
    await box.restore_link()
    await wait_for(lambda: box.availability_received == RELEASED, timeout=10, msg="Operative")
    async def settled():
        return await svc.store.list_operative_owed() == []
    await wait_for(settled)
    assert not box.connectors[1].inoperative


async def test_operative_not_taken_is_sent_again(setup, monkeypatch):
    monkeypatch.setattr(gateway, "RELEASE_GAP_S", 0.6)
    monkeypatch.setattr(gateway, "OPERATIVE_RETRY_S", 0.5)
    svc, box, api = await setup()
    await hang(api, box)
    await wait_for(lambda: box.connectors[1].inoperative, interval=0.01)
    box.cfg.reject_availability = True
    async def rejected():
        return [e for e in await own_commands(api) if e["data"]["result"] == {"status": "Rejected"}]
    await wait_for(rejected, msg="Operative rejected")
    assert len(await svc.store.list_operative_owed(CP)) == 1
    box.cfg.reject_availability = False
    await wait_for(lambda: box.availability_received == RELEASED, msg="Operative again")
    await wait_status(api, 1, "Available")


async def test_inoperative_refused_owes_nothing(setup):
    svc, box, api = await setup({"reject_availability": True})
    await hang(api, box)
    await wait_for(lambda: own_commands(api), msg="the attempt")
    await asyncio.sleep(1)
    assert [e["data"]["args"]["type"] for e in await own_commands(api)] == ["Inoperative"]
    assert await svc.store.list_operative_owed() == []


# --- somebody else's Inoperative --------------------------------------------

async def raw_inoperative(api, n: int) -> None:
    st, r = await api.post(f"/chargers/{CP}/ocpp/ChangeAvailability", {"connector_id": n, "type": "Inoperative"})
    assert st == 200 and r["result"]["status"] == "Accepted", r


async def test_inoperative_during_a_release_is_kept(setup, monkeypatch):
    """Sent between the gateway's two calls, it goes out after them."""
    monkeypatch.setattr(gateway, "RELEASE_GAP_S", 0.6)
    svc, box, api = await setup()
    await hang(api, box)
    await wait_status(api, 1, "Unavailable")
    await raw_inoperative(api, 1)
    assert box.availability_received == [*RELEASED, (1, "Inoperative")]
    await asyncio.sleep(1)
    assert box.connectors[1].inoperative and len(box.availability_received) == 3
    assert await svc.store.list_operative_owed() == []


@pytest.mark.parametrize("n", [1, 0])                             # 0 = the whole box
async def test_inoperative_takes_over_from_the_gateway(setup, n):
    """Set while a release is still to come, or while the gateway owes an
    Operative: no Operative from the gateway afterwards."""
    svc, box, api = await setup(expiry_check_interval_s=60)       # nothing on its own; driven here
    await hang(api, box)
    await raw_inoperative(api, n)
    await asyncio.sleep(0.6)
    await svc.gw.tend_connectors()
    await svc.gw.drain()
    assert svc.gw._starts == {}
    await svc.store.owe_operative(CP, 1, svc.gw.now())
    await raw_inoperative(api, n)
    await svc.gw.tend_connectors()
    await svc.gw.drain()
    assert box.availability_received == [(n, "Inoperative")] * 2 and box.connectors[1].inoperative
