# Development

```bash
uv run pytest            # about two minutes; needs nothing but uv
```

The tests start the gateway in-process and drive it with the simulator over
real websockets and HTTP. `test_openapi.py` holds `openapi.yaml` to the code,
and `test_replay.py` replays recorded traffic from `tests/fixtures/`.

| | |
|---|---|
| `ocpp_rest/app.py` | starts everything; admission at the handshake |
| `ocpp_rest/chargepoint.py` | messages from the box |
| `ocpp_rest/gateway.py` | commands, limits, verification, background loops |
| `ocpp_rest/chargeamps.py` | the question only ChargeAmps boxes can answer: why no current |
| `ocpp_rest/rest.py` | the REST API |
| `ocpp_rest/events.py` | the event types |
| `ocpp_rest/store.py`, `db.py` | all SQL, and SQLite access |
| `ocpp_rest/sim.py`, `simbox.py` | sim mode and the simulated box |
| `web/` | status page and API documentation page |
