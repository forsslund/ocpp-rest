# ocpp-rest

A REST gateway for building web applications on top of electric-vehicle
charge points.

Charge points speak OCPP, a protocol where each box keeps a websocket open to
a server. ocpp-rest is that server, and gives your application ordinary HTTP
and JSON instead. Use any language or framework with an HTTP client;
your application never has to deal with OCPP itself.

Limit a charging session to 10 A on one phase:

```http
PUT /chargers/SIM-AURA-1/connectors/1/limit

{"amps": 10, "phases": 1}
```

See what the car does, with `GET /chargers/SIM-AURA-1` (shortened):

```json
{
  "id": "SIM-AURA-1",
  "name": "Garage 1",
  "connected": true,
  "connectors": [
    {
      "connector": 1,
      "status": "Charging",
      "amps": {"L1": 9.3, "L2": 0.0, "L3": 0.0},
      "power_w": 2185.5,
      "energy_session_wh": 15,
      "verification": {"verdict": "ok", "detail": "9.3 A of 10 A, 1 phase(s)"}
    }
  ]
}
```

And follow everything that happens, in order, with `GET /events?since=25`.
One event (shortened):

```json
{
  "seq": 26,
  "ts": "2026-12-17T10:37:47.905336+00:00",
  "chargepoint_id": "SIM-AURA-1",
  "connector_id": 1,
  "transaction_id": 1,
  "event": "session_start",
  "data": {"id_tag": "TEST", "meter_start_wh": 24476000, "authorized": true}
}
```

**[API documentation](https://forsslund.github.io/ocpp-rest/)** ·
[`openapi.yaml`](openapi.yaml) · or `/docs` on a running gateway

```
charge points ──OCPP 1.6J, websocket──▶ [ocpp-rest] ◀──REST, JSON── your application
```

It is one Python process with one SQLite file, and needs no database server.
OCPP messages are handled with the [`ocpp`](https://github.com/mobilityhouse/ocpp)
library from The Mobility House. A built-in simulator lets you develop without a charge point.

## Why

Charge points do not always do what they answer. The boxes this was built
against accept several ways of setting a current limit, confirm them, and
ignore all but one. ocpp-rest uses the one that works, compares every limit
with the box's own meter readings, and tells you when they differ. See
[docs/hardware.md](docs/hardware.md).

It is deliberately small. It knows charge points, connectors and
transactions, but not sites, fuses, users or prices, and it does not balance
load. Those belong in what you build on top. It is developed as a component
of LeanCPMS, a charge point management system, and is usable on its own.

## Features

- **Charging control:** remote start and stop, current limit and 1 ⇄ 3 phase
  switching per connector, pause at 0 A and resume.
- **Verified limits:** each limit is checked against `MeterValues`, re-sent
  once if it did not take, then reported as `limit_divergence`.
- **No current, explained:** when a ChargeAmps box accepts a limit but holds
  the current back, it is asked why, and `no_current` gives the cause.
- **Safe when things die:** limits expire to a safe default if your code
  stops renewing them, and the box itself drops to 6 A on one phase if the
  gateway goes away.
- **Recovers by listening:** running transactions are learned from traffic
  after a restart or a reconnect.
- **Event log:** gap-free sequence numbers, read with `GET /events?since=`.
  The raw OCPP traffic is kept as daily JSONL files.
- **Security:** Basic Auth per box, keys generated and rotated over OCPP,
  bearer key on the REST API, closed admission with a timed window for
  installing new boxes. TLS is left to a reverse proxy.
- **Simulator:** `--sim` runs simulated boxes inside the gateway, so you can
  build against it without hardware.

## Run

Requires Python ≥ 3.12 and [`uv`](https://docs.astral.sh/uv/). With
simulated boxes, no hardware needed:

```bash
git clone https://github.com/forsslund/ocpp-rest && cd ocpp-rest
uv sync
uv run ocpp-rest --sim examples/sim.yaml
```

In another terminal, try the API with `curl`: claim a box, plug in a car,
start and limit a session:

```bash
curl -s localhost:8080/chargers | jq '.chargers[].id'
curl -s -X PUT  localhost:8080/chargers/SIM-AURA-1 -d '{"name":"Garage 1"}'
curl -s -X PUT  localhost:8080/authorizations/TEST -d '{}'
curl -s -X POST localhost:8080/sim/SIM-AURA-1/connectors/1/plug -d '{"max_amps":16,"phases":3}'
curl -s -X POST localhost:8080/chargers/SIM-AURA-1/connectors/1/start -d '{"id_tag":"TEST"}'
curl -s -X PUT  localhost:8080/chargers/SIM-AURA-1/connectors/1/limit -d '{"amps":10,"phases":1,"ttl_s":300}'
curl -s 'localhost:8080/events?since=0' | jq -c '.events[] | [.seq, .event, .connector_id]'
curl -s -X POST localhost:8080/chargers/SIM-AURA-1/connectors/1/stop
```

Open <http://127.0.0.1:8080/docs> to try the API from the browser, and
<http://127.0.0.1:8080/> for a small status page.

For real boxes, run `uv run ocpp-rest` and point a box at
`ws://<host>:9000/OCPP16`, without the box's id: it adds that itself. Read
[docs/deployment.md](docs/deployment.md) before exposing it to a network,
since without `OCPP_REST_API_KEY` the REST API has no authentication.

## Documentation

| | |
|---|---|
| [Configuration](docs/configuration.md) | every environment variable |
| [REST API and event log](docs/api.md) | overview, how to consume events, the `/docs` page ("Rendered documentation") |
| [Admission, keys and authorization](docs/admission.md) | which boxes get in ("Admission window"), "Keys over OCPP", which tags may charge |
| [What the gateway does on its own](docs/behaviour.md) | profiles, expiry, verification, "The safety net", storage |
| [Hardware](docs/hardware.md) | tested boxes and how they behave |
| [Simulator](docs/simulator.md) | "Sim mode" and the simulated box |
| [Deployment](docs/deployment.md) | reverse proxy, TLS, keys |
| [Development](docs/development.md) | tests and code layout |

## Status

Version 0.3, before 1.0: the API can still change. OCPP 1.6J only.

It runs against real boxes at a public charging station since October 2026.
Tested hardware is ChargeAmps Aura (firmware 155) and, more briefly,
ChargeAmps Dawn (firmware 1.7.5). Other makes are untested; reports are
welcome.

Known limits:

- `UnlockConnector`, the safety net on a Dawn, and the automatic release of a
  hung connector have not been run on hardware.
- `Idempotency-Key` is logged, not enforced.
- `GET /transactions/{id}` can be ambiguous for ids learned from two
  different boxes (use `?chargepoint_id=`).

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md), and [SECURITY.md](SECURITY.md) for
vulnerabilities. [MIT](LICENSE), copyright Forsslund Systems AB. Swagger UI
in `web/vendor/` is Apache-2.0 (see its [README](web/vendor/README.md)).
