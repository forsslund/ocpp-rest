# What the gateway does on its own

- **Every transaction gets a limit at once:** the connector's desired limit,
  or `DEFAULT_AMPS`/`DEFAULT_PHASES`.
- **Limits expire.** After `ttl_s` (default 300) the connector goes back to
  the default and `limit_expired` is emitted. If your code dies, charging
  gets slow, not uncontrolled.
- **Limits are sent only when they change,** plus the refresh below.
- **Limits are verified** against every `MeterValues`: `ok`, `over`,
  `under`, `phase_mismatch`, `pending` or `no_limit`. After
  `DIVERGENCE_SAMPLES` samples of `under` or `phase_mismatch` the profile is
  sent once more; if that does not help, `limit_divergence` is emitted. A
  nearly full car also looks like this.
- **A fresh reading after a change.** `METER_TRIGGER_DELAY_S` after a changed
  limit the box is asked for `MeterValues`, if it supports `RemoteTrigger`.
- **Transactions are learned from traffic** after a restart or a reconnect
  (`session_learned`). A connector that reports `Available` closes the
  transaction believed to be running (`session_end`, `inferred: true`).
- **`responsive` is the age of the last message,** less than twice the
  heartbeat interval, whatever the socket says.
- **One OCPP call at a time per box;** others queue.

## The safety net

With `SAFETY_NET=on` (the default) every profile has two periods: the wanted
limit for `SAFETY_WINDOW_S` (900 s), then `SAFETY_FALLBACK_AMPS` and
`SAFETY_FALLBACK_PHASES` (6 A on one phase) for good. The gateway renews it
every `REFRESH_INTERVAL_S` (600 s). If the gateway goes away, the box itself
drops to the fallback within fifteen minutes.

The same happens to a box that is unreachable for longer than the window.
Until then, count it at its last limit when you share out current.

A shorter window reacts faster but needs more frequent renewals, and each
one pauses an Aura for about 6 s.

## Hung remote starts

A box can leave a connector in `Preparing` for good after a remote start that
got no cable (see [hardware.md](hardware.md)). When `ConnectionTimeOut` plus
`HUNG_START_MARGIN_S` has passed, the gateway sends `ChangeAvailability`
`Inoperative` and a second later `Operative`. The connector shows
`Unavailable` for a moment, and both calls are `command` events with
`caller: "ocpp-rest"`.

- It waits while another remote start on the same box is within its time, and
  does nothing if `ConnectionTimeOut` cannot be read.
- It tries once per start. Starts are kept in memory, so one that was pending
  when the gateway restarted is not followed up.
- A connector is not left `Inoperative`: `Operative` is sent again until the
  box accepts it, also after a restart.
- An `Inoperative` you send yourself is respected.

## No current

A box can accept a limit and still hold the current back: the connector says
`SuspendedEVSE` with `NoError`, and nothing in standard OCPP says why. When
that has lasted `NO_CURRENT_AFTER_S` the gateway asks the box and logs the
event `no_current`, with a `cause` and the box's own list of limits.

- Only ChargeAmps boxes are asked (a vendor-specific `DataTransfer`, see
  [hardware.md](hardware.md)). Other makes give no event.
- A pause (0 A) does not count, nor does `SuspendedEV`, which is the car's
  choice, nor the short pause an Aura makes at every limit change.
- It asks once per transaction. If the box refuses, does not answer within
  15 s or disconnects, the event comes with the cause `unknown`. If the
  current is released while the box is being asked, there is no event.
- It changes nothing: the session and its limit go on as before.
- **Not verified:** the cause `cable` rests on `Cable Limit` 0 in one failed
  charge. That it is above 0 in a normal charge has not been measured.

## Database and files

State is one SQLite file (`DATABASE_PATH`), migrated at startup. Read it
freely for debugging, but build on the REST API: the tables are internal.

```bash
sqlite3 ocpp-rest.sqlite3 "select * from transactions where stopped_at is null"
tail -n 50 wire/SIM-AURA-1/$(date -u +%F).jsonl | jq -c '[.ts, .dir, .msg]'
```

Back it up with `sqlite3 ocpp-rest.sqlite3 ".backup copy.sqlite3"`, also
while the gateway runs. The wire log is for debugging and is deleted after
`WIRE_LOG_RETENTION_DAYS`.
