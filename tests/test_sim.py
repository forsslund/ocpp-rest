"""--sim mode: the gateway runs a scenario's simulated boxes itself and a
consumer drives them through /sim, seeing only REST and the event log."""
from __future__ import annotations

import pytest
import yaml

from ocpp_rest.sim import ScenarioError, load_scenario, parse_scenario

from .conftest import Api, charger_pred, connector, wait_event, wait_for

FAST = {"meter_interval": 0.25, "reconnect_delay": 0.3}


def write_scenario(tmp_path, boxes) -> str:
    path = tmp_path / "scenario.yaml"
    path.write_text(yaml.safe_dump({"boxes": boxes}))
    return str(path)


def test_parse_scenario():
    cfgs = parse_scenario({"boxes": [
        {"id": "SIM-AURA-1"},
        {"id": "SIM-DAWN-1", "connectors": 1, "model": "DAWN", "max_stack_level": 32,
         "skip_boot_on_reconnect": True, "auth_key": "k", "meter_interval": 10,
         "cable_fault": True}]})
    assert [c.cp_id for c in cfgs] == ["SIM-AURA-1", "SIM-DAWN-1"]
    assert cfgs[0].connectors == 2 and cfgs[0].ctl_port is None and cfgs[0].auth_key is None
    assert cfgs[1].connectors == 1 and cfgs[1].max_stack_level == 32 and cfgs[1].skip_boot_on_reconnect
    assert cfgs[1].auth_key == "k" and cfgs[1].meter_interval == 10.0 and cfgs[1].model == "DAWN"
    assert cfgs[1].cable_fault and not cfgs[0].cable_fault
    bad = [
        None, {"boxes": []}, {"boxes": [{"id": "SIM-1"}], "speed": 10},
        {"boxes": [{"id": "AURA-1"}]},                                 # not a SIM- id
        {"boxes": [{"id": "SIM-1"}, {"id": "SIM-1"}]},
        {"boxes": [{"id": "SIM-1", "time_scale": 60}]},                # no time acceleration
        {"boxes": [{"id": "SIM-1", "connectors": 0}]},
        {"boxes": [{"id": "SIM-1", "connectors": "two"}]},
        {"boxes": [{"id": "SIM-1", "skip_boot_on_reconnect": "yes"}]},
    ]
    for doc in bad:
        with pytest.raises(ScenarioError):
            parse_scenario(doc)


def test_example_scenario_loads():
    from pathlib import Path
    cfgs = load_scenario(str(Path(__file__).parent.parent / "examples" / "sim.yaml"))
    assert all(c.cp_id.startswith("SIM-") for c in cfgs) and len(cfgs) == 3
    with pytest.raises(ScenarioError):
        load_scenario("/nonexistent/scenario.yaml")


async def test_sim_routes_only_in_sim_mode(service, api):
    assert (await api.get("/sim"))[0] == 404
    assert (await api.post("/sim/SIM-1/connectors/1/plug", {}))[0] == 404


async def test_sim_mode_end_to_end(tmp_path, service_factory):
    path = write_scenario(tmp_path, [{"id": "SIM-X1", **FAST}, {"id": "SIM-X2", "connectors": 1, **FAST}])
    # new_ids_per_ip_per_hour=1: every sim box comes from 127.0.0.1 and must still get in
    svc = await service_factory(sim_scenario=path, new_ids_per_ip_per_hour=1)
    api = await Api(svc.rest_url).open()
    try:
        st, body = await api.get("/sim")
        assert st == 200 and [b["cp_id"] for b in body["boxes"]] == ["SIM-X1", "SIM-X2"]

        # the boxes connect on their own and are admitted unclaimed, like real ones
        async def both_connected():
            st, lst = await api.get("/chargers?claimed=false")
            return {c["id"] for c in lst["chargers"] if c["connected"]} == {"SIM-X1", "SIM-X2"}
        await wait_for(both_connected, msg="sim boxes admitted")
        ch = await wait_for(charger_pred(api, "SIM-X1", lambda ch: ch["boot"] and len(ch["connectors"]) == 2))
        assert ch["boot"]["charge_point_model"] == "AURA" and ch["remote_address"] == "127.0.0.1"
        assert (await api.put("/chargers/SIM-X1", {"name": "Sim one"}))[0] == 200
        assert (await api.put("/authorizations/TAG-1", {}))[0] == 200

        # an RFID swipe: plug a single-phase 16 A car in with a tag
        st, c = await api.post("/sim/SIM-X1/connectors/1/plug",
                               {"id_tag": "TAG-1", "max_amps": 16, "phases": 1, "full_after_wh": None})
        assert st == 200 and c["plugged"] and c["car"] == {"max_amps": 16.0, "phases": 1, "full_after_wh": None}
        start = await wait_event(api, "session_start", chargepoint_id="SIM-X1")
        assert start["data"]["id_tag"] == "TAG-1" and start["data"]["authorized"] is True
        tx = start["transaction_id"]
        await wait_event(api, "limit_sent", transaction_id=tx, reason="session_start")
        st, r = await api.put("/chargers/SIM-X1/connectors/1/limit", {"amps": 10, "phases": 3, "ttl_s": 0})
        assert st == 200 and r["applied"]

        async def single_phase_ten():
            c1 = connector(await api.charger("SIM-X1"), 1)
            return (c1["verification"]["verdict"] == "ok" and c1["amps"]["L2"] == 0
                    and c1["amps"]["L1"] and 9 < c1["amps"]["L1"] < 10 and c1)
        c1 = await wait_for(single_phase_ten, msg="the car takes 10 A on one phase")
        assert c1["status"] == "Charging" and c1["transaction"]["id"] == tx

        st, state = await api.get("/sim/SIM-X1")
        assert st == 200 and state["connectors"]["1"]["tx_id"] == tx
        assert state["connectors"]["1"]["effective"]["amps"] == 10.0

        # the driver leaves
        st, c = await api.post("/sim/SIM-X1/connectors/1/unplug")
        assert st == 200 and not c["plugged"] and c["tx_id"] is None
        end = await wait_event(api, "session_end", transaction_id=tx)
        assert end["data"]["reason"] == "EVDisconnected" and end["data"]["inferred"] is False

        # plugged without a tag, started from REST
        assert (await api.post("/sim/SIM-X2/connectors/1/plug", {}))[0] == 200
        await wait_for(charger_pred(api, "SIM-X2", lambda ch: connector(ch, 1)["status"] == "Preparing"))
        st, r = await api.post("/chargers/SIM-X2/connectors/1/start", {"id_tag": "LEANCPMS"})
        assert st == 200 and r["status"] == "Accepted"
        await wait_event(api, "session_start", chargepoint_id="SIM-X2")
        # the car fills up: current ramps down
        st, c = await api.post("/sim/SIM-X2/connectors/1/car", {"full_after_wh": 0})
        assert st == 200 and c["car"]["full_after_wh"] == 0

        # a 4G box that goes silent, and comes back
        st, r = await api.post("/sim/SIM-X2/drop-link", {"mode": "silent"})
        assert st == 200 and r == {"id": "SIM-X2", "link": "silent"}
        await wait_for(charger_pred(api, "SIM-X2", lambda ch: ch["connected"] and not ch["responsive"]),
                       timeout=6, msg="unresponsive")
        assert (await api.post("/sim/SIM-X2/restore-link"))[1]["link"] == "up"
        await wait_for(charger_pred(api, "SIM-X2", lambda ch: ch["responsive"]), timeout=6)

        # errors
        assert (await api.get("/sim/SIM-NOPE"))[0] == 404
        assert (await api.post("/sim/SIM-X2/connectors/2/plug", {}))[0] == 400
        assert (await api.post("/sim/SIM-X2/connectors/0/plug", {}))[0] == 400
        assert (await api.post("/sim/SIM-X1/connectors/1/plug", {"phases": 2}))[0] == 400
        assert (await api.post("/sim/SIM-X1/drop-link", {"mode": "maybe"}))[0] == 400
    finally:
        await api.close()
