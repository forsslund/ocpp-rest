# What the gateway does on its own

All of this follows from measurements on real boxes
([hardware.md](hardware.md)), not from the specification.

- **Every transaction gets a TxProfile immediately** — at `StartTransaction`
  and again when a transaction is *learned* from `MeterValues`. Without one
  the car sits at 6 A. The profile carries the connector's desired limit or
  `DEFAULT_AMPS`/`DEFAULT_PHASES`. Profile id is `100 + connector` and is
  reused so a new limit replaces instead of stacking; `stackLevel` is the
  box's `ChargeProfileMaxStackLevel`, read at boot.
- **Desired limits expire.** `PUT …/limit` carries `ttl_s` (default 300).
  When it lapses the connector reverts to the default and `limit_expired` is
  emitted. This is how *balancer down ⇒ slow charging* is met.
- **Self-expiring safety net in the box** — see [The safety
  net](#the-safety-net). This is how *ocpp-rest down ⇒ slow charging* is
  met.
- **Persistent transaction ids** in the database, never reused, bumped by
  any id a box shows us (`MeterValues`, `StopTransaction`).
- **State is re-learned from traffic.** Running transactions are learned
  from `MeterValues` (`session_learned`); a connector reporting `Available`
  closes what we believed was running (`session_end`, `inferred: true`); a
  `StopTransaction` for a transaction nobody here has seen is recorded with
  an unknown connector. State is keyed on charge point id in the database,
  never on the websocket.
- **Verification** on every `MeterValues`: verdicts `ok / over / under /
  phase_mismatch / pending / no_limit`. `under` or `phase_mismatch` for
  `DIVERGENCE_SAMPLES` samples ⇒ the profile is re-sent once; if the verdict
  still does not change ⇒ `limit_divergence`. A lost profile comes back
  after the re-send; a nearly full car does not — that is the separator.
- **Verified pause:** `amps: 0` is issued as `limit: 0`; the verdict is `ok`
  only while current is ≈ 0.
- **Liveness is message age:** `responsive` = last message younger than 2 ×
  heartbeat interval, regardless of TCP.
- **Reconnects are per connection:** a stale socket's cleanup never removes
  a newer live connection for the same id (a superseded socket is closed,
  and `superseded` says so).
- **One outstanding OCPP call per charge point**; calls queue.
- **Capabilities are read, not configured:** `GetConfiguration` at boot, and
  5 s after a connect without `BootNotification` (Dawn reconnects that way).
- **A profile is sent only when it changes.** Every `SetChargingProfile`
  makes an Aura (fw 155) flap Charging ↔ SuspendedEVSE for ~6 s (measured
  with frequent re-sends: ~25 % of the energy lost), so a `PUT …/limit`,
  `DELETE …/limit` or TTL expiry that leaves amps, phases, stack level and
  safety window as issued (and last `Accepted`) sends nothing. The
  safety-net refresh and the divergence re-send are the only re-sends of an
  unchanged profile.
- **A fresh reading after a limit change.** The car follows a new limit
  within seconds, but a box reports `MeterValues` only every
  `MeterValueSampleInterval` (30 s on Aura). A balancer comparing a site
  meter with the boxes' readings would count our own car's new current as
  somebody else's load for that long (seen live on an Aura). So
  `METER_TRIGGER_DELAY_S` (20 s) after a changed, `Accepted` limit the
  gateway sends `TriggerMessage(MeterValues, connectorId)` — only to boxes
  advertising `RemoteTrigger`, once after the last of a burst of changes,
  never for a refresh. The reading arrives as an ordinary `meter_values`
  event. Best effort: a failed trigger is only logged and recorded.
- **Raw wire log** of every message, both directions, in
  `WIRE_LOG_DIR/<chargepoint>/<date>.jsonl`, the replay fixtures' format.

## The safety net

Verified 2026-10-20 on an Aura (fw 155) with a 1-phase car at 24 A,
`SAFETY_WINDOW_S=180`: with ocpp-rest stopped, the station meter showed the
car drop to 6 A exactly one window after the last profile (a ~10 s pause for
the phase switch), stay there for six minutes, and keep charging; the box
reconnected by itself when ocpp-rest came back.

`TxDefaultProfile` is a no-op on our boxes, so the only protection the
hardware offers against a dead ocpp-rest is that a profile *survives* us and
that the box *ticks a multi-period schedule by itself* (both verified).
With `SAFETY_NET=on` every issued TxProfile is therefore:

```json
"chargingProfileKind": "Absolute", "chargingSchedule": {
  "startSchedule": "<now>", "chargingRateUnit": "A",
  "chargingSchedulePeriod": [
    {"startPeriod": 0,   "limit": 16, "numberPhases": 3},
    {"startPeriod": 900, "limit": 6,  "numberPhases": 1}]}
```

ocpp-rest re-issues an active profile when it is `REFRESH_INTERVAL_S` (600 s)
old, restarting the window, so the fallback never triggers while it is
alive. If ocpp-rest dies, every car drops to 6 A single-phase within fifteen
minutes with nobody alive to order it.

The window and the refresh are a trade-off. Each re-send costs a ~6 s flap
on Aura, so a refresh every two minutes would spend ~5 % of the charging
time flapping; every ten minutes is about 1 %. The price is up to fifteen
minutes at the last limit if the gateway dies. The 300 s between refresh and
window cover a refresh that times out (`CALL_TIMEOUT`, 60 s) and its retry
one check (150 s) later. A profile sent recently, for a limit change, is not
refreshed again until it is due. The refresh deliberately skips boxes that
are not `responsive` (a call to a box that lost its 4G link only times out),
so a box that is unreachable for longer than the window falls back too — the
balancer should count an unresponsive box at its issued limit only until
then. `Absolute` with `startSchedule = now` is required: a `Relative`
schedule would count from the *transaction* start, not from the last
refresh.

**What has been verified:** a single-period `Relative` TxProfile controls
current and phases on Aura and Dawn, survives server death, and the same
profile id replaces. On an Aura (fw 155, 2026-10-20, above) the box honoured
the two-period `Absolute` TxProfile on a running transaction and fell back
exactly one window after the last refresh, so its clock and `startSchedule`
agreed. **What has not:** the two-period schedule on a Dawn, and that
re-issuing the same id every ten minutes is harmless over hours
(`MaxChargingProfilesInstalled` is 24 on Aura; the id is reused, but this is
exactly the kind of thing a box misreports). `SAFETY_NET=off` gives
single-period profiles, with the balancer's TTL as the only automatic
fallback.

## Database and files

One SQLite file (`DATABASE_PATH`), WAL mode, `synchronous=FULL`, migrated
from `ocpp_rest/migrations/*.sql` at startup, versions recorded in
`schema_version`. One process, one writer: every statement runs on one
dedicated thread, off the event loop. Timestamps are ISO 8601 text in UTC,
booleans 0/1, JSON columns are text. Tables:

`chargepoints` (admission, claim, last boot/capabilities, first/last seen,
remote address), `connectors` (last `StatusNotification` per connector, so an
offline box still lists them), `transaction_counter`, `transactions`,
`desired_limits`, `issued_limits`, `authorizations`, `events`. Consumers read
through HTTP, never the file; the tables are internal.

```bash
sqlite3 ocpp-rest.sqlite3 "select id, remote_address, first_seen_at, boot->>'charge_point_model' from chargepoints where not claimed"
sqlite3 ocpp-rest.sqlite3 "select seq, ts, chargepoint_id, event, json_remove(data, '$.raw') from events order by seq desc limit 20"
sqlite3 ocpp-rest.sqlite3 "select * from transactions where stopped_at is null"
tail -n 50 wire/SIM-AURA-6/$(date -u +%F).jsonl | jq -c '[.ts, .dir, .msg[0:120]]'
```

Back up by copying the file while the gateway is stopped, with
`sqlite3 ocpp-rest.sqlite3 ".backup copy.sqlite3"` while it runs, or
continuously with litestream. The wire log is debugging data, not state.

SQLite is the only storage on purpose: one path to test and operate, for one
process, one writer and mostly appends.
