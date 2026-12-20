"""Pure-function tests: verdicts, profile building, credentials, parsing."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from ocpp_rest.app import cp_id_from_path
from ocpp_rest.auth import bearer_ok, hash_key, parse_basic_auth, verify_key
from ocpp_rest.config import Settings
from ocpp_rest.events import EVENT_FIELDS
from ocpp_rest.gateway import CpState, Gateway, GatewayError
from ocpp_rest.verify import parse_meter_values, verify

from .conftest import make_settings

T0 = datetime(2026, 9, 1, 10, 0, 0, tzinfo=timezone.utc)
T1 = datetime(2026, 9, 1, 10, 0, 10, tzinfo=timezone.utc)


def issued(amps, phases, changed_at=T0):
    return {"amps": amps, "phases": phases, "changed_at": changed_at, "sent_at": changed_at,
            "transaction_id": 1}


def meter(currents, ts=T1):
    return {"timestamp": ts.isoformat(), "current": currents}


def test_verify_verdicts():
    assert verify(None, meter({"L1": 5}))["verdict"] == "no_limit"
    assert verify(issued(16, 3), None)["verdict"] == "pending"
    # a sample older than the limit says nothing about the limit
    assert verify(issued(16, 3), meter({"L1": 5}, ts=T0))["verdict"] == "pending"
    assert verify(issued(16, 3), meter({"L1": 14.9, "L2": 14.8, "L3": 15.0}))["verdict"] == "ok"
    assert verify(issued(16, 3), meter({"L1": 17.5, "L2": 0, "L3": 0}))["verdict"] == "over"
    assert verify(issued(16, 3), meter({"L1": 5.0, "L2": 5.0, "L3": 5.0}))["verdict"] == "under"
    assert verify(issued(16, 3), meter({"L1": 0.0, "L2": 0.0, "L3": 0.0}))["verdict"] == "under"
    assert verify(issued(16, 1), meter({"L1": 15, "L2": 15, "L3": 15}))["verdict"] == "phase_mismatch"
    # a single-phase car on a 3-phase profile is the car's choice (Leaf)
    v = verify(issued(16, 3), meter({"L1": 15.9, "L2": 0.0, "L3": 0.0}))
    assert v["verdict"] == "ok" and "1 of 3 phases" in v["detail"]
    # verified pause: ok only when current is ~0
    assert verify(issued(0, 3), meter({"L1": 0.2, "L2": 0.0, "L3": 0.0}))["verdict"] == "ok"
    assert verify(issued(0, 3), meter({"L1": 6.0, "L2": 6.0, "L3": 6.0}))["verdict"] == "over"
    assert verify(issued(16, 3), meter({"L1": 5.0}))["measured"] == {"L1": 5.0}


def test_parse_meter_values_units_and_raw():
    sv = [{"value": "1350", "measurand": "Energy.Active.Import.Register", "unit": "Wh"},
          {"value": "22.1", "measurand": "Power.Active.Import", "unit": "kW"},
          {"value": "31.8", "measurand": "Current.Import", "phase": "L1", "unit": "A"},
          {"value": "237.5", "measurand": "Voltage", "phase": "L2", "unit": "V"},
          {"value": "34.2", "measurand": "Temperature", "unit": "Celsius"},
          {"value": "nope", "measurand": "Current.Import", "phase": "L2"}]
    p = parse_meter_values([{"timestamp": "2026-08-26T09:09:16Z", "sampled_value": sv}])
    assert p["energy_wh"] == 1350 and p["power_w"] == 22100.0
    assert p["current"] == {"L1": 31.8} and p["voltage"] == {"L2": 237.5}
    assert p["temperature_c"] == 34.2 and p["timestamp"] == "2026-08-26T09:09:16Z"
    assert p["raw"] == sv                      # untouched, including the unparsable one


def test_build_tx_profile_safety_net_and_off():
    gw = Gateway(make_settings(), store=None)
    profile, window = gw.build_tx_profile(2, 1042, 16.0, 1, stack_level=32, max_periods=100, now=T0)
    assert window == 900
    assert profile["chargingProfileId"] == 102 and profile["stackLevel"] == 32
    assert profile["transactionId"] == 1042 and profile["chargingProfilePurpose"] == "TxProfile"
    assert profile["chargingProfileKind"] == "Absolute"
    assert profile["chargingSchedule"]["startSchedule"] == "2026-09-01T10:00:00Z"
    assert profile["chargingSchedule"]["chargingSchedulePeriod"] == [
        {"startPeriod": 0, "limit": 16.0, "numberPhases": 1},
        {"startPeriod": 900, "limit": 6.0, "numberPhases": 1}]
    # a box that cannot take two periods gets the single-period Relative form
    profile, window = gw.build_tx_profile(1, 7, 10.0, 3, stack_level=7, max_periods=1, now=T0)
    assert window is None and profile["chargingProfileKind"] == "Relative"
    assert len(profile["chargingSchedule"]["chargingSchedulePeriod"]) == 1
    gw_off = Gateway(make_settings(safety_net=False), store=None)
    profile, window = gw_off.build_tx_profile(1, 7, 10.0, 3, stack_level=7, max_periods=8, now=T0)
    assert window is None and profile["chargingProfileKind"] == "Relative"
    assert "startSchedule" not in profile["chargingSchedule"]


def test_validate_limit():
    gw = Gateway(make_settings(), store=None)
    assert gw.validate_limit(16, 3) == (16.0, 3)
    assert gw.validate_limit("0", "1") == (0.0, 1)
    assert gw.validate_limit(10.5, 1) == (10.5, 1)
    for bad in [(5, 3), (33, 3), (16, 2), ("x", 3), (None, 1)]:
        with pytest.raises(GatewayError):
            gw.validate_limit(*bad)


def test_scrypt_hash_and_basic_auth():
    h = hash_key("s3cret")
    assert h.startswith("scrypt$") and h != hash_key("s3cret")   # fresh salt every time
    assert verify_key("s3cret", h) and not verify_key("wrong", h)
    assert not verify_key("s3cret", None) and not verify_key("s3cret", "garbage")
    assert parse_basic_auth("Basic " + "U0lNLUFVUkEtNjpwdw==") == ("SIM-AURA-6", "pw")
    assert parse_basic_auth("Bearer x") is None and parse_basic_auth(None) is None
    assert parse_basic_auth("Basic !!!") is None
    assert bearer_ok("Bearer k", "k") and not bearer_ok("Bearer x", "k") and not bearer_ok(None, "k")


def test_cp_id_from_path():
    assert cp_id_from_path("/OCPP16/SIM-AURA-6") == "SIM-AURA-6"
    assert cp_id_from_path("/OCPP16/SIM-DAWN-1/") == "SIM-DAWN-1"
    assert cp_id_from_path("/ocpp/BOX%206?x=1") == "BOX 6"
    assert cp_id_from_path("/") == "" and cp_id_from_path("") == ""


def test_settings_from_env_and_validation():
    s = Settings.from_env({"OCPP_PORTS": "9000,8011", "SAFETY_NET": "off", "OCPP_ADMISSION": "closed",
                           "OCPP_MAX_UNCLAIMED": "5", "DEFAULT_LIMIT_TTL_S": "120", "OCPP_REST_API_KEY": ""})
    assert s.ocpp_ports == [9000, 8011] and s.safety_net is False
    assert s.admission == "closed" and s.max_unclaimed == 5 and s.new_ids_per_ip_per_hour == 10
    assert s.default_limit_ttl_s == 120 and s.api_key is None
    assert Settings.from_env({}).admission == "open"
    assert Settings.from_env({}).database_path == "./ocpp-rest.sqlite3"
    assert Settings.from_env({}).sim_scenario is None
    assert Settings.from_env({"OCPP_REST_SIM": "s.yaml"}).sim_scenario == "s.yaml"
    d = Settings.from_env({})
    assert (d.safety_window_s, d.refresh_interval_s) == (900, 600.0) and d.wire_log_dir == "./wire"
    assert d.meter_trigger_delay_s == 20.0
    assert d.hung_start_margin_s == 30.0
    assert d.no_current_after_s == 30.0
    assert Settings.from_env({"NO_CURRENT_AFTER_S": "0"}).no_current_after_s == 0
    assert Settings.from_env({"HUNG_START_MARGIN_S": "0"}).hung_start_margin_s == 0
    assert d.admission_window_max_s == 3600
    assert Settings.from_env({"OCPP_ADMISSION_WINDOW_MAX_S": "900"}).admission_window_max_s == 900
    assert Settings.from_env({"METER_TRIGGER_DELAY_S": "0"}).meter_trigger_delay_s == 0
    from ocpp_rest.main import parse_args
    assert parse_args(["--sim", "x.yaml"]).sim == "x.yaml" and parse_args([]).sim is None
    assert Settings.from_env({"DATABASE_PATH": "/var/lib/ocpp-rest/db.sqlite3"}).database_path == \
        "/var/lib/ocpp-rest/db.sqlite3"
    # the pre-release name still works: true -> open, false -> closed
    assert Settings.from_env({"OCPP_ACCEPT_UNKNOWN": "true"}).admission == "open"
    assert Settings.from_env({"OCPP_ACCEPT_UNKNOWN": "false"}).admission == "closed"
    with pytest.raises(ValueError):
        Settings.from_env({"OCPP_ADMISSION": "maybe"})
    with pytest.raises(ValueError):
        Settings.from_env({"REFRESH_INTERVAL_S": "600", "SAFETY_WINDOW_S": "600"})
    with pytest.raises(ValueError):
        Settings.from_env({"DEFAULT_PHASES": "2"})


def test_supported_feature_profiles():
    st = CpState("SIM-1")
    assert not st.supports("RemoteTrigger")                       # capabilities not read yet
    st.capabilities = {"SupportedFeatureProfiles": "Core, FirmwareManagement,RemoteTrigger,SmartCharging"}
    assert st.supports("RemoteTrigger") and st.supports("SmartCharging")
    st.capabilities = {"SupportedFeatureProfiles": "Core,SmartCharging"}
    assert not st.supports("RemoteTrigger")


def test_event_catalogue_matches_architecture():
    expected = {"connected", "boot", "disconnected", "unknown_chargepoint", "status_change", "authorize",
                "session_start", "session_learned", "session_end", "meter_values", "limit_sent",
                "limit_verification", "limit_expired", "limit_divergence", "command", "auth_key", "error",
                "superseded", "admission", "no_current"}
    assert set(EVENT_FIELDS) == expected


def test_new_auth_key_and_redaction(tmp_path):
    from ocpp_rest.auth import new_auth_key, redact_config
    from ocpp_rest.wirelog import WireLog

    k = new_auth_key()
    assert len(k) == 20 and k.isalnum() and k.isascii() and new_auth_key() != k
    assert len(k.encode().hex()) == 40
    args = {"key": "AuthorizationKey", "value": k.encode().hex()}
    assert redact_config("ChangeConfiguration", args)["value"] == "<redacted>"
    assert args["value"] != "<redacted>"                                  # not mutated
    other = {"key": "HeartbeatInterval", "value": "60"}
    assert redact_config("ChangeConfiguration", other) is other
    w = WireLog(str(tmp_path / "wire"), retention_days=2)
    now = datetime(2026, 10, 21, 10, 0, tzinfo=timezone.utc)
    w.append(now, "SIM-1", "out", f'[2,"a","ChangeConfiguration",{{"key":"AuthorizationKey","value":"{args["value"]}"}}]')
    w.append(now, "SIM-1", "out", '[2,"b","ChangeConfiguration",{"key":"HeartbeatInterval","value":"60"}]')
    text = (tmp_path / "wire" / "SIM-1" / "2026-10-21.jsonl").read_text()
    assert args["value"] not in text and "<redacted>" in text and "HeartbeatInterval" in text


def test_wire_log_files_read_and_retention(tmp_path):
    from ocpp_rest.wirelog import WireLog, dir_name

    w = WireLog(str(tmp_path / "wire"), retention_days=2)
    old = datetime(2026, 10, 10, 23, 59, 59, tzinfo=timezone.utc)
    new = datetime(2026, 10, 19, 8, 0, 0, tzinfo=timezone.utc)
    w.append(old, "SIM-1", "in", '[2,"a","Heartbeat",{}]')
    w.append(new, "SIM-1", "out", '[3,"a",{}]')
    w.append(new.replace(second=1), "SIM-2", "in", '[2,"b","Heartbeat",{}]')
    assert (tmp_path / "wire" / "SIM-1" / "2026-10-10.jsonl").exists()
    rows = w.read(None, None, 10)
    assert [(r["chargepoint_id"], r["direction"]) for r in rows] == [("SIM-1", "in"), ("SIM-1", "out"), ("SIM-2", "in")]
    assert rows[0]["ts"] == old and rows[1]["message"] == '[3,"a",{}]'
    assert [r["chargepoint_id"] for r in w.read("SIM-2", None, 10)] == ["SIM-2"]
    assert [r["ts"] for r in w.read(None, old, 10)] == [new, new.replace(second=1)]
    assert len(w.read(None, None, 2)) == 2
    # retention: whole day files older than WIRE_LOG_RETENTION_DAYS go
    assert w.prune(new) == 1
    assert not (tmp_path / "wire" / "SIM-1" / "2026-10-10.jsonl").exists()
    assert len(w.read(None, None, 10)) == 2
    # an id from an unknown box never escapes the directory
    assert dir_name("../../etc") == "%2E%2E%2F%2E%2E%2Fetc" and dir_name("SIM-AURA-6") == "SIM-AURA-6"
    w.append(new, "../evil", "in", "x")
    assert not (tmp_path / "evil").exists()
    assert [r["chargepoint_id"] for r in w.read("../evil", None, 10)] == ["../evil"]
    assert w.read("NOBODY", None, 10) == [] and WireLog(str(tmp_path / "none"), 1).read(None, None, 5) == []
