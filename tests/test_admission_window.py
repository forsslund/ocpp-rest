"""Closed admission with a time-limited open window, and the alarm for two
parties using one charge point id (superseded connections that ping-pong)."""
from __future__ import annotations

import asyncio

import pytest

from ocpp_rest.app import Service
from ocpp_rest.gateway import Gateway

from .conftest import Api, make_settings, wait_event, wait_for


async def admission_events(api: Api) -> list[dict]:
    return [e["data"] for e in await api.events(event="admission")]


# --- the admission window -----------------------------------------------------

async def test_window_admits_unknown_ids_then_expires(service_factory, simbox_factory):
    svc = await service_factory(admission="closed", new_ids_per_ip_per_hour=1, admission_window_max_s=60)
    api = await Api(svc.rest_url).open()
    try:
        st, a = await api.get("/admission")
        assert st == 200 and a == {"default": "closed", "effective": "closed", "window": None,
                                   "window_max_s": 60}
        assert (await api.post("/admission/open", {}))[0] == 400                    # for_s is required
        for bad in (0, -5, 61, "soon", True, None):
            st, body = await api.post("/admission/open", {"for_s": bad})
            assert st == 400, (bad, body)
        assert await admission_events(api) == []

        st, a = await api.post("/admission/open", {"for_s": 1.5}, headers={"X-Caller": "installer"})
        assert st == 200 and a["effective"] == "open" and a["default"] == "closed"
        assert a["window"]["for_s"] == 1.5 and 0 < a["window"]["remaining_s"] <= 1.5
        assert a["window"]["caller"] == "installer" and a["window"]["admitted"] == []
        opened = (await admission_events(api))[0]
        assert opened["change"] == "opened" and opened["for_s"] == 1.5 and opened["caller"] == "installer"
        assert opened["until"] == a["window"]["until"] and opened["admitted"] is None

        # An unknown id gets in as in open mode, and the spam limits hold.
        box = await simbox_factory(svc, cp_id="SIM-NEW-1", admit=False)
        assert box.connected
        ev = await wait_event(api, "unknown_chargepoint", chargepoint_id="SIM-NEW-1")
        assert ev["data"]["admitted"] is True and ev["data"]["reason"] == "window"
        second = await simbox_factory(svc, cp_id="SIM-NEW-2", admit=False, reconnect_delay=30)
        assert second.last_handshake_status == 429                                 # one new id per address
        assert (await api.get("/admission"))[1]["window"]["admitted"] == ["SIM-NEW-1"]

        # It closes by itself.
        closed = await wait_for(lambda: _change(api, "expired"), timeout=5, msg="window expiry")
        assert closed["admitted"] == ["SIM-NEW-1"] and closed["caller"] is None
        assert closed["until"] == opened["until"]
        st, a = await api.get("/admission")
        assert a["effective"] == "closed" and a["window"] is None
        third = await simbox_factory(svc, cp_id="SIM-NEW-3", admit=False, reconnect_delay=30)
        assert third.last_handshake_status == 404
        ev = await wait_event(api, "unknown_chargepoint", chargepoint_id="SIM-NEW-3")
        assert ev["data"]["reason"] == "closed"
        # What got in has a row, unclaimed. Its connection is left alone when the window ends...
        ch = await api.charger("SIM-NEW-1")
        assert ch["claimed"] is False and ch["connected"]
        assert [e["change"] for e in await admission_events(api)] == ["opened", "expired"]
        # ...but once it reconnects, closed means claimed boxes only.
        await box.drop_link("close")
        await box.restore_link()
        await wait_for(lambda: box.last_handshake_status == 404, msg="unclaimed refused after the window")
        ev = await wait_event(api, "unknown_chargepoint", chargepoint_id="SIM-NEW-1", reason="unclaimed")
        assert ev["data"]["admitted"] is False
    finally:
        await api.close()


async def _change(api: Api, change: str):
    for d in await admission_events(api):
        if d["change"] == change:
            return d
    return None


async def test_window_reopen_moves_the_end_and_close_is_idempotent(service_factory):
    svc = await service_factory(admission="closed")
    api = await Api(svc.rest_url).open()
    try:
        st, a = await api.post("/admission/open", {"for_s": 600})
        assert st == 200 and a["window"]["for_s"] == 600
        task = svc.gw._window_task
        st, a = await api.post("/admission/open", {"for_s": 0.5})                  # shorter: the end moves
        assert st == 200 and a["window"]["for_s"] == 0.5 and a["window"]["remaining_s"] <= 0.5
        assert svc.gw._window_task is task                                         # one expiry task
        expired = await wait_for(lambda: _change(api, "expired"), timeout=3, msg="expiry at the new end")
        assert expired["for_s"] == 0.5 and task.done()

        st, a = await api.post("/admission/open", {"for_s": 600})
        assert st == 200 and a["window"]["admitted"] == []                         # a fresh window
        task = svc.gw._window_task
        st, a = await api.post("/admission/close", headers={"X-Caller": "cpms"})
        assert st == 200 and a["effective"] == "closed" and a["window"] is None
        assert a["closed"]["for_s"] == 600 and a["closed"]["admitted"] == []
        st, a = await api.post("/admission/close")                                 # nothing open: no event
        assert st == 200 and a["window"] is None and a["closed"] is None
        ev = await admission_events(api)
        assert [e["change"] for e in ev] == ["opened", "opened", "expired", "opened", "closed"]
        assert ev[4]["caller"] == "cpms" and ev[4]["admitted"] == [] and ev[4]["for_s"] == 600
        await asyncio.sleep(0.1)
        assert task.done()                                                         # it followed the close
    finally:
        await api.close()


async def test_a_window_opened_while_the_expiry_is_written_still_expires():
    """The expiry task writes `expired` (an await); a window opened meanwhile must not be orphaned."""
    gate = asyncio.Event()
    written: list[str] = []

    class SlowStore:
        async def insert_event(self, ts, cp_id, connector_id, transaction_id, event, data):
            if data["change"] == "expired" and not written.count("expired"):
                await gate.wait()
            written.append(data["change"])
            return len(written)

    gw = Gateway(make_settings(admission="closed"), store=SlowStore())
    try:
        await gw.open_admission(0.05)
        await wait_for(lambda: gw._window is None, timeout=2, msg="the first window ran out")
        await gw.open_admission(0.1)                        # while `expired` is still being written
        gate.set()
        await wait_for(lambda: written.count("expired") == 2, timeout=2, msg="the second window expires")
        assert written == ["opened", "opened", "expired", "expired"] or \
            written == ["opened", "expired", "opened", "expired"]
        assert gw._window is None
    finally:
        await gw.stop_background()


async def test_no_window_when_the_opened_event_cannot_be_written():
    class BrokenStore:
        async def insert_event(self, *args):
            raise OSError("disk full")

    gw = Gateway(make_settings(admission="closed"), store=BrokenStore())
    with pytest.raises(OSError):
        await gw.open_admission(600)
    assert gw._window is None and not gw.window_open() and gw._window_task is None


async def test_window_in_open_mode_is_refused(service, api):
    st, a = await api.get("/admission")
    assert a["default"] == "open" and a["effective"] == "open" and a["window"] is None
    st, body = await api.post("/admission/open", {"for_s": 60})
    assert st == 409 and "open already" in body["error"]


async def test_a_restart_loses_the_window_and_says_so(isolated_dir):
    settings = make_settings(admission="closed")
    svc = Service(settings)
    await svc.start()
    try:
        api = await Api(svc.rest_url).open()
        assert (await api.post("/admission/open", {"for_s": 600}))[0] == 200
        await api.close()
    finally:
        await svc.stop()
    svc = Service(settings)
    await svc.start()
    try:
        api = await Api(svc.rest_url).open()
        st, a = await api.get("/admission")
        assert a["effective"] == "closed" and a["window"] is None
        ev = await admission_events(api)
        assert [e["change"] for e in ev] == ["opened", "lost"] and ev[1]["for_s"] == 600
        await api.close()
    finally:
        await svc.stop()
    svc = Service(settings)                                # a second restart says nothing more
    await svc.start()
    try:
        api = await Api(svc.rest_url).open()
        assert [e["change"] for e in await admission_events(api)] == ["opened", "lost"]
        await api.close()
    finally:
        await svc.stop()


# --- superseded connections and the ping-pong alarm ---------------------------

def test_supersede_returns(monkeypatch):
    gw = Gateway(make_settings(supersede_window_s=3600), store=None)
    clock = [1000.0]
    monkeypatch.setattr("ocpp_rest.gateway.time.monotonic", lambda: clock[0])

    def note(cp, old, new, dt=60.0):
        clock[0] += dt
        return gw._note_supersede(cp, old, new)

    # A 4G box changing address now and then, and half-open sockets: no returns.
    assert note("SIM-4G", "A", "B") == (1, 0)
    assert note("SIM-4G", "B", "C") == (2, 0)
    assert note("SIM-4G", "C", "C") == (3, 0)
    assert note("SIM-4G", None, "D") == (4, 0)
    # ... nor a box rotating through addresses and coming back to an old one.
    assert note("SIM-ROT", "A", "B") == (1, 0)
    assert note("SIM-ROT", "B", "C") == (2, 0)
    assert note("SIM-ROT", "C", "A") == (3, 0)
    assert note("SIM-ROT", "A", "B") == (4, 0)
    # A carrier giving the previous address straight back once: one return, below the default of two.
    assert note("SIM-BACK", "A", "B") == (1, 0)
    assert note("SIM-BACK", "B", "A") == (2, 1)
    # Two parties: every round after the first is a return; the third supersede alarms.
    assert note("SIM-PP", "R", "X") == (1, 0)
    assert note("SIM-PP", "X", "R") == (2, 1)
    assert note("SIM-PP", "R", "X") == (3, 2)
    assert note("SIM-PP", "X", "R") == (4, 3)
    # Outside the window the history is forgotten.
    assert note("SIM-PP", "R", "X", dt=3601) == (1, 0)
    # An impostor that changes address each time still alarms, on the fourth.
    assert note("SIM-IMP", "R", "X1") == (1, 0)
    assert note("SIM-IMP", "X1", "R") == (2, 1)
    assert note("SIM-IMP", "R", "X2") == (3, 1)
    assert note("SIM-IMP", "X2", "R") == (4, 2)
    # A half-open reconnect of one party in between does not break the chain.
    assert note("SIM-HO", "R", "X") == (1, 0)
    assert note("SIM-HO", "X", "X") == (2, 0)
    assert note("SIM-HO", "X", "R") == (3, 1)


async def _superseded(api: Api, cp_id: str) -> list[dict]:
    return [e["data"] for e in await api.events(event="superseded", chargepoint_id=cp_id)]


async def test_one_address_change_is_not_suspicious(service_factory, simbox_factory):
    svc = await service_factory(trusted_proxies=frozenset({"127.0.0.1"}))
    api = await Api(svc.rest_url).open()
    try:
        old = await simbox_factory(svc, cp_id="SIM-P", reconnect_delay=30,
                                   extra_headers={"X-Forwarded-For": "198.51.100.1"})
        await old.drop_link("silent")                     # the old socket stays open, mute
        await simbox_factory(svc, cp_id="SIM-P", admit=False,
                             extra_headers={"X-Forwarded-For": "203.0.113.7"})
        ev = await wait_event(api, "superseded", chargepoint_id="SIM-P")
        d = ev["data"]
        assert d["old_remote_address"] == "198.51.100.1" and d["new_remote_address"] == "203.0.113.7"
        assert d["recent"] == 1 and d["returns"] == 0 and d["suspicious"] is False
        assert d["auth_key_status"] == "none" and d["has_auth_key"] is False
        assert d["old_connected_at"] and d["old_silence_s"] >= 0
        assert (await api.charger("SIM-P"))["remote_address"] == "203.0.113.7"
    finally:
        await api.close()


async def test_two_parties_with_one_id_ping_pong_and_alarm(service_factory, simbox_factory):
    svc = await service_factory(trusted_proxies=frozenset({"127.0.0.1"}))
    api = await Api(svc.rest_url).open()
    try:
        real = await simbox_factory(svc, cp_id="SIM-PP", reconnect_delay=0.3,
                                    extra_headers={"X-Forwarded-For": "198.51.100.1"})
        impostor = await simbox_factory(svc, cp_id="SIM-PP", admit=False, wait=False, reconnect_delay=0.3,
                                        extra_headers={"X-Forwarded-For": "203.0.113.66"})

        async def alarm():
            return [d for d in await _superseded(api, "SIM-PP") if d["suspicious"]]
        await wait_for(alarm, timeout=10, msg="a suspicious supersede")
        await impostor.stop()
        ev = await _superseded(api, "SIM-PP")
        first = next(i for i, d in enumerate(ev) if d["suspicious"])
        assert first == 2                                  # A->B, B->A, then the third one alarms
        assert [d["returns"] for d in ev[:3]] == [0, 1, 2]
        assert {d["new_remote_address"] for d in ev} == {"198.51.100.1", "203.0.113.66"}
        await wait_for(lambda: real.connected, msg="the real box keeps the id")
    finally:
        await api.close()


async def test_a_box_with_a_key_is_protected_but_a_leaked_key_still_alarms(service_factory, simbox_factory):
    svc = await service_factory(trusted_proxies=frozenset({"127.0.0.1"}))
    api = await Api(svc.rest_url).open()
    try:
        await simbox_factory(svc, cp_id="SIM-K", server_auth_key="box-secret", auth_key="box-secret",
                             reconnect_delay=0.3, extra_headers={"X-Forwarded-For": "198.51.100.1"})
        stranger = await simbox_factory(svc, cp_id="SIM-K", admit=False, reconnect_delay=0.3,
                                        extra_headers={"X-Forwarded-For": "203.0.113.66"})
        assert stranger.last_handshake_status == 401
        await asyncio.sleep(0.5)
        assert await _superseded(api, "SIM-K") == []      # without the key it never gets in
        await stranger.stop()
        await simbox_factory(svc, cp_id="SIM-K", admit=False, wait=False, auth_key="box-secret",
                             reconnect_delay=0.3, extra_headers={"X-Forwarded-For": "203.0.113.67"})

        async def alarm():
            return [d for d in await _superseded(api, "SIM-K") if d["suspicious"]]
        hits = await wait_for(alarm, timeout=10, msg="a suspicious supersede with the key")
        assert hits[0]["auth_key_status"] == "active" and hits[0]["has_auth_key"] is True
    finally:
        await api.close()


async def test_reconnects_from_one_address_never_alarm(service_factory, simbox_factory):
    """Half-open sockets from the box's own address: superseded, never suspicious. (Two parties
    behind one address look the same -- which is why TRUSTED_PROXIES matters behind a proxy.)"""
    svc = await service_factory()
    api = await Api(svc.rest_url).open()
    try:
        await simbox_factory(svc, cp_id="SIM-H", reconnect_delay=0.3)
        await simbox_factory(svc, cp_id="SIM-H", admit=False, wait=False, reconnect_delay=0.3)
        await wait_for(lambda: _count_at_least(api, "SIM-H", 4), timeout=10, msg="four supersedes")
        ev = await _superseded(api, "SIM-H")
        assert all(d["returns"] == 0 and not d["suspicious"] for d in ev)
        assert all(d["old_remote_address"] == d["new_remote_address"] == "127.0.0.1" for d in ev)
    finally:
        await api.close()


async def _count_at_least(api: Api, cp_id: str, n: int) -> bool:
    return len(await _superseded(api, cp_id)) >= n


@pytest.mark.parametrize("env,error", [
    ({"OCPP_ADMISSION_WINDOW_MAX_S": "0"}, "OCPP_ADMISSION_WINDOW_MAX_S"),
    ({"SUPERSEDE_ALARM_RETURNS": "0"}, "SUPERSEDE_ALARM_RETURNS"),
    ({"SUPERSEDE_WINDOW_S": "-1"}, "SUPERSEDE_WINDOW_S"),
])
def test_settings_validation(env, error):
    from ocpp_rest.config import Settings
    with pytest.raises(ValueError, match=error):
        Settings.from_env(env)


async def test_racing_registrations_do_not_interleave():
    """Three connections for one id at once: the stored address is the live one's, and each
    connection's `superseded` and `connected` are written together."""
    class SlowStore:
        def __init__(self):
            self.address, self.events = None, []

        async def get_chargepoint(self, cp_id):
            await asyncio.sleep(0.01)
            return {"id": cp_id, "auth_key_hash": None, "auth_key_pending_hash": None}

        async def list_connectors(self, cp_id):
            return []

        async def mark_connected(self, cp_id, address, now):
            await asyncio.sleep(0.02)
            self.address = address

        async def insert_event(self, ts, cp_id, connector_id, transaction_id, event, data):
            await asyncio.sleep(0.005)
            self.events.append((event, data.get("new_remote_address") or data.get("remote_address")))
            return len(self.events)

    class Conn:
        def __init__(self, address):
            self.id, self.remote_address, self.key_ok, self.superseded = "SIM-R", address, False, False
            self.connected_at = None

        def silence(self):
            return 0.0

        async def close(self, reason):
            pass

    store = SlowStore()
    gw = Gateway(make_settings(), store=store)
    conns = [Conn(f"198.51.100.{n}") for n in (1, 2, 3)]
    await asyncio.gather(*(gw.register(c) for c in conns))
    await gw.drain()
    assert gw.connections["SIM-R"] is conns[2] and store.address == "198.51.100.3"
    assert store.events == [("connected", "198.51.100.1"),
                            ("superseded", "198.51.100.2"), ("connected", "198.51.100.2"),
                            ("superseded", "198.51.100.3"), ("connected", "198.51.100.3")]


async def test_closed_admits_claimed_boxes_and_unclaimed_rows_only_in_a_window(isolated_dir):
    """A row a stranger created while the gateway ran open is refused once it runs closed, admitted
    again during a window; a claimed box gets in throughout."""
    from ocpp_rest.simbox import SimBoxConfig, SimBoxRunner

    async def box(svc, cp_id):
        b = await SimBoxRunner(SimBoxConfig(cp_id=cp_id, url=svc.ocpp_url(), ctl_port=0, meter_interval=0.25,
                                            reconnect_delay=0.3)).start()
        await wait_for(lambda: b.connected or b.last_handshake_status not in (None, 101), msg=cp_id)
        return b

    svc = Service(make_settings())                                   # open, as production runs today
    await svc.start()
    try:
        stranger = await box(svc, "SIM-BOT-1")
        assert stranger.connected
        await stranger.stop()
        api = await Api(svc.rest_url).open()
        assert (await api.put("/chargers/SIM-OWN-1", {"name": "ours"}))[0] == 200     # claimed
        await api.close()
    finally:
        await svc.stop()

    svc = Service(make_settings(admission="closed"))
    await svc.start()
    boxes = []
    api = await Api(svc.rest_url).open()
    try:
        ours = await box(svc, "SIM-OWN-1")
        boxes.append(ours)
        assert ours.connected
        stranger = await box(svc, "SIM-BOT-1")
        boxes.append(stranger)
        assert stranger.last_handshake_status == 404 and not stranger.connected
        ev = await wait_event(api, "unknown_chargepoint", chargepoint_id="SIM-BOT-1", reason="unclaimed")
        assert ev["data"]["admitted"] is False

        assert (await api.post("/admission/open", {"for_s": 600}))[0] == 200
        await wait_for(lambda: stranger.connected, msg="the unclaimed row admitted during a window")
        assert (await api.get("/admission"))[1]["window"]["admitted"] == ["SIM-BOT-1"]
        st, a = await api.post("/admission/close")
        assert a["closed"]["admitted"] == ["SIM-BOT-1"]

        # A claimed box reconnects with no window; the unclaimed one does not.
        for b in (ours, stranger):
            await b.drop_link("close")
            await b.restore_link()
        await wait_for(lambda: ours.connected, msg="claimed box back")
        await wait_for(lambda: stranger.last_handshake_status == 404, msg="unclaimed refused again")
    finally:
        await api.close()
        for b in boxes:
            await b.stop()
        await svc.stop()
