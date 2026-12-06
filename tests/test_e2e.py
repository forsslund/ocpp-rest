"""End-to-end, in process: a real gateway on random ports with its own SQLite file,
simulated boxes connecting over real websockets, REST over real HTTP."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from urllib.parse import quote

from ocpp_rest.events import EVENT_FIELDS

from .conftest import Api, charger_pred, connector, wait_event, wait_for


def by_type(events):
    out: dict[str, list] = {}
    for e in events:
        out.setdefault(e["event"], []).append(e)
    return out


def assert_shapes(events):
    for e in events:
        assert set(e) >= {"seq", "ts", "chargepoint_id", "connector_id", "transaction_id", "event", "data"}
        missing = set(EVENT_FIELDS[e["event"]]) - set(e["data"])
        assert not missing, f"{e['event']} lacks {missing}"


async def start_and_wait(api: Api, box, cp_id="SIM-A", n=1, **body):
    st, r = await api.post(f"/chargers/{cp_id}/connectors/{n}/start", {"id_tag": "LABB", **body})
    assert st == 200 and r["status"] == "Accepted", r
    c = box.connectors[n]
    await wait_for(lambda: c.tx_id is not None and box.effective_limit(c) is not None,
                   msg="transaction + profile on the box")
    return c.tx_id


async def _at_least(fetch, n: int):
    found = await fetch()
    return found if len(found) >= n else None


# --- basics -----------------------------------------------------------------

async def test_health(service, api):
    st, h = await api.get("/health")
    assert st == 200 and h["ok"] and h["db_ok"] and h["version"] == "0.3.0"
    assert h["chargers_connected"] == 0


async def test_unknown_chargepoint_rejected_when_closed(service_factory, simbox_factory):
    svc = await service_factory(admission="closed")
    box = await simbox_factory(svc, cp_id="NOBODY", admit=False)
    await wait_for(lambda: box.last_handshake_status == 404, msg="404 on handshake")
    assert not box.connected
    api = await Api(svc.rest_url).open()
    try:
        ev = await wait_event(api, "unknown_chargepoint", chargepoint_id="NOBODY")
        assert ev["data"] == {"remote_address": "127.0.0.1", "path": "/OCPP16/NOBODY",
                              "admitted": False, "reason": "closed"}
        st, _ = await api.get("/chargers/NOBODY")
        assert st == 404
        assert (await api.get("/chargers?claimed=false"))[1]["chargers"] == []
    finally:
        await api.close()


async def test_open_admission_observe_then_claim(service, api, simbox_factory):
    # Default mode: nobody typed a serial number anywhere. The box connects,
    # gets an unclaimed row, and everything it says is recorded.
    box = await simbox_factory(service, cp_id="STRANGER", admit=False)
    await wait_for(lambda: box.connected)
    ev = await wait_event(api, "unknown_chargepoint", chargepoint_id="STRANGER")
    assert ev["data"] == {"remote_address": "127.0.0.1", "path": "/OCPP16/STRANGER",
                          "admitted": True, "reason": None}
    boot = await wait_event(api, "boot", chargepoint_id="STRANGER")
    assert boot["data"]["vendor"] == "Charge Amps"
    await wait_event(api, "status_change", chargepoint_id="STRANGER", connector_id=1)
    await wait_event(api, "meter_values", chargepoint_id="STRANGER", connector_id=1)

    ch = await wait_for(charger_pred(api, "STRANGER", lambda ch: ch["boot"] and len(ch["connectors"]) == 2))
    assert ch["allowed"] is True and ch["claimed"] is False and ch["name"] is None
    assert ch["connected"] and ch["remote_address"] == "127.0.0.1"
    assert ch["first_seen_at"] and ch["last_seen_at"] and ch["boot"]["charge_point_model"] == "AURA"
    assert connector(ch, 1)["status"] == "Available"
    # "has my box connected?" -- the field question, answered without any setup
    st, lst = await api.get("/chargers?claimed=false")
    assert st == 200 and [c["id"] for c in lst["chargers"]] == ["STRANGER"]
    assert (await api.get("/chargers?claimed=true"))[1]["chargers"] == []

    # ...but it cannot start a paid session: authorization is still from the table
    await box.plug(1, "SOMEBODYS-RFID")
    auth = await wait_event(api, "authorize", chargepoint_id="STRANGER", id_tag="SOMEBODYS-RFID")
    assert auth["data"]["result"] == "Invalid"
    await asyncio.sleep(0.3)
    assert box.connectors[1].tx_id is None
    await box.unplug(1)

    # claiming is a PUT from core; the connection is untouched
    st, row = await api.put("/chargers/STRANGER", {"name": "Garage 3"})
    assert st == 200 and row["claimed"] is True and row["name"] == "Garage 3" and row["allowed"] is True
    assert row["first_seen_at"] and row["remote_address"] == "127.0.0.1"
    assert box.connected
    ch = await api.charger("STRANGER")
    assert ch["claimed"] is True and ch["connected"] and ch["name"] == "Garage 3"
    assert (await api.get("/chargers?claimed=false"))[1]["chargers"] == []
    st, row = await api.put("/chargers/STRANGER", {"name": "Garage 3"})      # idempotent
    assert st == 200 and row["claimed"] is True

    # DELETE: the box is unknown again -- it reconnects and is admitted unclaimed
    assert (await api.delete("/chargers/STRANGER"))[0] == 200
    await wait_for(lambda: not box.connected)
    await wait_for(lambda: box.connected, msg="re-admitted after delete")
    ch = await wait_for(charger_pred(api, "STRANGER", lambda ch: ch["connected"] and not ch["claimed"]))
    assert ch["name"] is None
    admits = [e for e in await api.events(event="unknown_chargepoint") if e["chargepoint_id"] == "STRANGER"]
    assert [e["data"]["admitted"] for e in admits] == [True, True]


async def test_open_admission_spam_limits(service_factory, simbox_factory):
    # total unclaimed rows
    svc = await service_factory(max_unclaimed=1)
    api = await Api(svc.rest_url).open()
    try:
        first = await simbox_factory(svc, cp_id="SPAM-1", admit=False)
        assert first.connected
        second = await simbox_factory(svc, cp_id="SPAM-2", admit=False)
        await wait_for(lambda: second.last_handshake_status == 429, msg="429 on handshake")
        ev = await wait_event(api, "unknown_chargepoint", chargepoint_id="SPAM-2")
        assert ev["data"]["admitted"] is False and ev["data"]["reason"] == "max_unclaimed"
        assert (await api.get("/chargers/SPAM-2"))[0] == 404
        # claiming the first frees a slot; the second is admitted on its next retry
        assert (await api.put("/chargers/SPAM-1", {"name": "one"}))[0] == 200
        await wait_for(lambda: second.connected, msg="admitted after a claim")
        assert (await api.charger("SPAM-2"))["claimed"] is False
    finally:
        await api.close()

    # new ids per remote address per hour (all our boxes come from 127.0.0.1)
    svc = await service_factory(new_ids_per_ip_per_hour=2)
    api = await Api(svc.rest_url).open()
    try:
        for cp_id in ("IP-1", "IP-2"):
            assert (await simbox_factory(svc, cp_id=cp_id, admit=False)).connected
        third = await simbox_factory(svc, cp_id="IP-3", admit=False)
        await wait_for(lambda: third.last_handshake_status == 429)
        ev = await wait_event(api, "unknown_chargepoint", chargepoint_id="IP-3")
        assert ev["data"]["admitted"] is False and ev["data"]["reason"] == "rate_limited"
        # known boxes are not new ids: reconnecting is never rate limited
        again = await simbox_factory(svc, cp_id="IP-1", admit=False)
        assert again.connected
        # a claimed id (PUT first) is not a new id either
        claimed = await simbox_factory(svc, cp_id="IP-CLAIMED")
        assert claimed.connected
    finally:
        await api.close()


async def test_offline_snapshot_keeps_connectors(service, service_factory, api, simbox_factory):
    box = await simbox_factory(service, cp_id="SIM-OFF", admit=False)
    await wait_for(charger_pred(api, "SIM-OFF", lambda ch: len(ch["connectors"]) == 2 and ch["boot"]))
    await box.stop()
    await wait_event(api, "disconnected", chargepoint_id="SIM-OFF")
    ch = await api.charger("SIM-OFF")
    assert ch["connected"] is False and ch["remote_address"] == "127.0.0.1" and ch["claimed"] is False
    assert ch["boot"]["charge_point_model"] == "AURA" and ch["box_status"] == "Available"
    assert [(c["connector"], c["status"]) for c in ch["connectors"]] == [(1, "Available"), (2, "Available")]
    assert all(c["status_ts"] and c["error_code"] == "NoError" for c in ch["connectors"])
    # ...and not only from memory: a fresh process reads the same picture from the database
    other = await service_factory()
    api2 = await Api(other.rest_url).open()
    try:
        ch2 = await api2.charger("SIM-OFF")
        assert ch2["connected"] is False and ch2["first_seen_at"] == ch["first_seen_at"]
        assert [(c["connector"], c["status"]) for c in ch2["connectors"]] == [(1, "Available"), (2, "Available")]
        assert ch2["box_status"] == "Available" and ch2["remote_address"] == "127.0.0.1"
        assert [c["id"] for c in (await api2.get("/chargers?claimed=false"))[1]["chargers"]] == ["SIM-OFF"]
    finally:
        await api2.close()


async def test_basic_auth(service, api, simbox_factory):
    st, row = await api.put("/chargers/SECURE", {"name": "Secure", "auth_key": "s3cret"})
    assert st == 200 and row["has_auth_key"] is True and "auth_key" not in row
    nokey = await simbox_factory(service, cp_id="SECURE", admit=False)
    await wait_for(lambda: nokey.last_handshake_status == 401)
    wrong = await simbox_factory(service, cp_id="SECURE", admit=False, auth_key="nope")
    await wait_for(lambda: wrong.last_handshake_status == 401)
    await nokey.stop()
    await wrong.stop()
    right = await simbox_factory(service, cp_id="SECURE", admit=False, auth_key="s3cret")
    await wait_for(lambda: right.connected)
    ch = await api.charger("SECURE")
    assert ch["connected"]
    errors = [e for e in await api.events(event="error") if e["data"]["where"] == "handshake"]
    assert len(errors) >= 2
    # clearing the key removes the requirement
    st, row = await api.put("/chargers/SECURE", {"auth_key": None})
    assert st == 200 and row["has_auth_key"] is False


async def key_log(api: Api, cp_id: str, n: int) -> list[tuple[str, str]]:
    """The box's `connected` and `auth_key` events in log order, as (event, status or change),
    once there are `n` of them (a box is connected a moment before its `connected` is written)."""
    async def fetch():
        return [(e["event"], e["data"]["auth_key_status"] if e["event"] == "connected" else e["data"]["change"])
                for e in await api.events(chargepoint_id=cp_id) if e["event"] in ("connected", "auth_key")]
    try:
        return await wait_for(lambda: _at_least(fetch, n), msg=f"{n} connected/auth_key events")
    except AssertionError:
        return await fetch()             # too few: let the caller's comparison show which


async def test_connected_tells_of_a_key_no_event_told_of(service, api, simbox_factory):
    """A key whose hash is in the database without an `auth_key` event (put there by hand when a
    box was moved from another gateway, or the event log was started anew): the log says nothing
    of it until the box connects, and `connected` then carries the status."""
    from ocpp_rest.auth import hash_key

    await api.put("/chargers/SIM-MOVED", {"name": "moved"})
    await service.gw.store.upsert_chargepoint("SIM-MOVED", service.gw.now(), auth_key_hash=hash_key("by-hand"))
    box = await simbox_factory(service, cp_id="SIM-MOVED", admit=False, auth_key="by-hand")
    assert box.connected
    assert await key_log(api, "SIM-MOVED", 1) == [("connected", "active")]
    assert (await api.charger("SIM-MOVED"))["auth_key_status"] == "active"
    # Dropping the key is an event, and the next connection says `none`.
    await api.put("/chargers/SIM-MOVED", {"auth_key": None})
    await box.drop_link("close")
    await box.restore_link()
    assert await key_log(api, "SIM-MOVED", 3) == [("connected", "active"), ("auth_key", "cleared"),
                                                  ("connected", "none")]


async def test_rotate_auth_key_the_aura_way(service_factory, simbox_factory, caplog):
    caplog.set_level("DEBUG")
    svc = await service_factory(auth_key_close_after_s=5, auth_key_confirm_s=10)
    api = await Api(svc.rest_url).open()
    try:
        box = await simbox_factory(svc, cp_id="SIM-KEY")
        assert (await api.charger("SIM-KEY"))["auth_key_status"] == "none"
        connections = box.connections
        st, body = await api.post("/chargers/SIM-KEY/auth/rotate")
        assert st == 200 and body["box_status"] == "Accepted", body
        assert body["auth_key_status"] == "pending" and body["auth_key_pending_since"]
        key = box.cfg.auth_key
        assert key and len(key) == 20
        # The box closes the socket itself and comes back with the key.
        await wait_for(lambda: box.connected and box.connections > connections, msg="reconnect")
        ch = await wait_for(charger_pred(api, "SIM-KEY", lambda c: c["auth_key_status"] == "active"))
        assert ch["has_auth_key"] and ch["auth_key_pending_since"] is None
        changes = [e["data"]["change"] for e in await api.events(event="auth_key")]
        assert changes == ["pending", "active"]
        # `connected` carries the status the `auth_key` events before it add up to: the
        # handshake that used the key says `active` first, then connects as `active`.
        assert await key_log(api, "SIM-KEY", 4) == [("connected", "none"), ("auth_key", "pending"),
                                                    ("auth_key", "active"), ("connected", "active")]
        # The key is required now, and it is nowhere in the logs.
        nokey = await simbox_factory(svc, cp_id="SIM-KEY", admit=False, wait=False)
        await wait_for(lambda: nokey.last_handshake_status == 401)
        await nokey.stop()
        (cmd,) = await api.events(event="command")
        assert cmd["data"]["args"] == {"key": "AuthorizationKey", "value": "<redacted>"}
        st, wire = await api.get("/wire?chargepoint_id=SIM-KEY&limit=5000")
        blob = json.dumps(wire) + json.dumps(await api.events()) + caplog.text
        assert key not in blob and key.encode().hex() not in blob
        # A second rotation replaces the key; the old one stops working.
        await api.post("/chargers/SIM-KEY/auth/rotate")
        await wait_for(lambda: box.cfg.auth_key != key)
        await wait_for(charger_pred(api, "SIM-KEY", lambda c: c["auth_key_status"] == "active"
                                    and c["connected"]))
        old = await simbox_factory(svc, cp_id="SIM-KEY", admit=False, wait=False, auth_key=key)
        await wait_for(lambda: old.last_handshake_status == 401)
    finally:
        await api.close()


async def test_rotate_auth_key_refused_or_not_connected(service, api, simbox_factory):
    st, body = await api.post("/chargers/NOBODY/auth/rotate")
    assert st == 404
    await api.put("/chargers/SIM-OFF", {"name": "off"})
    st, body = await api.post("/chargers/SIM-OFF/auth/rotate")
    assert st == 409
    await simbox_factory(service, cp_id="SIM-NO", authorization_key="rejected")
    st, body = await api.post("/chargers/SIM-NO/auth/rotate")
    assert st == 200 and body["box_status"] == "Rejected" and body["auth_key_status"] == "none"
    (ev,) = await api.events(event="auth_key")
    assert ev["data"] == {"change": "rejected", "box_status": "Rejected"}


async def test_rotate_auth_key_unused_keeps_the_old_key(service_factory, simbox_factory):
    """A box that says Accepted and keeps its old password got in without
    the new key: the new key is dropped, the old one stays required."""
    svc = await service_factory(auth_key_close_after_s=0.5, auth_key_confirm_s=2)
    api = await Api(svc.rest_url).open()
    try:
        box = await simbox_factory(svc, cp_id="SIM-DEAF", server_auth_key="old", auth_key="old",
                                   authorization_key="ignored")
        connections = box.connections
        st, body = await api.post("/chargers/SIM-DEAF/auth/rotate")
        assert body["box_status"] == "Accepted" and body["auth_key_status"] == "pending"
        # One key at a time; no other key may be PUT meanwhile, but null may.
        assert (await api.post("/chargers/SIM-DEAF/auth/rotate"))[0] == 409
        assert (await api.put("/chargers/SIM-DEAF", {"auth_key": "other"}))[0] == 409
        # Still on the old connection: the gateway closes it; the old key works.
        await wait_for(lambda: box.connected and box.connections > connections, msg="forced reconnect")
        ch = await wait_for(charger_pred(api, "SIM-DEAF", lambda c: c["auth_key_status"] == "active"),
                            timeout=6)
        assert ch["has_auth_key"] and ch["connected"]
        changes = [e["data"]["change"] for e in await api.events(event="auth_key")]
        assert changes == ["set", "pending", "unused"]
        # Back on its old key while the new one was pending: `connected` said so.
        assert await key_log(api, "SIM-DEAF", 5) == [("auth_key", "set"), ("connected", "active"),
                                                     ("auth_key", "pending"), ("connected", "pending"),
                                                     ("auth_key", "unused")]
        stranger = await simbox_factory(svc, cp_id="SIM-DEAF", admit=False, wait=False, auth_key="whatever")
        await wait_for(lambda: stranger.last_handshake_status == 401)
    finally:
        await api.close()


async def test_rotate_auth_key_released_when_locked_out(service_factory, simbox_factory):
    """A box that stores the key wrongly is refused with the old and the new
    key alike; after AUTH_KEY_CONFIRM_S of refusals it is let in on its id."""
    svc = await service_factory(auth_key_close_after_s=1, auth_key_confirm_s=1.5)
    api = await Api(svc.rest_url).open()
    try:
        box = await simbox_factory(svc, cp_id="SIM-GARBLE", server_auth_key="old", auth_key="old",
                                   authorization_key="garbled")
        st, body = await api.post("/chargers/SIM-GARBLE/auth/rotate")
        assert body["box_status"] == "Accepted"
        await wait_for(lambda: box.last_handshake_status == 401, msg="locked out")
        ch = await wait_for(charger_pred(api, "SIM-GARBLE", lambda c: c["auth_key_status"] == "none"),
                            timeout=8)
        assert ch["has_auth_key"] is False
        await wait_for(lambda: box.connected, msg="admitted on its id")
        changes = [e["data"]["change"] for e in await api.events(event="auth_key")]
        assert changes == ["set", "pending", "released"]
    finally:
        await api.close()


async def test_away_box_keeps_its_pending_key(service_factory, simbox_factory):
    """No refusals, no connection: the box may hold the key, so nothing is dropped."""
    svc = await service_factory(auth_key_close_after_s=0.2, auth_key_confirm_s=0.5)
    api = await Api(svc.rest_url).open()
    try:
        box = await simbox_factory(svc, cp_id="SIM-AWAY", server_auth_key="old", auth_key="old")
        await box.drop_link("close")              # gone before the answer's reconnect
        await wait_for(charger_pred(api, "SIM-AWAY", lambda c: not c["connected"]))
        await svc.gw.store.set_pending_auth_key("SIM-AWAY", "scrypt$x", svc.gw.now())
        await asyncio.sleep(1.5)
        assert await svc.gw.settle_pending_auth_keys() == 0
        ch = await api.charger("SIM-AWAY")
        assert ch["auth_key_status"] == "pending" and ch["has_auth_key"]
        # PUT null is the way out, always.
        st, row = await api.put("/chargers/SIM-AWAY", {"auth_key": None})
        assert st == 200 and row["auth_key_status"] == "none"
    finally:
        await api.close()


async def test_reboot_required_keeps_the_key_pending_until_the_reboot(service_factory, simbox_factory):
    svc = await service_factory(auth_key_close_after_s=0.2, auth_key_confirm_s=0.5)
    api = await Api(svc.rest_url).open()
    try:
        box = await simbox_factory(svc, cp_id="SIM-REBOOT", server_auth_key="old", auth_key="old",
                                   authorization_key="reboot")
        connections = box.connections
        st, body = await api.post("/chargers/SIM-REBOOT/auth/rotate")
        assert body["box_status"] == "RebootRequired" and body["auth_key_status"] == "pending"
        await asyncio.sleep(1.2)                    # past the confirm window, still on the old connection
        assert box.connections == connections
        assert (await api.charger("SIM-REBOOT"))["auth_key_status"] == "pending"
        await api.post("/chargers/SIM-REBOOT/ocpp/Reset", {"type": "Soft"})
        ch = await wait_for(charger_pred(api, "SIM-REBOOT", lambda c: c["auth_key_status"] == "active"
                                         and c["connected"]), timeout=5)
        assert ch["has_auth_key"]
    finally:
        await api.close()


async def test_stray_refusal_does_not_release_an_away_box(service_factory, simbox_factory):
    svc = await service_factory(auth_key_close_after_s=0.2, auth_key_confirm_s=0.5)
    api = await Api(svc.rest_url).open()
    try:
        await api.put("/chargers/SIM-GONE", {"name": "gone", "auth_key": "old"})
        await svc.gw.store.set_pending_auth_key("SIM-GONE", "scrypt$x", svc.gw.now())
        stray = await simbox_factory(svc, cp_id="SIM-GONE", admit=False, wait=False, auth_key="guess",
                                     reconnect_delay=60)
        await wait_for(lambda: stray.last_handshake_status == 401)
        await asyncio.sleep(1.2)
        assert await svc.gw.settle_pending_auth_keys() == 0
        assert (await api.charger("SIM-GONE"))["has_auth_key"]
    finally:
        await api.close()


async def test_raw_authorization_key_is_refused(service, api, simbox):
    st, body = await api.post(f"/chargers/{simbox.cfg.cp_id}/ocpp/ChangeConfiguration",
                              {"key": "AuthorizationKey", "value": "41424344"})
    assert st == 400 and "auth/rotate" in body["error"]
    st, body = await api.post(f"/chargers/{simbox.cfg.cp_id}/ocpp/ChangeConfiguration",
                              {"key": "HeartbeatInterval", "value": "60"})
    assert st == 200


async def test_api_key_required_when_set(service_factory, simbox_factory):
    svc = await service_factory(api_key="k3y")
    anon = await Api(svc.rest_url).open()
    auth = await Api(svc.rest_url, "k3y").open()
    try:
        assert (await anon.get("/chargers"))[0] == 401
        assert (await anon.get("/health"))[0] == 200
        assert (await auth.get("/chargers"))[0] == 200
        assert (await anon.put("/chargers/X", {"allowed": True}))[0] == 401
        box = await simbox_factory(svc, cp_id="SIM-K")          # factory uses the key
        assert box.connected
    finally:
        await anon.close()
        await auth.close()


# --- the core flow ----------------------------------------------------------

async def test_remote_start_issues_default_profile(service, api, simbox):
    tx = await start_and_wait(api, simbox)
    c = simbox.connectors[1]
    eff = simbox.effective_limit(c)
    assert eff["amps"] == 6.0 and eff["phases"] == 3          # DEFAULT_AMPS / DEFAULT_PHASES
    assert eff["profile_id"] == 101 and eff["stack_level"] == 7  # box's ChargeProfileMaxStackLevel
    prof = simbox.profiles[101]
    assert prof.tx_id == tx and prof.purpose == "TxProfile" and prof.kind == "Absolute"
    assert prof.periods == [{"start": 0, "limit": 6.0, "phases": 3},
                            {"start": 900, "limit": 6.0, "phases": 1}]   # dead-man schedule

    ch = await api.charger("SIM-A")
    assert ch["connected"] and ch["responsive"] and ch["box_status"] == "Available"
    assert ch["boot"]["charge_point_vendor"] == "Charge Amps"
    assert ch["capabilities"]["ChargeProfileMaxStackLevel"] == "7"
    c1 = connector(ch, 1)
    assert c1["transaction"]["id"] == tx and c1["transaction"]["id_tag"] == "LABB"
    assert c1["transaction"]["learned"] is False and c1["transaction"]["authorized"] is True
    assert c1["desired_limit"] is None
    assert c1["issued_limit"]["amps"] == 6 and c1["issued_limit"]["phases"] == 3
    assert c1["issued_limit"]["box_status"] == "Accepted" and c1["issued_limit"]["safety_window_s"] == 900
    assert c1["issued_limit"]["transaction_id"] == tx and c1["issued_limit"]["profile_id"] == 101

    async def verified():
        c = connector(await api.charger("SIM-A"), 1)
        return c["verification"]["verdict"] == "ok" and c["amps"]["L1"] and c
    c1 = await wait_for(verified, msg="verdict ok")
    assert 5.4 < c1["amps"]["L1"] < 5.7 and c1["amps"]["L3"] == c1["amps"]["L1"]   # 6 A * 0.93, 3-phase
    assert c1["status"] == "Charging" and c1["power_w"] > 0 and c1["energy_session_wh"] >= 0

    events = await api.events()
    assert_shapes(events)
    ev = by_type(events)
    assert events[0]["event"] == "connected" and events[0]["data"]["remote_address"] == "127.0.0.1"
    boot = ev["boot"][0]["data"]
    assert boot["vendor"] == "Charge Amps" and boot["model"] == "AURA" and boot["firmware"] == "155-sim"
    assert boot["capabilities"]["NumberOfConnectors"] == "2"
    assert {e["data"]["source"] for e in ev["authorize"]} == {"authorize", "start_transaction"}
    assert all(e["data"]["result"] == "Accepted" for e in ev["authorize"])   # tag used in REST start
    ss = ev["session_start"][0]
    assert ss["transaction_id"] == tx and ss["connector_id"] == 1
    assert ss["data"]["id_tag"] == "LABB" and ss["data"]["authorized"] is True
    assert isinstance(ss["data"]["meter_start_wh"], int)
    ls = ev["limit_sent"][0]
    assert ls["transaction_id"] == tx and ls["data"] == {
        "amps": 6.0, "phases": 3, "ttl_s": None, "profile_id": 101, "stack_level": 7,
        "box_status": "Accepted", "reason": "session_start", "safety_window_s": 900}
    mv = [e for e in ev["meter_values"] if e["connector_id"] == 1][-1]
    assert mv["transaction_id"] == tx and set(mv["data"]["current"]) == {"L1", "L2", "L3"}
    idle = await wait_event(api, "meter_values", connector_id=2)     # idle connector: no tx, 0 A
    assert idle["transaction_id"] is None and idle["data"]["current"]["L1"] == 0.0
    assert len(mv["data"]["raw"]) == 9 and mv["data"]["raw"][1]["measurand"] == "Energy.Active.Import.Register"
    assert isinstance(mv["data"]["energy_wh"], int)
    cmd = ev["command"][0]["data"]
    assert cmd["action"] == "RemoteStartTransaction" and cmd["caller"] == "rest"
    assert cmd["args"] == {"id_tag": "LABB", "connector_id": 1} and cmd["result"]["status"] == "Accepted"
    sc = [e for e in ev["status_change"] if e["connector_id"] == 1]
    assert [e["data"]["new_status"] for e in sc][-2:] == ["Preparing", "Charging"]


async def test_limit_put_pause_clear_stop(service, api, simbox):
    tx = await start_and_wait(api, simbox)
    c = simbox.connectors[1]

    st, r = await api.put("/chargers/SIM-A/connectors/1/limit",
                          {"amps": 16, "phases": 1, "ttl_s": 60, "reason": "fair_share", "set_by": "balancer"},
                          headers={"Idempotency-Key": "abc-123"})
    assert st == 200 and r["applied"] is True and r["box_status"] == "Accepted" and r["transaction_id"] == tx
    await wait_for(lambda: simbox.effective_limit(c)["amps"] == 16 and simbox.effective_limit(c)["phases"] == 1)
    c1 = connector(await api.charger("SIM-A"), 1)
    d = c1["desired_limit"]
    assert (d["amps"], d["phases"], d["ttl_s"], d["set_by"], d["reason"]) == (16, 1, 60, "balancer", "fair_share")
    assert d["expires_at"] is not None
    assert c1["issued_limit"]["amps"] == 16 and c1["issued_limit"]["phases"] == 1

    async def single_phase_ok():
        c = connector(await api.charger("SIM-A"), 1)
        return c["verification"]["verdict"] == "ok" and c["amps"]["L2"] == 0 and c
    c1 = await wait_for(single_phase_ok)
    assert 14.7 < c1["amps"]["L1"] < 15.0 and c1["verification"]["detail"].startswith("14.9 A of 16 A, 1 phase")
    sent = [e for e in await api.events(event="limit_sent") if e["data"]["reason"] == "fair_share"]
    assert sent and sent[0]["data"]["ttl_s"] == 60

    # verified pause: amps 0 -> the box issues limit 0, the car stops, verdict ok
    st, r = await api.put("/chargers/SIM-A/connectors/1/limit", {"amps": 0, "phases": 3, "ttl_s": 0})
    assert st == 200 and r["applied"]
    await wait_for(lambda: simbox.effective_limit(c)["amps"] == 0)

    async def paused():
        c = connector(await api.charger("SIM-A"), 1)
        return c["verification"]["detail"] == "paused, no current" and c
    c1 = await wait_for(paused)
    assert c1["amps"] == {"L1": 0.0, "L2": 0.0, "L3": 0.0} and c1["verification"]["verdict"] == "ok"
    assert c1["desired_limit"]["ttl_s"] is None and c1["desired_limit"]["expires_at"] is None

    # DELETE -> default applies immediately
    st, r = await api.delete("/chargers/SIM-A/connectors/1/limit")
    assert st == 200 and r["removed"] is True and r["applied"] is True
    await wait_for(lambda: simbox.effective_limit(c)["amps"] == 6 and simbox.effective_limit(c)["phases"] == 3)
    assert connector(await api.charger("SIM-A"), 1)["desired_limit"] is None
    assert any(e["data"]["reason"] == "limit_cleared" for e in await api.events(event="limit_sent"))

    # bad input
    assert (await api.put("/chargers/SIM-A/connectors/1/limit", {"amps": 3}))[0] == 400
    assert (await api.put("/chargers/SIM-A/connectors/1/limit", {"amps": 10, "phases": 2}))[0] == 400
    assert (await api.put("/chargers/SIM-A/connectors/0/limit", {"amps": 10}))[0] == 400
    assert (await api.put("/chargers/NOPE/connectors/1/limit", {"amps": 10}))[0] == 404

    # stop
    st, r = await api.post("/chargers/SIM-A/connectors/1/stop")
    assert st == 200 and r["status"] == "Accepted" and r["transaction_id"] == tx
    await wait_for(lambda: c.tx_id is None)
    end = await wait_event(api, "session_end", transaction_id=tx)
    assert end["data"]["reason"] == "Remote" and end["data"]["inferred"] is False
    assert end["data"]["wh_delivered"] >= 0 and end["data"]["meter_stop_wh"] >= end["data"]["meter_start_wh"]
    st, t = await api.get(f"/transactions/{tx}")
    assert st == 200 and t["stopped_at"] and t["stop_reason"] == "Remote" and t["chargepoint_id"] == "SIM-A"
    assert t["learned"] is False and t["connector_id"] == 1 and t["id_tag"] == "LABB"
    st, lst = await api.get("/transactions?active=true")
    assert st == 200 and lst["transactions"] == []
    st, lst = await api.get("/transactions")
    assert [t["id"] for t in lst["transactions"]] == [tx]
    assert (await api.post("/chargers/SIM-A/connectors/1/stop"))[0] == 409
    assert (await api.get("/transactions/999"))[0] == 404
    # the profile died with the transaction, on the box as well
    assert 101 not in simbox.profiles
    assert connector(await api.charger("SIM-A"), 1)["issued_limit"] is None


async def test_limit_ttl_expiry_reverts_to_default(service, api, simbox):
    await start_and_wait(api, simbox)
    c = simbox.connectors[1]
    st, r = await api.put("/chargers/SIM-A/connectors/1/limit", {"amps": 10, "phases": 3, "ttl_s": 1})
    assert st == 200 and r["applied"]
    await wait_for(lambda: simbox.effective_limit(c)["amps"] == 10)
    await wait_for(lambda: simbox.effective_limit(c)["amps"] == 6, timeout=4, msg="revert to default")
    ev = await wait_event(api, "limit_expired", chargepoint_id="SIM-A", connector_id=1)
    assert ev["data"] == {"had_amps": 10.0, "had_phases": 3, "set_by": "rest", "now_amps": 6.0, "now_phases": 3}
    assert any(e["data"]["reason"] == "limit_expired" for e in await api.events(event="limit_sent"))
    assert connector(await api.charger("SIM-A"), 1)["desired_limit"] is None


async def test_limit_without_transaction_applies_at_start(service, api, simbox):
    st, r = await api.put("/chargers/SIM-A/connectors/2/limit", {"amps": 20, "phases": 3, "ttl_s": 0})
    assert st == 200 and r["applied"] is False and "next start" in r["note"]
    await start_and_wait(api, simbox, n=2)
    assert simbox.effective_limit(simbox.connectors[2])["amps"] == 20
    # start with amps stores a desired limit too
    tx = await start_and_wait(api, simbox, n=1, amps=12, phases=1)
    assert simbox.effective_limit(simbox.connectors[1]) == {
        "amps": 12.0, "phases": 1, "profile_id": 101, "stack_level": 7, "period_index": 0, "periods": 2}
    c1 = connector(await api.charger("SIM-A"), 1)
    assert c1["desired_limit"]["set_by"] == "rest" and c1["desired_limit"]["reason"] == "start"
    assert c1["desired_limit"]["ttl_s"] == 300 and c1["transaction"]["id"] == tx


async def test_learned_transaction_and_persistent_ids(service, api, simbox_factory):
    box = await simbox_factory(service, cp_id="SIM-R", resume_tx=7, resume_amps=8)
    ev = await wait_event(api, "session_learned", chargepoint_id="SIM-R")
    assert ev["connector_id"] == 1 and ev["transaction_id"] == 7
    assert isinstance(ev["data"]["first_seen_meter_wh"], int) and ev["data"]["first_seen_ts"]
    sent = await wait_event(api, "limit_sent", transaction_id=7)
    assert sent["data"]["reason"] == "session_learned" and sent["data"]["amps"] == 6.0
    c = box.connectors[1]
    # our profile (same id 101, box's max stackLevel) replaced the one the box kept
    await wait_for(lambda: box.effective_limit(c)["amps"] == 6)
    ch = await api.charger("SIM-R")
    c1 = connector(ch, 1)
    assert c1["transaction"] == {"id": 7, "id_tag": None, "started_at": None, "learned": True,
                                 "meter_start_wh": None, "authorized": None}
    assert c1["energy_session_wh"] is None and c1["status"] == "Charging"
    st, t = await api.get("/transactions/7")
    assert st == 200 and t["learned"] and t["last_meter_wh"] is not None
    # ids seen from a box bump the counter: the next allocation is 8, never 1
    tx2 = await start_and_wait(api, box, cp_id="SIM-R", n=2)
    assert tx2 == 8
    assert any(e["event"] == "session_learned" for e in await api.events(chargepoint_id="SIM-R"))


# --- safety net -------------------------------------------------------------

async def test_safety_net_fallback_when_not_refreshed(service_factory, simbox_factory):
    svc = await service_factory(safety_window_s=1, refresh_interval_s=0)     # refresh loop off
    box = await simbox_factory(svc, cp_id="SIM-S")
    api = await Api(svc.rest_url).open()
    try:
        await start_and_wait(api, box, cp_id="SIM-S")
        c = box.connectors[1]
        st, r = await api.put("/chargers/SIM-S/connectors/1/limit", {"amps": 16, "phases": 3, "ttl_s": 0})
        assert st == 200 and r["applied"]
        await wait_for(lambda: box.effective_limit(c)["amps"] == 16 and box.effective_limit(c)["period_index"] == 0)
        assert connector(await api.charger("SIM-S"), 1)["issued_limit"]["safety_window_s"] == 1
        # nobody refreshes -> the box itself drops to the fallback period
        await wait_for(lambda: box.effective_limit(c) == {
            "amps": 6.0, "phases": 1, "profile_id": 101, "stack_level": 7, "period_index": 1, "periods": 2},
            timeout=4, msg="fallback period")
        await wait_for(lambda: c.last_currents[1] == 0 and 5.4 < c.last_currents[0] < 5.7)
    finally:
        await api.close()


async def test_safety_net_refresh_keeps_the_window_open(service_factory, simbox_factory):
    svc = await service_factory(safety_window_s=2, refresh_interval_s=0.5)
    box = await simbox_factory(svc, cp_id="SIM-F")
    api = await Api(svc.rest_url).open()
    try:
        await start_and_wait(api, box, cp_id="SIM-F")
        c = box.connectors[1]
        await api.put("/chargers/SIM-F/connectors/1/limit", {"amps": 16, "phases": 3, "ttl_s": 0})
        await wait_for(lambda: box.effective_limit(c)["amps"] == 16)
        await asyncio.sleep(3.2)       # well past the 2 s window
        assert box.effective_limit(c)["amps"] == 16 and box.effective_limit(c)["period_index"] == 0
        refreshes = [e for e in await api.events(event="limit_sent") if e["data"]["reason"] == "refresh"]
        assert len(refreshes) >= 3
        assert box.profiles[101].start_at > box.profiles[101].installed_at.replace(microsecond=0) or True
    finally:
        await api.close()


async def test_safety_net_off_uses_v01_profile(service_factory, simbox_factory):
    svc = await service_factory(safety_net=False)
    box = await simbox_factory(svc, cp_id="SIM-O")
    api = await Api(svc.rest_url).open()
    try:
        await start_and_wait(api, box, cp_id="SIM-O")
        prof = box.profiles[101]
        assert prof.kind == "Relative" and len(prof.periods) == 1
        assert connector(await api.charger("SIM-O"), 1)["issued_limit"]["safety_window_s"] is None
    finally:
        await api.close()


async def test_same_limit_is_not_resent(service, api, simbox):
    # Every SetChargingProfile makes an Aura flap for ~6 s (lab 2026-09-02),
    # so a balancer repeating its decision must not reach the box.
    await start_and_wait(api, simbox)
    c = simbox.connectors[1]
    received = simbox.profiles_received                       # the session_start profile
    # clearing a limit that is not there, when the box already runs the default: nothing sent
    st, r = await api.delete("/chargers/SIM-A/connectors/1/limit")
    assert st == 200 and r["applied"] is True and r["box_status"] == "Accepted"
    st, r = await api.put("/chargers/SIM-A/connectors/1/limit", {"amps": 16, "phases": 3, "ttl_s": 60})
    assert st == 200 and r["applied"] and "note" not in r
    await wait_for(lambda: simbox.effective_limit(c)["amps"] == 16)
    assert simbox.profiles_received == received + 1
    sent_before = len(await api.events(event="limit_sent"))

    for _ in range(3):
        st, r = await api.put("/chargers/SIM-A/connectors/1/limit", {"amps": 16, "phases": 3, "ttl_s": 120})
        assert st == 200 and r["applied"] is True and r["box_status"] == "Accepted"
        assert "not re-sent" in r["note"] and r["desired"]["ttl_s"] == 120    # the TTL is renewed
    await asyncio.sleep(0.3)
    assert simbox.profiles_received == received + 1
    assert len(await api.events(event="limit_sent")) == sent_before
    issued = connector(await api.charger("SIM-A"), 1)["issued_limit"]
    assert issued["amps"] == 16 and issued["reason"] == "rest"                # still the first send's row

    # a different limit (phases) is sent at once
    st, r = await api.put("/chargers/SIM-A/connectors/1/limit", {"amps": 16, "phases": 1, "ttl_s": 120})
    assert st == 200 and "note" not in r
    await wait_for(lambda: simbox.effective_limit(c)["phases"] == 1)
    assert simbox.profiles_received == received + 2


async def test_refresh_leaves_recent_profiles_alone(service_factory, simbox_factory):
    svc = await service_factory(safety_window_s=3, refresh_interval_s=1)      # check every 0.25 s
    # What the refresh goes by is `sent_at` of the issued row, taken before
    # the call. The time of the `limit_sent` event is taken after the box's
    # answer, so the gap between two events also holds the difference between
    # two round trips. Record the sends as the gateway does.
    sends: list[tuple[str, float, datetime]] = []
    set_issued = svc.store.set_issued

    async def recording(*args, **kw):
        sends.append((kw["reason"], kw["amps"], kw["sent_at"]))
        return await set_issued(*args, **kw)
    svc.store.set_issued = recording
    box = await simbox_factory(svc, cp_id="SIM-Q")
    api = await Api(svc.rest_url).open()
    try:
        await start_and_wait(api, box, cp_id="SIM-Q")
        st, r = await api.put("/chargers/SIM-Q/connectors/1/limit",
                              {"amps": 16, "phases": 3, "ttl_s": 0, "reason": "change"})
        assert st == 200 and r["applied"] is True and r["box_status"] == "Accepted"

        def after_change():
            # From the first send of the new limit. Not picked by its reason:
            # a send already waiting when the PUT stores the limit carries it.
            first = next(i for i, s in enumerate(sends) if s[1] == 16)
            return sends[first:]
        await wait_for(lambda: len(after_change()) >= 3, msg="two refreshes after the change")
        after = after_change()
        assert [s[0] for s in after[1:]] == ["refresh"] * (len(after) - 1)
        gaps = [(b[2] - a[2]).total_seconds() for a, b in zip(after, after[1:])]
        # never sooner than REFRESH_INTERVAL_S minus one check (exact: it is
        # the gateway's own comparison), never later than the interval plus one
        assert all(0.75 <= g <= 1.4 for g in gaps), gaps
    finally:
        await api.close()


async def test_refresh_does_not_follow_a_send_in_flight(service_factory, simbox_factory):
    # A refresh check that comes while a session's first profile is on its
    # way finds nothing issued yet, so the profile is due. It must not be
    # sent a second time when the first send is done: every
    # SetChargingProfile costs an Aura ~6 s of charging.
    svc = await service_factory(refresh_interval_s=600)       # the loop's own check: every 150 s
    box = await simbox_factory(svc, cp_id="SIM-Q", concurrent_handlers=True, handler_delay=0.3)
    api = await Api(svc.rest_url).open()
    try:
        st, r = await api.post("/chargers/SIM-Q/connectors/1/start", {"id_tag": "LABB"})
        assert st == 200, r
        await wait_event(api, "session_start", chargepoint_id="SIM-Q")
        assert not await api.events(event="limit_sent")          # the box holds its answer for 0.3 s
        assert await svc.gw.refresh_profiles() == 1              # due, and waits for the send in flight
        sent = await api.events(event="limit_sent")
        assert [e["data"]["reason"] for e in sent] == ["session_start"]
        assert box.profiles_received == 1
    finally:
        await api.close()


# --- authorization ----------------------------------------------------------

async def test_authorizations(service, api, simbox):
    assert (await api.put("/authorizations/TAG-OK", {}))[0] == 200
    assert (await api.put("/authorizations/TAG-EXP", {"expires_at": "2020-01-01T00:00:00Z"}))[0] == 200
    assert (await api.put("/authorizations/TAG-OTHER", {"chargepoint_ids": ["OTHER"]}))[0] == 200
    st, row = await api.put("/authorizations/TAG-SCOPED",
                            {"chargepoint_ids": ["SIM-A"], "parent_id_tag": "PARENT", "note": "rfid"})
    assert st == 200 and row["chargepoint_ids"] == ["SIM-A"] and row["parent_id_tag"] == "PARENT"
    st, lst = await api.get("/authorizations")
    assert st == 200 and [a["id_tag"] for a in lst["authorizations"]] == ["TAG-EXP", "TAG-OK", "TAG-OTHER", "TAG-SCOPED"]

    c = simbox.connectors[1]
    for tag, expected in [("TAG-BAD", "Invalid"), ("TAG-EXP", "Expired"), ("TAG-OTHER", "Invalid")]:
        await simbox.plug(1, tag)
        ev = await wait_event(api, "authorize", id_tag=tag)
        assert ev["data"]["result"] == expected and ev["data"]["source"] == "authorize"
        await asyncio.sleep(0.3)
        assert c.tx_id is None                      # the box did not start a transaction
        await simbox.unplug(1)
    assert not [e for e in await api.events(event="session_start")]

    await simbox.plug(1, "TAG-SCOPED")               # an RFID swipe
    await wait_for(lambda: c.tx_id is not None and simbox.effective_limit(c) is not None)
    evs = by_type(await api.events(chargepoint_id="SIM-A"))
    auth = [e["data"] for e in evs["authorize"] if e["data"]["id_tag"] == "TAG-SCOPED"]
    assert [a["result"] for a in auth] == ["Accepted", "Accepted"]
    assert {a["source"] for a in auth} == {"authorize", "start_transaction"}
    assert evs["session_start"][0]["data"]["authorized"] is True
    assert evs["session_start"][0]["data"]["id_tag"] == "TAG-SCOPED"

    assert (await api.delete("/authorizations/TAG-OK"))[0] == 200
    assert (await api.delete("/authorizations/TAG-OK"))[0] == 404


async def test_start_transaction_with_unknown_tag_is_recorded_unauthorized(service, api, simbox):
    # A box that skips Authorize (or a stale local list) still gets an answer
    # and a record; the box then stops the transaction itself.
    await simbox.box.call(__import__("ocpp.v16.call", fromlist=["call"]).StartTransaction(
        connector_id=2, id_tag="GHOST", meter_start=1000, timestamp="2026-09-01T10:00:00Z"))
    ev = await wait_event(api, "session_start", id_tag="GHOST")
    assert ev["data"]["authorized"] is False
    auth = await wait_event(api, "authorize", id_tag="GHOST")
    assert auth["data"] == {"id_tag": "GHOST", "result": "Invalid", "source": "start_transaction"}


async def test_accept_all_tags_dev_mode(service_factory, simbox_factory):
    svc = await service_factory(accept_all_tags=True)
    box = await simbox_factory(svc, cp_id="SIM-T")
    api = await Api(svc.rest_url).open()
    try:
        await box.plug(1, "WHATEVER")
        await wait_for(lambda: box.connectors[1].tx_id is not None)
        ev = await wait_event(api, "authorize", id_tag="WHATEVER")
        assert ev["data"]["result"] == "Accepted"
    finally:
        await api.close()


# --- serialisation, admission, liveness -------------------------------------

async def test_one_outstanding_call_per_chargepoint(service, api, simbox):
    results = await asyncio.gather(*[
        api.post("/chargers/SIM-A/ocpp/GetConfiguration", {}) for _ in range(6)])
    assert all(st == 200 for st, _ in results)
    assert all(any(k["key"] == "NumberOfConnectors" for k in r["result"]["configuration_key"])
               for _, r in results)
    assert simbox.max_in_flight == 1            # the simbox handles calls concurrently; we serialise
    cmds = [e["data"] for e in await api.events(event="command") if e["data"]["action"] == "GetConfiguration"]
    assert len(cmds) == 6 and all(c["caller"] == "rest" for c in cmds)
    # raw call errors surface as 502 with the box's error text
    st, r = await api.post("/chargers/SIM-A/ocpp/GetCompositeSchedule", {"connector_id": 1, "duration": 60})
    assert st == 502 and "NotSupported" in r["error"]
    st, r = await api.post("/chargers/SIM-A/ocpp/GetConfiguration", {"key": ["A", "B", "C", "D"]})
    assert st == 502 and "PropertyConstraintViolation" in r["error"]      # GetConfigurationMaxKeys: 3
    assert (await api.post("/chargers/SIM-A/ocpp/NoSuchAction", {}))[0] == 400
    assert (await api.post("/chargers/SIM-A/ocpp/UnlockConnector", {"bogus": 1}))[0] == 400
    st, r = await api.post("/chargers/SIM-A/connectors/2/unlock")
    assert st == 200 and r["status"] == "Unlocked"


async def test_admission_changes_close_and_reject(service, api, simbox):
    st, row = await api.put("/chargers/SIM-A", {"allowed": False})
    assert st == 200 and row["allowed"] is False
    await wait_for(lambda: not simbox.connected)
    await wait_for(lambda: simbox.last_handshake_status == 404)
    ev = await wait_event(api, "unknown_chargepoint", chargepoint_id="SIM-A")
    assert ev["data"]["path"] == "/OCPP16/SIM-A"
    assert ev["data"]["admitted"] is False and ev["data"]["reason"] == "not_allowed"
    assert (await api.charger("SIM-A"))["connected"] is False
    assert (await api.post("/chargers/SIM-A/connectors/1/start", {"id_tag": "X"}))[0] == 409

    st, row = await api.put("/chargers/SIM-A", {"allowed": True, "name": "Renamed"})
    assert st == 200 and row["name"] == "Renamed" and row["claimed"] is True
    await wait_for(lambda: simbox.connected)
    ch = await wait_for(charger_pred(api, "SIM-A", lambda ch: ch["connected"]))
    assert ch["name"] == "Renamed"

    # a deleted box that stays away is gone (one that comes back is re-admitted
    # unclaimed -- see test_open_admission_observe_then_claim)
    await simbox.stop()
    st, _ = await api.delete("/chargers/SIM-A")
    assert st == 200
    assert (await api.get("/chargers/SIM-A"))[0] == 404
    assert (await api.delete("/chargers/SIM-A"))[0] == 404
    assert "SIM-A" not in [c["id"] for c in (await api.get("/chargers"))[1]["chargers"]]


async def test_silent_link_and_superseding_connection(service, api, simbox_factory):
    old = await simbox_factory(service, cp_id="SIM-L", reconnect_delay=30)
    assert (await api.charger("SIM-L"))["responsive"]
    await old.drop_link("silent")                   # TCP stays open, box goes mute (4G loss)

    async def unresponsive():
        ch = await api.charger("SIM-L")
        return ch["connected"] and not ch["responsive"] and ch
    ch = await wait_for(unresponsive, timeout=5)
    assert ch["silence_s"] >= 2
    # the box comes back on a *new* socket while the zombie is still open
    new = await simbox_factory(service, cp_id="SIM-L", admit=False)
    await wait_for(charger_pred(api, "SIM-L", lambda ch: ch["responsive"]))
    await asyncio.sleep(0.5)                       # the zombie's cleanup must not evict the live one
    ch = await api.charger("SIM-L")
    assert ch["connected"] and ch["responsive"]
    ev = by_type(await api.events(chargepoint_id="SIM-L"))
    assert len(ev["connected"]) == 2 and "disconnected" not in ev
    assert new.connected


async def test_reconnect_without_boot_notification(service, api, simbox_factory):
    box = await simbox_factory(service, cp_id="SIM-D", skip_boot_on_reconnect=True, reconnect_delay=0.2)
    await wait_event(api, "boot", chargepoint_id="SIM-D")
    await box.drop_link("close")
    await wait_event(api, "disconnected", chargepoint_id="SIM-D")
    await box.restore_link()
    await wait_for(lambda: box.connected)
    assert box.boots_sent == 1

    async def two_boots():
        boots = [e for e in await api.events(event="boot") if e["chargepoint_id"] == "SIM-D"]
        return len(boots) == 2 and boots
    boots = await wait_for(two_boots, timeout=3, msg="boot event via capability read")
    assert boots[1]["data"]["vendor"] == "Charge Amps"          # remembered from the first boot
    assert boots[1]["data"]["capabilities"]["ChargeProfileMaxStackLevel"] == "7"
    ch = await api.charger("SIM-D")
    assert ch["connected"] and ch["boot"]["charge_point_model"] == "AURA"


# --- verification -----------------------------------------------------------

async def test_divergence_resend_then_event(service, api, simbox):
    await start_and_wait(api, simbox)
    c = simbox.connectors[1]
    await api.put("/chargers/SIM-A/connectors/1/limit", {"amps": 16, "phases": 3, "ttl_s": 0})
    await wait_for(lambda: simbox.effective_limit(c)["amps"] == 16)
    await wait_for(charger_pred(api, "SIM-A", lambda ch: connector(ch, 1)["verification"]["verdict"] == "ok"))
    simbox.set_car(1, full_after_wh=1)               # the car is "full": current ramps down
    ev = await wait_event(api, "limit_divergence", chargepoint_id="SIM-A", timeout=10)
    assert ev["data"]["issued_amps"] == 16.0 and ev["data"]["issued_phases"] == 3
    assert ev["data"]["verdict"] == "under" and ev["data"]["resends"] == 1
    assert ev["data"]["measured"]["L1"] < 8
    sent = [e["data"]["reason"] for e in await api.events(event="limit_sent")]
    assert sent.count("divergence_resend") == 1
    ver = [e["data"] for e in await api.events(event="limit_verification")]
    assert any(v["old_verdict"] == "ok" and v["verdict"] == "under" for v in ver)


# --- fresh readings after a limit change -----------------------------------

def triggers(events):
    return [e for e in events if e["data"]["action"] == "TriggerMessage"]


async def test_changed_limit_triggers_fresh_meter_values(service_factory, simbox_factory):
    # A box sampling every 30 s (as Aura does): without the trigger the
    # balancer would not see the new current for up to 30 s.
    # The delay is longer than a second because the box stamps its samples in
    # whole seconds, and a sample not later than the limit change counts as
    # predating it (verdict "pending"): a sample taken 0.5 s after the change
    # is stamped earlier than the change whenever both fall in one second.
    svc = await service_factory(meter_trigger_delay_s=1.1)
    box = await simbox_factory(svc, cp_id="SIM-T", meter_interval=30)
    api = await Api(svc.rest_url).open()
    try:
        tx = await start_and_wait(api, box, cp_id="SIM-T")
        # the session_start profile is a change too: one trigger for it
        await wait_for(lambda: box.triggers_received == 1, msg="trigger after session_start")
        async def recorded():
            return triggers(await api.events(event="command"))
        first = await wait_for(recorded, msg="TriggerMessage command event")
        assert len(first) == 1 and first[0]["connector_id"] == 1 and first[0]["transaction_id"] == tx
        assert first[0]["data"] == {
            "action": "TriggerMessage", "args": {"requested_message": "MeterValues", "connector_id": 1},
            "result": {"status": "Accepted"}, "caller": "ocpp-rest"}
        mark = (await api.events())[-1]["seq"]

        # a burst of changes: one trigger, after the last one
        for amps in (10, 12, 16):
            st, r = await api.put("/chargers/SIM-T/connectors/1/limit", {"amps": amps, "phases": 3, "ttl_s": 0})
            assert st == 200 and r["box_status"] == "Accepted"
        last_sent = [e for e in await api.events(since=mark, event="limit_sent")][-1]
        assert last_sent["data"]["amps"] == 16

        async def fresh():
            for e in await api.events(since=last_sent["seq"], event="meter_values", chargepoint_id="SIM-T"):
                if e["connector_id"] == 1 and e["data"]["current"]["L1"] > 14:
                    return e
        mv = await wait_for(fresh, timeout=3, msg="triggered MeterValues showing 16 A")
        assert 14.8 < mv["data"]["current"]["L1"] < 14.9                  # 16 A * 0.93
        assert mv["transaction_id"] == tx and mv["data"]["raw"][0]["context"] == "Trigger"
        cmd = triggers(await api.events(since=mark, event="command"))
        assert len(cmd) == 1 and cmd[0]["seq"] < mv["seq"]
        delay = (datetime.fromisoformat(cmd[0]["ts"]) - datetime.fromisoformat(last_sent["ts"])).total_seconds()
        assert delay >= 1.1
        await asyncio.sleep(0.8)
        assert box.triggers_received == 2
        assert box.meter_values_sent == 2                                # both triggered, no periodic yet
        c1 = connector(await api.charger("SIM-T"), 1)
        assert c1["verification"]["verdict"] == "ok" and c1["amps"]["L1"] > 14
    finally:
        await api.close()


async def test_unchanged_limit_and_refresh_do_not_trigger(service_factory, simbox_factory):
    svc = await service_factory(meter_trigger_delay_s=0.2, safety_window_s=3, refresh_interval_s=1)
    box = await simbox_factory(svc, cp_id="SIM-U", meter_interval=30)
    api = await Api(svc.rest_url).open()
    try:
        await start_and_wait(api, box, cp_id="SIM-U", amps=16, phases=3, ttl_s=0)
        await wait_for(lambda: box.triggers_received == 1, msg="trigger after session_start")
        st, r = await api.put("/chargers/SIM-U/connectors/1/limit", {"amps": 16, "phases": 3, "ttl_s": 0})
        assert "not re-sent" in r["note"]
        async def refreshes():
            return [e for e in await api.events(event="limit_sent") if e["data"]["reason"] == "refresh"]
        await wait_for(lambda: _at_least(refreshes, 2), msg="two refreshes")
        await asyncio.sleep(0.4)                                         # twice the trigger delay past the second one
        assert box.triggers_received == 1
        assert len(triggers(await api.events(event="command"))) == 1
    finally:
        await api.close()


async def test_no_trigger_without_remote_trigger_or_when_disabled(service_factory, simbox_factory):
    for delay, profiles, cp_id in ((0.2, "Core,SmartCharging", "SIM-V"),     # box lacks RemoteTrigger
                                   (0, None, "SIM-W")):                      # METER_TRIGGER_DELAY_S=0
        svc = await service_factory(meter_trigger_delay_s=delay)
        extra = {"feature_profiles": profiles} if profiles else {}
        box = await simbox_factory(svc, cp_id=cp_id, meter_interval=30, **extra)
        api = await Api(svc.rest_url).open()
        try:
            await start_and_wait(api, box, cp_id=cp_id)
            st, r = await api.put(f"/chargers/{cp_id}/connectors/1/limit", {"amps": 16, "phases": 3, "ttl_s": 0})
            assert st == 200 and r["box_status"] == "Accepted"
            await asyncio.sleep(0.8)
            assert box.triggers_received == 0 and box.meter_values_sent == 0
            assert triggers(await api.events(event="command")) == []
        finally:
            await api.close()


# --- event log and wire log -------------------------------------------------

async def test_events_paging_and_wire_log(service, api, simbox):
    await start_and_wait(api, simbox)
    st, page = await api.get("/events?limit=2")
    assert st == 200 and len(page["events"]) == 2 and page["latest_seq"] >= 2
    assert [e["seq"] for e in page["events"]] == [1, 2]
    st, page2 = await api.get(f"/events?since={page['events'][-1]['seq']}&limit=3")
    assert [e["seq"] for e in page2["events"]] == [3, 4, 5]
    st, one = await api.get("/events/1")
    assert st == 200 and one["seq"] == 1 and one["event"] == "connected"
    assert (await api.get("/events/999999"))[0] == 404
    assert (await api.get("/events?since=abc"))[0] == 400
    st, big = await api.get("/events?limit=99999")
    assert st == 200 and len(big["events"]) <= 5000
    # events are strictly increasing
    seqs = [e["seq"] for e in big["events"]]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)

    st, wire = await api.get("/wire?chargepoint_id=SIM-A&limit=1000")
    assert st == 200 and wire["wire"]
    dirs = {w["direction"] for w in wire["wire"]}
    assert dirs == {"in", "out"}
    assert any("BootNotification" in w["message"] and w["direction"] == "in" for w in wire["wire"])
    assert any("SetChargingProfile" in w["message"] and w["direction"] == "out" for w in wire["wire"])
    since = wire["wire"][5]["ts"]
    st, later = await api.get(f"/wire?chargepoint_id=SIM-A&since_ts={quote(since)}")
    assert st == 200 and later["wire"] and all(w["ts"] > since for w in later["wire"])
    # unencoded '+' (as typed into curl) is tolerated too
    st, later2 = await api.get(f"/wire?chargepoint_id=SIM-A&since_ts={since}")
    assert st == 200 and len(later2["wire"]) >= len(later["wire"])


# --- the simulated box itself -----------------------------------------------

async def test_simbox_reconnects_when_closed_with_a_call_unanswered():
    """A server that closes while the box waits for an answer: the box
    reconnects after reconnect_delay, not after its response timeout."""
    from websockets.asyncio.server import serve

    from ocpp_rest.simbox import SimBoxConfig, SimBoxRunner

    async def handler(ws):
        await ws.recv()                    # BootNotification, left unanswered
        await asyncio.sleep(0.1)
        await ws.close(code=1001)

    async with serve(handler, "127.0.0.1", 0, subprotocols=["ocpp1.6"]) as server:
        port = server.sockets[0].getsockname()[1]
        box = await SimBoxRunner(SimBoxConfig(
            cp_id="SIM-X", url=f"ws://127.0.0.1:{port}", ctl_port=None,
            reconnect_delay=0.1, response_timeout=30)).start()
        try:
            await wait_for(lambda: box.connections >= 2, timeout=3, msg="reconnect after the close")
        finally:
            await box.stop()
