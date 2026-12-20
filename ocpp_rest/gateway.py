"""The gateway: connected charge points, bookkeeping, the commands the REST
layer exposes, and the background loops (TTL expiry, safety-net refresh, wire
log retention). All knowledge of *how* a ChargeAmps box is actually controlled
sits here.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ocpp.exceptions import OCPPError
from ocpp.v16 import call

from . import chargeamps
from .auth import hash_key, is_authorization_key, new_auth_key, parse_basic_auth, redact_config, verify_key
from .config import Settings
from .events import Events
from .store import Store
from .util import now_utc
from .verify import DIVERGENT_VERDICTS, PAUSED_MAX_A, verify
from .wirelog import WireLog

log = logging.getLogger("ocpp-rest.gw")


class GatewayError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class VerifyState:
    last_verdict: str | None = None
    streak: int = 0        # consecutive divergent samples since last (re)send
    resends: int = 0
    reported: bool = False


@dataclass(eq=False)
class RemoteStart:
    """A remote start the box has not refused, until a transaction starts, the
    connector leaves Preparing, or it has been looked into."""
    timeout_s: float               # the box's ConnectionTimeOut as last read; 0 = not known
    sent_at: float | None = None   # monotonic; None = the box has not answered yet


@dataclass
class CpState:
    """What we know about a charge point, keyed on its id. Survives reconnects
    (state must hang on the id, not the connection)."""
    id: str
    boot: dict | None = None
    capabilities: dict = field(default_factory=dict)
    connectors: dict[int, dict] = field(default_factory=dict)   # connectorId -> status record
    meter: dict[int, dict] = field(default_factory=dict)        # connectorId -> parsed MeterValues
    verification: dict[int, VerifyState] = field(default_factory=dict)
    hydrated: bool = False

    def _cap_int(self, key: str, fallback: int) -> int:
        try:
            return int(self.capabilities.get(key, fallback))
        except (TypeError, ValueError):
            return fallback

    def max_stack_level(self) -> int:
        """ChargeProfileMaxStackLevel from the box (Aura 7, Dawn 32). Highest
        stackLevel wins, and a profile somebody left on the transaction (seen on a Dawn) silently shadows ours otherwise -- the
        box answers Accepted and carries on. Fallback is Aura's, the lowest seen."""
        return self._cap_int("ChargeProfileMaxStackLevel", 7)

    def max_periods(self) -> int:
        return self._cap_int("ChargingScheduleMaxPeriods", 8)

    def number_of_connectors(self) -> int | None:
        n = self._cap_int("NumberOfConnectors", 0)
        return n or None

    def supports(self, feature_profile: str) -> bool:
        """SupportedFeatureProfiles from GetConfiguration, e.g.
        "Core,FirmwareManagement,RemoteTrigger,SmartCharging". Unknown = no."""
        raw = self.capabilities.get("SupportedFeatureProfiles") or ""
        return feature_profile in {p.strip() for p in str(raw).split(",")}


# Between the two calls that release a hung start. Measured on an Aura (fw
# 155): about 1 s and 15 s both work.
RELEASE_GAP_S = 1.0
# An Operative the box did not take is sent again this often on the same
# connection, and at once on a new one.
OPERATIVE_RETRY_S = 60.0
# How long to wait for the answer to "why no current?". Shorter than
# CALL_TIMEOUT: limits for the same box wait in line behind the question.
NO_CURRENT_TIMEOUT_S = 15.0


def _seconds(value) -> float | None:
    """A positive number of seconds from a configuration value, else None."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if 0 < seconds < float("inf") else None


def _f(value):
    return None if value is None else float(value)


class Gateway:
    def __init__(self, settings: Settings, store: Store, clock=None):
        self.settings = settings
        self.store = store
        self.clock = clock or now_utc          # replaceable for replay tests
        self.events = Events(store, self.now)
        self.wire = WireLog(settings.wire_log_dir, settings.wire_log_retention_days)
        self.states: dict[str, CpState] = {}
        self.connections: dict[str, "ChargePoint"] = {}   # noqa: F821
        self._call_locks: dict[str, asyncio.Lock] = {}
        self._apply_locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()
        self._bg: list[asyncio.Task] = []
        self._recent_tags: dict[str, float] = {}        # id_tag -> monotonic deadline
        self._new_ids: dict[str, deque[float]] = {}     # remote address -> monotonic admit times
        self._last_touch: dict[str, float] = {}
        self._meter_triggers: dict[tuple[str, int], float] = {}   # (cp, connector) -> monotonic due time
        self._starts: dict[tuple[str, int | None], RemoteStart] = {}   # (cp, connector) -> the latest
        self._availability_locks: dict[str, asyncio.Lock] = {}
        self._operative_retry: dict[tuple[str, int], tuple] = {}   # (cp, connector) -> (connection, monotonic)
        self._no_current_asked: dict[tuple[str, int], int] = {}    # (cp, connector) -> transaction id
        self._key_locks: dict[str, asyncio.Lock] = {}
        # cp -> [first, last, count] of refused handshakes while a key is pending
        self._key_refused: dict[str, list] = {}
        self.rate_limit_exempt: frozenset[str] = frozenset()   # --sim boxes (all from loopback)
        # POST /admission/open: unknown ids admitted until this monotonic
        # deadline (closed mode). In memory only; a restart closes it.
        self._open_until: float | None = None
        self._open_until_at: datetime | None = None     # the same, wall clock, for display
        self._register_locks: dict[str, asyncio.Lock] = {}
        self.started_at = self.now()

    # --- plumbing -----------------------------------------------------------

    def now(self) -> datetime:
        return self.clock()

    def spawn(self, coro, name: str | None = None) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("background task %s failed: %r", task.get_name(), task.exception())

    async def drain(self) -> None:
        """Wait for every spawned task (tests and replay)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def state_for(self, cp_id: str) -> CpState:
        st = self.states.get(cp_id)
        if st is None:
            st = self.states[cp_id] = CpState(cp_id)
        return st

    async def hydrate_state(self, cp_id: str) -> CpState:
        st = self.state_for(cp_id)
        if not st.hydrated:
            row = await self.store.get_chargepoint(cp_id)
            if row:
                st.boot = st.boot or row.get("boot")
                st.capabilities = st.capabilities or (row.get("capabilities") or {})
            # Last StatusNotification per connector, so an offline box (or one
            # that has not spoken since our restart) still lists its connectors.
            for c in await self.store.list_connectors(cp_id):
                st.connectors.setdefault(c["connector_id"], {
                    "status": c["status"], "error_code": c["error_code"], "ts": c["updated_at"],
                    "info": c["info"], "vendor_error_code": c["vendor_error_code"]})
            st.hydrated = True
        return st

    async def touch(self, cp_id: str) -> None:
        """last_seen_at, throttled to once a minute per box."""
        mono = time.monotonic()
        if mono - self._last_touch.get(cp_id, 0) > 60:
            self._last_touch[cp_id] = mono
            await self.store.touch_chargepoint(cp_id, self.now())

    # --- admission ---------------------------------------------------

    async def admit(self, cp_id: str, remote_address, path: str,
                    auth_header: str | None) -> tuple[int, str] | None:
        """None = accept the handshake; else (http_status, text) to reject.

        Open by default: an unknown id gets a row with claimed=false and
        is observed; somebody claims it later with PUT. The installer's only
        job is the right wss:// address, and "has my box even tried to
        connect?" is answered by GET /chargers?claimed=false, never by an
        authentication failure."""
        async def refuse(status: int, text: str, reason: str):
            log.warning("%s: refused (%s) from %s path=%s", cp_id or "<no id>", reason,
                        remote_address, path)
            await self.events.emit("unknown_chargepoint", cp_id or None, remote_address=remote_address,
                                   path=path, admitted=False, reason=reason)
            return status, text

        if not cp_id:
            return await refuse(404, "missing charge point id", "missing_id")
        row = await self.store.get_chargepoint(cp_id)
        created = row is None
        if row is None:
            via_window = self.settings.admission != "open"
            if via_window and not self.window_open():
                return await refuse(404, "unknown charge point", "closed")
            # Spam protection: a bound on unclaimed rows in total, and on new
            # ids per remote address per hour (sliding window, in memory).
            if await self.store.count_unclaimed() >= self.settings.max_unclaimed:
                return await refuse(429, "too many unclaimed charge points", "max_unclaimed")
            if via_window and not self.window_open():                 # again, after the await
                return await refuse(404, "unknown charge point", "closed")
            if cp_id not in self.rate_limit_exempt and not self._new_id_allowed(remote_address):
                return await refuse(429, "too many new charge points from this address", "rate_limited")
            row = await self.store.admit_unknown_chargepoint(cp_id, remote_address, self.now())
            log.info("%s: unknown charge point admitted unclaimed from %s%s -- claim it with "
                     "PUT /chargers/%s", cp_id, remote_address,
                     " (admission window)" if via_window else "", cp_id)
            await self.events.emit("unknown_chargepoint", cp_id, remote_address=remote_address,
                                   path=path, admitted=True, reason="window" if via_window else None)
        if not row["allowed"]:
            return await refuse(404, "unknown charge point", "not_allowed")
        if not row["claimed"] and self.settings.admission != "open" and not created:
            # Closed means claimed boxes only: a row created while the gateway
            # ran open (a bot, a guessed serial) or during an earlier window
            # gets in again only while a window is open, and says so like a new
            # id does. A connection already up when the window ends is left
            # alone until it reconnects.
            if not self.window_open():
                return await refuse(404, "unknown charge point", "unclaimed")
            await self.events.emit("unknown_chargepoint", cp_id, remote_address=remote_address,
                                   path=path, admitted=True, reason="window")
        if row["auth_key_hash"] or row["auth_key_pending_hash"]:
            creds = parse_basic_auth(auth_header)
            async with self._key_lock(cp_id):
                row = await self.store.get_chargepoint(cp_id)      # again, under the lock
                if row is None:
                    return await refuse(404, "unknown charge point", "not_allowed")
                pending, active = row["auth_key_pending_hash"], row["auth_key_hash"]
                if creds is not None and pending and verify_key(creds[1], pending):
                    # The box uses the key it was given: from now on it is the key.
                    if await self.store.activate_pending_auth_key(cp_id, pending, self.now()):
                        log.info("%s: connected with its new authorization key -- now required", cp_id)
                        await self.events.emit("auth_key", cp_id, change="active")
                elif active and (creds is None or not verify_key(creds[1], active)):
                    if pending:
                        now = self.now()
                        r = self._key_refused.setdefault(cp_id, [now, now, 0])
                        r[1], r[2] = now, r[2] + 1
                    log.warning("%s: basic auth failed from %s", cp_id, remote_address)
                    await self.events.emit("error", cp_id, where="handshake",
                                           message=f"basic auth failed from {remote_address}")
                    return 401, "authentication required"
                self._key_refused.pop(cp_id, None)
            if creds is not None and creds[0] != cp_id:
                # Profile 1 says username = charge point id; the password is
                # what actually proves identity, so only warn.
                log.warning("%s: basic auth username %r differs from charge point id", cp_id, creds[0])
        return None

    def _key_lock(self, cp_id: str) -> asyncio.Lock:
        """Serialises what touches one box's keys: admission, rotation, release."""
        return self._key_locks.setdefault(cp_id, asyncio.Lock())

    def _new_id_allowed(self, remote_address) -> bool:
        """Count a new id against its remote address; False when the hourly
        budget is spent. Refusals are not counted, so a box that retries after
        the window opens again."""
        now = time.monotonic()
        window = self._new_ids.setdefault(str(remote_address), deque())
        while window and now - window[0] > 3600:
            window.popleft()
        if len(window) >= self.settings.new_ids_per_ip_per_hour:
            return False
        window.append(now)
        return True

    async def register(self, cp) -> None:
        # One registration per id at a time, so that a third connection racing
        # in cannot interleave its writes and events with this one's.
        async with self._register_locks.setdefault(cp.id, asyncio.Lock()):
            await self._register(cp)

    async def _register(self, cp) -> None:
        old = self.connections.get(cp.id)
        superseded = None
        if old is not None and old is not cp:
            # Dawn came back from a new LTE IP while the dead socket was still
            # open; the old one reported its close eight minutes later. So the
            # newer connection wins, and `superseded` records who replaced whom.
            superseded = {"old_remote_address": old.remote_address,
                          "new_remote_address": cp.remote_address,
                          "old_connected_at": old.connected_at, "old_silence_s": round(old.silence(), 1)}
            log.warning("%s: new connection from %s supersedes the one from %s",
                        cp.id, cp.remote_address, old.remote_address)
            old.superseded = True
            old.gone.set()      # before its socket is closed: a half-open one takes its time
            self.spawn(old.close("superseded by a newer connection"), name=f"close_old:{cp.id}")
        self.connections[cp.id] = cp
        await self.hydrate_state(cp.id)
        self._last_touch[cp.id] = time.monotonic()
        await self.store.mark_connected(cp.id, cp.remote_address, self.now())
        # The key's status is read and written to the log under the box's key
        # lock, as every `auth_key` event is: `connected` then says what the
        # `auth_key` events before it add up to (after a handshake that made a
        # pending key the key: `auth_key {active}`, then `connected` with
        # `active`), and a change made meanwhile comes after it. A consumer
        # can take the status from here, also for a key no event told of.
        async with self._key_lock(cp.id):
            row = await self.store.get_chargepoint(cp.id)
            status = self.auth_key_json(row)["auth_key_status"] if row else "none"
            if superseded is not None:
                await self.events.emit("superseded", cp.id, auth_key_status=status, **superseded)
            await self.events.emit("connected", cp.id, remote_address=cp.remote_address,
                                   auth_key_status=status)

    async def unregister(self, cp, reason) -> None:
        # Clean up per connection, not per id: a stale socket's cleanup must
        # never remove a newer live connection.
        cp.gone.set()
        if self.connections.get(cp.id) is cp:
            del self.connections[cp.id]
            await self.events.emit("disconnected", cp.id, reason=str(reason))
        else:
            log.info("%s: stale connection closed (%s); the live one stays", cp.id, reason)

    async def require_chargepoint(self, cp_id: str) -> dict:
        row = await self.store.get_chargepoint(cp_id)
        if row is None:
            raise GatewayError(f"unknown charge point {cp_id}", 404)
        return row

    async def require_connection(self, cp_id: str):
        cp = self.connections.get(cp_id)
        if cp is None:
            await self.require_chargepoint(cp_id)
            raise GatewayError(f"{cp_id} is not connected", 409)
        return cp

    # --- OCPP calls ---------------------------------------------------------

    async def call(self, cp, payload, timeout: float | None = None) -> dict:
        """Send one call and return the response as a dict. At most one
        outstanding call per charge point (Aura serialisation). A CALLERROR from the box becomes a GatewayError -- quirks must
        show, never be swallowed (suppress=False).

        A call whose connection closes or is superseded fails at once (409):
        its answer cannot come any more, and until it gave up it would keep
        the lock from the box's next connection for up to CALL_TIMEOUT.

        Unless the answer is already read: a box that answers and closes at
        once (Aura after a key rotation, any box after Reset) has answered.
        The library checks an answer in a thread, so the connection can be
        gone before the call has returned.

        `timeout` replaces CALL_TIMEOUT when it is shorter, for a call that
        must not keep the others waiting that long."""
        lock = self._call_locks.setdefault(cp.id, asyncio.Lock())
        async with lock:
            if self.connections.get(cp.id) is not cp:
                raise GatewayError(f"{cp.id}: connection is gone", 409)
            unique_id = str(uuid.uuid4())
            request = asyncio.ensure_future(cp.call(payload, suppress=False, unique_id=unique_id))
            gone = asyncio.ensure_future(cp.gone.wait())
            try:
                await asyncio.wait({request, gone}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if not request.done() and cp.answer_read == unique_id:
                    # Not a wait for the box: the answer is here, and what is
                    # left is the library's check of it.
                    await asyncio.wait({request})
                answered, timed_out = request.done(), not gone.done()
            finally:
                request.cancel()
                gone.cancel()
            if not answered and timed_out:
                raise GatewayError(f"{cp.id} did not answer within {timeout:g} s", 504)
            if not answered:
                raise GatewayError(
                    f"{cp.id}: connection closed or superseded with {type(payload).__name__} unanswered", 409)
            try:
                result = request.result()
            except TimeoutError:
                # `from None`: the library's message holds the whole call,
                # which may carry an AuthorizationKey.
                raise GatewayError(
                    f"{cp.id} did not answer within {self.settings.call_timeout_s:g} s", 504) from None
            except OCPPError as e:
                raise GatewayError(f"{type(e).__name__}: {getattr(e, 'description', '') or e}", 502)
            except Exception as e:  # noqa: BLE001
                raise GatewayError(f"{type(e).__name__}: {e}", 502)
        return dict(getattr(result, "__dict__", {}) or {})

    async def _command(self, cp, action: str, payload, args: dict, caller: str) -> dict:
        args = redact_config(action, args)
        try:
            result = await self.call(cp, payload)
        except GatewayError as e:
            await self.events.emit("command", cp.id, action=action, args=args,
                                   result={"error": str(e), "status": e.status}, caller=caller)
            raise
        await self.events.emit("command", cp.id, action=action, args=args, result=result, caller=caller)
        return result

    # --- limits -------------------------------------------------------------

    def validate_limit(self, amps, phases) -> tuple[float, int]:
        try:
            amps = float(amps)
            phases = int(phases)
        except (TypeError, ValueError):
            raise GatewayError("amps must be a number and phases 1 or 3")
        if phases not in (1, 3):
            raise GatewayError("phases must be 1 or 3")
        if amps != 0 and not (self.settings.min_amps <= amps <= self.settings.max_amps):
            raise GatewayError(
                f"amps must be 0 (pause) or {self.settings.min_amps:g}-{self.settings.max_amps:g}")
        return amps, phases

    def _ttl(self, ttl_s) -> tuple[int | None, datetime | None]:
        """ttl_s None -> default; 0 -> never expires."""
        if ttl_s is None:
            ttl_s = self.settings.default_limit_ttl_s
        try:
            ttl_s = int(ttl_s)
        except (TypeError, ValueError):
            raise GatewayError("ttl_s must be an integer number of seconds")
        if ttl_s < 0:
            raise GatewayError("ttl_s must be >= 0")
        if ttl_s == 0:
            return None, None
        return ttl_s, self.now() + timedelta(seconds=ttl_s)

    def build_tx_profile(self, connector_id: int, transaction_id: int, amps: float, phases: int,
                         stack_level: int, max_periods: int, now: datetime) -> tuple[dict, int | None]:
        """The only form that works on Aura fw 155 (docs/hardware.md): TxProfile +
        transactionId, per outlet. The profile id is reused per outlet so a
        new limit *replaces* instead of stacking (verified on both
        Aura and Dawn). stackLevel must be the box's max.

        With the safety net on, the schedule has two periods:
        the desired limit for SAFETY_WINDOW_S, then the fallback forever. The
        box ticks the schedule itself, so if ocpp-rest dies the car drops to
        the fallback without anyone alive to order it. `Absolute` with
        startSchedule=now so every re-issue restarts the window (a Relative
        schedule would count from the transaction start). Verified on an
        Aura, not on a Dawn (docs/behaviour.md, "The safety net").
        """
        s = self.settings
        periods = [{"startPeriod": 0, "limit": amps, "numberPhases": phases}]
        schedule: dict = {"chargingRateUnit": "A", "chargingSchedulePeriod": periods}
        window = None
        if s.safety_net and max_periods >= 2:
            window = s.safety_window_s
            periods.append({"startPeriod": window, "limit": s.safety_fallback_amps,
                            "numberPhases": s.safety_fallback_phases})
            kind = "Absolute"
            schedule["startSchedule"] = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        else:
            kind = "Relative"
        profile = {
            "chargingProfileId": 100 + connector_id,
            "stackLevel": stack_level,
            "transactionId": transaction_id,
            "chargingProfilePurpose": "TxProfile",
            "chargingProfileKind": kind,
            "chargingSchedule": schedule,
        }
        return profile, window

    async def apply_limit(self, cp_id: str, connector_id: int, reason: str = "",
                          force: bool = False, only_if_due: bool = False) -> dict | None:
        """Send a TxProfile for the connector's running transaction with the
        desired limit (or the default). Record what was sent and what the box
        said. Returns the issued row, or None if nothing could be sent.

        Unless `force`, nothing is sent when the box already runs exactly this
        profile (same transaction, amps, phases, stack level and safety
        window, and it answered Accepted); the issued row is returned with
        `unchanged: True`. Every SetChargingProfile costs energy on Aura fw
        155: the session flaps Charging <-> SuspendedEVSE for ~6 s. Only the
        safety-net refresh and the divergence re-send force a re-send.

        `only_if_due` is the refresh's: it decided before it had the lock,
        and a send that was in flight then (a session start, a limit change)
        may have made the profile fresh meanwhile. Then nothing is sent."""
        lock = self._apply_locks.setdefault(cp_id, asyncio.Lock())
        async with lock:
            cp = self.connections.get(cp_id)
            tx = await self.store.active_transaction(cp_id, connector_id)
            if cp is None or tx is None:
                return None
            desired = await self.store.get_desired(cp_id, connector_id)
            if desired is not None:
                amps, phases, ttl_s = float(desired["amps"]), int(desired["phases"]), desired["ttl_s"]
            else:
                amps, phases, ttl_s = self.settings.default_amps, self.settings.default_phases, None
            st = self.state_for(cp_id)
            if not st.capabilities:
                # stackLevel must be the box's max; read capabilities rather
                # than guess (Dawn once got fallback 7 when a PUT beat the
                # read -- fine, 7 > 4, but luck).
                await cp.read_capabilities()
            now = self.now()
            profile, window = self.build_tx_profile(
                connector_id, tx["id"], amps, phases, st.max_stack_level(), st.max_periods(), now)
            prev = await self.store.get_issued(cp_id, connector_id)
            if only_if_due and not self._refresh_due(prev, tx, now):
                return {**prev, "unchanged": True}
            if (not force and prev is not None and prev["box_status"] == "Accepted"
                    and prev["transaction_id"] == tx["id"] and float(prev["amps"]) == amps
                    and int(prev["phases"]) == phases and prev["stack_level"] == profile["stackLevel"]
                    and prev["safety_window_s"] == window):
                log.info("%s: connector %s already runs %g A %s-phase (tx %s) [%s] -- not re-sent",
                         cp_id, connector_id, amps, phases, tx["id"], reason)
                return {**prev, "unchanged": True}
            try:
                r = await self.call(cp, call.SetChargingProfile(
                    connector_id=connector_id, cs_charging_profiles=profile))
                status = str(r.get("status"))
            except GatewayError as e:
                status = f"error: {e}"
            changed = (prev is None or float(prev["amps"]) != amps or int(prev["phases"]) != phases
                       or prev["transaction_id"] != tx["id"])
            issued = await self.store.set_issued(
                cp_id, connector_id, amps=amps, phases=phases, transaction_id=tx["id"],
                profile_id=profile["chargingProfileId"], stack_level=profile["stackLevel"],
                sent_at=now, changed_at=now if changed else prev["changed_at"], box_status=status,
                safety_window_s=window, reason=reason)
            if changed:
                st.verification.pop(connector_id, None)
            log.info("%s: TxProfile %g A %s-phase -> connector %s (tx %s) [%s] -> %s",
                     cp_id, amps, phases, connector_id, tx["id"], reason, status)
            await self.events.emit(
                "limit_sent", cp_id, connector_id=connector_id, transaction_id=tx["id"],
                amps=amps, phases=phases, ttl_s=ttl_s, profile_id=profile["chargingProfileId"],
                stack_level=profile["stackLevel"], box_status=status, reason=reason,
                safety_window_s=window)
            # The car's current moves now; the box's own reading of it may be
            # MeterValueSampleInterval away. A refresh of an unchanged, already
            # Accepted limit moves nothing and asks for nothing.
            if status == "Accepted" and (changed or prev["box_status"] != "Accepted"):
                self.schedule_meter_trigger(cp_id, connector_id)
            return issued

    # --- fresh readings after a limit change --------------------------------

    def schedule_meter_trigger(self, cp_id: str, connector_id: int) -> None:
        """Ask the box for MeterValues METER_TRIGGER_DELAY_S from now. A
        change while one is pending moves it, so a burst of changes gets one
        trigger after the last of them."""
        delay = self.settings.meter_trigger_delay_s
        if delay <= 0 or not self.state_for(cp_id).supports("RemoteTrigger"):
            return
        key = (cp_id, connector_id)
        pending = key in self._meter_triggers
        self._meter_triggers[key] = time.monotonic() + delay
        if not pending:
            self.spawn(self._meter_trigger(cp_id, connector_id),
                       name=f"meter_trigger:{cp_id}:{connector_id}")

    async def _meter_trigger(self, cp_id: str, connector_id: int) -> None:
        """Best effort and invisible to the limit path: a rejection, a
        CALLERROR or a timeout is logged and recorded as a `command` event,
        nothing more. The MeterValues it provokes take the normal route."""
        key = (cp_id, connector_id)
        try:
            while (wait := self._meter_triggers[key] - time.monotonic()) > 0:
                await asyncio.sleep(wait)
        finally:
            # From here on a new change schedules a trigger of its own.
            self._meter_triggers.pop(key, None)
        cp = self.connections.get(cp_id)
        tx = await self.store.active_transaction(cp_id, connector_id)
        if cp is None or tx is None:
            return
        args = {"requested_message": "MeterValues", "connector_id": connector_id}
        try:
            result = await self.call(cp, call.TriggerMessage(**args))
        except GatewayError as e:
            result = {"error": str(e), "status": e.status}
        if result.get("status") != "Accepted":
            log.warning("%s: TriggerMessage(MeterValues) connector %s -> %s",
                        cp_id, connector_id, result)
        await self.events.emit("command", cp_id, connector_id=connector_id, transaction_id=tx["id"],
                               action="TriggerMessage", args=args, result=result,
                               caller="ocpp-rest")

    async def set_limit(self, cp_id: str, connector_id: int, amps, phases, ttl_s=None,
                        reason: str | None = None, set_by: str = "rest") -> dict:
        """PUT limit: store the desired limit and apply it now if a transaction
        is running; otherwise it applies when the next one starts."""
        await self.require_chargepoint(cp_id)
        amps, phases = self.validate_limit(amps, phases)
        ttl, expires_at = self._ttl(ttl_s)
        desired = await self.store.set_desired(
            cp_id, connector_id, amps=amps, phases=phases, ttl_s=ttl, expires_at=expires_at,
            set_by=set_by, reason=reason, now=self.now())
        tx = await self.store.active_transaction(cp_id, connector_id)
        out = {"desired": self._desired_json(desired), "applied": False, "transaction_id": None,
               "box_status": None}
        if tx is None:
            out["note"] = "no running transaction -- the limit applies at the next start"
            return out
        out["transaction_id"] = tx["id"]
        if cp_id not in self.connections:
            out["note"] = "charge point not connected -- the limit applies when it is"
            return out
        issued = await self.apply_limit(cp_id, connector_id, reason=reason or "rest")
        out["applied"] = issued is not None
        out["box_status"] = issued["box_status"] if issued else None
        if issued and issued.get("unchanged"):
            out["note"] = "the box already runs this limit -- not re-sent; the TTL is renewed"
        return out

    async def clear_limit(self, cp_id: str, connector_id: int) -> dict:
        await self.require_chargepoint(cp_id)
        removed = await self.store.delete_desired(cp_id, connector_id)
        out = {"removed": removed is not None, "applied": False,
               "default": {"amps": self.settings.default_amps, "phases": self.settings.default_phases}}
        tx = await self.store.active_transaction(cp_id, connector_id)
        if tx is not None and cp_id in self.connections:
            issued = await self.apply_limit(cp_id, connector_id, reason="limit_cleared")
            out["applied"] = issued is not None
            out["box_status"] = issued["box_status"] if issued else None
        return out

    async def expire_limits(self) -> int:
        """Desired limits past their TTL revert to the default."""
        n = 0
        for d in await self.store.expired_desired(self.now()):
            cp_id, connector_id = d["chargepoint_id"], d["connector_id"]
            await self.store.delete_desired(cp_id, connector_id)
            n += 1
            log.info("%s connector %s: desired limit %g A/%s-ph (set by %s) expired -> default",
                     cp_id, connector_id, d["amps"], d["phases"], d["set_by"])
            await self.events.emit(
                "limit_expired", cp_id, connector_id=connector_id,
                had_amps=_f(d["amps"]), had_phases=d["phases"], set_by=d["set_by"],
                now_amps=self.settings.default_amps, now_phases=self.settings.default_phases)
            if cp_id in self.connections and await self.store.active_transaction(cp_id, connector_id):
                await self.apply_limit(cp_id, connector_id, reason="limit_expired")
        return n

    def refresh_tick_s(self) -> float:
        """How often the refresh loop looks for profiles that are due."""
        return self.settings.refresh_interval_s / 4

    def _refresh_due(self, issued: dict | None, tx: dict, now: datetime) -> bool:
        due_age = self.settings.refresh_interval_s - self.refresh_tick_s()
        return not (issued is not None and issued["box_status"] == "Accepted"
                    and issued["transaction_id"] == tx["id"]
                    and (now - issued["sent_at"]).total_seconds() < due_age)

    async def refresh_profiles(self) -> int:
        """Re-issue active profiles so the box's dead-man window never runs
        out while we are alive. This is the only periodic
        re-send. A profile is due when it would be older than
        REFRESH_INTERVAL_S at the next check, or when its last send was not
        Accepted; one sent recently (a limit change) is left alone, so a
        change is not followed by a needless refresh. Boxes that are silent
        are skipped -- they would only time out, and letting their schedule
        fall back is the point."""
        now = self.now()
        jobs = []
        for tx in await self.store.active_transactions():
            cp = self.connections.get(tx["chargepoint_id"])
            if cp is None or not tx["connector_id"] or not cp.responsive:
                continue
            issued = await self.store.get_issued(tx["chargepoint_id"], tx["connector_id"])
            if not self._refresh_due(issued, tx, now):
                continue
            # Asked again under the lock: a send in flight now may cover it.
            jobs.append(self.apply_limit(tx["chargepoint_id"], tx["connector_id"], reason="refresh",
                                         force=True, only_if_due=True))
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
        return len(jobs)

    # --- hung remote starts -------------------------------------------------
    #
    # An Aura (fw 155) given a remote start on each connector, the second
    # within ConnectionTimeOut of the first, and no cable: the first connector
    # stays in Preparing for good (measured 2026-12-16). Inoperative followed
    # by Operative releases it.

    def _availability_lock(self, cp_id: str) -> asyncio.Lock:
        """Serialises every ChangeAvailability to one box, so that nobody
        else's comes between the two of a release."""
        return self._availability_locks.setdefault(cp_id, asyncio.Lock())

    async def _start_command(self, cp, payload, args: dict, caller: str) -> dict:
        """Send a RemoteStartTransaction and keep it in mind. It replaces the
        connector's earlier one from before it is sent, so that a release
        never cancels it. Only a refusal brings the earlier one back: after a
        timeout the box may well have accepted it."""
        if self.settings.hung_start_margin_s <= 0:
            return await self._command(cp, "RemoteStartTransaction", payload, args, caller)
        connector_id = args.get("connector_id")      # a raw call may leave it out, or get it wrong
        key = (cp.id, connector_id if isinstance(connector_id, int) else None)
        earlier = self._starts.get(key)
        start = self._starts[key] = RemoteStart(
            _seconds(self.state_for(cp.id).capabilities.get("ConnectionTimeOut")) or 0)
        refused = False
        try:
            r = await self._command(cp, "RemoteStartTransaction", payload, args, caller)
            refused = r.get("status") != "Accepted"
            return r
        finally:
            start.sent_at = time.monotonic()
            if refused and self._starts.get(key) is start:
                del self._starts[key]
                if earlier is not None:
                    self._starts[key] = earlier

    def start_resolved(self, cp_id: str, connector_id: int, left_preparing: bool = False) -> None:
        """A transaction started, or the connector left Preparing. The latter
        says nothing about a start the box has not answered yet."""
        start = self._starts.get((cp_id, connector_id))
        if start is not None and not (left_preparing and start.sent_at is None):
            del self._starts[(cp_id, connector_id)]

    def _next_hung_start(self, cp_id: str) -> tuple[int, RemoteStart] | None:
        """A connector still in Preparing when every remote start on the box
        has run out. While one of them may still get its cable nothing is
        hung: what a release does to the other connector's timer is not known."""
        starts = {n: s for (c, n), s in self._starts.items() if c == cp_id}
        now, margin = time.monotonic(), self.settings.hung_start_margin_s
        if any(s.sent_at is None or now < s.sent_at + s.timeout_s + margin for s in starts.values()):
            return None
        for connector_id, start in starts.items():
            if self.state_for(cp_id).connectors.get(connector_id, {}).get("status") == "Preparing":
                return connector_id, start
            del self._starts[(cp_id, connector_id)]
        return None

    def _settled_connection(self, cp_id: str):
        """The box's connection if it answers and has had time to boot and
        report its connectors, else None."""
        cp = self.connections.get(cp_id)
        if cp is None or not cp.responsive:
            return None
        age = (self.now() - cp.connected_at).total_seconds()
        return cp if age >= self.settings.capabilities_delay_s else None

    async def tend_connectors(self) -> None:
        """Release hung remote starts, and send the Operative that an
        interrupted release still owes. One task per box, so that a slow box
        holds up no other."""
        boxes = {cp_id for cp_id, _ in self._starts}
        boxes |= {row["chargepoint_id"] for row in await self.store.list_operative_owed()}
        for cp_id in boxes:
            if not self._availability_lock(cp_id).locked():
                self.spawn(self._tend_connectors(cp_id), name=f"tend_connectors:{cp_id}")

    async def _tend_connectors(self, cp_id: str) -> None:
        async with self._availability_lock(cp_id):
            cp = self._settled_connection(cp_id)
            if cp is None:
                return
            owed = await self.store.list_operative_owed(cp_id)
            for row in owed:
                failed_on, retry_at = self._operative_retry.get((cp_id, row["connector_id"]), (None, 0))
                if failed_on is not cp or time.monotonic() >= retry_at:
                    await self._send_operative(cp, row["connector_id"])
            hung = self._next_hung_start(cp_id)
            if hung is not None and not owed:
                await self._release(cp, *hung)

    async def _release(self, cp, connector_id: int, start: RemoteStart) -> None:
        key = (cp.id, connector_id)
        # Read again: it may have been changed since boot, and a value too low
        # would cancel a start that is still good.
        timeout = await self._read_connection_timeout(cp)
        if self.connections.get(cp.id) is not cp:
            return
        if timeout is None:
            log.warning("%s: connector %s still Preparing after a remote start, but ConnectionTimeOut "
                        "is not known -- left alone", cp.id, connector_id)
            if self._starts.get(key) is start:
                del self._starts[key]
            return
        for (cp_id, _), s in self._starts.items():
            if cp_id == cp.id:
                s.timeout_s = timeout
        if await self.store.active_transaction(cp.id, connector_id) is not None:
            self.start_resolved(cp.id, connector_id, left_preparing=True)
            return
        # The debt first, then a last look, with nothing awaited between that
        # and the call taking its place in the box's queue.
        await self.store.owe_operative(cp.id, connector_id, self.now())
        if self._next_hung_start(cp.id) != (connector_id, start) or self.connections.get(cp.id) is not cp:
            await self.store.settle_operative(cp.id, connector_id)
            return
        del self._starts[key]            # one attempt per start
        log.warning("%s: connector %s still Preparing %g s after a remote start (ConnectionTimeOut %g s) "
                    "-- releasing it", cp.id, connector_id, time.monotonic() - start.sent_at, timeout)
        if await self._change_availability(cp, connector_id, "Inoperative") == "Rejected":
            await self.store.settle_operative(cp.id, connector_id)
            return
        # Any other answer, or none, may mean the box took it.
        await asyncio.sleep(RELEASE_GAP_S)
        cp = self._settled_connection(cp.id)
        if cp is not None:               # else tend_connectors sends it later
            await self._send_operative(cp, connector_id)

    async def _read_connection_timeout(self, cp) -> float | None:
        try:
            r = await self.call(cp, call.GetConfiguration(key=["ConnectionTimeOut"]))
        except GatewayError as e:
            log.warning("%s: GetConfiguration(ConnectionTimeOut) failed: %s", cp.id, e)
            await self.events.emit("error", cp.id, where="GetConfiguration", message=str(e))
            return None
        return next((_seconds(k.get("value")) for k in r.get("configuration_key") or []
                     if k.get("key") == "ConnectionTimeOut"), None)

    async def _send_operative(self, cp, connector_id: int) -> None:
        key = (cp.id, connector_id)
        if await self._change_availability(cp, connector_id, "Operative") in ("Accepted", "Scheduled"):
            await self.store.settle_operative(cp.id, connector_id)
            self._operative_retry.pop(key, None)
        else:
            self._operative_retry[key] = (cp, time.monotonic() + OPERATIVE_RETRY_S)

    async def _change_availability(self, cp, connector_id: int, type_: str) -> str | None:
        """The gateway's own; a failure is recorded, not raised (None)."""
        args = {"connector_id": connector_id, "type": type_}
        try:
            result = await self.call(cp, call.ChangeAvailability(**args))
        except GatewayError as e:
            result = {"error": str(e), "status": e.status}
        log.log(logging.INFO if result.get("status") == "Accepted" else logging.WARNING,
                "%s: ChangeAvailability(%s) connector %s -> %s", cp.id, type_, connector_id, result)
        await self.events.emit("command", cp.id, connector_id=connector_id, action="ChangeAvailability",
                               args=args, result=result, caller="ocpp-rest")
        return None if "error" in result else str(result.get("status"))

    async def _availability_command(self, cp, payload, args: dict, caller: str) -> dict:
        """Somebody else's ChangeAvailability. An Inoperative the box took is
        meant to last: the gateway then owes that connector (0 = all of them)
        no Operative and has no start there to release."""
        async with self._availability_lock(cp.id):
            r = await self._command(cp, "ChangeAvailability", payload, args, caller)
            if args.get("type") == "Inoperative" and r.get("status") in ("Accepted", "Scheduled"):
                connector_id = args["connector_id"] or None
                await self.store.settle_operative(cp.id, connector_id)
                for key in [k for k in self._starts if k[0] == cp.id and connector_id in (None, k[1])]:
                    del self._starts[key]
            return r

    # --- no current although there is a limit -------------------------------

    async def check_no_current(self) -> None:
        """Find connectors where the box has held the current back for
        NO_CURRENT_AFTER_S, and ask it why. One task per question, so that a
        slow box holds up no other."""
        for cp_id in list(self.connections):
            st, cp = self.state_for(cp_id), self._settled_connection(cp_id)
            if cp is None or (st.boot or {}).get("charge_point_vendor") != chargeamps.VENDOR:
                continue
            for connector_id in [n for n in st.connectors if n != 0]:
                held = await self._held_back(cp_id, connector_id)
                if held is None or not self._held_long_enough(cp, connector_id, held[1]):
                    continue
                key, tx_id = (cp_id, connector_id), held[0]["id"]
                if self._no_current_asked.get(key) == tx_id:
                    continue
                # Before it is sent: whatever comes of it, it is not repeated.
                self._no_current_asked[key] = tx_id
                # The log remembers it across a restart of the gateway.
                if not await self.store.has_event("no_current", cp_id, tx_id):
                    self.spawn(self._ask_no_current(cp, connector_id, tx_id),
                               name=f"no_current:{cp_id}:{connector_id}")

    async def _held_back(self, cp_id: str, connector_id: int) -> tuple[dict, dict] | None:
        """(transaction, issued limit) if the box says that it, not the car,
        withholds the current, although it has accepted a limit to charge at."""
        if self.state_for(cp_id).connectors.get(connector_id, {}).get("status") != "SuspendedEVSE":
            return None
        tx = await self.store.active_transaction(cp_id, connector_id)
        issued = await self.store.get_issued(cp_id, connector_id)
        if (tx is None or issued is None or issued["transaction_id"] != tx["id"]
                or issued["box_status"] != "Accepted" or float(issued["amps"]) < self.settings.min_amps):
            return None
        return tx, issued

    def _held_long_enough(self, cp, connector_id: int, issued: dict) -> bool:
        st = self.state_for(cp.id)
        status, meter = st.connectors[connector_id], st.meter.get(connector_id)
        # Time under an earlier limit (a pause) does not count, nor time when
        # the box was away and could not say that the status had changed.
        since = max(status.get("since", status["ts"]), issued["changed_at"] or issued["sent_at"],
                    cp.connected_at)
        if (self.now() - since).total_seconds() < self.settings.no_current_after_s:
            return False
        if meter is not None and meter["received_at"] >= since and meter["current"]:
            return max(meter["current"].values()) <= PAUSED_MAX_A
        # No reading to go by. Then the status must be from this connection: a
        # box that reconnects does not always repeat it.
        return status["ts"] >= cp.connected_at

    async def _ask_no_current(self, cp, connector_id: int, tx_id: int) -> None:
        """Ask once and log the answer. A refusal, a timeout or a lost
        connection also gives the event, with the cause `unknown`."""
        limits = None
        try:
            r = await self.call(cp, call.DataTransfer(**chargeamps.QUESTION), timeout=NO_CURRENT_TIMEOUT_S)
        except GatewayError as e:
            cause, detail = "unknown", f"error: {e}"
        else:
            if r.get("status") == "Accepted":
                limits = chargeamps.read_limits(r.get("data"), connector_id)
                cause, detail = (chargeamps.find_cause(limits, self.settings.min_amps) if limits
                                 else ("unknown", "the box's answer could not be read"))
            else:
                cause, detail = "unknown", f"the box answered {r.get('status')}"
        held = await self._held_back(cp.id, connector_id)
        if held is None or held[0]["id"] != tx_id:
            log.info("%s: connector %s no longer held back -- answer dropped", cp.id, connector_id)
            return
        log.warning("%s: connector %s gives no current (tx %s): %s, %s",
                    cp.id, connector_id, tx_id, cause, detail)
        await self.events.emit(
            "no_current", cp.id, connector_id=connector_id, transaction_id=tx_id, cause=cause,
            detail=detail, issued_amps=_f(held[1]["amps"]), issued_phases=held[1]["phases"], limits=limits)

    # --- transactions -------------------------------------------------------

    async def close_transaction_inferred(self, cp_id: str, tx: dict, reason: str) -> None:
        now = self.now()
        final = await self.store.stop_transaction(
            cp_id, tx["id"], meter_stop_wh=tx["last_meter_wh"], stopped_at=now, reason=reason)
        if tx["connector_id"]:
            await self.store.delete_issued(cp_id, tx["connector_id"])
            self.state_for(cp_id).verification.pop(tx["connector_id"], None)
        wh = None
        if final["meter_start_wh"] is not None and final["meter_stop_wh"] is not None:
            wh = final["meter_stop_wh"] - final["meter_start_wh"]
        log.info("%s: transaction %s assumed over (%s)", cp_id, tx["id"], reason)
        await self.events.emit(
            "session_end", cp_id, connector_id=tx["connector_id"], transaction_id=tx["id"],
            id_tag=final["id_tag"], meter_start_wh=final["meter_start_wh"],
            meter_stop_wh=final["meter_stop_wh"], wh_delivered=wh, started_at=final["started_at"],
            stopped_at=now, reason=reason, inferred=True)

    # --- commands -----------------------------------------------------------

    async def remote_start(self, cp_id: str, connector_id: int, id_tag: str = "OCPP-REST",
                           amps=None, phases=None, ttl_s=None, caller: str = "rest") -> dict:
        cp = await self.require_connection(cp_id)
        if amps is not None:
            a, p = self.validate_limit(amps, phases or self.settings.default_phases)
            ttl, expires_at = self._ttl(ttl_s)
            await self.store.set_desired(cp_id, connector_id, amps=a, phases=p, ttl_s=ttl,
                                         expires_at=expires_at, set_by=caller, reason="start",
                                         now=self.now())
        # Aura has AuthorizeRemoteTxRequests: true, so the box will ask us to
        # authorize this tag before StartTransaction. Accept it for a while so
        # curl debugging works without pushing an authorization first.
        self._recent_tags[id_tag] = time.monotonic() + self.settings.remote_start_grace_s
        args = {"id_tag": id_tag, "connector_id": connector_id}
        r = await self._start_command(cp, call.RemoteStartTransaction(**args), args, caller)
        return {"status": r.get("status"),
                "note": "the transaction starts when the box sends StartTransaction; "
                        "a TxProfile is issued automatically"}

    async def remote_stop(self, cp_id: str, connector_id: int, caller: str = "rest") -> dict:
        cp = await self.require_connection(cp_id)
        tx = await self.store.active_transaction(cp_id, connector_id)
        if tx is None:
            raise GatewayError(f"no running transaction on connector {connector_id}", 409)
        args = {"transaction_id": tx["id"]}
        r = await self._command(cp, "RemoteStopTransaction",
                                call.RemoteStopTransaction(**args), args, caller)
        return {"status": r.get("status"), "transaction_id": tx["id"]}

    async def unlock(self, cp_id: str, connector_id: int, caller: str = "rest") -> dict:
        cp = await self.require_connection(cp_id)
        args = {"connector_id": connector_id}
        r = await self._command(cp, "UnlockConnector", call.UnlockConnector(**args), args, caller)
        return {"status": r.get("status")}

    async def raw(self, cp_id: str, action: str, kwargs: dict, caller: str = "rest") -> dict:
        """Any ocpp.v16.call class with its kwargs. For debugging, and for finding out what a box really does."""
        cp = await self.require_connection(cp_id)
        cls = getattr(call, action, None)
        if cls is None or not isinstance(cls, type):
            raise GatewayError(f"unknown OCPP action {action}")
        if action == "ChangeConfiguration" and is_authorization_key(kwargs.get("key")):
            # A key set behind the gateway's back locks a box with a key out.
            raise GatewayError("AuthorizationKey goes through POST /chargers/{id}/auth/rotate")
        try:
            payload = cls(**kwargs)
        except TypeError as e:
            raise GatewayError(f"bad arguments for {action}: {e}")
        if action == "RemoteStartTransaction":
            return await self._start_command(cp, payload, kwargs, caller)
        if action == "ChangeAvailability":
            return await self._availability_command(cp, payload, kwargs, caller)
        return await self._command(cp, action, payload, kwargs, caller)

    # --- admission management (REST) ---------------------------------------

    @staticmethod
    def auth_key_json(row: dict) -> dict:
        """`auth_key_status`: none (admitted on its id), pending (the box was given a
        key and has not connected with it yet; the old requirement, if any,
        still holds) or active (the key is required)."""
        state = ("pending" if row.get("auth_key_pending_hash")
                 else "active" if row.get("auth_key_hash") else "none")
        return {"has_auth_key": bool(row.get("auth_key_hash")), "auth_key_status": state,
                "auth_key_pending_since": row.get("auth_key_pending_at")}

    @classmethod
    def chargepoint_json(cls, row: dict) -> dict:
        return {"id": row["id"], "name": row.get("name"), "allowed": row.get("allowed", True),
                "claimed": row.get("claimed", False),
                **cls.auth_key_json(row),
                "remote_address": row.get("remote_address"),
                "first_seen_at": row.get("first_seen_at"), "last_seen_at": row.get("last_seen_at"),
                "created_at": row.get("created_at"), "updated_at": row.get("updated_at")}

    async def put_chargepoint(self, cp_id: str, body: dict) -> dict:
        """Upsert admission. This is also the *claim*: LeanCPMS is the only
        caller, so any PUT flips claimed to true."""
        kwargs: dict = {}
        if "name" in body:
            kwargs["name"] = body["name"]
        if "allowed" in body:
            kwargs["allowed"] = bool(body["allowed"])
        else:
            existing = await self.store.get_chargepoint(cp_id)
            if existing is None:
                kwargs["allowed"] = True
        if "auth_key" in body:
            key = body["auth_key"]
            if key is not None and not isinstance(key, str):
                raise GatewayError("auth_key must be a string or null")
            kwargs["auth_key_hash"] = hash_key(key) if key else None
        async with self._key_lock(cp_id):
            existing = await self.store.get_chargepoint(cp_id)
            if kwargs.get("auth_key_hash") and existing and existing["auth_key_pending_hash"]:
                # The box may already hold the pending key; null (no key at
                # all) is always allowed.
                raise GatewayError(f"{cp_id} has a key pending; set auth_key null to drop every key", 409)
            row = await self.store.upsert_chargepoint(cp_id, self.now(), **kwargs)
            if "auth_key_hash" in kwargs:
                self._key_refused.pop(cp_id, None)
                await self.events.emit("auth_key", cp_id,
                                       change="set" if kwargs["auth_key_hash"] else "cleared")
        if not row["allowed"]:
            await self.close_connection(cp_id, "admission revoked")
        return self.chargepoint_json(row)

    async def rotate_auth_key(self, cp_id: str, caller: str = "rest") -> dict:
        """Give the box a new key over OCPP (Basic Auth without anyone
        typing a key). The key is generated here and never leaves the gateway
        except to the box; only its hash is stored. One key pending at a time.

        The pending hash is stored *before* the ChangeConfiguration: Aura
        closes the socket and reconnects with the new key at once, and that
        handshake must find it. Only `Rejected` or `NotSupported` drops it
        again. Anything else may mean the box holds the key (`RebootRequired`
        means it will use it after a reboot; a timeout or a malformed answer
        tells nothing), so the key stays pending: admission makes it the key
        on the first handshake that uses it, `settle_pending_auth_keys` ends
        it otherwise."""
        cp = await self.require_connection(cp_id)
        key = new_auth_key()
        key_hash = hash_key(key)
        async with self._key_lock(cp_id):
            if not await self.store.set_pending_auth_key(cp_id, key_hash, self.now()):
                raise GatewayError(f"{cp_id} already has a key pending: wait until it is used or "
                                   "settled, or drop every key with PUT auth_key null", 409)
            self._key_refused.pop(cp_id, None)
        args = {"key": "AuthorizationKey", "value": key.encode("ascii").hex()}
        error: GatewayError | None = None
        try:
            r = await self._command(cp, "ChangeConfiguration", call.ChangeConfiguration(**args),
                                    args, caller)
            box_status = str(r.get("status"))
        except GatewayError as e:
            error, box_status = e, f"error: {e}"
        async with self._key_lock(cp_id):
            row = await self.require_chargepoint(cp_id)
            still_pending = row["auth_key_pending_hash"] == key_hash
            if box_status in ("Rejected", "NotSupported"):
                await self.store.drop_pending_auth_key(cp_id, key_hash, self.now())
                await self.events.emit("auth_key", cp_id, change="rejected", box_status=box_status)
            elif still_pending:
                # Not yet used (otherwise admission has said "active").
                log.info("%s: new authorization key -> %s; waiting for a handshake with it",
                         cp_id, box_status)
                await self.events.emit("auth_key", cp_id, change="pending", box_status=box_status)
                if box_status != "RebootRequired":
                    # After a timeout or an odd answer a reconnect shows
                    # which key the box has. RebootRequired: only a reboot
                    # does (POST .../ocpp/Reset); until then it stays pending.
                    self.spawn(self._reconnect_for_key(cp, key_hash), name=f"reconnect_for_key:{cp_id}")
            row = await self.require_chargepoint(cp_id)
        if error is not None:
            raise error
        return {"box_status": box_status, **self.auth_key_json(row)}

    async def _reconnect_for_key(self, cp, key_hash: str) -> None:
        """A box that took the key but stays on the old connection would only
        use it at its next reconnect; make that happen now."""
        await asyncio.sleep(self.settings.auth_key_close_after_s)
        if self.connections.get(cp.id) is cp:
            row = await self.store.get_chargepoint(cp.id)
            if row and row["auth_key_pending_hash"] == key_hash:
                log.info("%s: still on the old connection -- closing it so it uses the new key", cp.id)
                await cp.close("reconnect with the new authorization key")

    async def settle_pending_auth_keys(self) -> int:
        """End keys still pending after AUTH_KEY_CONFIRM_S. Two cases:

        - The box connected after the key was given, without it: it did not
          take it. Drop the pending key, keep the old requirement (`unused`).
          A box still on the connection it had before keeps the key pending
          (after RebootRequired it uses the key only after a reboot).
        - The box has been refused for AUTH_KEY_CONFIRM_S, again and again
          (at least three times, the last within half of that): it may have
          stored the key wrongly and be locked out. Drop every key, so it is
          admitted on its id alone (`released`). Fail open and say so,
          rather than a dark station.

        A box that is simply away keeps its pending key until it is back: it
        may well hold the key, and dropping the old one would let anyone with
        its id in. A stray wrong handshake does not change that."""
        now = self.now()
        window = timedelta(seconds=self.settings.auth_key_confirm_s)
        n = 0
        for row in await self.store.stale_pending_auth_keys(now - window):
            cp_id, key_hash = row["id"], row["auth_key_pending_hash"]
            async with self._key_lock(cp_id):
                cp = self.connections.get(cp_id)
                if cp is not None:
                    if cp.connected_at <= row["auth_key_pending_at"]:
                        continue
                    if await self.store.drop_pending_auth_key(cp_id, key_hash, now):
                        n += 1
                        log.warning("%s: connected without its new authorization key -- dropped; "
                                    "the old requirement stays", cp_id)
                        await self.events.emit("auth_key", cp_id, change="unused")
                    continue
                refused = self._key_refused.get(cp_id)
                if (refused is None or now - refused[0] < window or now - refused[1] > window / 2
                        or refused[2] < 3):
                    continue
                if await self.store.release_auth_keys(cp_id, key_hash, now):
                    n += 1
                    self._key_refused.pop(cp_id, None)
                    log.warning("%s: refused for %s s with a new authorization key pending -- every key "
                                "dropped, admitted on its id alone", cp_id, self.settings.auth_key_confirm_s)
                    await self.events.emit("auth_key", cp_id, change="released")
        return n

    # --- the admission window (REST) ---------------------------------------

    def window_open(self) -> bool:
        return self._open_until is not None and time.monotonic() < self._open_until

    def admission_json(self) -> dict:
        is_open = self.window_open()
        return {
            "default": self.settings.admission,
            "effective": "open" if self.settings.admission == "open" or is_open else "closed",
            "window": {"until": self._open_until_at,
                       "remaining_s": round(self._open_until - time.monotonic(), 1)} if is_open else None,
            "window_max_s": self.settings.admission_window_max_s,
        }

    async def open_admission(self, for_s, caller: str = "rest") -> dict:
        """Admit unknown ids (and unclaimed rows) for `for_s` seconds, as in
        open mode, spam limits included. Opening an open window moves its
        end, either way. Only meaningful with OCPP_ADMISSION=closed. There is
        no timer: admission compares with the deadline."""
        limit = self.settings.admission_window_max_s
        if self.settings.admission == "open":
            raise GatewayError("admission is open already (OCPP_ADMISSION=open); a window changes nothing", 409)
        if isinstance(for_s, bool):
            raise GatewayError("for_s must be a number of seconds")
        try:
            for_s = float(for_s)
        except (TypeError, ValueError):
            raise GatewayError("for_s must be a number of seconds")
        if not 0 < for_s <= limit:
            raise GatewayError(f"for_s must be more than 0 and at most {limit:g} (OCPP_ADMISSION_WINDOW_MAX_S)")
        until = self.now() + timedelta(seconds=for_s)
        deadline = time.monotonic() + for_s
        # The event first: if it cannot be written, the request fails and no
        # window is open behind the error.
        await self.events.emit("admission", None, change="opened", until=until, for_s=for_s, caller=caller)
        self._open_until, self._open_until_at = deadline, until
        log.warning("admission window OPEN until %s (%g s, by %s): unknown charge points are admitted",
                    until.isoformat(timespec="seconds"), for_s, caller)
        return self.admission_json()

    async def close_admission(self, caller: str = "rest") -> dict:
        """Close the window now. Idempotent: no open window, no event."""
        was_open = self.window_open()
        self._open_until = self._open_until_at = None
        if was_open:
            log.warning("admission window closed by %s", caller)
            await self.events.emit("admission", None, change="closed", caller=caller)
        return {**self.admission_json(), "closed": was_open}

    async def delete_chargepoint(self, cp_id: str) -> None:
        if not await self.store.delete_chargepoint(cp_id):
            raise GatewayError(f"unknown charge point {cp_id}", 404)
        await self.close_connection(cp_id, "admission removed")

    async def close_connection(self, cp_id: str, reason: str) -> None:
        cp = self.connections.get(cp_id)
        if cp is not None:
            await cp.close(reason)

    # --- authorization -----------------------------------------------

    async def authorize(self, cp_id: str, id_tag: str, source: str) -> tuple[str, dict]:
        row = None
        deadline = self._recent_tags.get(id_tag)
        if deadline is not None and deadline < time.monotonic():
            self._recent_tags.pop(id_tag, None)
            deadline = None
        if self.settings.accept_all_tags:
            result = "Accepted"
        elif deadline is not None:
            result = "Accepted"
        else:
            row = await self.store.get_authorization(id_tag)
            if row is None:
                result = "Invalid"
            elif row["expires_at"] is not None and row["expires_at"] <= self.now():
                result = "Expired"
            elif row["chargepoint_ids"] is not None and cp_id not in row["chargepoint_ids"]:
                result = "Invalid"
            else:
                result = "Accepted"
        await self.events.emit("authorize", cp_id, id_tag=id_tag, result=result, source=source)
        info: dict = {"status": result}
        if row is not None and result == "Accepted":
            if row["expires_at"] is not None:
                info["expiry_date"] = row["expires_at"].astimezone(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")
            if row["parent_id_tag"]:
                info["parent_id_tag"] = row["parent_id_tag"]
        return result, info

    async def put_authorization(self, id_tag: str, body: dict) -> dict:
        from .util import parse_ts
        expires_at = None
        if body.get("expires_at") is not None:
            expires_at = parse_ts(body["expires_at"])
            if expires_at is None:
                raise GatewayError("expires_at must be an ISO 8601 timestamp")
        cps = body.get("chargepoint_ids")
        if cps is not None and (not isinstance(cps, list) or not all(isinstance(c, str) for c in cps)):
            raise GatewayError("chargepoint_ids must be a list of strings or null")
        return await self.store.upsert_authorization(
            id_tag, expires_at=expires_at, chargepoint_ids=cps,
            parent_id_tag=body.get("parent_id_tag"), note=body.get("note"), now=self.now())

    # --- verification -----------------------------

    async def verify_sample(self, cp_id: str, connector_id: int) -> dict:
        st = self.state_for(cp_id)
        issued = await self.store.get_issued(cp_id, connector_id)
        v = verify(issued, st.meter.get(connector_id))
        if v["verdict"] == "pending":
            return v
        vs = st.verification.setdefault(connector_id, VerifyState())
        tx_id = issued["transaction_id"] if issued else None
        if vs.last_verdict is not None and vs.last_verdict != v["verdict"]:
            await self.events.emit(
                "limit_verification", cp_id, connector_id=connector_id, transaction_id=tx_id,
                old_verdict=vs.last_verdict, verdict=v["verdict"], detail=v["detail"],
                issued_amps=_f(issued["amps"]) if issued else None,
                issued_phases=issued["phases"] if issued else None, measured=v["measured"])
        vs.last_verdict = v["verdict"]
        if v["verdict"] == "over":
            log.warning("%s connector %s: %s", cp_id, connector_id, v["detail"])
        if issued is not None and v["verdict"] in DIVERGENT_VERDICTS:
            vs.streak += 1
            if vs.streak >= self.settings.divergence_samples:
                vs.streak = 0
                if vs.resends == 0:
                    # Re-send once: a lost profile comes back, a nearly full
                    # car does not. That is the separator.
                    vs.resends = 1
                    log.info("%s connector %s: %s for %s samples -- re-sending the profile once",
                             cp_id, connector_id, v["verdict"], self.settings.divergence_samples)
                    self.spawn(self.apply_limit(cp_id, connector_id, reason="divergence_resend",
                                                force=True),
                               name=f"resend:{cp_id}:{connector_id}")
                elif not vs.reported:
                    vs.reported = True
                    await self.events.emit(
                        "limit_divergence", cp_id, connector_id=connector_id, transaction_id=tx_id,
                        issued_amps=_f(issued["amps"]), issued_phases=issued["phases"],
                        measured=v["measured"], verdict=v["verdict"], resends=vs.resends)
        else:
            vs.streak = 0
            if v["verdict"] == "ok":
                vs.resends = 0
                vs.reported = False
        return v

    # --- background loops ---------------------------------------------------

    async def start_background(self) -> None:
        s = self.settings
        self._bg.append(asyncio.create_task(
            self._loop(self.expire_limits, s.expiry_check_interval_s, "expiry")))
        if s.safety_net and s.refresh_interval_s > 0:
            self._bg.append(asyncio.create_task(
                self._loop(self.refresh_profiles, self.refresh_tick_s(), "refresh")))
        self._bg.append(asyncio.create_task(
            self._loop(self.tend_connectors, s.expiry_check_interval_s, "connectors")))
        if s.no_current_after_s > 0:
            self._bg.append(asyncio.create_task(
                self._loop(self.check_no_current, s.expiry_check_interval_s, "no_current")))
        self._bg.append(asyncio.create_task(self._loop(self.prune_wire_log, 3600, "wire_prune")))
        self._bg.append(asyncio.create_task(
            self._loop(self.settle_pending_auth_keys, s.expiry_check_interval_s, "auth_key_settle")))

    async def stop_background(self) -> None:
        for t in self._bg:
            t.cancel()
        await asyncio.gather(*self._bg, return_exceptions=True)
        self._bg.clear()
        for t in list(self._tasks):
            t.cancel()
        await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _loop(self, fn, interval: float, name: str) -> None:
        while True:
            try:
                await asyncio.sleep(interval)
                await fn()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("%s loop failed", name)

    async def prune_wire_log(self) -> int:
        n = await asyncio.to_thread(self.wire.prune, self.now())
        if n:
            log.info("wire log: deleted %s files older than %s days", n, self.settings.wire_log_retention_days)
        return n

    # --- snapshots for REST ------------------------------------------

    @staticmethod
    def _desired_json(d: dict | None) -> dict | None:
        if d is None:
            return None
        return {"amps": _f(d["amps"]), "phases": d["phases"], "ttl_s": d["ttl_s"],
                "expires_at": d["expires_at"], "set_by": d["set_by"], "reason": d["reason"],
                "set_at": d["set_at"]}

    @staticmethod
    def _issued_json(i: dict | None) -> dict | None:
        if i is None:
            return None
        return {"amps": _f(i["amps"]), "phases": i["phases"], "transaction_id": i["transaction_id"],
                "profile_id": i["profile_id"], "stack_level": i["stack_level"], "sent_at": i["sent_at"],
                "changed_at": i["changed_at"], "box_status": i["box_status"],
                "safety_window_s": i["safety_window_s"], "reason": i["reason"]}

    def _connector_json(self, st: CpState | None, n: int, tx, desired, issued) -> dict:
        status = (st.connectors.get(n) if st else None) or {}
        meter = (st.meter.get(n) if st else None) or {}
        cur = meter.get("current") or {}
        volt = meter.get("voltage") or {}
        energy_session = None
        if meter.get("energy_wh") is not None and tx and tx["meter_start_wh"] is not None:
            energy_session = int(round(meter["energy_wh"])) - tx["meter_start_wh"]
        v = verify(issued, meter or None)
        return {
            "connector": n,
            "status": status.get("status"),
            "error_code": status.get("error_code"),
            "status_ts": status.get("ts"),
            "transaction": {
                "id": tx["id"], "id_tag": tx["id_tag"], "started_at": tx["started_at"],
                "learned": tx["learned"], "meter_start_wh": tx["meter_start_wh"],
                "authorized": tx["authorized"],
            } if tx else None,
            "amps": {p: cur.get(p) for p in ("L1", "L2", "L3")},
            "voltage": {p: volt.get(p) for p in ("L1", "L2", "L3")},
            "power_w": meter.get("power_w"),
            "energy_wh": None if meter.get("energy_wh") is None else int(round(meter["energy_wh"])),
            "energy_session_wh": energy_session,
            "meter_ts": meter.get("timestamp"),
            "desired_limit": self._desired_json(desired),
            "issued_limit": self._issued_json(issued),
            "verification": {"verdict": v["verdict"], "detail": v["detail"]},
        }

    async def charger_snapshot(self, row: dict) -> dict:
        cp_id = row["id"]
        cp = self.connections.get(cp_id)
        # Hydrating pulls the last known connectors from the database, so an
        # offline box does not show connectors: [].
        st = await self.hydrate_state(cp_id)
        boot = (st.boot if st and st.boot else row.get("boot")) or None
        caps = (st.capabilities if st and st.capabilities else row.get("capabilities")) or {}
        active = {t["connector_id"]: t for t in await self.store.active_transactions(cp_id)
                  if t["connector_id"]}
        desired = {d["connector_id"]: d for d in await self.store.list_desired(cp_id)}
        issued = {i["connector_id"]: i for i in await self.store.list_issued(cp_id)}
        ids = set(active) | set(desired) | set(issued)
        if st:
            ids |= {c for c in st.connectors if c != 0}
            ids |= {c for c in st.meter if c != 0}
            n = st.number_of_connectors()
            if n:
                ids |= set(range(1, n + 1))
        return {
            "id": cp_id,
            "name": row.get("name"),
            "allowed": row.get("allowed", True),
            "claimed": row.get("claimed", False),
            **self.auth_key_json(row),
            "connected": cp is not None,
            "responsive": bool(cp and cp.responsive),
            "silence_s": round(cp.silence(), 1) if cp else None,
            "connected_at": cp.connected_at if cp else None,
            "remote_address": cp.remote_address if cp else row.get("remote_address"),
            "first_seen_at": row.get("first_seen_at"),
            "last_seen_at": row.get("last_seen_at"),
            "boot": boot,
            "capabilities": caps,
            "box_status": (st.connectors.get(0) or {}).get("status") if st else None,
            "connectors": [self._connector_json(st, n, active.get(n), desired.get(n), issued.get(n))
                           for n in sorted(ids)],
        }

    async def chargers_snapshot(self, claimed: bool | None = None) -> list[dict]:
        rows = await self.store.list_chargepoints(claimed)
        known = {r["id"] for r in rows}
        out = [await self.charger_snapshot(r) for r in rows]
        if claimed is None:
            for cp_id in self.connections:
                if cp_id not in known:
                    out.append(await self.charger_snapshot({"id": cp_id, "name": None, "allowed": True}))
        return out

    async def one_charger_snapshot(self, cp_id: str) -> dict:
        row = await self.store.get_chargepoint(cp_id)
        if row is None:
            if cp_id in self.connections:
                row = {"id": cp_id, "name": None, "allowed": True}
            else:
                raise GatewayError(f"unknown charge point {cp_id}", 404)
        return await self.charger_snapshot(row)
