# Development

## Testing

```bash
uv run pytest            # ~30 s; needs nothing but uv
```

Every test gets its own SQLite file and wire log directory under pytest's
`tmp_path`. The suite starts the gateway in-process on random ports and
drives it with the simulator over real websockets and HTTP. It covers remote
start with automatic TxProfile, limit changes and pause, TTL expiry, learned
transactions and id persistence, the safety-net fallback (simulator drops to
the second period when nobody refreshes) and the refresh loop keeping it
open, Basic Auth accept/reject, open admission (observe, claim, delete, the
two spam limits, offline snapshot with connectors) and closed-mode
rejection, authorization Accepted/Invalid/Expired/scope, call serialisation,
silent-link liveness and superseding connections, reconnect without
`BootNotification`, divergence re-send and event, an unchanged limit not
being re-sent, the refresh leaving recent profiles alone, a
`TriggerMessage(MeterValues)` after a changed limit (one per burst, none for
refreshes, none without `RemoteTrigger` or with `METER_TRIGGER_DELAY_S=0`),
the admission window (unknown ids admitted with the spam limits, the
deadline, close, a moved end, a restart, claimed-only under `closed`),
`superseded` (both addresses behind a simulated proxy, the key presented, a
party without the key refused with 401, racing registrations kept in order),
the key's status in `connected` (a key no event told of, the handshake that
activates a key, a key change in progress), event paging and the wire log,
the SQLite store (types, gap-free sequence across a restart), and sim mode
(scenario parsing, plug/unplug/car/drop-link driving a session end to end).

`tests/test_openapi.py` holds `openapi.yaml` to the code: the spec is valid
OpenAPI 3.1, it lists exactly the routes the app registers (the `/sim` ones
marked sim-only), the public paths and the event types with their fields,
its examples match its schemas, and real responses from an in-process
gateway and every event they produce match it. `tests/test_docs.py` covers
the documentation routes: served without a key, `GET` only, the page asks
for nothing outside the gateway, "Try it out" is on only on a gateway, and
the vendored Swagger UI is the recorded files.

`tests/test_replay.py` feeds recorded traffic from `tests/fixtures/` through
the message router with a fake connection: the 2026-08-26 wire log (fake
boxes quoting stale transaction ids after three server restarts) and state
snapshots from an early test server, carrying the real Aura's and Dawn's
`sampledValue` lists verbatim (Dawn's learned transaction at the 5 A pilot
minimum, the Leaf's `under` → re-send → `ok` recovery, Dawn's single-phase
switch on L1).

## Files

```
ocpp_rest/
  main.py         entrypoint, --sim, logging, signals
  app.py          Service: DB + REST + one websocket listener per port (+ sim boxes); admission on the handshake
  chargepoint.py  OCPP handlers; learns from traffic
  gateway.py      commands, TxProfile building, limits/TTL, verification, background loops, snapshots
  store.py        all SQL
  db.py           SQLite on one worker thread, type conversion, migration runner
  wirelog.py      wire log files: append, read for GET /wire, retention
  events.py       event catalogue and emitter
  verify.py       MeterValues parsing and verdicts
  auth.py         scrypt hashing, Basic/Bearer parsing, key generation and redaction
  rest.py         aiohttp routes (+ /sim in sim mode), /docs and /openapi.yaml
  config.py       Settings from env
  sim.py          --sim: scenario file, in-process simulated boxes
  simbox.py       simulated charge point (importable)
  migrations/     0001_initial.sql (SQLite)
docs/             configuration, API, behaviour, hardware, deployment
openapi.yaml      the contract: OpenAPI 3.1 for the REST API and event log (tests/test_openapi.py holds it to the code)
tools/simbox.py   command-line entry for the simulator
examples/sim.yaml example scenario
web/index.html    status page
web/docs.html     the documentation page (/docs, and GitHub Pages)
web/swagger-initializer.js  the page's settings
web/vendor/       Swagger UI, the renderer behind /docs, vendored (see its README.md)
.github/workflows/  test.yml (tests, then deploy); pages.yml (docs on GitHub Pages)
tests/            unit, store, end-to-end, replay (+ fixtures/), sim
```
