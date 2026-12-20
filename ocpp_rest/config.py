"""Configuration from environment variables.

Every value has a default that suits a local development machine; docs/configuration.md
carries the table. `Settings` is a plain dataclass so tests can construct one
with short intervals instead of mutating the environment.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    # One SQLite file; created with its directory on start.
    database_path: str = "./ocpp-rest.sqlite3"

    # Normally one port on localhost behind a TLS proxy (wss://). A list, so a
    # second plain ws:// port can serve a box on a LAN that cannot do TLS.
    ocpp_host: str = "0.0.0.0"
    ocpp_ports: list[int] = field(default_factory=lambda: [9000])

    # The REST API binds to localhost by default; a reverse proxy or an ssh
    # tunnel exposes it. Bearer auth is skipped (with a warning) when unset.
    rest_host: str = "127.0.0.1"
    rest_port: int = 8080
    api_key: str | None = None

    # Admission. "open": an unknown box is admitted, observed and
    # claimed later -- in the field the only thing you should need is the
    # right wss:// address. "closed": a strict list (404 for unknown ids).
    admission: str = "open"
    max_unclaimed: int = 200            # total unclaimed rows before new unknowns get 429
    # Reverse proxies (e.g. Apache terminating wss://) whose X-Forwarded-For we
    # believe. Without this every box behind the proxy has the proxy's address,
    # and the per-address limit below counts them all as one.
    trusted_proxies: frozenset[str] = frozenset()
    new_ids_per_ip_per_hour: int = 10   # new ids from one remote address per hour
    # POST /admission/open: a closed gateway admits unknown ids as in open
    # mode for a while (commissioning a box). The window is in memory only:
    # a restart closes it. An hour covers a site visit; open it again for more.
    admission_window_max_s: float = 3600.0

    # Dev convenience. Logged loudly at startup when on.
    accept_all_tags: bool = False      # answer every Authorize with Accepted

    # The limit a new transaction gets when nothing was requested. 6 A is the
    # IEC 61851 minimum and what the box does on its own without a profile --
    # safe but not useful. Without a profile nobody charges faster, so *something* is always sent.
    default_amps: float = 6.0
    default_phases: int = 3
    default_limit_ttl_s: int = 300
    min_amps: float = 6.0       # IEC 61851: no lower PWM exists
    max_amps: float = 32.0      # one outlet; 50 % PWM

    # Dead-man schedule (docs/behaviour.md, "The safety net"). Verified on
    # an Aura, not on a Dawn.
    # Window and refresh were 600/120 s until 2026-10: every SetChargingProfile
    # makes Aura fw 155 flap Charging <-> SuspendedEVSE for ~6 s (measured
    # with frequent re-sends: ~25 % of the energy lost); a refresh every two minutes alone
    # is ~5 % of the charging time spent flapping. 900/600 re-sends a quarter
    # as often; the price is that a dead ocpp-rest leaves cars at their last
    # limit for up to 15 minutes instead of 10. The 300 s margin covers a
    # timed-out refresh (CALL_TIMEOUT 60 s) and its retry one tick (150 s)
    # later.
    safety_net: bool = True
    safety_window_s: int = 900
    safety_fallback_amps: float = 6.0
    safety_fallback_phases: int = 1
    refresh_interval_s: float = 600.0

    # Verification loop.
    divergence_samples: int = 3

    # After a changed limit is Accepted on a running transaction, ask the box
    # for a fresh MeterValues (TriggerMessage) this many seconds later, once
    # the car has ramped; 0 = never. Aura samples every 30 s, and in between
    # a balancer comparing the site meter with the boxes' own readings counts
    # our own car's new current as somebody else's load (seen live
    # 2026-10-20). Only boxes advertising the RemoteTrigger feature profile.
    # 20 s: an Aura pauses ~7 s on every limit change, then the car ramps; a
    # reading taken during the pause would be as misleading as a stale one.
    meter_trigger_delay_s: float = 20.0

    # A connector still Preparing without a transaction this many seconds
    # after a remote start should have timed out (the box's own
    # ConnectionTimeOut) is released with ChangeAvailability Inoperative,
    # Operative; 0 = never. An Aura (fw 155) leaves it hung for good when the
    # other connector was started meanwhile. The margin is for a box whose
    # clock or StatusNotification is a little late: releasing too early would
    # cancel a driver's valid start.
    hung_start_margin_s: float = 30.0

    # A connector in SuspendedEVSE this long, although its transaction has a
    # limit above 0 A, is looked into: the box is asked why, once per
    # transaction, and the answer is the event `no_current`. 0 = never. Only
    # ChargeAmps boxes can be asked. An Aura is in SuspendedEVSE for ~6 s
    # after every limit change, which is not a fault.
    no_current_after_s: float = 30.0

    heartbeat_interval_s: int = 60
    call_timeout_s: float = 60.0
    # A box that merely reconnects sends no BootNotification (Dawn, verified
    # 2026-08-26). Read capabilities anyway after this many seconds.
    capabilities_delay_s: float = 5.0
    expiry_check_interval_s: float = 5.0
    # Raw OCPP traffic as files, wire/<chargepoint>/<date>.jsonl.
    wire_log_dir: str = "./wire"
    wire_log_retention_days: int = 90
    # An id_tag used in a REST start is auto-accepted for this long.
    remote_start_grace_s: float = 120.0
    # POST /chargers/{id}/auth/rotate: a box that accepted a new key and is
    # still on the old connection this long later is disconnected, so it
    # reconnects with the key (Aura does so by itself at once). A key not
    # used within AUTH_KEY_CONFIRM_S is given up: the box is admitted on its
    # id alone rather than locked out. 600 s covers Aura's ~3 min backoff.
    auth_key_close_after_s: float = 30.0
    auth_key_confirm_s: float = 600.0

    # --sim scenario.yaml / OCPP_REST_SIM: run simulated boxes in-process.
    sim_scenario: str | None = None

    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env=None) -> "Settings":
        e = os.environ if env is None else env
        s = cls()
        s.database_path = e.get("DATABASE_PATH") or s.database_path
        if e.get("DATABASE_URL"):
            logging.getLogger("ocpp-rest").warning(
                "DATABASE_URL is ignored since v0.3 -- ocpp-rest uses SQLite at DATABASE_PATH (%s)",
                s.database_path)
        s.ocpp_host = e.get("OCPP_HOST", s.ocpp_host)
        if e.get("OCPP_PORTS"):
            s.ocpp_ports = [int(p) for p in e["OCPP_PORTS"].split(",") if p.strip()]
        s.rest_host = e.get("REST_HOST", s.rest_host)
        s.rest_port = int(e.get("REST_PORT", s.rest_port))
        s.api_key = e.get("OCPP_REST_API_KEY") or None
        s.admission = (e.get("OCPP_ADMISSION") or s.admission).strip().lower()
        if e.get("OCPP_ACCEPT_UNKNOWN", "").strip():
            # v0.2 pre-release name. true -> open, false -> closed.
            logging.getLogger("ocpp-rest").warning(
                "OCPP_ACCEPT_UNKNOWN is deprecated -- use OCPP_ADMISSION=open|closed")
            if not e.get("OCPP_ADMISSION"):
                s.admission = "open" if _bool(e["OCPP_ACCEPT_UNKNOWN"]) else "closed"
        s.max_unclaimed = int(e.get("OCPP_MAX_UNCLAIMED", s.max_unclaimed))
        s.new_ids_per_ip_per_hour = int(e.get("OCPP_NEW_IDS_PER_IP_PER_HOUR", s.new_ids_per_ip_per_hour))
        s.admission_window_max_s = float(e.get("OCPP_ADMISSION_WINDOW_MAX_S", s.admission_window_max_s))
        s.trusted_proxies = frozenset(a.strip() for a in e.get("TRUSTED_PROXIES", "").split(",") if a.strip())
        s.accept_all_tags = _bool(e.get("OCPP_ACCEPT_ALL_TAGS"), s.accept_all_tags)
        s.default_amps = float(e.get("DEFAULT_AMPS", s.default_amps))
        s.default_phases = int(e.get("DEFAULT_PHASES", s.default_phases))
        s.default_limit_ttl_s = int(e.get("DEFAULT_LIMIT_TTL_S", s.default_limit_ttl_s))
        s.safety_net = e.get("SAFETY_NET", "on").strip().lower() not in ("off", "0", "false", "no")
        s.safety_window_s = int(e.get("SAFETY_WINDOW_S", s.safety_window_s))
        s.safety_fallback_amps = float(e.get("SAFETY_FALLBACK_AMPS", s.safety_fallback_amps))
        s.safety_fallback_phases = int(e.get("SAFETY_FALLBACK_PHASES", s.safety_fallback_phases))
        s.refresh_interval_s = float(e.get("REFRESH_INTERVAL_S", s.refresh_interval_s))
        s.divergence_samples = int(e.get("DIVERGENCE_SAMPLES", s.divergence_samples))
        s.meter_trigger_delay_s = float(e.get("METER_TRIGGER_DELAY_S", s.meter_trigger_delay_s))
        s.hung_start_margin_s = float(e.get("HUNG_START_MARGIN_S", s.hung_start_margin_s))
        s.no_current_after_s = float(e.get("NO_CURRENT_AFTER_S", s.no_current_after_s))
        s.heartbeat_interval_s = int(e.get("HEARTBEAT_INTERVAL_S", s.heartbeat_interval_s))
        s.call_timeout_s = float(e.get("CALL_TIMEOUT", s.call_timeout_s))
        s.capabilities_delay_s = float(e.get("CAPABILITIES_DELAY_S", s.capabilities_delay_s))
        s.expiry_check_interval_s = float(e.get("EXPIRY_CHECK_INTERVAL_S", s.expiry_check_interval_s))
        s.wire_log_dir = e.get("WIRE_LOG_DIR") or s.wire_log_dir
        s.wire_log_retention_days = int(e.get("WIRE_LOG_RETENTION_DAYS", s.wire_log_retention_days))
        s.remote_start_grace_s = float(e.get("REMOTE_START_GRACE_S", s.remote_start_grace_s))
        s.auth_key_close_after_s = float(e.get("AUTH_KEY_CLOSE_AFTER_S", s.auth_key_close_after_s))
        s.auth_key_confirm_s = float(e.get("AUTH_KEY_CONFIRM_S", s.auth_key_confirm_s))
        s.sim_scenario = e.get("OCPP_REST_SIM") or None
        s.log_level = e.get("LOG_LEVEL", s.log_level)
        s.validate()
        return s

    def validate(self) -> None:
        if self.admission not in ("open", "closed"):
            raise ValueError("OCPP_ADMISSION must be open or closed")
        if self.admission_window_max_s <= 0:
            raise ValueError("OCPP_ADMISSION_WINDOW_MAX_S must be positive")
        if self.auth_key_confirm_s <= self.auth_key_close_after_s:
            raise ValueError("AUTH_KEY_CONFIRM_S must be larger than AUTH_KEY_CLOSE_AFTER_S")
        if self.default_phases not in (1, 3) or self.safety_fallback_phases not in (1, 3):
            raise ValueError("phases must be 1 or 3")
        if self.safety_net and self.refresh_interval_s >= self.safety_window_s:
            raise ValueError("REFRESH_INTERVAL_S must be smaller than SAFETY_WINDOW_S, "
                             "otherwise the box falls back while we are alive")
