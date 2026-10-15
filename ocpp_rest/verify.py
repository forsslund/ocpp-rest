"""The verification loop: compare what we asked for with what MeterValues show.

Per the lab notes (underlag §6.4, §6.7) this is what replaces a quirk
framework: a box answering Accepted means nothing. A profile can vanish
without notice, a car can taper off because it is nearly full, firmware can
have been updated overnight. All three look identical in the meter data and
can only be told apart against what we requested.

Verdicts:
  no_limit        no profile issued (the outlet charges at 6 A or not at all)
  pending         the limit is newer than the latest sample -- wait one interval
  ok              peak phase current within the limit, right number of phases
  over            the car draws MORE than the limit -> the profile did not take. Fuse risk.
  under           the car draws clearly less than allowed. Nearly full, or the
                  profile is gone -- re-send once and see if it changes.
  phase_mismatch  more active phases than numberPhases (fewer is the car's
                  choice, e.g. a single-phase Leaf)
"""
from __future__ import annotations

from .util import parse_ts

ACTIVE_PHASE_THRESHOLD_A = 1.0   # below this a phase counts as inactive
OVER_MARGIN_A = 1.0              # the box's measurement circuit: +-1 A is noise
UNDER_FRACTION = 0.5
PAUSED_MAX_A = 1.0               # amps: 0 is "ok" only when current is ~0

DIVERGENT_VERDICTS = ("under", "phase_mismatch")


def verify(issued: dict | None, meter: dict | None) -> dict:
    """issued: row from ocpp.issued_limits (or None); meter: parsed MeterValues."""
    measured = dict((meter or {}).get("current") or {})
    if issued is None:
        return {"verdict": "no_limit", "detail": "no TxProfile issued", "measured": measured}
    if not meter or not meter.get("current"):
        return {"verdict": "pending", "detail": "no meter values yet", "measured": measured}

    changed = parse_ts(issued.get("changed_at") or issued.get("sent_at"))
    seen = parse_ts(meter.get("timestamp"))
    if changed and seen and seen <= changed:
        return {"verdict": "pending", "detail": "latest sample predates the limit",
                "measured": measured}

    currents = [v for v in meter["current"].values() if v is not None]
    if not currents:
        return {"verdict": "pending", "detail": "no phase currents in the sample",
                "measured": measured}
    peak = max(currents)
    active = sum(1 for v in currents if v > ACTIVE_PHASE_THRESHOLD_A)
    amps = float(issued["amps"])
    phases = int(issued["phases"])

    if amps == 0:
        if peak <= PAUSED_MAX_A:
            return {"verdict": "ok", "detail": "paused, no current", "measured": measured}
        return {"verdict": "over",
                "detail": f"{peak:.1f} A measured while paused -- the pause did not take",
                "measured": measured}
    if peak > amps + OVER_MARGIN_A:
        return {"verdict": "over",
                "detail": f"{peak:.1f} A measured against {amps:g} A requested -- the profile did not take",
                "measured": measured}
    if active == 0:
        return {"verdict": "under", "detail": "no current flowing -- car full, paused or faulty",
                "measured": measured}
    if active > phases:
        # More phases than we allowed: the phase switch did not take (or is
        # shadowed by a profile with a higher stackLevel).
        return {"verdict": "phase_mismatch",
                "detail": f"{active} active phases, {phases} requested", "measured": measured}
    if peak < amps * UNDER_FRACTION:
        return {"verdict": "under",
                "detail": f"{peak:.1f} A of {amps:g} A allowed -- nearly full, or the profile is gone",
                "measured": measured}
    note = f", car uses {active} of {phases} phases" if active < phases else ""
    return {"verdict": "ok", "detail": f"{peak:.1f} A of {amps:g} A, {active} phase(s){note}",
            "measured": measured}


def parse_meter_values(meter_value: list) -> dict:
    """Extract what we care about from a MeterValues call (latest sample).

    `raw` keeps every sampledValue dict exactly as received -- PRD §3.6: raw
    register readings are stored untouched so certified metering can be added
    later without re-architecting.
    """
    out = {"timestamp": None, "energy_wh": None, "power_w": None,
           "current": {}, "voltage": {}, "temperature_c": None, "raw": []}
    if not meter_value:
        return out
    for mv in meter_value:
        out["raw"].extend(mv.get("sampled_value") or [])
    mv = meter_value[-1]
    out["timestamp"] = mv.get("timestamp")
    for sv in mv.get("sampled_value") or []:
        measurand = sv.get("measurand") or "Energy.Active.Import.Register"
        try:
            val = float(sv.get("value"))
        except (TypeError, ValueError):
            continue
        unit = sv.get("unit")
        phase = sv.get("phase")
        if measurand == "Energy.Active.Import.Register" and not phase:
            out["energy_wh"] = val * 1000 if unit == "kWh" else val
        elif measurand == "Power.Active.Import" and not phase:
            out["power_w"] = val * 1000 if unit == "kW" else val
        elif measurand == "Current.Import" and phase in ("L1", "L2", "L3"):
            out["current"][phase] = val
        elif measurand == "Voltage" and phase in ("L1", "L2", "L3"):
            out["voltage"][phase] = val
        elif measurand == "Temperature":
            out["temperature_c"] = val
    return out
