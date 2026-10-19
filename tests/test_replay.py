"""Replay tests: recorded traffic fed through the message router with a fake
connection; assertions on the resulting state and events.

Two kinds of fixtures live in tests/fixtures/ (copied from ../logs):

* `wire-20260826.jsonl` -- a real wire log (`{"ts","cp","dir","msg"}`) from
  the lab CSMS. It holds the *fake* boxes of that day (FAKE-6, LIVENESS-TEST,
  TYSTBOX), not the real hardware: the old csms.py handed out transaction id
  1 on every restart, so the box keeps quoting ids we have since closed --
  a useful abuse case.
* `dawn1.jsonl`, `restore.jsonl`, `leafrestore.jsonl`, `dawnphase.jsonl` --
  csms.py state snapshots taken while the *real* Aura (SIM-AURA-6) and Dawn
  (SIM-DAWN-1) were connected. They carry the boxes' sampledValue lists
  verbatim plus the transactions the lab server knew about. `snapshot_wire`
  turns them back into the MeterValues/StatusNotification calls the boxes
  sent. The readings are the recorded truth; the message framing is ours.

The gateway clock follows the recorded timestamps so TTLs and the
verification loop's "sample predates the limit" gate behave as they did
that day.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ocpp_rest.chargepoint import ChargePoint
from ocpp_rest.db import Database
from ocpp_rest.events import EVENT_FIELDS
from ocpp_rest.gateway import Gateway
from ocpp_rest.store import Store
from ocpp_rest.util import parse_ts

from .conftest import make_settings

FIXTURES = Path(__file__).parent / "fixtures"
AURA = "SIM-AURA-6"
DAWN = "SIM-DAWN-1"

AURA_CONFIG = {
    "NumberOfConnectors": "2", "GetConfigurationMaxKeys": "3", "ChargeProfileMaxStackLevel": "7",
    "MaxChargingProfilesInstalled": "24", "ChargingScheduleMaxPeriods": "8",
    "ACPhaseSwitchingSupported": "true", "MeterValueSampleInterval": "10",
    "AuthorizeRemoteTxRequests": "true", "ConnectorPhaseRotation": "0.RST",
}
DAWN_CONFIG = {**AURA_CONFIG, "NumberOfConnectors": "1", "GetConfigurationMaxKeys": "128",
               "ChargeProfileMaxStackLevel": "32", "ChargingScheduleMaxPeriods": "100",
               "MaxChargingProfilesInstalled": "6400", "ConnectorSwitch3to1PhaseSupported": "true"}


def responder_for(config: dict):
    def respond(action: str, payload: dict) -> dict:
        if action == "GetConfiguration":
            return {"configurationKey": [{"key": k, "readonly": False, "value": v} for k, v in config.items()]}
        if action in ("SetChargingProfile", "RemoteStartTransaction", "RemoteStopTransaction",
                      "ClearChargingProfile", "ChangeConfiguration"):
            return {"status": "Accepted"}
        return {}
    return respond


class FakeConnection:
    """Captures what the gateway sends; answers its CALLs like a box would."""

    def __init__(self, responder):
        self.responder = responder
        self.sent: list[str] = []
        self.calls: list[tuple[str, dict]] = []
        self.remote_address = ("10.10.10.10", 40000)
        self.cp: ChargePoint | None = None

    async def send(self, message: str) -> None:
        self.sent.append(message)
        msg = json.loads(message)
        if msg[0] == 2:
            self.calls.append((msg[2], msg[3]))
            raw = json.dumps([3, msg[1], self.responder(msg[2], msg[3])])
            asyncio.get_running_loop().call_soon(asyncio.ensure_future, self.cp.route_message(raw))

    async def recv(self):
        await asyncio.Future()

    async def close(self, code=1000, reason=""):
        pass


def load_wire(name: str | Path, cp_id: str) -> list[tuple[datetime, str]]:
    out = []
    for line in (FIXTURES / name).read_text().splitlines():     # an absolute Path wins over FIXTURES
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get("cp") != cp_id or r.get("dir") != "in":
            continue
        msg = json.loads(r["msg"])
        if msg[0] != 2:          # the box's answers to the *old* server's calls
            continue
        out.append((parse_ts(r["ts"]), r["msg"]))
    return out


def _camel(sv: dict) -> dict:
    return {("location" if k == "location" else k): v for k, v in sv.items()}


def snapshot_wire(name: str, cp_id: str, tx_override: dict[int, int] | None = None,
                  statuses: bool = True) -> list[tuple[datetime, str]]:
    """Reconstruct the box's MeterValues (and initial StatusNotifications)
    from csms.py state snapshots. Sampled values are copied verbatim."""
    out: list[tuple[datetime, str]] = []
    seen: set[tuple[str, str]] = set()
    first = True
    for line in (FIXTURES / name).read_text().splitlines():
        if not line.strip():
            continue
        snap = json.loads(line)
        for cp in snap.get("connected", []):
            if cp["id"] != cp_id:
                continue
            active = {t["connector_id"]: int(tx_id) for tx_id, t in (cp.get("transactions") or {}).items()
                      if t.get("stopped") is None}
            if tx_override:
                active.update(tx_override)
            if first and statuses:
                for n, st in sorted(cp.get("connectors", {}).items(), key=lambda kv: int(kv[0])):
                    out.append((parse_ts(st["ts"]), json.dumps(
                        [2, str(uuid.uuid4()), "StatusNotification",
                         {"connectorId": int(n), "errorCode": st["error_code"], "status": st["status"]}])))
                first = False
            for n, mv in (cp.get("meter_values") or {}).items():
                key = (n, mv["ts"])
                if key in seen:
                    continue
                seen.add(key)
                payload = {"connectorId": int(n), "meterValue": [
                    {"timestamp": v["timestamp"], "sampledValue": [_camel(sv) for sv in v["sampled_value"]]}
                    for v in mv["values"]]}
                if active.get(int(n)) is not None:
                    payload["transactionId"] = active[int(n)]
                out.append((parse_ts(mv["ts"]), json.dumps([2, str(uuid.uuid4()), "MeterValues", payload])))
    out.sort(key=lambda x: x[0])
    return out


def synthetic(ts: str, action: str, payload: dict) -> tuple[datetime, str]:
    return parse_ts(ts), json.dumps([2, str(uuid.uuid4()), action, payload])


@pytest.fixture
async def gw():
    settings = make_settings(accept_all_tags=True)            # the lab CSMS accepted every tag
    db = Database(settings.database_path)
    await db.open()
    await db.migrate()
    g = Gateway(settings, Store(db))
    yield g
    await g.stop_background()
    await db.close()


async def replay(gw: Gateway, cp_id: str, messages, config=AURA_CONFIG, fake=None) -> FakeConnection:
    fake = fake or FakeConnection(responder_for(config))
    await gw.store.upsert_chargepoint(cp_id, messages[0][0], name=cp_id, allowed=True)
    cp = ChargePoint(cp_id, fake, gw)
    fake.cp = cp
    gw.clock = lambda ts=messages[0][0]: ts
    await gw.register(cp)
    for ts, raw in messages:
        gw.clock = lambda ts=ts: ts
        await cp.route_message(raw)
        await gw.drain()
    await gw.unregister(cp, "replay finished")
    return fake


def by_type(events):
    out: dict[str, list] = {}
    for e in events:
        out.setdefault(e["event"], []).append(e)
    return out


def check_shapes(events):
    for e in events:
        missing = set(EVENT_FIELDS[e["event"]]) - set(e["data"])
        assert not missing, f"{e['event']} lacks {missing}"


def scp_calls(fake: FakeConnection):
    return [p for a, p in fake.calls if a == "SetChargingProfile"]


# --- the recorded wire log ----------------------------------------------------

async def test_fake6_three_server_restarts(gw):
    msgs = load_wire("wire-20260826.jsonl", "FAKE-6")
    assert len(msgs) == 47                       # 52 "in" lines minus the box's CALLRESULT/CALLERRORs
    fake = await replay(gw, "FAKE-6", msgs)
    events = await gw.store.events_since(0, 5000)
    check_shapes(events)
    ev = by_type(events)

    # three BootNotifications -> three boot events with the capabilities read each time
    assert len(ev["boot"]) == 3
    assert ev["boot"][0]["data"]["vendor"] == "ChargeAmps" and ev["boot"][0]["data"]["firmware"] == "1.2.3-fake"
    assert ev["boot"][0]["data"]["capabilities"]["ChargeProfileMaxStackLevel"] == "7"
    assert ev["boot"][0]["ts"].isoformat().startswith("2026-08-26T09:09:15")    # the clock follows the log

    # four StartTransactions -> ids 1..4 from *our* counter, in order
    starts = ev["session_start"]
    assert [e["transaction_id"] for e in starts] == [1, 2, 3, 4]
    assert [e["data"]["id_tag"] for e in starts] == ["LOKAL-RFID-123", "LOKAL-RFID-123", "LABB", "LOKAL-RFID-123"]
    assert [e["connector_id"] for e in starts] == [1, 1, 2, 1]
    assert starts[0]["data"] == {"id_tag": "LOKAL-RFID-123", "meter_start_wh": 1000,
                                 "started_at": "2026-08-26T09:09:15.912832+00:00", "authorized": True}
    assert all(e["data"]["result"] == "Accepted" for e in ev["authorize"])

    # every transaction got a TxProfile at once, with the right id and stack level
    sent = ev["limit_sent"]
    assert [e["transaction_id"] for e in sent] == [1, 2, 3, 4]
    assert all(e["data"]["reason"] == "session_start" and e["data"]["stack_level"] == 7
               and e["data"]["box_status"] == "Accepted" and e["data"]["safety_window_s"] == 600 for e in sent)
    assert [e["data"]["profile_id"] for e in sent] == [101, 101, 102, 101]
    profiles = scp_calls(fake)
    assert [p["csChargingProfiles"]["transactionId"] for p in profiles] == [1, 2, 3, 4]
    assert [p["connectorId"] for p in profiles] == [1, 1, 2, 1]
    assert all(p["csChargingProfiles"]["chargingProfilePurpose"] == "TxProfile"
               and p["csChargingProfiles"]["chargingProfileKind"] == "Absolute"
               and len(p["csChargingProfiles"]["chargingSchedule"]["chargingSchedulePeriod"]) == 2
               for p in profiles)

    # the first session ended properly: 1000 -> 1700 Wh, reason Local
    ends = ev["session_end"]
    assert ends[0]["transaction_id"] == 1 and ends[0]["data"]["wh_delivered"] == 700
    assert ends[0]["data"]["reason"] == "Local" and ends[0]["data"]["inferred"] is False
    assert ends[0]["data"]["meter_stop_wh"] == 1700 and ends[0]["data"]["stopped_at"].startswith("2026-08-26T09:09:17")

    # after each "restart" the box quoted transactionId 1 again: that id is
    # closed on our side and must not be resurrected, while the transactions
    # the box never stopped explicitly are inferred closed from Available
    assert "session_learned" not in ev
    assert {e["transaction_id"] for e in ends} == {1, 2, 3, 4}
    assert any(e["data"]["inferred"] for e in ends)
    assert await gw.store.active_transactions() == []

    # every MeterValues message is one event with the untouched readings
    mvs = ev["meter_values"]
    assert len(mvs) == 8
    for e in mvs:
        assert e["data"]["current"] == {"L1": 31.8, "L2": None, "L3": None}
        assert e["data"]["power_w"] == 22100.0                # kW on the wire -> W
        assert e["data"]["energy_wh"] in (1350, 1700)
        assert e["data"]["raw"][0] == {"value": str(e["data"]["energy_wh"]),
                                       "measurand": "Energy.Active.Import.Register", "unit": "Wh"}
        assert e["data"]["raw"][1]["unit"] == "kW"           # raw keeps the box's unit
    # the counter never goes backwards
    assert await gw.store.peek_next_transaction_id() == 5
    # wire log persisted both directions
    wire = gw.wire.read("FAKE-6", None, 5000)
    assert {w["direction"] for w in wire} == {"in", "out"} and len(wire) > len(msgs)


async def test_wire_log_files_have_the_fixture_format(gw):
    msgs = load_wire("wire-20260826.jsonl", "FAKE-6")
    await replay(gw, "FAKE-6", msgs)
    # one file per box and UTC day, in the same line format as the fixtures...
    day_file = Path(gw.settings.wire_log_dir) / "FAKE-6" / "2026-08-26.jsonl"
    assert sorted(p.name for p in day_file.parent.iterdir()) == ["2026-08-26.jsonl"]
    lines = [json.loads(line) for line in day_file.read_text().splitlines()]
    assert all(set(r) == {"ts", "cp", "dir", "msg"} for r in lines)
    assert {r["dir"] for r in lines} == {"in", "out"}
    # ...so a recorded day replays like a fixture: the same calls, in order
    again = load_wire(day_file, "FAKE-6")
    assert [raw for _, raw in again] == [raw for _, raw in msgs]
    assert [ts for ts, _ in again] == [ts for ts, _ in msgs]


async def test_liveness_box_and_silent_box(gw):
    fake = await replay(gw, "LIVENESS-TEST", load_wire("wire-20260826.jsonl", "LIVENESS-TEST"))
    ev = by_type(await gw.store.events_since(0, 5000, cp_id="LIVENESS-TEST"))
    assert [e["transaction_id"] for e in ev["session_start"]] == [1, 2]
    assert ev["session_end"][0]["data"]["wh_delivered"] == 700
    assert len(scp_calls(fake)) == 2 and await gw.store.active_transactions("LIVENESS-TEST") == []
    # TYSTBOX only ever sent a BootNotification
    await replay(gw, "TYSTBOX", load_wire("wire-20260826.jsonl", "TYSTBOX"))
    ev = by_type(await gw.store.events_since(0, 5000, cp_id="TYSTBOX"))
    assert ev["boot"][0]["data"]["model"] == "X" and ev["boot"][0]["data"]["vendor"] == "Y"
    assert set(ev) == {"connected", "boot", "disconnected"}


# --- real hardware readings from the snapshots --------------------------------

async def test_dawn_transaction_learned_from_meter_values(gw):
    msgs = snapshot_wire("dawn1.jsonl", DAWN)
    fake = await replay(gw, DAWN, msgs, config=DAWN_CONFIG)
    ev = by_type(await gw.store.events_since(0, 5000, cp_id=DAWN))
    check_shapes(await gw.store.events_since(0, 5000))

    learned = ev["session_learned"]
    assert len(learned) == 1
    assert learned[0]["connector_id"] == 1 and learned[0]["transaction_id"] == 1
    assert learned[0]["data"] == {"first_seen_meter_wh": 16917776, "first_seen_ts": "2026-08-26T12:29:26+00:00"}

    # a learned transaction gets a TxProfile too (guarantee 1), at Dawn's stackLevel 32
    sent = ev["limit_sent"]
    assert len(sent) == 1 and sent[0]["transaction_id"] == 1 and sent[0]["data"]["reason"] == "session_learned"
    assert sent[0]["data"]["stack_level"] == 32 and sent[0]["data"]["amps"] == 6.0
    scp = scp_calls(fake)
    assert scp[0]["connectorId"] == 1 and scp[0]["csChargingProfiles"]["transactionId"] == 1

    # Dawn held the car at the pilot minimum without a profile: ~5 A on all three phases
    mvs = ev["meter_values"]
    assert len(mvs) == 3
    for e in mvs:
        cur = e["data"]["current"]
        assert all(4.9 < cur[p] < 5.2 for p in ("L1", "L2", "L3")), cur
        assert e["transaction_id"] == 1 and e["data"]["power_w"] == 3424.0
        assert e["data"]["raw"][0]["measurand"] == "Energy.Active.Import.Register"
    assert [e["data"]["energy_wh"] for e in mvs] == [16917776, 16917804, 16917832]

    tx = await gw.store.get_transaction(DAWN, 1)
    assert tx["learned"] and tx["meter_start_wh"] is None and tx["last_meter_wh"] == 16917832
    assert tx["connector_id"] == 1 and tx["stopped_at"] is None
    assert await gw.store.peek_next_transaction_id() == 2

    snap = await gw.one_charger_snapshot(DAWN)
    c1 = [c for c in snap["connectors"] if c["connector"] == 1][0]
    assert c1["transaction"]["learned"] is True and c1["energy_wh"] == 16917832
    assert c1["amps"]["L1"] == 5.064 and c1["status"] == "Charging"
    assert c1["issued_limit"]["stack_level"] == 32
    assert c1["verification"]["verdict"] == "ok"           # 5.1 A of 6 A


async def test_aura_two_learned_transactions_resend_and_recovery(gw):
    # The lab had asked for 16 A single-phase on the Leaf's outlet (connector 2).
    t0 = parse_ts("2026-08-26T09:51:00+00:00")
    await gw.store.set_desired(AURA, 2, amps=16, phases=1, ttl_s=None, expires_at=None,
                               set_by="lab", reason="leaf 1-phase", now=t0)
    fake = await replay(gw, AURA, snapshot_wire("restore.jsonl", AURA))
    ev = by_type(await gw.store.events_since(0, 5000, cp_id=AURA))

    learned = {(e["connector_id"], e["transaction_id"]) for e in ev["session_learned"]}
    assert learned == {(1, 4), (2, 2)}                     # Tesla on 1 (tx 4), Leaf on 2 (tx 2)
    assert await gw.store.peek_next_transaction_id() == 5

    first_sent = [e for e in ev["limit_sent"] if e["data"]["reason"] == "session_learned"]
    assert {(e["connector_id"], e["data"]["amps"], e["data"]["phases"]) for e in first_sent} == {(1, 6.0, 3), (2, 16.0, 1)}

    # the Leaf kept drawing 5.9 A single-phase: three `under` samples -> one re-send
    leaf = [e for e in ev["meter_values"] if e["connector_id"] == 2]
    assert len(leaf) == 4 and all(e["data"]["current"]["L2"] == 0.0 and e["data"]["current"]["L3"] == 0.0 for e in leaf)
    assert all(5.8 < e["data"]["current"]["L1"] < 6.1 for e in leaf)
    resend = [e for e in ev["limit_sent"] if e["data"]["reason"] == "divergence_resend"]
    assert len(resend) == 1 and resend[0]["connector_id"] == 2 and resend[0]["transaction_id"] == 2
    assert len(scp_calls(fake)) == 3
    assert "limit_divergence" not in ev

    # the Tesla ramps 10 -> 15 A on three phases against our 6 A default: `over`
    snap = await gw.one_charger_snapshot(AURA)
    c1 = [c for c in snap["connectors"] if c["connector"] == 1][0]
    assert c1["verification"]["verdict"] == "over" and 14.5 < c1["amps"]["L1"] < 15.5
    assert c1["transaction"]["id"] == 4 and c1["transaction"]["learned"]

    # a minute later (leafrestore.jsonl) the re-sent profile has taken: 15.9 A on L1
    await replay(gw, AURA, snapshot_wire("leafrestore.jsonl", AURA, statuses=False), fake=fake)
    ev = by_type(await gw.store.events_since(0, 5000, cp_id=AURA))
    ver = [e for e in ev["limit_verification"] if e["connector_id"] == 2]
    assert len(ver) == 1
    assert ver[0]["data"]["old_verdict"] == "under" and ver[0]["data"]["verdict"] == "ok"
    assert ver[0]["data"]["issued_amps"] == 16.0 and ver[0]["data"]["issued_phases"] == 1
    assert 15.8 < ver[0]["data"]["measured"]["L1"] < 16.0 and ver[0]["data"]["measured"]["L2"] == 0.0
    assert "limit_divergence" not in ev
    snap = await gw.one_charger_snapshot(AURA)
    c2 = [c for c in snap["connectors"] if c["connector"] == 2][0]
    assert c2["verification"]["verdict"] == "ok" and c2["verification"]["detail"].startswith("15.9 A of 16 A, 1 phase")
    assert c2["issued_limit"]["reason"] == "divergence_resend"


async def test_dawn_single_phase_switch(gw):
    # Dawn had lost the lab server's memory of tx 1 but kept sending it
    # (underlag §6.10); the lab asked for 16 A single-phase.
    t0 = parse_ts("2026-08-26T13:00:00+00:00")
    await gw.store.set_desired(DAWN, 1, amps=16, phases=1, ttl_s=None, expires_at=None,
                               set_by="lab", reason="phase test", now=t0)
    await replay(gw, DAWN, snapshot_wire("dawnphase.jsonl", DAWN, tx_override={1: 1}), config=DAWN_CONFIG)
    ev = by_type(await gw.store.events_since(0, 5000, cp_id=DAWN))
    assert ev["session_learned"][0]["transaction_id"] == 1
    mvs = ev["meter_values"]
    assert len(mvs) == 8
    charging = [e for e in mvs if e["data"]["current"]["L1"] > 10]
    assert len(charging) == 6
    # a single-phase session runs on the box's L1 (verified on Aura and Dawn)
    assert all(e["data"]["current"]["L2"] == 0.0 and e["data"]["current"]["L3"] == 0.0 for e in charging)
    assert all(14.9 < e["data"]["current"]["L1"] < 15.3 for e in charging)
    ver = ev["limit_verification"]
    assert [(v["data"]["old_verdict"], v["data"]["verdict"]) for v in ver] == [("under", "ok")]
    snap = await gw.one_charger_snapshot(DAWN)
    c1 = snap["connectors"][0]
    assert c1["verification"]["verdict"] == "ok" and c1["verification"]["detail"].startswith("15.1 A of 16 A, 1 phase")
    assert c1["voltage"]["L2"] == 0.0                     # Dawn reports 0 V on unused phases


# --- synthetic edge cases the lab predicted -----------------------------------

async def test_stop_transaction_for_unknown_transaction(gw):
    # Dawn's transaction was stopped from the Tesla app while the server was
    # down; the StopTransaction arrives for an id nobody here has seen.
    msgs = [synthetic("2026-08-26T15:00:00Z", "StopTransaction",
                      {"transactionId": 42, "meterStop": 16930000, "timestamp": "2026-08-26T14:58:00Z",
                       "reason": "Remote"})]
    await replay(gw, DAWN, msgs, config=DAWN_CONFIG)
    ev = by_type(await gw.store.events_since(0, 5000, cp_id=DAWN))
    end = ev["session_end"][0]
    assert end["transaction_id"] == 42 and end["connector_id"] is None
    assert end["data"]["wh_delivered"] is None and end["data"]["meter_stop_wh"] == 16930000
    assert end["data"]["reason"] == "Remote" and end["data"]["inferred"] is False
    tx = await gw.store.get_transaction(DAWN, 42)
    assert tx["learned"] and tx["connector_id"] is None and tx["stopped_at"] is not None
    assert await gw.store.peek_next_transaction_id() == 43


async def test_inferred_close_then_definitive_stop(gw):
    msgs = [
        synthetic("2026-09-01T10:00:00Z", "BootNotification", {"chargePointModel": "AURA", "chargePointVendor": "Charge Amps"}),
        synthetic("2026-09-01T10:00:01Z", "StartTransaction",
                  {"connectorId": 1, "idTag": "T", "meterStart": 1000, "timestamp": "2026-09-01T10:00:01Z"}),
        # the box reports Available before we ever hear StopTransaction
        synthetic("2026-09-01T10:10:00Z", "StatusNotification", {"connectorId": 1, "errorCode": "NoError", "status": "Available"}),
        synthetic("2026-09-01T10:10:05Z", "StopTransaction",
                  {"transactionId": 1, "meterStop": 3500, "timestamp": "2026-09-01T10:09:59Z", "reason": "EVDisconnected"}),
        # a duplicate stop is ignored
        synthetic("2026-09-01T10:10:06Z", "StopTransaction",
                  {"transactionId": 1, "meterStop": 3500, "timestamp": "2026-09-01T10:09:59Z", "reason": "EVDisconnected"}),
    ]
    await replay(gw, "SYN-1", msgs)
    ev = by_type(await gw.store.events_since(0, 5000, cp_id="SYN-1"))
    ends = ev["session_end"]
    assert [e["data"]["inferred"] for e in ends] == [True, False]
    assert ends[0]["data"]["reason"] == "inferred: connector Available" and ends[0]["data"]["wh_delivered"] == 0
    assert ends[1]["data"]["wh_delivered"] == 2500 and ends[1]["data"]["reason"] == "EVDisconnected"
    tx = await gw.store.get_transaction("SYN-1", 1)
    assert tx["meter_stop_wh"] == 3500 and tx["stop_reason"] == "EVDisconnected"
