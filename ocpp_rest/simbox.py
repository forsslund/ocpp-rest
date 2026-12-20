#!/usr/bin/env python3
"""Simulated ChargeAmps-like charge point that behaves as the real boxes did.

    uv run python tools/simbox.py [cp_id] [ws-url]
    SIMBOX_CONNECTORS=2 SIMBOX_CTL_PORT=9100 uv run python tools/simbox.py SIM-1 ws://127.0.0.1:9000/OCPP16

The gateway's own tests drive it in-process, and `ocpp-rest --sim` runs a
scenario's worth of them inside the gateway (ocpp_rest/sim.py).

The box keeps its state (transactions, profiles, energy counters) across
reconnects, like the real thing; only the websocket is new. Verified quirks
it reproduces (docs/hardware.md):

  * without a TxProfile the car charges at 6 A (pilot minimum)
  * only a TxProfile with the *matching transactionId* on the *connector*
    takes effect; TxDefaultProfile, connector 0 and wrong tx are accepted and
    ignored
  * highest stackLevel wins among installed profiles for the transaction
    (the Dawn shadowing seen on hardware); same profile id replaces
  * numberPhases switches between 1 and 3 phases mid-session
  * profiles die with their transaction
  * GetCompositeSchedule -> CALLERROR NotSupported
  * ClearChargingProfile answers Accepted if the profile existed, else Unknown
  * GetConfigurationMaxKeys: 3 -- asking for more keys by name is an error,
    asking for *all* keys (no list) works
  * the car draws a little less than the limit (Tesla factor 0.93)
  * honours a two-period schedule: after the first period's window passes
    without a refresh the box itself drops to the second period. That is
    how the safety net gets tested. Absolute schedules count from
    startSchedule, Relative ones from installation (the transaction start
    is unknown to a fresh connection).
  * MaxChargingProfilesInstalled: a new profile id beyond the limit is
    Rejected (ASSUMPTION -- untested on hardware)
  * AuthorizeRemoteTxRequests: RemoteStartTransaction triggers Authorize
    before StartTransaction, as on Aura
  * one timer for remote starts waiting for a cable (auto_plug off), shared
    by the connectors: a second start within ConnectionTimeOut takes it over,
    and the first connector stays in Preparing until ChangeAvailability
    Inoperative + Operative, or a new remote start, frees it (measured on an
    Aura 2026-12-16; that it is a shared timer is a guess). ASSUMPTIONS: a
    cable in a hung connector starts the session, and Inoperative is kept
    across a reboot
  * with cable_fault every session fails the way one did on an Aura (fw 155):
    the limit is Accepted, the connector goes to SuspendedEVSE with NoError,
    no current flows
  * DataTransfer com.chargeamps / ChargingLimitations answers with each
    connector's limits. Cable Limit is 0 with cable_fault and on a free
    connector (both measured). ASSUMPTION: it is 32 in a normal charge
  * TriggerMessage(MeterValues) answers Accepted and then sends one
    MeterValues (context Trigger) for the requested connector, or for all
    of them without connectorId; it only reads, the energy register advances
    with the periodic samples

Extras for testing (SIMBOX_* env or SimBoxConfig):

  * N connectors, HTTP Basic Auth (and a new AuthorizationKey over OCPP,
    the Aura way, or a box that rejects or ignores it), reconnect without BootNotification
    (Dawn), resume with an in-flight transaction (SIMBOX_RESUME_TX=<id>: no
    StartTransaction, only MeterValues carrying the id -- a real Aura after a
    server restart)
  * a car model per connector (max amps, 1/3-phase, "full after N Wh" ramps
    the current down like a nearly full battery)
  * a control API on SIMBOX_CTL_PORT (default 9100):
      POST /plug {connector, id_tag?}   plug a car in; with id_tag the box does
                                        Authorize + StartTransaction (RFID swipe)
      POST /unplug {connector}          StopTransaction(EVDisconnected) if running
      POST /car {connector, max_amps?, phases?, full_after_wh?}
      POST /drop-link {mode?}           "silent" (default): TCP stays open, box
                                        goes mute -- what real 4G loss looks like;
                                        "close": actually closes the socket
      POST /restore-link
      GET  /state
  * incoming calls are handled concurrently and tracked (max_in_flight) so
    a test can prove the gateway serialises its calls per charge point
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

import websockets
from aiohttp import web
from ocpp.exceptions import NotSupportedError, PropertyConstraintViolationError
from ocpp.routing import on
from ocpp.v16 import ChargePoint as BaseChargePoint
from ocpp.v16 import call, call_result
from ocpp.v16.enums import Action
from websockets.exceptions import InvalidStatus

log = logging.getLogger("simbox")

PILOT_MIN_A = 6.0
_KEEP = object()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ocpp_time(dt: datetime | None = None) -> str:
    return (dt or utcnow()).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class SimBoxConfig:
    cp_id: str = "SIM-1"
    url: str = "ws://127.0.0.1:9000/OCPP16"
    connectors: int = 2
    auth_key: str | None = None
    # ChangeConfiguration(AuthorizationKey): "hex" = Aura (fw 155): a hex
    # value is Accepted, its decoded bytes become the password, the socket is
    # closed and the box reconnects with it; anything else Rejected.
    # "rejected" = never; "ignored" = Accepted, and nothing changes;
    # "garbled" = Accepted, then it reconnects with a wrong password (a box
    # that stores the key wrongly: locked out until the gateway gives up);
    # "reboot" = RebootRequired, and the key is used after the next Reset.
    authorization_key: str = "hex"
    skip_boot_on_reconnect: bool = False
    resume_tx: int | None = None
    resume_amps: float = 8.0
    resume_phases: int = 3
    meter_interval: float = 5.0
    ctl_host: str = "127.0.0.1"
    ctl_port: int | None = 9100          # None = no control API, 0 = random
    # RemoteStart on an empty connector plugs a car in. False: as the real box,
    # Preparing until a cable comes (plug) or ConnectionTimeOut has passed.
    auto_plug: bool = True
    connection_timeout: int = 180        # ConnectionTimeOut until ChangeConfiguration changes it
    one_start_timer: bool = True         # the Aura fault; False = a timer per connector
    cable_fault: bool = False            # no session gets any current, and Cable Limit is 0
    reject_availability: bool = False    # answer every ChangeAvailability with Rejected
    vendor: str = "Charge Amps"
    model: str = "AURA"
    firmware: str = "155-sim"
    meter_type: str = "ATM90E32AS"
    max_profiles: int = 24
    max_stack_level: int = 7
    max_periods: int = 8
    feature_profiles: str = "Core,FirmwareManagement,LocalAuthListManagement,RemoteTrigger,SmartCharging"
    get_configuration_max_keys: int = 3
    reconnect_delay: float = 3.0
    finishing_delay: float = 1.0
    car_factor: float = 0.93
    concurrent_handlers: bool = True
    handler_delay: float = 0.05          # makes call concurrency observable
    response_timeout: float = 10.0
    # Extra handshake headers, e.g. X-Forwarded-For to play a box behind a proxy.
    extra_headers: dict[str, str] | None = None

    @classmethod
    def from_env(cls, argv: list[str] | None = None) -> "SimBoxConfig":
        argv = sys.argv[1:] if argv is None else argv
        e = os.environ
        c = cls()
        if len(argv) > 0:
            c.cp_id = argv[0]
        if len(argv) > 1:
            c.url = argv[1]
        c.cp_id = e.get("SIMBOX_CP_ID", c.cp_id)
        c.url = e.get("SIMBOX_URL", c.url)
        c.connectors = int(e.get("SIMBOX_CONNECTORS", c.connectors))
        c.auth_key = e.get("SIMBOX_AUTH_KEY") or None
        c.skip_boot_on_reconnect = _env_bool("SIMBOX_SKIP_BOOT_ON_RECONNECT", c.skip_boot_on_reconnect)
        c.resume_tx = int(e["SIMBOX_RESUME_TX"]) if e.get("SIMBOX_RESUME_TX") else None
        c.resume_amps = float(e.get("SIMBOX_RESUME_AMPS", c.resume_amps))
        c.resume_phases = int(e.get("SIMBOX_RESUME_PHASES", c.resume_phases))
        c.meter_interval = float(e.get("SIMBOX_METER_INTERVAL", c.meter_interval))
        c.ctl_host = e.get("SIMBOX_CTL_HOST", c.ctl_host)
        c.ctl_port = int(e.get("SIMBOX_CTL_PORT", c.ctl_port))
        c.auto_plug = _env_bool("SIMBOX_AUTO_PLUG", c.auto_plug)
        c.model = e.get("SIMBOX_MODEL", c.model)
        c.max_profiles = int(e.get("SIMBOX_MAX_PROFILES", c.max_profiles))
        c.max_stack_level = int(e.get("SIMBOX_MAX_STACK_LEVEL", c.max_stack_level))
        c.reconnect_delay = float(e.get("SIMBOX_RECONNECT_DELAY", c.reconnect_delay))
        return c


@dataclass
class Car:
    max_amps: float = 32.0
    phases: int = 3
    full_after_wh: float | None = None


@dataclass
class Profile:
    id: int
    stack_level: int
    purpose: str
    tx_id: int | None
    kind: str
    connector: int
    periods: list[dict]          # [{"start": s, "limit": A, "phases": n}]
    start_at: datetime           # Absolute: startSchedule; else installation time
    installed_at: datetime

    def limit_at(self, now: datetime) -> tuple[float, int, int]:
        elapsed = (now - self.start_at).total_seconds()
        idx = 0
        for i, p in enumerate(self.periods):
            if p["start"] <= elapsed:
                idx = i
        p = self.periods[idx]
        return p["limit"], p["phases"], idx

    def to_json(self) -> dict:
        d = asdict(self)
        d["start_at"] = self.start_at.isoformat()
        d["installed_at"] = self.installed_at.isoformat()
        return d


class Connector:
    def __init__(self, n: int):
        self.n = n
        self.status = "Available"
        self.tx_id: int | None = None
        self.id_tag: str | None = None
        self.plugged = False
        self.inoperative = False
        self.waiting_tag: str | None = None      # remote start accepted, no cable yet
        self.car = Car()
        self.energy_wh = 24_475_000.0 + n * 1000
        self.session_start_wh: float | None = None
        self.full_factor = 1.0
        self.last_currents = [0.0, 0.0, 0.0]


class SimBox(BaseChargePoint):
    """One websocket connection's worth of protocol handling; the durable
    state lives on the runner."""

    def __init__(self, ws, runner: "SimBoxRunner"):
        super().__init__(runner.cfg.cp_id, ws, response_timeout=runner.cfg.response_timeout)
        self.runner = runner
        self.cfg = runner.cfg

    # --- traffic ------------------------------------------------------------

    async def route_message(self, raw_message):
        if self.runner.link == "silent":
            self.runner.dropped += 1
            return
        try:
            msg = json.loads(raw_message)
        except ValueError:
            return await super().route_message(raw_message)
        if isinstance(msg, list) and msg and msg[0] == 2 and self.cfg.concurrent_handlers:
            self.runner.received_calls.append(msg[2])
            del self.runner.received_calls[:-50]
            asyncio.create_task(self._handle_tracked(raw_message))
            return None
        if isinstance(msg, list) and msg and msg[0] == 2:
            self.runner.received_calls.append(msg[2])
        return await super().route_message(raw_message)

    async def _handle_tracked(self, raw_message):
        r = self.runner
        r.calls_in_flight += 1
        r.calls_total += 1
        r.max_in_flight = max(r.max_in_flight, r.calls_in_flight)
        try:
            if self.cfg.handler_delay:
                await asyncio.sleep(self.cfg.handler_delay)
            await super().route_message(raw_message)
        finally:
            r.calls_in_flight -= 1

    async def _send(self, message):
        if self.runner.link == "silent":
            self.runner.dropped += 1
            return None
        return await super()._send(message)

    async def call(self, payload, **kw):
        """A call whose answer cannot come any more fails at once. The
        library alone would wait `response_timeout` on a closed socket, and
        the box would be gone for that long instead of reconnecting: a
        connection closed while MeterValues was unanswered kept it away for
        10 s."""
        request = asyncio.ensure_future(super().call(payload, **kw))
        closed = asyncio.ensure_future(self._connection.wait_closed())
        try:
            await asyncio.wait({request, closed}, return_when=asyncio.FIRST_COMPLETED)
            if not request.done():
                raise ConnectionError(f"connection closed before the answer to {type(payload).__name__}")
            return request.result()
        finally:
            request.cancel()
            closed.cancel()

    # --- server -> box ------------------------------------------------------

    @on(Action.remote_start_transaction)
    async def on_remote_start(self, id_tag, connector_id=None, **kw):
        c = self.runner.connectors.get(connector_id or 1)
        if c is None or c.tx_id is not None or c.inoperative:
            return call_result.RemoteStartTransaction(status="Rejected")
        if not c.plugged:
            if not self.cfg.auto_plug:
                self.runner.wait_for_cable(c, id_tag, float(self.configuration()["ConnectionTimeOut"]))
                return call_result.RemoteStartTransaction(status="Accepted")
            c.plugged = True
        asyncio.create_task(self.runner.start_session(c, id_tag))
        return call_result.RemoteStartTransaction(status="Accepted")

    @on(Action.remote_stop_transaction)
    async def on_remote_stop(self, transaction_id, **kw):
        for c in self.runner.connectors.values():
            if c.tx_id == transaction_id:
                asyncio.create_task(self.runner.stop_session(c, "Remote"))
                return call_result.RemoteStopTransaction(status="Accepted")
        return call_result.RemoteStopTransaction(status="Rejected")

    @on(Action.change_availability)
    async def on_change_availability(self, connector_id, type, **kw):
        r = self.runner
        targets = [c for c in r.connectors.values() if connector_id in (0, c.n)]
        if not targets or self.cfg.reject_availability:
            return call_result.ChangeAvailability(status="Rejected")
        r.availability_received.append((connector_id, type))
        for c in targets:
            c.inoperative = type == "Inoperative"
            if c.inoperative:
                c.waiting_tag = None
        asyncio.create_task(r.show_availability(targets))
        scheduled = type == "Inoperative" and any(c.tx_id is not None for c in targets)
        return call_result.ChangeAvailability(status="Scheduled" if scheduled else "Accepted")

    @on(Action.set_charging_profile)
    async def on_set_charging_profile(self, connector_id, cs_charging_profiles, **kw):
        p = cs_charging_profiles
        r = self.runner
        pid = int(p["charging_profile_id"])
        purpose = p.get("charging_profile_purpose")
        sched = p["charging_schedule"]
        periods = [{"start": int(x["start_period"]), "limit": float(x["limit"]),
                    "phases": int(x.get("number_phases", 3))}
                   for x in sched["charging_schedule_period"]]
        if pid not in r.profiles and len(r.profiles) >= self.cfg.max_profiles:
            log.info("SetChargingProfile %s rejected: %s profiles installed", pid, len(r.profiles))
            return call_result.SetChargingProfile(status="Rejected")
        if len(periods) > self.cfg.max_periods:
            return call_result.SetChargingProfile(status="Rejected")
        now = utcnow()
        kind = p.get("charging_profile_kind") or "Relative"
        start_at = _parse_ts(sched.get("start_schedule")) if kind == "Absolute" else None
        prof = Profile(id=pid, stack_level=int(p.get("stack_level", 0)), purpose=purpose,
                       tx_id=p.get("transaction_id"), kind=kind, connector=connector_id,
                       periods=periods, start_at=start_at or now, installed_at=now)
        r.profiles[pid] = prof          # same id replaces (verified on Aura and Dawn)
        r.profiles_received += 1
        c = r.connectors.get(connector_id)
        applies = (purpose == "TxProfile" and c is not None and c.tx_id is not None
                   and prof.tx_id == c.tx_id)
        if applies:
            eff = r.effective_profile(c)
            shadowed = eff is not None and eff.id != pid
            log.info("connector %s: TxProfile %s %s (%s periods, stack %s)%s", connector_id, pid,
                     "APPLIED" if not shadowed else "accepted but SHADOWED by stack %s" % eff.stack_level,
                     len(periods), prof.stack_level, "" if not shadowed else "")
        else:
            log.info("connector %s: %s %s accepted but IGNORED (tx=%s, connector tx=%s)",
                     connector_id, purpose, pid, prof.tx_id, c.tx_id if c else None)
        return call_result.SetChargingProfile(status="Accepted")

    @on(Action.clear_charging_profile)
    async def on_clear(self, id=None, connector_id=None, charging_profile_purpose=None,
                       stack_level=None, **kw):
        r = self.runner
        if id is not None:
            if id in r.profiles:
                del r.profiles[id]
                return call_result.ClearChargingProfile(status="Accepted")
            return call_result.ClearChargingProfile(status="Unknown")
        victims = [pid for pid, p in r.profiles.items()
                   if (connector_id is None or p.connector == connector_id)
                   and (charging_profile_purpose is None or p.purpose == charging_profile_purpose)
                   and (stack_level is None or p.stack_level == stack_level)]
        for pid in victims:
            del r.profiles[pid]
        return call_result.ClearChargingProfile(status="Accepted" if victims else "Unknown")

    @on(Action.get_composite_schedule)
    async def on_composite(self, **kw):
        # A real Aura: CALLERROR NotSupported, not a CALLRESULT.
        raise NotSupportedError(details={"cause": "GetCompositeSchedule not supported"})

    def configuration(self) -> dict:
        cfg = self.cfg
        keys = {
            "NumberOfConnectors": str(cfg.connectors),
            "GetConfigurationMaxKeys": str(cfg.get_configuration_max_keys),
            "SupportedFeatureProfiles": cfg.feature_profiles,
            "ChargeProfileMaxStackLevel": str(cfg.max_stack_level),
            "MaxChargingProfilesInstalled": str(cfg.max_profiles),
            "ChargingScheduleMaxPeriods": str(cfg.max_periods),
            "ChargingScheduleAllowedChargingRateUnit": "Current,Power",
            "ACPhaseSwitchingSupported": "true",
            "MeterValueSampleInterval": str(int(cfg.meter_interval)),
            "AuthorizeRemoteTxRequests": "true",
            "ConnectionTimeOut": str(cfg.connection_timeout),
            "HeartbeatInterval": str(self.runner.heartbeat_interval),
            "InstallationCurrent": "0.63," + ",".join(f"{n}.32" for n in range(1, cfg.connectors + 1)),
            "InstallationOfflineCurrent": ",".join(f"{n}.32" for n in range(1, cfg.connectors + 1)),
            "ConnectorPhaseRotation": "0.RST",
            "LocalAuthListEnabled": "false",
        }
        keys.update(self.runner.config_overrides)
        return keys

    @on(Action.get_configuration)
    async def on_get_configuration(self, key=None, **kw):
        keys = self.configuration()
        if key and len(key) > self.cfg.get_configuration_max_keys:
            # GetConfigurationMaxKeys: 3 -- a real Aura errors here.
            raise PropertyConstraintViolationError(
                details={"cause": f"at most {self.cfg.get_configuration_max_keys} keys"})
        wanted = key or list(keys)
        return call_result.GetConfiguration(
            configuration_key=[{"key": k, "readonly": False, "value": keys[k]} for k in wanted if k in keys],
            unknown_key=[k for k in wanted if k not in keys] or None)

    @on(Action.change_configuration)
    async def on_change_configuration(self, key, value, **kw):
        if key == "AuthorizationKey":
            return self.change_authorization_key(value)
        # Accepted, stored, readable back -- and, like the real box for three
        # of four "obvious" keys, without any effect.
        self.runner.config_overrides[key] = value
        return call_result.ChangeConfiguration(status="Accepted")

    def change_authorization_key(self, value: str):
        # Write-only: never stored in config_overrides, never read back.
        mode = self.cfg.authorization_key
        if mode == "ignored":
            return call_result.ChangeConfiguration(status="Accepted")
        try:
            password = bytes.fromhex(value).decode("utf-8")
        except ValueError:
            password = None
        if mode not in ("hex", "garbled", "reboot") or not password:
            return call_result.ChangeConfiguration(status="Rejected")
        if mode == "reboot":
            self.runner.key_after_reboot = password
            return call_result.ChangeConfiguration(status="RebootRequired")
        self.cfg.auth_key = password if mode == "hex" else password[::-1] + "?"

        async def reconnect():
            await asyncio.sleep(0.05)          # the .conf goes first
            await self._connection.close(code=1001)
        asyncio.create_task(reconnect())
        return call_result.ChangeConfiguration(status="Accepted")

    @on(Action.unlock_connector)
    async def on_unlock(self, connector_id, **kw):
        return call_result.UnlockConnector(status="Unlocked")

    @on(Action.trigger_message)
    async def on_trigger(self, requested_message, connector_id=None, **kw):
        r = self.runner
        r.triggers_received += 1
        if requested_message != "MeterValues":
            return call_result.TriggerMessage(status="NotImplemented")
        if connector_id is not None and connector_id not in r.connectors:
            return call_result.TriggerMessage(status="Rejected")

        async def send():
            await asyncio.sleep(0.05)          # the .conf goes first, as on the real box
            try:
                await r.send_meter_values(only=connector_id, trigger=True)
            except Exception as e:  # noqa: BLE001
                log.info("%s: triggered MeterValues failed: %s", self.cfg.cp_id, e)
        asyncio.create_task(send())
        return call_result.TriggerMessage(status="Accepted")

    @on(Action.data_transfer)
    async def on_data_transfer(self, vendor_id, message_id=None, data=None, **kw):
        if vendor_id != "com.chargeamps":
            return call_result.DataTransfer(status="UnknownVendorId")
        if message_id != "ChargingLimitations":
            return call_result.DataTransfer(status="UnknownMessageId")
        return await self.charging_limitations()

    async def charging_limitations(self):
        """The reply of an Aura (fw 155): JSON in a string."""
        connectors = []
        for c in self.runner.connectors.values():
            limits = [{"limitationId": 1, "limitationName": "HW Limit", "current": 32, "phases": 3},
                      {"limitationId": 2, "limitationName": "Installation Limit", "current": 32, "phases": 3},
                      {"limitationId": 3, "limitationName": "Assigned Limit", "current": 32, "phases": 3},
                      {"limitationId": 4, "limitationName": "User Limit", "current": 32}]
            offered = 32
            eff = self.runner.effective_limit(c)
            if eff is not None:
                offered = eff["amps"]
                limits.append({"limitationId": 6, "limitationName": "TxProfile",
                               "current": eff["amps"], "phases": eff["phases"]})
            cable = 32 if c.tx_id is not None and not self.cfg.cable_fault else 0
            limits.append({"limitationId": 9, "limitationName": "Cable Limit", "current": cable})
            if c.tx_id is not None:            # a free Aura connector offers 32 A all the same
                offered = min(offered, cable)
            connectors.append({"connectorId": c.n, "currentOffered": offered, "phasesOffered": 3,
                               "limitations": limits})
        return call_result.DataTransfer(
            status="Accepted", data=json.dumps({"version": 1, "connectors": connectors}))

    @on(Action.reset)
    async def on_reset(self, type, **kw):
        asyncio.create_task(self.runner.reboot())
        return call_result.Reset(status="Accepted")

    @on(Action.get_local_list_version)
    async def on_get_local_list_version(self, **kw):
        return call_result.GetLocalListVersion(list_version=-1)


class SimBoxRunner:
    """Durable box state + connection loop + control API."""

    def __init__(self, cfg: SimBoxConfig):
        self.cfg = cfg
        self.connectors = {n: Connector(n) for n in range(1, cfg.connectors + 1)}
        self.profiles: dict[int, Profile] = {}
        self.config_overrides: dict[str, str] = {}
        self.box: SimBox | None = None
        self.connected = False
        self.link = "up"                      # up | silent | closed
        self._link_restored = asyncio.Event()
        self._link_restored.set()
        self._stopping = False
        self._tasks: list[asyncio.Task] = []
        self._ctl_runner: web.AppRunner | None = None
        self.ctl_port: int | None = None
        self.heartbeat_interval = 60
        self.boots_sent = 0
        self.connections = 0
        self.reboot_pending = False
        self.last_handshake_status: int | None = None
        self.last_error: str | None = None
        self.calls_in_flight = 0
        self.max_in_flight = 0
        self.calls_total = 0
        self.dropped = 0
        self.profiles_received = 0
        self.received_calls: list[str] = []
        self.meter_values_sent = 0
        self.triggers_received = 0
        self.availability_received: list[tuple[int, str]] = []
        self._cable_timers: dict[int, asyncio.Task] = {}      # connector, or 0 when shared
        self.key_after_reboot: str | None = None

    # --- lifecycle ----------------------------------------------------------

    async def start(self) -> "SimBoxRunner":
        if self.cfg.ctl_port is not None:
            await self._start_ctl()
        self._tasks.append(asyncio.create_task(self._run(), name=f"simbox:{self.cfg.cp_id}"))
        return self

    async def stop(self) -> None:
        self._stopping = True
        self.link = "closed"
        self._link_restored.set()
        if self.box is not None:
            try:
                await self.box._connection.close()
            except Exception:  # noqa: BLE001
                pass
        tasks = [*self._tasks, *self._cable_timers.values()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._ctl_runner is not None:
            await self._ctl_runner.cleanup()

    async def _run(self) -> None:
        first = True
        while not self._stopping:
            if self.link == "closed":
                await self._link_restored.wait()
                if self._stopping:
                    break
                await asyncio.sleep(0.05)
                continue
            headers = dict(self.cfg.extra_headers or {})
            if self.cfg.auth_key is not None:
                token = base64.b64encode(f"{self.cfg.cp_id}:{self.cfg.auth_key}".encode()).decode()
                headers["Authorization"] = f"Basic {token}"
            url = f"{self.cfg.url.rstrip('/')}/{self.cfg.cp_id}"
            try:
                async with websockets.connect(url, subprotocols=["ocpp1.6"], additional_headers=headers,
                                              ping_interval=None, open_timeout=10) as ws:
                    self.last_handshake_status = 101
                    self.box = SimBox(ws, self)
                    self.connected = True
                    self.connections += 1
                    recv_task = asyncio.create_task(self.box.start())
                    hb_task = asyncio.create_task(self._heartbeat_loop())
                    try:
                        await self._on_connected(first)
                        first = False
                        await self._meter_loop(recv_task)
                    finally:
                        hb_task.cancel()
                        recv_task.cancel()
                        await asyncio.gather(hb_task, recv_task, return_exceptions=True)
                        self.connected = False
                        self.box = None
            except asyncio.CancelledError:
                raise
            except InvalidStatus as e:
                self.last_handshake_status = e.response.status_code
                self.last_error = f"handshake rejected: HTTP {e.response.status_code}"
                log.info("%s: %s", self.cfg.cp_id, self.last_error)
            except Exception as e:  # noqa: BLE001
                self.last_error = f"{type(e).__name__}: {e}"
                log.info("%s: connection ended (%s)", self.cfg.cp_id, self.last_error)
            if self._stopping:
                break
            await asyncio.sleep(self.cfg.reconnect_delay)

    async def _on_connected(self, first: bool) -> None:
        box = self.box
        send_boot = first or self.reboot_pending or not self.cfg.skip_boot_on_reconnect
        if send_boot:
            r = await box.call(call.BootNotification(
                charge_point_model=self.cfg.model, charge_point_vendor=self.cfg.vendor,
                charge_point_serial_number=self.cfg.cp_id, firmware_version=self.cfg.firmware,
                meter_type=self.cfg.meter_type))
            self.boots_sent += 1
            self.reboot_pending = False
            self.heartbeat_interval = int(getattr(r, "interval", 60) or 60)
            log.info("%s: BootNotification -> %s (interval %s)", self.cfg.cp_id, r.status, r.interval)
        else:
            log.info("%s: reconnected without BootNotification (Dawn style)", self.cfg.cp_id)
        await box.call(call.StatusNotification(connector_id=0, error_code="NoError", status="Available"))
        if first and self.cfg.resume_tx is not None:
            c = self.connectors[1]
            c.tx_id = int(self.cfg.resume_tx)
            c.plugged = True
            c.status = "Charging"
            c.session_start_wh = c.energy_wh - 500
            now = utcnow()
            self.profiles[101] = Profile(
                id=101, stack_level=self.cfg.max_stack_level, purpose="TxProfile", tx_id=c.tx_id,
                kind="Relative", connector=1,
                periods=[{"start": 0, "limit": self.cfg.resume_amps, "phases": self.cfg.resume_phases}],
                start_at=now, installed_at=now)
            log.info("%s: pretending tx %s already runs on connector 1 at %g A",
                     self.cfg.cp_id, c.tx_id, self.cfg.resume_amps)
        for c in self.connectors.values():
            await self.set_status(c, c.status)

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_interval)
            if self.link == "up" and self.box is not None:
                try:
                    await self.box.call(call.Heartbeat())
                except Exception as e:  # noqa: BLE001
                    log.info("%s: heartbeat failed: %s", self.cfg.cp_id, e)

    async def _meter_loop(self, recv_task: asyncio.Task) -> None:
        while not recv_task.done() and self.link != "closed" and not self._stopping:
            await asyncio.sleep(self.cfg.meter_interval)
            if self.link != "up" or recv_task.done() or self.box is None:
                continue
            try:
                await self.send_meter_values()
            except Exception as e:  # noqa: BLE001
                log.info("%s: MeterValues failed: %s", self.cfg.cp_id, e)
                if recv_task.done():
                    break

    # --- the electrical model -----------------------------------------------

    def effective_profile(self, c: Connector) -> Profile | None:
        if c.tx_id is None:
            return None
        candidates = [p for p in self.profiles.values()
                      if p.purpose == "TxProfile" and p.connector == c.n and p.tx_id == c.tx_id]
        if not candidates:
            return None
        return max(candidates, key=lambda p: (p.stack_level, p.installed_at))

    def effective_limit(self, c: Connector, now: datetime | None = None) -> dict | None:
        prof = self.effective_profile(c)
        if prof is None:
            return None
        limit, phases, idx = prof.limit_at(now or utcnow())
        return {"amps": limit, "phases": phases, "profile_id": prof.id,
                "stack_level": prof.stack_level, "period_index": idx, "periods": len(prof.periods)}

    def currents(self, c: Connector, now: datetime) -> list[float]:
        if c.tx_id is None or not c.plugged or self.cfg.cable_fault:
            return [0.0, 0.0, 0.0]
        eff = self.effective_limit(c, now)
        if eff is not None:
            limit, phases = eff["amps"], eff["phases"]
        else:
            limit, phases = PILOT_MIN_A, 3
        phases = min(phases, c.car.phases)
        a = min(limit, c.car.max_amps) * self.cfg.car_factor
        if (c.car.full_after_wh is not None and c.session_start_wh is not None
                and c.energy_wh - c.session_start_wh >= c.car.full_after_wh):
            c.full_factor *= 0.6
            a *= c.full_factor
            if a < 0.3:
                a = 0.0
        return [a] * 3 if phases == 3 else [a, 0.0, 0.0]

    async def send_meter_values(self, only: int | None = None, trigger: bool = False) -> None:
        """One MeterValues per connector (or only connector `only`). A
        periodic sample integrates the energy over the interval; a triggered
        one only reads, so it never counts energy twice."""
        box = self.box
        if box is None:
            return
        now = utcnow()
        ctx = "Trigger" if trigger else "Sample.Periodic"
        for c in list(self.connectors.values()):
            if only is not None and c.n != only:
                continue
            i = self.currents(c, now)
            c.last_currents = i
            power = sum(i) * 235.0
            if not trigger:
                c.energy_wh += power * self.cfg.meter_interval / 3600
            sv = [{"value": "34.2", "context": ctx, "measurand": "Temperature",
                   "location": "Body", "unit": "Celsius"},
                  {"value": str(int(c.energy_wh)), "context": ctx,
                   "measurand": "Energy.Active.Import.Register", "unit": "Wh"},
                  {"value": f"{power:.2f}", "context": ctx,
                   "measurand": "Power.Active.Import", "unit": "W"}]
            for ph, a in zip(("L1", "L2", "L3"), i):
                sv.append({"value": f"{a:.3f}", "context": ctx,
                           "measurand": "Current.Import", "phase": ph, "unit": "A"})
                sv.append({"value": "237.5", "context": ctx,
                           "measurand": "Voltage", "phase": ph, "unit": "V"})
            kw = {"transaction_id": c.tx_id} if c.tx_id is not None else {}
            await box.call(call.MeterValues(
                connector_id=c.n, meter_value=[{"timestamp": ocpp_time(now), "sampledValue": sv}], **kw))
            self.meter_values_sent += 1

    # --- box -> server actions ----------------------------------------------

    async def set_status(self, c: Connector, status: str) -> None:
        c.status = status
        if self.box is not None and self.link == "up":
            await self.box.call(call.StatusNotification(
                connector_id=c.n, error_code="NoError", status=status))

    async def _show(self, c: Connector, status: str) -> None:
        """set_status from a task of its own: the link may go at any time."""
        try:
            await self.set_status(c, status)
        except Exception as e:  # noqa: BLE001
            log.info("connector %s: StatusNotification failed: %s", c.n, e)

    def wait_for_cable(self, c: Connector, id_tag: str, timeout: float) -> None:
        c.waiting_tag = id_tag
        asyncio.create_task(self._show(c, "Preparing"))
        n = 0 if self.cfg.one_start_timer else c.n
        if n in self._cable_timers:
            self._cable_timers[n].cancel()       # the fault: it may be the other connector's
        self._cable_timers[n] = asyncio.create_task(self._cable_timeout(c, timeout))

    async def _cable_timeout(self, c: Connector, timeout: float) -> None:
        await asyncio.sleep(timeout)
        if c.waiting_tag is not None:
            c.waiting_tag = None
            await self._show(c, "Available")

    async def show_availability(self, connectors: list[Connector]) -> None:
        await asyncio.sleep(0.05)                # the .conf goes first
        for c in connectors:
            if c.inoperative and c.tx_id is None:
                await self._show(c, "Unavailable")
            elif not c.inoperative and c.status == "Unavailable":
                await self._show(c, "Preparing" if c.plugged else "Available")

    async def start_session(self, c: Connector, id_tag: str) -> None:
        box = self.box
        if box is None or c.tx_id is not None:
            return
        try:
            if c.status != "Preparing":
                await self.set_status(c, "Preparing")
            auth = await box.call(call.Authorize(id_tag=id_tag))
            status = (auth.id_tag_info or {}).get("status")
            if status != "Accepted":
                log.info("connector %s: Authorize(%s) -> %s, not starting", c.n, id_tag, status)
                return
            r = await box.call(call.StartTransaction(
                connector_id=c.n, id_tag=id_tag, meter_start=int(c.energy_wh), timestamp=ocpp_time()))
            c.tx_id = r.transaction_id
            c.id_tag = id_tag
            c.session_start_wh = c.energy_wh
            c.full_factor = 1.0
            if (r.id_tag_info or {}).get("status") != "Accepted":
                log.info("connector %s: StartTransaction tx %s not accepted -> stopping (DeAuthorized)",
                         c.n, c.tx_id)
                await self.stop_session(c, "DeAuthorized")
                return
            log.info("connector %s: transaction %s started, charging at %s A (no profile yet)",
                     c.n, c.tx_id, PILOT_MIN_A)
            await self.set_status(c, "SuspendedEVSE" if self.cfg.cable_fault else "Charging")
        except Exception as e:  # noqa: BLE001
            log.info("connector %s: start_session failed: %s", c.n, e)

    async def stop_session(self, c: Connector, reason: str) -> None:
        box = self.box
        tx = c.tx_id
        if tx is None:
            return
        try:
            if box is not None and self.link == "up":
                await box.call(call.StopTransaction(
                    transaction_id=tx, meter_stop=int(c.energy_wh), timestamp=ocpp_time(), reason=reason))
        except Exception as e:  # noqa: BLE001
            log.info("connector %s: StopTransaction failed: %s", c.n, e)
        c.tx_id, c.id_tag, c.session_start_wh = None, None, None
        # The profile dies with its transaction.
        self.profiles = {pid: p for pid, p in self.profiles.items()
                         if not (p.purpose == "TxProfile" and p.connector == c.n)}
        log.info("connector %s: transaction %s stopped (%s)", c.n, tx, reason)
        await self.set_status(c, "Finishing")
        await asyncio.sleep(self.cfg.finishing_delay)
        await self.set_status(c, "Unavailable" if c.inoperative else "Available")

    async def plug(self, connector: int, id_tag: str | None = None) -> dict:
        c = self.connectors[connector]
        c.plugged = True
        if c.tx_id is None and not c.inoperative:
            id_tag, c.waiting_tag = id_tag or c.waiting_tag, None
            await self.set_status(c, "Preparing")
            if id_tag:
                asyncio.create_task(self.start_session(c, id_tag))
        return self.connector_state(c)

    async def unplug(self, connector: int) -> dict:
        c = self.connectors[connector]
        if c.tx_id is not None:
            await self.stop_session(c, "EVDisconnected")
        c.plugged = False
        await self.set_status(c, "Unavailable" if c.inoperative else "Available")
        return self.connector_state(c)

    def set_car(self, connector: int, max_amps=None, phases=None, full_after_wh=_KEEP) -> dict:
        """What the car can take. full_after_wh=None clears a "full" setting;
        leave it out to keep the current one."""
        c = self.connectors[connector]
        if max_amps is not None:
            c.car.max_amps = float(max_amps)
        if phases is not None:
            c.car.phases = int(phases)
        if full_after_wh is not _KEEP:
            c.car.full_after_wh = None if full_after_wh is None else float(full_after_wh)
        c.full_factor = 1.0
        return self.connector_state(c)

    async def drop_link(self, mode: str = "silent") -> None:
        if mode == "close":
            self.link = "closed"
            self._link_restored.clear()
            if self.box is not None:
                try:
                    await self.box._connection.close()
                except Exception:  # noqa: BLE001
                    pass
        else:
            self.link = "silent"
        log.info("%s: link dropped (%s)", self.cfg.cp_id, mode)

    async def restore_link(self) -> None:
        self.link = "up"
        self._link_restored.set()
        log.info("%s: link restored", self.cfg.cp_id)

    async def reboot(self) -> None:
        await asyncio.sleep(0.2)
        self.reboot_pending = True
        if self.key_after_reboot is not None:
            self.cfg.auth_key, self.key_after_reboot = self.key_after_reboot, None
        if self.box is not None:
            try:
                await self.box._connection.close()
            except Exception:  # noqa: BLE001
                pass

    # --- state --------------------------------------------------------------

    def connector_state(self, c: Connector) -> dict:
        return {
            "connector": c.n, "status": c.status, "tx_id": c.tx_id, "id_tag": c.id_tag,
            "plugged": c.plugged, "car": asdict(c.car),
            "energy_wh": int(c.energy_wh),
            "session_wh": None if c.session_start_wh is None else int(c.energy_wh - c.session_start_wh),
            "effective": self.effective_limit(c),
            "currents": [round(a, 3) for a in c.last_currents],
        }

    def state(self) -> dict:
        return {
            "cp_id": self.cfg.cp_id, "connected": self.connected, "link": self.link,
            "boots_sent": self.boots_sent, "connections": self.connections,
            "last_handshake_status": self.last_handshake_status, "last_error": self.last_error,
            "calls": {"in_flight": self.calls_in_flight, "max_in_flight": self.max_in_flight,
                      "total": self.calls_total, "dropped": self.dropped},
            "profiles": [p.to_json() for p in self.profiles.values()],
            "profiles_received": self.profiles_received,
            "meter_values_sent": self.meter_values_sent,
            "triggers_received": self.triggers_received,
            "received_calls": list(self.received_calls),
            "connectors": {str(n): self.connector_state(c) for n, c in self.connectors.items()},
        }

    # --- control API --------------------------------------------------------

    async def _start_ctl(self) -> None:
        app = web.Application()

        async def body(request):
            text = await request.text()
            return json.loads(text) if text.strip() else {}

        def conn(b):
            n = int(b.get("connector", 1))
            if n not in self.connectors:
                raise web.HTTPBadRequest(text=json.dumps({"error": f"no connector {n}"}),
                                         content_type="application/json")
            return n

        async def h_plug(request):
            b = await body(request)
            return web.json_response(await self.plug(conn(b), b.get("id_tag")))

        async def h_unplug(request):
            b = await body(request)
            return web.json_response(await self.unplug(conn(b)))

        async def h_car(request):
            b = await body(request)
            return web.json_response(self.set_car(
                conn(b), b.get("max_amps"), b.get("phases"),
                b["full_after_wh"] if "full_after_wh" in b else _KEEP))

        async def h_drop(request):
            b = await body(request)
            await self.drop_link(b.get("mode", "silent"))
            return web.json_response({"link": self.link})

        async def h_restore(request):
            await self.restore_link()
            return web.json_response({"link": self.link})

        async def h_state(request):
            return web.json_response(self.state())

        app.router.add_post("/plug", h_plug)
        app.router.add_post("/unplug", h_unplug)
        app.router.add_post("/car", h_car)
        app.router.add_post("/drop-link", h_drop)
        app.router.add_post("/restore-link", h_restore)
        app.router.add_get("/state", h_state)
        self._ctl_runner = web.AppRunner(app, access_log=None)
        await self._ctl_runner.setup()
        site = web.TCPSite(self._ctl_runner, self.cfg.ctl_host, self.cfg.ctl_port)
        await site.start()
        self.ctl_port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
        log.info("%s: control API on http://%s:%s/", self.cfg.cp_id, self.cfg.ctl_host, self.ctl_port)


async def start_simbox(**overrides) -> SimBoxRunner:
    """Start a simulated box from code (tests). Returns the running runner;
    await `runner.stop()` when done."""
    cfg = SimBoxConfig(**overrides)
    return await SimBoxRunner(cfg).start()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s SIMBOX %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("ocpp").setLevel(logging.WARNING)
    logging.getLogger("websockets").setLevel(logging.WARNING)
    cfg = SimBoxConfig.from_env()

    async def _main():
        runner = await SimBoxRunner(cfg).start()
        log.info("%s -> %s (%s connectors)", cfg.cp_id, cfg.url, cfg.connectors)
        try:
            await asyncio.Event().wait()
        finally:
            await runner.stop()

    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
