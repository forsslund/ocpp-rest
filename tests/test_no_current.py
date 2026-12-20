"""A box that accepts a limit and gives no current is asked why, once.

The simulated box with cable_fault fails like an Aura (fw 155) did:
SuspendedEVSE, NoError, no current, Cable Limit 0. Here NO_CURRENT_AFTER_S is
0.6 s and the check runs every 0.1 s.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from ocpp.v16 import call_result

from ocpp_rest import gateway
from ocpp_rest.app import Service
from ocpp_rest.chargeamps import find_cause, read_limits
from ocpp_rest.simbox import SimBox

from .conftest import Api, connector, make_settings, wait_event, wait_for
from .test_openapi import SPEC, assert_valid

CP = "SIM-N"
FAST = {"no_current_after_s": 0.6, "expiry_check_interval_s": 0.1}
QUIET = 1.8        # seconds to wait before saying that nothing happened

# An Aura's reply during a failed charge on connector 1; connector 2 is free.
REPLY = {"version": 1, "connectors": [
    {"connectorId": 1, "currentOffered": 0, "phasesOffered": 3, "limitations": [
        {"limitationId": 1, "limitationName": "HW Limit", "current": 32, "phases": 3},
        {"limitationId": 2, "limitationName": "Installation Limit", "current": 32, "phases": 3},
        {"limitationId": 3, "limitationName": "Assigned Limit", "current": 32, "phases": 3},
        {"limitationId": 4, "limitationName": "User Limit", "current": 32},
        {"limitationId": 6, "limitationName": "TxProfile", "current": 6, "phases": 3},
        {"limitationId": 9, "limitationName": "Cable Limit", "current": 0}]},
    {"connectorId": 2, "currentOffered": 32, "phasesOffered": 3, "limitations": [
        {"limitationId": 1, "limitationName": "HW Limit", "current": 32, "phases": 3},
        {"limitationId": 2, "limitationName": "Installation Limit", "current": 32, "phases": 3},
        {"limitationId": 3, "limitationName": "Assigned Limit", "current": 32, "phases": 3},
        {"limitationId": 4, "limitationName": "User Limit", "current": 32},
        {"limitationId": 9, "limitationName": "Cable Limit", "current": 0}]}]}
LIMITS = [{"name": "HW Limit", "amps": 32, "phases": 3}, {"name": "Installation Limit", "amps": 32, "phases": 3},
          {"name": "Assigned Limit", "amps": 32, "phases": 3}, {"name": "User Limit", "amps": 32, "phases": None},
          {"name": "TxProfile", "amps": 6, "phases": 3}, {"name": "Cable Limit", "amps": 0, "phases": None}]


# --- reading the reply ------------------------------------------------------

def test_the_reply_of_an_aura():
    assert read_limits(json.dumps(REPLY), 1) == LIMITS
    assert find_cause(LIMITS, 6) == ("cable", "Cable Limit 0 A")


@pytest.mark.parametrize("low, cause", [
    ({}, "unknown"), ({"Cable Limit": 0}, "cable"), ({"Installation Limit": 5.9}, "installation"),
    ({"HW Limit": 0}, "hardware"), ({"TxProfile": 0}, "profile"), ({"TxDefaultProfile": 0}, "profile"),
    ({"Assigned Limit": 0}, "other"), ({"Something New": 0}, "other"),
    ({"Cable Limit": 0, "HW Limit": 0}, "unknown"),        # not clear which
    ({"User Limit": -1}, "unknown"),                       # not a current
])
def test_cause(low, cause):
    amps = {"HW Limit": 32, "Cable Limit": 20, "TxProfile": 6, **low}
    assert find_cause([{"name": n, "amps": a, "phases": None} for n, a in amps.items()], 6)[0] == cause


@pytest.mark.parametrize("data", [
    None, "", "no", "[]", "{}", "null", '{"connectors": 1}', '{"connectors": []}', '{"connectors": [{"connectorId": 2}]}',
    *(json.dumps({"connectors": [{"connectorId": 1, "limitations": x}]}) for x in
      (None, [], [1], [{}], [{"limitationName": "A"}], [{"limitationName": "A", "current": "x"}],
       [{"limitationName": "A", "current": float("nan")}], [{"limitationName": "A", "current": 10 ** 400}])),
    "[" * 100_000,
])
def test_unreadable_replies(data):
    assert read_limits(data, 1) is None


# --- the gateway ------------------------------------------------------------

@pytest.fixture
async def setup(service_factory, simbox_factory):
    apis = []

    async def make(box_cfg=None, **settings):
        svc = await service_factory(**{**FAST, **settings})
        box = await simbox_factory(svc, cp_id=CP, **{"cable_fault": True, **(box_cfg or {})})
        api = await Api(svc.rest_url).open()
        apis.append(api)
        await wait_event(api, "boot", chargepoint_id=CP)
        return svc, box, api

    yield make
    for api in apis:
        await api.close()


async def start(api, **body) -> int:
    st, r = await api.post(f"/chargers/{CP}/connectors/1/start", {"id_tag": "LABB", "ttl_s": 0, **body})
    assert st == 200 and r["status"] == "Accepted", r
    tx = (await wait_event(api, "session_start"))["transaction_id"]
    await wait_event(api, "limit_sent", transaction_id=tx)
    return tx


async def status(api) -> str:
    return connector(await api.charger(CP), 1)["status"]


async def no_current(api) -> list[dict]:
    return await api.events(event="no_current")


def asked(box) -> int:
    return box.received_calls.count("DataTransfer")


async def assert_quiet(api, box) -> None:
    await asyncio.sleep(QUIET)
    assert asked(box) == 0 and await no_current(api) == []


async def test_one_question_one_event(setup):
    _svc, box, api = await setup()
    tx = await start(api, amps=16, phases=3)
    ev = await wait_event(api, "no_current")
    assert (ev["chargepoint_id"], ev["connector_id"], ev["transaction_id"]) == (CP, 1, tx)
    assert ev["data"] == {"cause": "cable", "detail": "Cable Limit 0 A", "issued_amps": 16, "issued_phases": 3,
                          "limits": [{**x, "amps": 16} if x["name"] == "TxProfile" else x for x in LIMITS]}
    assert_valid(SPEC["components"]["schemas"]["Event"], ev, "no_current")
    # Not again, not even after a new limit. The session is as it was.
    assert (await api.put(f"/chargers/{CP}/connectors/1/limit", {"amps": 10, "phases": 3}))[1]["applied"]
    await asyncio.sleep(QUIET)
    assert asked(box) == 1 and len(await no_current(api)) == 1
    assert box.connectors[1].tx_id == tx and box.effective_limit(box.connectors[1])["amps"] == 10
    # The next transaction is another question.
    await box.unplug(1)
    await api.post(f"/chargers/{CP}/connectors/1/start", {"id_tag": "LABB"})
    await wait_for(lambda: asked(box) == 2, msg="asked for the next transaction")


async def test_normal_charge_is_left_alone(setup):
    _svc, box, api = await setup({"cable_fault": False})
    await start(api, amps=16)
    await assert_quiet(api, box)


async def test_pause_is_left_alone_until_it_ends(setup):
    _svc, box, api = await setup()
    await start(api, amps=0)
    await assert_quiet(api, box)
    assert await status(api) == "SuspendedEVSE"
    # The time in the pause does not count against the new limit.
    await api.put(f"/chargers/{CP}/connectors/1/limit", {"amps": 16, "phases": 3})
    await asyncio.sleep(0.3)
    assert asked(box) == 0
    await wait_event(api, "no_current", cause="cable", issued_amps=16)


async def test_short_flaps_are_left_alone(setup):
    _svc, box, api = await setup({"cable_fault": False})
    await start(api, amps=16)
    for _ in range(6):                     # 1.8 s in SuspendedEVSE in all, never 0.6 s at a time
        await box.set_status(box.connectors[1], "SuspendedEVSE")
        await asyncio.sleep(0.3)
        await box.set_status(box.connectors[1], "Charging")
        await asyncio.sleep(0.05)
    assert asked(box) == 0 and await no_current(api) == []


async def test_the_cars_choice_is_left_alone(setup):
    _svc, box, api = await setup()
    await start(api, amps=16)
    await box.set_status(box.connectors[1], "SuspendedEV")
    await assert_quiet(api, box)


async def test_current_in_the_readings_outweighs_the_status(setup):
    _svc, box, api = await setup({"cable_fault": False})
    await start(api, amps=16)
    await box.set_status(box.connectors[1], "SuspendedEVSE")
    await assert_quiet(api, box)


async def test_other_vendors_are_not_asked(setup):
    _svc, box, api = await setup({"vendor": "Another Make"})
    await start(api, amps=16)
    await assert_quiet(api, box)


async def test_the_setting_off(setup):
    _svc, box, api = await setup(no_current_after_s=0)
    await start(api, amps=16)
    await assert_quiet(api, box)


async def silence(_self):
    await asyncio.sleep(60)


async def hang_up(self):
    await self._connection.close()
    await asyncio.sleep(60)


def reply(status: str, data=None):
    async def answer(_self):
        return call_result.DataTransfer(status=status, data=data)
    return answer


@pytest.mark.parametrize("answer, detail", [
    (reply("Rejected"), "the box answered Rejected"),
    (reply("UnknownMessageId"), "the box answered UnknownMessageId"),
    (reply("Accepted"), "could not be read"),
    (reply("Accepted", "{]"), "could not be read"),
    (reply("Accepted", {"connectors": []}), "error: "),        # not a string: breaks OCPP's schema
    (silence, "did not answer within 0.5 s"),
    (hang_up, "connection closed"),
])
async def test_no_readable_answer(setup, monkeypatch, answer, detail):
    monkeypatch.setattr(gateway, "NO_CURRENT_TIMEOUT_S", 0.5)
    monkeypatch.setattr(SimBox, "charging_limitations", answer)
    _svc, box, api = await setup()
    tx = await start(api, amps=16)
    ev = await wait_event(api, "no_current", transaction_id=tx)
    assert ev["data"]["cause"] == "unknown" and ev["data"]["limits"] is None and detail in ev["data"]["detail"]
    assert_valid(SPEC["components"]["schemas"]["Event"], ev, "no_current")
    await asyncio.sleep(QUIET)                                  # no retry
    assert asked(box) == 1 and len(await no_current(api)) == 1
    # The session runs on and limits still get through.
    st, r = await api.put(f"/chargers/{CP}/connectors/1/limit", {"amps": 10, "phases": 1})
    assert st == 200 and r["box_status"] == "Accepted" and r["transaction_id"] == tx
    assert await api.events(event="session_end") == []


async def test_answer_after_the_session_is_dropped(setup, monkeypatch):
    real = SimBox.charging_limitations

    async def slow(self):
        await asyncio.sleep(0.6)
        return await real(self)
    monkeypatch.setattr(SimBox, "charging_limitations", slow)
    _svc, box, api = await setup()
    await start(api, amps=16)
    await wait_for(lambda: asked(box) == 1, msg="the question")
    await box.unplug(1)
    await asyncio.sleep(1)
    assert await no_current(api) == []


async def test_a_restart_does_not_ask_again(simbox_factory):
    settings = make_settings(**FAST)
    svc = Service(settings)
    await svc.start()
    try:
        box = await simbox_factory(svc, cp_id=CP, cable_fault=True, skip_boot_on_reconnect=True)
        api = await Api(svc.rest_url).open()
        await start(api, amps=16)
        await wait_event(api, "no_current")
        await api.close()
    finally:
        await svc.stop()
    svc = Service(settings)
    await svc.start()
    try:
        box.cfg.url = svc.ocpp_url()
        api = await Api(svc.rest_url).open()
        await wait_for(lambda: box.connections == 2 and box.connected, msg="reconnect")
        await asyncio.sleep(QUIET)
        assert await status(api) == "SuspendedEVSE"
        assert asked(box) == 1 and len(await no_current(api)) == 1
        await api.close()
    finally:
        await svc.stop()


async def test_a_restart_before_the_question_still_asks(simbox_factory):
    """Vendor, status, transaction and limit come from the database; this box
    sends neither BootNotification nor a changed status."""
    settings = make_settings(**{**FAST, "no_current_after_s": 60})
    svc = Service(settings)
    await svc.start()
    try:
        box = await simbox_factory(svc, cp_id=CP, cable_fault=True, skip_boot_on_reconnect=True)
        api = await Api(svc.rest_url).open()
        tx = await start(api, amps=16)
        await wait_for(lambda: box.connectors[1].status == "SuspendedEVSE")
        await api.close()
    finally:
        await svc.stop()
    settings.no_current_after_s = FAST["no_current_after_s"]
    svc = Service(settings)
    await svc.start()
    try:
        box.cfg.url = svc.ocpp_url()
        api = await Api(svc.rest_url).open()
        await wait_event(api, "no_current", transaction_id=tx, cause="cable")
        await api.close()
    finally:
        await svc.stop()
