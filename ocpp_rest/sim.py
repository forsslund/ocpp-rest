"""`ocpp-rest --sim scenario.yaml`: a gateway with its own simulated boxes,
so a consumer (LeanCPMS) can be developed without hardware and without
running simulators of its own.

The boxes are `simbox.SimBoxRunner` instances in this process, connecting
over loopback to the gateway's own OCPP listener. Everything above the
websocket -- admission, learning, profiles, verification, the event log --
is therefore exactly the code that serves real boxes, and every quirk the
simulator encodes stays in force. The consumer sees only REST and the event
log; the websocket is internal to this process. A few extra REST endpoints
under /sim (mounted only in this mode) play the driver: plug a car in,
unplug it, change what the car takes, drop and restore the link.

Scenario file:

    boxes:
      - id: SIM-AURA-1          # required, must start with SIM-
        connectors: 2           # default 2
      - id: SIM-DAWN-1
        connectors: 1
        model: DAWN
        auth_key: secret        # the box sends Basic Auth; claim it with the same auth_key
        skip_boot_on_reconnect: true
        max_stack_level: 32

Optional per box: connectors, auth_key, authorization_key (how the box
takes a key over OCPP: hex (default, Aura), rejected, ignored, garbled, reboot), vendor,
model, firmware, meter_interval (s, default 5), skip_boot_on_reconnect,
max_stack_level, cable_fault (no session gets any current), reconnect_delay (s, default 3). The simulator has no time acceleration:
it runs on the wall clock, like the gateway's TTLs and safety net.
"""
from __future__ import annotations

import logging
from pathlib import Path

import yaml

from .simbox import SimBoxConfig, SimBoxRunner

log = logging.getLogger("ocpp-rest.sim")

BOX_KEYS = {
    "connectors": int, "auth_key": str, "authorization_key": str, "vendor": str, "model": str,
    "firmware": str,
    "meter_interval": float, "skip_boot_on_reconnect": bool, "max_stack_level": int,
    "reconnect_delay": float, "cable_fault": bool,
}


class ScenarioError(ValueError):
    pass


def parse_scenario(doc) -> list[SimBoxConfig]:
    """Scenario document (parsed YAML) -> one SimBoxConfig per box. The
    URL is filled in when the gateway knows its listener."""
    if not isinstance(doc, dict) or set(doc) - {"boxes"}:
        raise ScenarioError("a scenario is a mapping with one key, boxes")
    boxes = doc.get("boxes")
    if not isinstance(boxes, list) or not boxes:
        raise ScenarioError("boxes must be a non-empty list")
    out: list[SimBoxConfig] = []
    seen: set[str] = set()
    for i, b in enumerate(boxes):
        if not isinstance(b, dict):
            raise ScenarioError(f"boxes[{i}] must be a mapping")
        cp_id = b.get("id")
        # Simulated ids never look like real ones, so a sim box can never
        # be mistaken for (or collide with) hardware in a shared database.
        if not isinstance(cp_id, str) or not cp_id.startswith("SIM-"):
            raise ScenarioError(f"boxes[{i}].id must be a string starting with SIM-")
        if cp_id in seen:
            raise ScenarioError(f"duplicate box id {cp_id}")
        seen.add(cp_id)
        unknown = set(b) - set(BOX_KEYS) - {"id"}
        if unknown:
            raise ScenarioError(f"{cp_id}: unknown keys {sorted(unknown)} (known: {sorted(BOX_KEYS)})")
        kwargs = {}
        for k, typ in BOX_KEYS.items():
            if k not in b or b[k] is None:
                continue
            v = b[k]
            if typ is bool and not isinstance(v, bool):
                raise ScenarioError(f"{cp_id}: {k} must be true or false")
            try:
                kwargs[k] = typ(v)
            except (TypeError, ValueError):
                raise ScenarioError(f"{cp_id}: {k} must be {typ.__name__}")
        if kwargs.get("connectors", 2) < 1:
            raise ScenarioError(f"{cp_id}: connectors must be at least 1")
        out.append(SimBoxConfig(cp_id=cp_id, ctl_port=None, **kwargs))
    return out


def load_scenario(path: str) -> list[SimBoxConfig]:
    p = Path(path)
    try:
        doc = yaml.safe_load(p.read_text(encoding="utf-8"))
    except OSError as e:
        raise ScenarioError(f"cannot read scenario {path}: {e}")
    except yaml.YAMLError as e:
        raise ScenarioError(f"scenario {path} is not valid YAML: {e}")
    return parse_scenario(doc)


class Sim:
    """The simulated boxes of one gateway process."""

    def __init__(self, configs: list[SimBoxConfig]):
        self.configs = configs
        self.boxes: dict[str, SimBoxRunner] = {}

    @property
    def ids(self) -> frozenset[str]:
        return frozenset(c.cp_id for c in self.configs)

    async def start(self, ocpp_url: str) -> None:
        for cfg in self.configs:
            cfg.url = ocpp_url
            self.boxes[cfg.cp_id] = await SimBoxRunner(cfg).start()
        log.warning("SIM MODE: %s simulated box(es) connecting to %s: %s", len(self.boxes), ocpp_url,
                    ", ".join(self.boxes))

    async def stop(self) -> None:
        for box in self.boxes.values():
            await box.stop()
        self.boxes.clear()
