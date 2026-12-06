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

async def test_window_admits_unknown_ids_until_its_deadline(service_factory, simbox_factory):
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
        assert 0 < a["window"]["remaining_s"] <= 1.5 and a["window"]["until"]
        assert await admission_events(api) == [{"change": "opened", "until": a["window"]["until"],
                                                "for_s": 1.5, "caller": "installer"}]

        # An unknown id gets in as in open mode, and the spam limits hold.
        box = await simbox_factory(svc, cp_id="SIM-NEW-1", admit=False)
        assert box.connected
        ev = await wait_event(api, "unknown_chargepoint", chargepoint_id="SIM-NEW-1")
        assert ev["data"]["admitted"] is True and ev["data"]["reason"] == "window"
        second = await simbox_factory(svc, cp_id="SIM-NEW-2", admit=False, reconnect_delay=30)
        assert second.last_handshake_status == 429                                 # one new id per address

        # At the deadline it is closed: no timer, no event.
        await wait_for(lambda: _effective(api, "closed"), timeout=5, msg="past the deadline")
        assert (await api.get("/admission"))[1]["window"] is None
        third = await simbox_factory(svc, cp_id="SIM-NEW-3", admit=False, reconnect_delay=30)
        assert third.last_handshake_status == 404
        ev = await wait_event(api, "unknown_chargepoint", chargepoint_id="SIM-NEW-3")
        assert ev["data"]["reason"] == "closed"
        assert [e["change"] for e in await admission_events(api)] == ["opened"]
        # What got in has a row, unclaimed. Its connection is left alone after the deadline...
        ch = await api.charger("SIM-NEW-1")
        assert ch["claimed"] is False and ch["connected"]
        # ...but once it reconnects, closed means claimed boxes only.
        await box.drop_link("close")
        await wait_for(lambda: not box.connected, msg="link down")
        await box.restore_link()
        await wait_for(lambda: box.last_handshake_status == 404, msg="unclaimed refused after the window")
        ev = await wait_event(api, "unknown_chargepoint", chargepoint_id="SIM-NEW-1", reason="unclaimed")
        assert ev["data"]["admitted"] is False
    finally:
        await api.close()


async def _effective(api: Api, state: str) -> bool:
    return (await api.get("/admission"))[1]["effective"] == state


async def test_window_reopen_moves_the_end_and_close_is_idempotent(service_factory):
    svc = await service_factory(admission="closed")
    api = await Api(svc.rest_url).open()
    try:
        st, a = await api.post("/admission/open", {"for_s": 600})
        assert st == 200 and a["window"]["remaining_s"] > 590
        st, a = await api.post("/admission/open", {"for_s": 0.5})                  # shorter: the end moves
        assert st == 200 and a["window"]["remaining_s"] <= 0.5
        await wait_for(lambda: _effective(api, "closed"), timeout=3, msg="closed at the new end")

        assert (await api.post("/admission/open", {"for_s": 600}))[0] == 200
        st, a = await api.post("/admission/close", headers={"X-Caller": "cpms"})
        assert st == 200 and a["effective"] == "closed" and a["window"] is None and a["closed"] is True
        st, a = await api.post("/admission/close")                                 # nothing open: no event
        assert st == 200 and a["window"] is None and a["closed"] is False
        ev = await admission_events(api)
        assert [e["change"] for e in ev] == ["opened", "opened", "opened", "closed"]
        assert ev[3] == {"change": "closed", "until": None, "for_s": None, "caller": "cpms"}
    finally:
        await api.close()


async def test_no_window_when_the_opened_event_cannot_be_written():
    class BrokenStore:
        async def insert_event(self, *args):
            raise OSError("disk full")

    gw = Gateway(make_settings(admission="closed"), store=BrokenStore())
    with pytest.raises(OSError):
        await gw.open_admission(600)
    assert not gw.window_open() and gw.admission_json()["window"] is None


async def test_window_in_open_mode_is_refused(service, api):
    st, a = await api.get("/admission")
    assert a["default"] == "open" and a["effective"] == "open" and a["window"] is None
    st, body = await api.post("/admission/open", {"for_s": 60})
    assert st == 409 and "open already" in body["error"]


async def test_a_restart_closes_the_window(isolated_dir):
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
        assert [e["change"] for e in await admission_events(api)] == ["opened"]     # `until` says when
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
                     "auth_key_status": "none"}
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
        assert ev["data"]["auth_key_status"] == "active"
        connected = await wait_event(api, "connected", chargepoint_id="SIM-K", remote_address="198.51.100.2")
        assert connected["seq"] == ev["seq"] + 1 and connected["data"]["auth_key_status"] == "active"
    finally:
        await api.close()


@pytest.mark.parametrize("env,error", [
    ({"OCPP_ADMISSION_WINDOW_MAX_S": "0"}, "OCPP_ADMISSION_WINDOW_MAX_S"),
])
def test_settings_validation(env, error):
    from ocpp_rest.config import Settings
    with pytest.raises(ValueError, match=error):
        Settings.from_env(env)


class SlowStore:
    """What a registration needs of the store, slow enough for others to get in between."""

    def __init__(self):
        self.address, self.events, self.statuses, self.key_hash = None, [], [], None

    async def get_chargepoint(self, cp_id):
        await asyncio.sleep(0.01)
        return {"id": cp_id, "auth_key_hash": self.key_hash, "auth_key_pending_hash": None}

    async def list_connectors(self, cp_id):
        return []

    async def mark_connected(self, cp_id, address, now):
        await asyncio.sleep(0.02)
        self.address = address

    async def insert_event(self, ts, cp_id, connector_id, transaction_id, event, data):
        await asyncio.sleep(0.005)
        self.events.append((event, data.get("new_remote_address") or data.get("remote_address")
                            or data.get("change")))
        self.statuses.append(data.get("auth_key_status"))
        return len(self.events)


class Conn:
    def __init__(self, address):
        self.id, self.remote_address, self.key_ok, self.superseded = "SIM-R", address, False, False
        self.connected_at, self.gone = None, asyncio.Event()

    def silence(self):
        return 0.0

    async def close(self, reason):
        pass


async def test_racing_registrations_do_not_interleave():
    """Three connections for one id at once: the stored address is the live one's, and each
    connection's `superseded` and `connected` are written together."""
    store = SlowStore()
    gw = Gateway(make_settings(), store=store)
    conns = [Conn(f"198.51.100.{n}") for n in (1, 2, 3)]
    await asyncio.gather(*(gw.register(c) for c in conns))
    await gw.drain()
    assert gw.connections["SIM-R"] is conns[2] and store.address == "198.51.100.3"
    assert store.events == [("connected", "198.51.100.1"),
                            ("superseded", "198.51.100.2"), ("connected", "198.51.100.2"),
                            ("superseded", "198.51.100.3"), ("connected", "198.51.100.3")]
    assert store.statuses == ["none"] * 5


async def test_connected_waits_for_a_key_change_in_progress():
    """`connected` reads the key's status and is written under the box's key lock, like every
    `auth_key` event: a change in progress lands before it in the log, and `connected` carries
    the status after that change, never the one before it."""
    store = SlowStore()
    gw = Gateway(make_settings(), store=store)
    async with gw._key_lock("SIM-R"):                  # a key change in progress (a PUT, a rotation)
        registering = asyncio.create_task(gw.register(Conn("198.51.100.1")))
        await asyncio.sleep(0.2)
        assert store.events == []                      # the registration waits
        store.key_hash = "scrypt$x"
        await gw.events.emit("auth_key", "SIM-R", change="set")
    await registering
    assert store.events == [("auth_key", "set"), ("connected", "198.51.100.1")]
    assert store.statuses == [None, "active"]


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
        ev = await wait_event(api, "unknown_chargepoint", chargepoint_id="SIM-BOT-1", reason="window")
        assert ev["data"]["admitted"] is True and ev["data"]["path"] == "/OCPP16/SIM-BOT-1"
        st, a = await api.post("/admission/close")
        assert a["closed"] is True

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
