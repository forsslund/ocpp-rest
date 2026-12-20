# Simulator

## Sim mode

```bash
uv run ocpp-rest --sim examples/sim.yaml
```

runs simulated boxes inside the gateway. They connect over OCPP like real
ones and go through the same code, so what you build against them works the
same way with hardware. Use a separate `DATABASE_PATH` for it.

```yaml
boxes:
  - id: SIM-AURA-1          # required, must start with SIM-
    connectors: 2
  - id: SIM-DAWN-1
    connectors: 1
    model: DAWN
    max_stack_level: 32
    skip_boot_on_reconnect: true
```

Also per box: `auth_key`, `authorization_key` (how it reacts to a new key:
`hex`, `rejected`, `ignored`, `garbled` or `reboot`), `vendor`, `firmware`,
`meter_interval` and `reconnect_delay` (seconds), and `cable_fault: true`: the
box accepts every limit but gives no current, so each session leads to the
event `no_current` with the cause `cable`.

Claim the boxes as usual, then play the driver:

```bash
B=localhost:8080/sim/SIM-AURA-1
curl -s -X POST $B/connectors/1/plug -d '{"id_tag":"TEST","max_amps":16,"phases":1}'  # swipe a tag
curl -s -X POST $B/connectors/1/car -d '{"full_after_wh":0}'                          # the car is full
curl -s -X POST $B/connectors/1/unplug
curl -s -X POST $B/drop-link -d '{"mode":"silent"}'                                   # lost 4G
curl -s -X POST $B/restore-link
```

`plug` without `id_tag` only plugs the car in; start it over REST. Time runs
at normal speed.

## The simulated box

It also runs on its own, against any OCPP 1.6J server:

```bash
uv run python tools/simbox.py SIM-1 ws://127.0.0.1:9000/OCPP16
```

Its options and control API are described in `ocpp_rest/simbox.py`.
