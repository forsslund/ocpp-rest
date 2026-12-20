"""The OCPP side: one ChargePoint per websocket connection.

Handlers do three things: answer the box per spec, update the gateway's
picture of the world, and *learn* from the traffic. The last one is decisive:
after a gateway restart the box reconnects without summarising anything, and
the only thing that reveals a running transaction is the transactionId in
MeterValues (docs/hardware.md).

Everything that must survive a reconnect lives in the gateway's per-id
`CpState` and in the database, never on this object.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import timezone

from ocpp.routing import on
from ocpp.v16 import ChargePoint as BaseChargePoint
from ocpp.v16 import call, call_result
from ocpp.v16.enums import Action
from websockets.exceptions import ConnectionClosed

from .auth import RedactAuthorizationKey
from .util import parse_ts
from .verify import parse_meter_values

log = logging.getLogger("ocpp-rest.ocpp")
logging.getLogger("ocpp").addFilter(RedactAuthorizationKey())


def _int_or_none(value):
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return int(round(f))


def _num(value):
    """Integral floats become ints (energy is integer Wh on the wire anyway)."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _phases(d: dict | None) -> dict:
    d = d or {}
    return {p: d.get(p) for p in ("L1", "L2", "L3")}


# Keys read from GetConfiguration at boot. Aura and Dawn differ (docs/hardware.md)
# on every one of these, so they are read, not configured.
CAPABILITY_KEYS = (
    "NumberOfConnectors", "SupportedFeatureProfiles",
    "ChargeProfileMaxStackLevel", "MaxChargingProfilesInstalled",
    "ChargingScheduleMaxPeriods", "ChargingScheduleAllowedChargingRateUnit",
    "ACPhaseSwitchingSupported", "ConnectorSwitch3to1PhaseSupported",
    "GetConfigurationMaxKeys", "MeterValueSampleInterval",
    "AuthorizeRemoteTxRequests", "ConnectionTimeOut",
    "InstallationCurrent", "InstallationOfflineCurrent",
    "ConnectorPhaseRotation", "LocalAuthListEnabled",
    "LocalAuthorizeOffline", "HeartbeatInterval",
)


def answer_id(raw_message) -> str | None:
    """The unique id of a CALLRESULT or CALLERROR: the box's answer to a call
    of ours. None for a call from the box, and for anything unreadable."""
    try:
        message = json.loads(raw_message)
        return message[1] if message[0] in (3, 4) else None
    except (ValueError, TypeError, LookupError):
        return None


def ocpp_time(dt) -> str:
    """The boxes send and expect 'YYYY-MM-DDTHH:MM:SSZ'."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ChargePoint(BaseChargePoint):
    def __init__(self, cp_id: str, connection, gateway):
        super().__init__(cp_id, connection, response_timeout=gateway.settings.call_timeout_s)
        self.gw = gateway
        self.store = gateway.store
        self.st = gateway.state_for(cp_id)
        self.connected_at = gateway.now()
        addr = getattr(connection, "remote_address", None)
        self.remote_address = addr[0] if addr else None
        self.last_message_mono = time.monotonic()
        self.booted = False        # BootNotification seen on *this* connection
        self.superseded = False    # a newer connection for the same id took over
        self.gone = asyncio.Event()   # closed or superseded: a pending call to the box fails
        self.answer_read = None    # unique id of the last answer read from the box
        self.reply_failed = False  # the box closed while we handled one of its messages

    # --- traffic ------------------------------------------------------------

    async def route_message(self, raw_message):
        self.last_message_mono = time.monotonic()
        try:
            self.gw.wire.append(self.gw.now(), self.id, "in", raw_message)
        except Exception as e:  # noqa: BLE001 -- the wire log must never stop traffic
            log.error("%s: wire log failed: %s", self.id, e)
        answer = answer_id(raw_message)
        if answer is not None:
            # Noted here, as it is read: Gateway.call lets it count even if
            # the connection is gone before the library has checked it.
            self.answer_read = answer
        elif self.reply_failed:
            return      # a message from the box that can no longer be answered
        try:
            return await super().route_message(raw_message)
        except ConnectionClosed:
            # Our reply had nowhere to go: the box closed while we handled
            # its message. Do not end the read loop on that. What the box
            # sent before it closed is still to be read, and the answer to a
            # call of ours may be in it (Aura answers a key rotation and
            # closes). The loop ends when recv() has nothing left.
            self.reply_failed = True

    async def _send(self, message):
        # Send first, log second: the response to StartTransaction (carrying
        # the new transactionId) must reach the box before the TxProfile we
        # spawn for that id, and the websocket write happens before the first
        # await inside send().
        result = await super()._send(message)
        try:
            self.gw.wire.append(self.gw.now(), self.id, "out", message)
        except Exception as e:  # noqa: BLE001
            log.error("%s: wire log failed: %s", self.id, e)
        return result

    def silence(self) -> float:
        return time.monotonic() - self.last_message_mono

    @property
    def responsive(self) -> bool:
        # Dawn once hung with the websocket open and total silence for sixteen
        # minutes. Connected is not the same as responsive.
        return self.silence() < self.gw.settings.heartbeat_interval_s * 2

    async def close(self, reason: str = "closed") -> None:
        try:
            await self._connection.close(code=1001, reason=reason[:120])
        except Exception:  # noqa: BLE001
            pass

    # --- the box speaks -----------------------------------------------------

    @on(Action.boot_notification)
    async def on_boot_notification(self, **kwargs):
        self.st.boot = kwargs
        self.booted = True
        # Persist + read capabilities in a task so the BootNotification.conf
        # goes out first (a GetConfiguration before the conf confuses boxes).
        self.gw.spawn(self.after_boot(), name=f"after_boot:{self.id}")
        return call_result.BootNotification(
            current_time=ocpp_time(self.gw.now()),
            interval=self.gw.settings.heartbeat_interval_s,
            status="Accepted")

    async def after_boot(self):
        await self.store.save_chargepoint_boot(self.id, self.st.boot, None, self.gw.now())
        await self.read_capabilities()
        await self.emit_boot()

    async def ensure_capabilities(self):
        """A box that merely reconnects sends no BootNotification (Dawn,
        verified 2026-08-26). Read the capabilities anyway after a grace
        period, and emit `boot` so consumers see the (re)connection."""
        await asyncio.sleep(self.gw.settings.capabilities_delay_s)
        if self.booted or self.gw.connections.get(self.id) is not self:
            return
        log.info("%s: no BootNotification -- reading capabilities anyway", self.id)
        if await self.read_capabilities():
            await self.emit_boot()

    async def read_capabilities(self) -> bool:
        """Ask the box what it can do. All keys at once -- that works even on
        Aura despite GetConfigurationMaxKeys: 3 (lists must be chunked, but
        'everything' is not a list)."""
        from .gateway import GatewayError
        try:
            r = await self.gw.call(self, call.GetConfiguration())
        except GatewayError as e:
            log.warning("%s: GetConfiguration failed: %s", self.id, e)
            await self.gw.events.emit("error", self.id, where="GetConfiguration", message=str(e))
            return False
        keys = {k["key"]: k.get("value") for k in (r.get("configuration_key") or [])}
        caps = {k: keys[k] for k in CAPABILITY_KEYS if k in keys}
        caps["_total_keys"] = len(keys)
        self.st.capabilities = caps
        await self.store.save_chargepoint_boot(self.id, self.st.boot, caps, self.gw.now())
        log.info("%s: capabilities %s", self.id, caps)
        return True

    async def emit_boot(self):
        boot = self.st.boot or {}
        await self.gw.events.emit(
            "boot", self.id,
            vendor=boot.get("charge_point_vendor"), model=boot.get("charge_point_model"),
            firmware=boot.get("firmware_version"), serial=boot.get("charge_point_serial_number"),
            meter_type=boot.get("meter_type"), capabilities=self.st.capabilities or None)

    @on(Action.heartbeat)
    async def on_heartbeat(self, **kwargs):
        await self.gw.touch(self.id)
        return call_result.Heartbeat(current_time=ocpp_time(self.gw.now()))

    @on(Action.status_notification)
    async def on_status_notification(self, connector_id, status, error_code, **kwargs):
        now = self.gw.now()
        previous = self.st.connectors.get(connector_id, {})
        old = previous.get("status")
        self.st.connectors[connector_id] = {
            "status": status, "error_code": error_code, "ts": now,
            # ts is the latest report, since the first one of this status
            "since": previous.get("since", previous["ts"]) if old == status else now,
            "info": kwargs.get("info"), "vendor_error_code": kwargs.get("vendor_error_code"),
        }
        if old == "Preparing" and status != "Preparing":
            self.gw.start_resolved(self.id, connector_id, left_preparing=True)
        # Persisted so GET /chargers/{id} can list the connectors of a box that
        # is offline right now, or that has not spoken since our restart.
        await self.store.save_connector_status(
            self.id, connector_id, status=status, error_code=error_code, info=kwargs.get("info"),
            vendor_error_code=kwargs.get("vendor_error_code"), now=now)
        if old != status:
            await self.gw.events.emit(
                "status_change", self.id, connector_id=connector_id,
                old_status=old, new_status=status, error_code=error_code,
                info=kwargs.get("info"), vendor_error_code=kwargs.get("vendor_error_code"))
        if status == "Available" and connector_id != 0:
            # An Available connector has no transaction. If we believe one is
            # running (e.g. from the database after a restart) it is provably
            # over -- the box may have sent StopTransaction while we were down.
            tx = await self.store.active_transaction(self.id, connector_id)
            if tx is not None:
                await self.gw.close_transaction_inferred(
                    self.id, tx, reason="inferred: connector Available")
        if error_code and error_code != "NoError":
            await self.gw.events.emit(
                "error", self.id, connector_id=connector_id, where="StatusNotification",
                message=f"{error_code} {kwargs.get('info') or ''} {kwargs.get('vendor_error_code') or ''}".strip())
        return call_result.StatusNotification()

    @on(Action.authorize)
    async def on_authorize(self, id_tag, **kwargs):
        _result, info = await self.gw.authorize(self.id, id_tag, source="authorize")
        return call_result.Authorize(id_tag_info=info)

    @on(Action.start_transaction)
    async def on_start_transaction(self, connector_id, id_tag, meter_start, timestamp, **kwargs):
        now = self.gw.now()
        self.gw.start_resolved(self.id, connector_id)
        result, info = await self.gw.authorize(self.id, id_tag, source="start_transaction")
        stale = await self.store.active_transaction(self.id, connector_id)
        if stale is not None:
            # We missed its StopTransaction; the box has moved on.
            await self.gw.close_transaction_inferred(
                self.id, stale, reason="inferred: new StartTransaction on connector")
        tx_id = await self.store.allocate_transaction_id()
        started_at = parse_ts(timestamp) or now
        await self.store.insert_transaction(
            self.id, tx_id, connector_id=connector_id, id_tag=id_tag,
            meter_start_wh=_int_or_none(meter_start), started_at=started_at, learned=False,
            authorized=(result == "Accepted"), last_meter_wh=_int_or_none(meter_start),
            last_meter_ts=started_at, now=now)
        # The old profile died with its transaction.
        await self.store.delete_issued(self.id, connector_id)
        self.st.verification.pop(connector_id, None)
        log.info("%s: transaction %s started on connector %s (idTag %s, %s)",
                 self.id, tx_id, connector_id, id_tag, result)
        await self.gw.events.emit(
            "session_start", self.id, connector_id=connector_id, transaction_id=tx_id,
            id_tag=id_tag, meter_start_wh=_int_or_none(meter_start), started_at=started_at,
            authorized=(result == "Accepted"))
        # Without a TxProfile the car sits at 6 A. Send the
        # outlet's desired limit, or the default, as soon as the transaction
        # exists. Own task: the StartTransaction.conf with the id goes first.
        self.gw.spawn(self.gw.apply_limit(self.id, connector_id, reason="session_start"),
                      name=f"apply_limit:{self.id}:{connector_id}")
        return call_result.StartTransaction(transaction_id=tx_id, id_tag_info=info)

    @on(Action.stop_transaction)
    async def on_stop_transaction(self, transaction_id, meter_stop, timestamp, **kwargs):
        now = self.gw.now()
        reason = kwargs.get("reason")
        stopped_at = parse_ts(timestamp) or now
        await self.store.bump_transaction_id(transaction_id)
        tx = await self.store.get_transaction(self.id, transaction_id)
        if tx is None:
            # Started under a server incarnation that never heard of it and
            # never metered here either -- e.g. Dawn's transaction stopped
            # from the car's app while the gateway was down.
            # We do not know the connector; the box does not say.
            tx = await self.store.insert_transaction(
                self.id, transaction_id, connector_id=None, id_tag=kwargs.get("id_tag"),
                meter_start_wh=None, started_at=None, learned=True, authorized=None, now=now)
            log.info("%s: StopTransaction for unknown tx %s -- recorded as learned, connector unknown",
                     self.id, transaction_id)
        elif tx["stopped_at"] is not None and not (tx["stop_reason"] or "").startswith("inferred"):
            log.warning("%s: StopTransaction for tx %s which is already stopped -- ignored",
                        self.id, transaction_id)
            return call_result.StopTransaction(id_tag_info={"status": "Accepted"})
        final = await self.store.stop_transaction(
            self.id, transaction_id, meter_stop_wh=_int_or_none(meter_stop),
            stopped_at=stopped_at, reason=reason)
        connector_id = final["connector_id"]
        if connector_id:
            await self.store.delete_issued(self.id, connector_id)
            self.st.verification.pop(connector_id, None)
        wh = None
        if final["meter_start_wh"] is not None and final["meter_stop_wh"] is not None:
            wh = final["meter_stop_wh"] - final["meter_start_wh"]
        log.info("%s: transaction %s stopped, %s Wh, reason=%s", self.id, transaction_id, wh, reason)
        await self.gw.events.emit(
            "session_end", self.id, connector_id=connector_id, transaction_id=transaction_id,
            id_tag=final["id_tag"], meter_start_wh=final["meter_start_wh"],
            meter_stop_wh=final["meter_stop_wh"], wh_delivered=wh,
            started_at=final["started_at"], stopped_at=stopped_at, reason=reason, inferred=False)
        return call_result.StopTransaction(id_tag_info={"status": "Accepted"})

    @on(Action.meter_values)
    async def on_meter_values(self, connector_id, meter_value, transaction_id=None, **kwargs):
        now = self.gw.now()
        parsed = parse_meter_values(meter_value)
        parsed["received_at"] = now
        parsed["transaction_id"] = transaction_id
        self.st.meter[connector_id] = parsed
        sample_ts = parse_ts(parsed["timestamp"]) or now
        energy = _int_or_none(parsed["energy_wh"])
        tx_for_event = transaction_id

        if transaction_id is not None:
            await self.store.bump_transaction_id(transaction_id)
            tx = await self.store.get_transaction(self.id, transaction_id)
            if tx is None:
                # We know nothing about this transaction -- it started before
                # we did. Learn it.
                other = await self.store.active_transaction(self.id, connector_id)
                if other is not None:
                    await self.gw.close_transaction_inferred(
                        self.id, other, reason="inferred: box reports another transaction on connector")
                await self.store.insert_transaction(
                    self.id, transaction_id, connector_id=connector_id, id_tag=None,
                    meter_start_wh=None, started_at=None, learned=True, authorized=None,
                    last_meter_wh=energy, last_meter_ts=sample_ts, now=now)
                await self.store.delete_issued(self.id, connector_id)
                self.st.verification.pop(connector_id, None)
                log.info("%s: learned running transaction %s on connector %s from MeterValues",
                         self.id, transaction_id, connector_id)
                await self.gw.events.emit(
                    "session_learned", self.id, connector_id=connector_id,
                    transaction_id=transaction_id, first_seen_meter_wh=energy, first_seen_ts=sample_ts)
                # We do not know which profile the box runs on. Issue ours
                # (desired or default) so bookkeeping and box agree.
                self.gw.spawn(self.gw.apply_limit(self.id, connector_id, reason="session_learned"),
                              name=f"apply_limit:{self.id}:{connector_id}")
            elif tx["stopped_at"] is not None:
                log.warning("%s: MeterValues for tx %s which we have as stopped -- not resurrecting",
                            self.id, transaction_id)
            else:
                if tx["connector_id"] != connector_id:
                    log.warning("%s: tx %s reported on connector %s, we have it on %s",
                                self.id, transaction_id, connector_id, tx["connector_id"])
                await self.store.update_transaction_meter(self.id, transaction_id, energy, sample_ts)
        else:
            active = await self.store.active_transaction(self.id, connector_id)
            if active is not None:
                tx_for_event = active["id"]
                await self.store.update_transaction_meter(self.id, active["id"], energy, sample_ts)

        await self.gw.touch(self.id)
        await self.gw.events.emit(
            "meter_values", self.id, connector_id=connector_id, transaction_id=tx_for_event,
            ts=parsed["timestamp"], energy_wh=_num(parsed["energy_wh"]), power_w=parsed["power_w"],
            current=_phases(parsed["current"]), voltage=_phases(parsed["voltage"]),
            temperature_c=parsed["temperature_c"], raw=parsed["raw"])
        # Verify continuously against what we requested.
        await self.gw.verify_sample(self.id, connector_id)
        return call_result.MeterValues()

    @on(Action.data_transfer)
    async def on_data_transfer(self, vendor_id, **kwargs):
        log.info("%s: DataTransfer vendor=%s message=%s data=%s", self.id, vendor_id,
                 kwargs.get("message_id"), kwargs.get("data"))
        return call_result.DataTransfer(status="Accepted")

    @on(Action.firmware_status_notification)
    async def on_firmware_status(self, **kwargs):
        return call_result.FirmwareStatusNotification()

    @on(Action.diagnostics_status_notification)
    async def on_diagnostics_status(self, **kwargs):
        return call_result.DiagnosticsStatusNotification()
