"""The append-only event log -- the primary integration
contract. Every event is one row in `events` and one log line on stdout.

`EVENT_FIELDS` is the documented `data` shape per event type. `emit` fills
missing keys with null so consumers can rely on every field being present.
"""
from __future__ import annotations

import logging

from .util import json_dumps, jsonable

log = logging.getLogger("ocpp-rest.events")

EVENT_FIELDS: dict[str, tuple[str, ...]] = {
    "connected": ("remote_address", "auth_key_status"),
    "boot": ("vendor", "model", "firmware", "serial", "meter_type", "capabilities"),
    "disconnected": ("reason",),
    "unknown_chargepoint": ("remote_address", "path", "admitted", "reason"),
    "superseded": ("old_remote_address", "new_remote_address", "old_connected_at", "old_silence_s",
                   "auth_key_status"),
    "admission": ("change", "until", "for_s", "caller"),
    "status_change": ("old_status", "new_status", "error_code", "info", "vendor_error_code"),
    "authorize": ("id_tag", "result", "source"),
    "session_start": ("id_tag", "meter_start_wh", "started_at", "authorized"),
    "session_learned": ("first_seen_meter_wh", "first_seen_ts"),
    "session_end": ("id_tag", "meter_start_wh", "meter_stop_wh", "wh_delivered",
                    "started_at", "stopped_at", "reason", "inferred"),
    "meter_values": ("ts", "energy_wh", "power_w", "current", "voltage", "temperature_c", "raw"),
    "limit_sent": ("amps", "phases", "ttl_s", "profile_id", "stack_level", "box_status",
                   "reason", "safety_window_s"),
    "limit_verification": ("old_verdict", "verdict", "detail", "issued_amps", "issued_phases",
                           "measured"),
    "limit_expired": ("had_amps", "had_phases", "set_by", "now_amps", "now_phases"),
    "limit_divergence": ("issued_amps", "issued_phases", "measured", "verdict", "resends"),
    "no_current": ("cause", "detail", "issued_amps", "issued_phases", "limits"),
    "command": ("action", "args", "result", "caller"),
    "auth_key": ("change", "box_status"),
    "error": ("where", "message"),
}


class Events:
    def __init__(self, store, clock):
        self.store = store
        self.clock = clock

    async def emit(self, event: str, chargepoint_id: str | None = None, *,
                   connector_id: int | None = None, transaction_id: int | None = None,
                   **data) -> int:
        fields = EVENT_FIELDS.get(event)
        if fields is None:
            raise ValueError(f"unknown event type {event!r}")
        payload = {k: data.get(k) for k in fields}
        payload.update({k: v for k, v in data.items() if k not in payload})
        payload = jsonable(payload)
        ts = self.clock()
        seq = await self.store.insert_event(ts, chargepoint_id, connector_id, transaction_id,
                                            event, payload)
        if event != "meter_values":
            summary = json_dumps({k: v for k, v in payload.items() if k not in ("raw", "capabilities")})
        else:
            summary = json_dumps({"energy_wh": payload.get("energy_wh"),
                                  "power_w": payload.get("power_w"),
                                  "current": payload.get("current")})
        log.info("EVENT %s seq=%s cp=%s c=%s tx=%s %s", event, seq, chargepoint_id,
                 connector_id, transaction_id, summary)
        return seq
