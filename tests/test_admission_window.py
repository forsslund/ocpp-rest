"""Closed admission with a time-limited open window, and the `superseded`
event when a new connection replaces a live one."""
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
        await wait_for(lambda: not box.connected, msg="link down")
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


# --- superseded connections ---------------------------------------------------

async def _superseded(api: Api, cp_id: str) -> list[dict]:
    return [e["data"] for e in await api.events(event="superseded", chargepoint_id=cp_id)]


async def test_a_new_connection_supersedes_the_live_one(service_factory, simbox_factory):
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
        assert d == {"old_remote_address": "198.51.100.1", "new_remote_address": "203.0.113.7",
                     "old_connected_at": d["old_connected_at"], "old_silence_s": d["old_silence_s"],
                     "auth_key_status": "none", "has_auth_key": False}
        assert d["old_connected_at"] and d["old_silence_s"] >= 0
        assert (await api.charger("SIM-P"))["remote_address"] == "203.0.113.7"
        kinds = [e["event"] for e in await api.events(chargepoint_id="SIM-P")
                 if e["event"] in ("superseded", "connected", "disconnected")]
        assert kinds == ["connected", "superseded", "connected"]       # the old socket's close is silent
    finally:
        await api.close()


async def test_a_box_with_a_key_cannot_be_superseded_without_it(service_factory, simbox_factory):
    svc = await service_factory(trusted_proxies=frozenset({"127.0.0.1"}))
    api = await Api(svc.rest_url).open()
    try:
        box = await simbox_factory(svc, cp_id="SIM-K", server_auth_key="box-secret", auth_key="box-secret",
                                   reconnect_delay=30, extra_headers={"X-Forwarded-For": "198.51.100.1"})
        stranger = await simbox_factory(svc, cp_id="SIM-K", admit=False, reconnect_delay=30,
                                        extra_headers={"X-Forwarded-For": "203.0.113.66"})
        assert stranger.last_handshake_status == 401
        await asyncio.sleep(0.3)
        assert await _superseded(api, "SIM-K") == [] and box.connected
        # The box itself, back on a new socket with its key: superseded, and the key was presented.
        await box.drop_link("silent")
        await simbox_factory(svc, cp_id="SIM-K", admit=False, auth_key="box-secret",
                             extra_headers={"X-Forwarded-For": "198.51.100.2"})
        ev = await wait_event(api, "superseded", chargepoint_id="SIM-K")
        assert ev["data"]["auth_key_status"] == "active" and ev["data"]["has_auth_key"] is True
    finally:
        await api.close()


@pytest.mark.parametrize("env,error", [
    ({"OCPP_ADMISSION_WINDOW_MAX_S": "0"}, "OCPP_ADMISSION_WINDOW_MAX_S"),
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
            await wait_for(lambda: not b.connected, msg="link down")
            await b.restore_link()
        await wait_for(lambda: ours.connected, msg="claimed box back")
        await wait_for(lambda: stranger.last_handshake_status == 404, msg="unclaimed refused again")
    finally:
        await api.close()
        for b in boxes:
            await b.stop()
        await svc.stop()
