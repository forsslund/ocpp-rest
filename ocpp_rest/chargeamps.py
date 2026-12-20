"""What only a ChargeAmps box can be asked: which limit holds the current back.

`DataTransfer` com.chargeamps / ChargingLimitations, tried on an Aura (fw
155). `data` in the reply is JSON in a string: per connector `currentOffered`
and a list of limits. tests/test_no_current.py has a whole one.

NOT VERIFIED: that `Cable Limit` is above 0 while a car charges normally. It
was 0 in a failed charge, but a free connector shows 0 as well.
"""
from __future__ import annotations

import json
import math

VENDOR = "Charge Amps"          # chargePointVendor in BootNotification
QUESTION = {"vendor_id": "com.chargeamps", "message_id": "ChargingLimitations"}

# limitationName -> the event's cause. Any name with "Profile" in it is
# `profile`; the rest (Assigned Limit, User Limit, and others the box may
# have) are `other`.
CAUSES = {"Cable Limit": "cable", "Installation Limit": "installation", "HW Limit": "hardware"}


def read_limits(data, connector_id: int) -> list[dict] | None:
    """The connector's limits as [{name, amps, phases}], None if the reply
    cannot be read."""
    try:
        connectors = json.loads(data)["connectors"]
        entries = next(c for c in connectors if c["connectorId"] == connector_id)["limitations"]
        limits = [{"name": str(e["limitationName"]), "amps": float(e["current"]),
                   "phases": int(e["phases"]) if e.get("phases") is not None else None} for e in entries]
    except Exception:  # noqa: BLE001 -- whatever a box may say, it only means "not readable"
        return None
    return limits if limits and all(math.isfinite(x["amps"]) for x in limits) else None


def find_cause(limits: list[dict], min_amps: float) -> tuple[str, str]:
    """(cause, detail). A car cannot charge below `min_amps`, so the limits
    under it are what stops it. `unknown` unless they agree on one cause."""
    low = [x for x in limits if 0 <= x["amps"] < min_amps]
    if not low:
        return "unknown", f"no limit below {min_amps:g} A"
    causes = {"profile" if "profile" in x["name"].lower() else CAUSES.get(x["name"], "other") for x in low}
    detail = ", ".join(f"{x['name']} {x['amps']:g} A" for x in low)
    return (causes.pop() if len(causes) == 1 else "unknown"), detail
