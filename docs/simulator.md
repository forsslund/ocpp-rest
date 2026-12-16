# Simulator

## Sim mode

`ocpp-rest --sim scenario.yaml` (or `OCPP_REST_SIM=scenario.yaml`) runs the
scenario's simulated boxes inside the gateway process, so a consumer (a
CPMS, a balancer) can be built and run without hardware and without starting
simulators of its own. Each box is a `ocpp_rest/simbox.py` instance that
connects over loopback to the gateway's own OCPP listener: admission,
learning, profiles, verification and the event log are the same code that
serves real boxes, and every quirk the simulator encodes (6 A without a
profile, reconnect without `BootNotification`, the dead-man schedule, …)
stays in force. The consumer sees only REST and the event log.

```yaml
boxes:
  - id: SIM-AURA-1          # required, must start with SIM-
    connectors: 2           # default 2
  - id: SIM-DAWN-1
    connectors: 1
    model: DAWN
    max_stack_level: 32
    skip_boot_on_reconnect: true
    auth_key: secret        # optional: the box sends Basic Auth; claim it with the same auth_key
```

Optional keys per box: `connectors`, `auth_key`, `authorization_key` (how
the box takes a key over OCPP: `hex`, the default and Aura's way,
`rejected`, `ignored`, `garbled` or `reboot`), `vendor`, `model`,
`firmware`, `meter_interval` (s, default 5), `skip_boot_on_reconnect`,
`max_stack_level`, `reconnect_delay` (s, default 3); unknown keys are an
error. There is no time acceleration: the simulator, the TTLs and the safety
net all run on the wall clock. `examples/sim.yaml` has three boxes.

The boxes connect on their own and are admitted unclaimed like real ones
(`GET /chargers?claimed=false`); claim them and push tags as usual. They are
exempt from `OCPP_NEW_IDS_PER_IP_PER_HOUR`, since they all come from
127.0.0.1. Use a separate `DATABASE_PATH` for sim mode so simulated boxes
never mix with real ones. The driver endpoints under `/sim` exist **only in
sim mode** (plain 404 otherwise) and use the same bearer token: `GET /sim`
and `GET /sim/{id}` show each box's simulator state, and per connector
`plug` (a car arrives; with `id_tag` it is an RFID swipe that starts a
session, without one start it over REST), `unplug` (the driver leaves) and
`car` (change what the car takes mid-session, or make it full); per box
`drop-link` (`silent`, the default, goes mute with TCP open as real 4G loss
looks; `close` closes the socket) and `restore-link`. Bodies and responses
are in `openapi.yaml` (tag `sim`).

```bash
curl -s -X POST localhost:8080/sim/SIM-AURA-1/connectors/1/plug -d '{"id_tag":"TEST","max_amps":16,"phases":1}' | jq
curl -s -X POST localhost:8080/sim/SIM-AURA-1/connectors/1/car -d '{"full_after_wh":0}'
curl -s -X POST localhost:8080/sim/SIM-AURA-1/drop-link -d '{"mode":"silent"}'
```

The websocket between the simulated boxes and the gateway is real but
internal to the process, so simulated and real boxes go through the same
code.

## The simulated box

`ocpp_rest/simbox.py` (run it as `uv run python tools/simbox.py SIM-1
ws://127.0.0.1:9000/OCPP16`) is an importable, N-connector ChargeAmps-like
box with the quirks in [hardware.md](hardware.md) plus a control API
(`SIMBOX_CTL_PORT`, default 9100): `POST /plug {connector, id_tag?}`, `POST
/unplug`, `POST /car {connector, max_amps, phases, full_after_wh}`, `POST
/drop-link {mode: silent|close}`, `POST /restore-link`, `GET /state`.
`SimBoxConfig.extra_headers` adds handshake headers (an `X-Forwarded-For`
plays a box behind a proxy). Env: `SIMBOX_CONNECTORS`, `SIMBOX_AUTH_KEY`,
`SIMBOX_SKIP_BOOT_ON_RECONNECT`, `SIMBOX_RESUME_TX`,
`SIMBOX_METER_INTERVAL`, `SIMBOX_MAX_PROFILES`, `SIMBOX_MAX_STACK_LEVEL`.
`TriggerMessage(MeterValues)` makes it send one `MeterValues` (context
`Trigger`) for the requested connector; `SimBoxConfig.feature_profiles` sets
`SupportedFeatureProfiles` (drop `RemoteTrigger` to model a box without it).
Its `MaxChargingProfilesInstalled` behaviour (Rejected beyond the limit) is
an assumption; the real boxes have not been driven to 24.
