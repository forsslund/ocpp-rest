# ocpp-rest

OCPP 1.6J ⇄ REST gateway with a Postgres-backed, append-only event log. One
process, asyncio, no framework beyond aiohttp, no ORM. Everything it knows is
inspectable with `curl` and `psql`.

```
charge point ──ws://host:9000/OCPP16/<id>──▶ [ocpp-rest] ──http://127.0.0.1:8080──▶ balancer / core / curl
                                                  │
                                             PostgreSQL schema `ocpp`
```

It is **tenant-unaware and site-unaware**: it knows charge points by OCPP id,
connectors by number, transactions by id, and reports phase currents in the
box's own labels. Organizations, sites, fuse groups and phase rotation live in
LeanCPMS; allocation policy lives in its balancer. The seams were first
fixed in §4 of `ARCHITECTURE.md` in the lab repository (`ocpplab`); this
README is now the component's own documentation.

Built against what two real ChargeAmps boxes actually do (Aura fw 155, Dawn fw
1.7.5, see `ocpp-rest-underlag.md` in the lab repository, cited in the code
as "underlag §n"), not against the specification. v0.1 of
this code ran against both boxes on 2026-08-26; v0.2 adds persistence,
admission, authorization, TTLs and the safety net, and has so far only been
exercised against the simulator and recorded traffic. See "Status" at the end.

## Run

Requires Python ≥ 3.12, [`uv`](https://docs.astral.sh/uv/), and PostgreSQL
with a database you can reach (default `postgresql:///cpms`, peer auth). The
schema `ocpp` is created and migrated at startup.

```bash
cd ocpp-rest
uv sync
uv run ocpp-rest                  # or: uv run python -m ocpp_rest
```

Then in another terminal, a simulated box and a first session:

```bash
uv run ocpp-rest &
uv run python tools/simbox.py SIM-1 ws://127.0.0.1:9000/OCPP16
curl -s 'localhost:8080/chargers?claimed=false' | jq     # who has connected?
curl -s -X PUT localhost:8080/chargers/SIM-1 -d '{"name":"Sim 1"}'   # claim it
curl -s localhost:8080/chargers | jq
curl -s -X POST localhost:8080/chargers/SIM-1/connectors/1/start -d '{"id_tag":"LABB"}'
curl -s -X PUT  localhost:8080/chargers/SIM-1/connectors/1/limit -d '{"amps":16,"phases":1,"ttl_s":300,"reason":"demo"}'
curl -s localhost:8080/events?since=0 | jq '.events[] | [.seq,.event,.connector_id,.transaction_id]'
curl -s -X POST localhost:8080/chargers/SIM-1/connectors/1/stop
```

`http://127.0.0.1:8080/` serves a small status page (chargers, currents,
verdicts, event tail, start/stop/limit buttons) for debugging. Copy
`.env.example` to `.env` for configuration.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `postgresql:///cpms` | psycopg conninfo; schema `ocpp` is created/migrated at startup |
| `OCPP_HOST` / `OCPP_PORTS` | `0.0.0.0` / `9000` | websocket listeners, comma-separated ports (Auras 9000 via tunnel, Dawn 8011 via 4G in the lab) |
| `REST_HOST` / `REST_PORT` | `127.0.0.1` / `8080` | REST API + event log + status page |
| `OCPP_REST_API_KEY` | – | bearer token required on every REST path except `/health` and `/`. Unset ⇒ no auth, warning at startup |
| `OCPP_ADMISSION` | `open` | `open`: unknown charge points are admitted unclaimed and observed; `closed`: they get 404. See "Admission" below. (`OCPP_ACCEPT_UNKNOWN` `true`/`false` is the deprecated alias) |
| `OCPP_MAX_UNCLAIMED` | `200` | open mode: total unclaimed rows before further unknown boxes get 429 |
| `OCPP_NEW_IDS_PER_IP_PER_HOUR` | `10` | open mode: new ids admitted per remote address per hour (sliding window, in memory) |
| `OCPP_ACCEPT_ALL_TAGS` | `false` | dev: every `Authorize`/`StartTransaction` is `Accepted` |
| `DEFAULT_AMPS` / `DEFAULT_PHASES` | `6` / `3` | limit issued when no desired limit exists |
| `DEFAULT_LIMIT_TTL_S` | `300` | TTL of a `PUT …/limit` without `ttl_s` (`ttl_s: 0` = never expires) |
| `SAFETY_NET` | `on` | `off` ⇒ single-period Relative TxProfiles (v0.1 behaviour) |
| `SAFETY_WINDOW_S` | `600` | first period of the dead-man schedule |
| `SAFETY_FALLBACK_AMPS` / `SAFETY_FALLBACK_PHASES` | `6` / `1` | second period, forever |
| `REFRESH_INTERVAL_S` | `120` | re-issue every active profile this often; must be `< SAFETY_WINDOW_S` |
| `DIVERGENCE_SAMPLES` | `3` | consecutive `under`/`phase_mismatch` samples before the one re-send, and again before `limit_divergence` |
| `HEARTBEAT_INTERVAL_S` | `60` | sent in `BootNotification.conf`; `responsive` = last message younger than 2× this |
| `CALL_TIMEOUT` | `60` | seconds to wait for a box to answer a call |
| `CAPABILITIES_DELAY_S` | `5` | read `GetConfiguration` this long after a connect without `BootNotification` |
| `EXPIRY_CHECK_INTERVAL_S` | `5` | TTL sweep interval |
| `WIRE_LOG_RETENTION_DAYS` | `90` | `ocpp.wire_log` rows older than this are deleted hourly |
| `REMOTE_START_GRACE_S` | `120` | an `id_tag` used in a REST start is auto-accepted this long |
| `LOG_LEVEL` | `INFO` | |

## REST API

All JSON. Errors are `{"error": "..."}`; a CALLERROR from the box is `502` with
the box's error text, a box that does not answer is `504`, a known but
disconnected box is `409`, an unknown id is `404`. `{id}` is the OCPP charge
point id, `{n}` a connector `1..N` (never 0). Optional headers on every
request: `X-Caller` (recorded in `command` events) and `Idempotency-Key`
(accepted and logged, not yet enforced).

| Method | Path | Body / notes |
|---|---|---|
| GET | `/health` | `{ok, version, chargers_connected, db_ok, started_at}` — 503 when the database is unreachable |
| GET | `/chargers` | every row of `ocpp.chargepoints` merged with live state (shape in ARCHITECTURE §4.4). `?claimed=false` lists the boxes that connected on their own and nobody has claimed yet |
| GET | `/chargers/{id}` | one; 404 if unknown. Offline boxes keep `boot`, `remote_address`, `first_seen_at`, `last_seen_at` and the last known `connectors` |
| PUT | `/chargers/{id}` | `{name?, allowed?, auth_key?}` — upsert admission **and claim** (`claimed: true`, always). `auth_key` is scrypt-hashed, never returned (`has_auth_key`); `null` clears it. `allowed:false` closes a live connection. Idempotent |
| DELETE | `/chargers/{id}` | forget the box; a live connection is closed. In `open` mode it is re-admitted unclaimed the next time it connects; in `closed` mode it gets 404 |
| POST | `/chargers/{id}/connectors/{n}/start` | `{id_tag?, amps?, phases?, ttl_s?}` → `RemoteStartTransaction`. `amps` is stored as the desired limit. `id_tag` defaults to `OCPP-REST` and is auto-accepted for `REMOTE_START_GRACE_S` |
| POST | `/chargers/{id}/connectors/{n}/stop` | `RemoteStopTransaction` on the active transaction; 409 if none |
| PUT | `/chargers/{id}/connectors/{n}/limit` | `{amps, phases, ttl_s?, reason?, set_by?}` — `amps` 0 (pause) or 6–32 (float ok), `phases` 1\|3. Applied now if a transaction runs, else at the next start. Idempotent |
| DELETE | `/chargers/{id}/connectors/{n}/limit` | drop the desired limit → default applies (issued immediately if a transaction runs) |
| POST | `/chargers/{id}/connectors/{n}/unlock` | `UnlockConnector` (untested on hardware) |
| POST | `/chargers/{id}/ocpp/{Action}` | raw call, body = kwargs of `ocpp.v16.call.{Action}` in snake_case. The debugging tool from the lab |
| GET | `/transactions/{tx_id}` | record (§4.5); `?chargepoint_id=` disambiguates ids learned from different boxes |
| GET | `/transactions?active=true` | active transactions; without `active` the 200 most recent (`?chargepoint_id=`, `?limit=`) |
| PUT | `/authorizations/{id_tag}` | `{expires_at?, chargepoint_ids?, parent_id_tag?, note?}` — `chargepoint_ids` null = valid everywhere |
| DELETE | `/authorizations/{id_tag}` | revoke |
| GET | `/authorizations` | list |
| GET | `/events?since={seq}&limit={n}` | `seq > since`, ascending, default 500, max 5000; `?chargepoint_id=`, `?event=` filters. Response `{events, latest_seq}` |
| GET | `/events/{seq}` | one event |
| GET | `/wire?chargepoint_id=&since_ts=&limit=` | raw wire log, both directions, for support |

```bash
curl -H "Authorization: Bearer $OCPP_REST_API_KEY" -X PUT localhost:8080/chargers/SIM-AURA-6 \
     -d '{"name":"SBG-6","allowed":true,"auth_key":"AuthorizationKey-from-the-box"}'
curl -X PUT localhost:8080/authorizations/DRPABCDEFGHIJKLMNOPQ \
     -d '{"expires_at":"2026-09-01T12:10:00Z","chargepoint_ids":["SIM-AURA-6"]}'
curl -X POST localhost:8080/chargers/SIM-AURA-6/ocpp/ClearChargingProfile -d '{"id":101}'
curl -X POST localhost:8080/chargers/SIM-AURA-6/ocpp/GetConfiguration -d '{"key":["ChargeProfileMaxStackLevel"]}'
```

### Admission: open, observe, claim

Field experience (2026-09-01): the first worry is always *has my box even
tried to connect?*, and the only thing an installer should need to type is
the right `wss://` address. So by default (`OCPP_ADMISSION=open`) an unknown
charge point is **admitted**, not rejected: it gets a row with
`allowed: true, claimed: false`, its `BootNotification` is `Accepted`, and
every `boot`, `status_change` and `meter_values` event flows. You then see
what the box calls itself and **claim** it:

```bash
curl -s 'localhost:8080/chargers?claimed=false' | jq '.chargers[] | {id, remote_address, first_seen_at, boot, connectors: [.connectors[].status]}'
curl -s -X PUT localhost:8080/chargers/SIM-AURA-6 -d '{"name":"SBG-6"}'       # claim
```

`PUT` is the claim (core is the only caller, so any `PUT` sets
`claimed: true`); `DELETE` forgets the box again. An unclaimed box can talk
but cannot charge for anyone: `Authorize` is still answered from
`ocpp.authorizations` only, and core pushes tokens to claimed boxes. Each
admitted unknown emits `unknown_chargepoint` with `admitted: true`, so a
consumer can raise "new box seen" without polling.

Spam protection, both configurable: at most `OCPP_MAX_UNCLAIMED` (200)
unclaimed rows in total, and at most `OCPP_NEW_IDS_PER_IP_PER_HOUR` (10) new
ids from one remote address per hour. Beyond either the handshake gets HTTP
429 and `unknown_chargepoint {admitted: false, reason: "max_unclaimed" |
"rate_limited"}`; the box retries on its own and gets in once a slot frees
up (claim or delete something). Known ids are never rate limited.

`OCPP_ADMISSION=closed` is the strict list: unknown ids get 404 and
`unknown_chargepoint {admitted: false, reason: "closed"}`. Use it for a
hosted instance where every box is provisioned in advance and an unexpected
id is itself the signal. In both modes `allowed: false` means 404
(`reason: "not_allowed"`) and a live connection is closed.

Per-box Basic Auth (`auth_key`) is opt-in and set at claim time, so "does it
connect at all?" never competes with "is the key right?".

### Authorization

`Authorize` and `StartTransaction` are answered from `ocpp.authorizations`:
`Accepted` if the tag exists, is not expired and the charge point is in its
scope; `Expired` if expired; otherwise `Invalid`. Every decision is an
`authorize` event. Core pushes tokens before it calls `start`; Aura has
`AuthorizeRemoteTxRequests: true`, so a remote start *does* go through this
path. A `StartTransaction` with a rejected tag is still recorded
(`authorized: false`) and still gets a TxProfile — the box stops it itself.

## Event log

`ocpp.events(seq, ts, chargepoint_id, connector_id, transaction_id, event, data)`,
append-only, `seq` strictly increasing. Every `data` field listed is always
present (`null` when unknown).

| event | data |
|---|---|
| `connected` | `{remote_address}` |
| `boot` | `{vendor, model, firmware, serial, meter_type, capabilities}` — also after the capability read on a reconnect without `BootNotification` |
| `disconnected` | `{reason}` |
| `unknown_chargepoint` | `{remote_address, path, admitted, reason}` — a box we had no row for connected. `admitted: true` (open mode, row created unclaimed) or `false` with `reason` ∈ `closed, max_unclaimed, rate_limited, not_allowed, missing_id` |
| `status_change` | `{old_status, new_status, error_code, info, vendor_error_code}` — connector 0 is the box |
| `authorize` | `{id_tag, result, source: "authorize"\|"start_transaction"}` |
| `session_start` | `{id_tag, meter_start_wh, started_at, authorized}` |
| `session_learned` | `{first_seen_meter_wh, first_seen_ts}` — a transaction seen in `MeterValues` without a `StartTransaction` |
| `session_end` | `{id_tag, meter_start_wh, meter_stop_wh, wh_delivered, started_at, stopped_at, reason, inferred}` — `inferred: true` when closed from a connector going `Available` (or a new transaction on the connector); a definitive `session_end` with `inferred: false` may follow if the box's `StopTransaction` arrives later |
| `meter_values` | `{ts, energy_wh, power_w, current: {L1,L2,L3}, voltage: {L1,L2,L3}, temperature_c, raw}` — one per `MeterValues` message; `raw` is the `sampledValue` list exactly as received (units, strings and all) |
| `limit_sent` | `{amps, phases, ttl_s, profile_id, stack_level, box_status, reason, safety_window_s}` — `reason` ∈ `session_start, session_learned, rest, <your reason>, limit_cleared, limit_expired, refresh, divergence_resend` |
| `limit_verification` | `{old_verdict, verdict, detail, issued_amps, issued_phases, measured}` — on every verdict change (`pending` excluded) |
| `limit_expired` | `{had_amps, had_phases, set_by, now_amps, now_phases}` |
| `limit_divergence` | `{issued_amps, issued_phases, measured, verdict, resends}` |
| `command` | `{action, args, result, caller}` — every REST-initiated OCPP call (start/stop/unlock/raw); limits are covered by `limit_sent` |
| `error` | `{where, message}` — failed handshake auth, failed `GetConfiguration`, connector error codes |

Consumers poll `GET /events?since=<cursor>` and are idempotent on `seq`.
`refresh` `limit_sent` events arrive every `REFRESH_INTERVAL_S` per active
session; filter on `reason` if you only want changes.

## What it does on its own

All of this follows from the lab results, not from the spec.

- **Every transaction gets a TxProfile immediately** — at `StartTransaction`
  and again when a transaction is *learned* from `MeterValues`. Without one
  the car sits at 6 A. The profile carries the connector's desired limit or
  `DEFAULT_AMPS`/`DEFAULT_PHASES`. Profile id is `100 + connector` and is
  reused so a new limit replaces instead of stacking; `stackLevel` is the
  box's `ChargeProfileMaxStackLevel`, read at boot.
- **Desired limits expire.** `PUT …/limit` carries `ttl_s` (default 300).
  When it lapses the connector reverts to the default and `limit_expired`
  is emitted. This is how *balancer down ⇒ slow charging* is met.
- **Self-expiring safety net in the box** — see the next section. This is
  how *ocpp-rest down ⇒ slow charging* is met.
- **Persistent transaction ids** in `ocpp.transaction_counter`, never
  reused, bumped by any id a box shows us (`MeterValues`, `StopTransaction`).
- **State is re-learned from traffic.** Running transactions are learned
  from `MeterValues` (`session_learned`); a connector reporting `Available`
  closes what we believed was running (`session_end`, `inferred: true`); a
  `StopTransaction` for a transaction nobody here has seen is recorded with
  an unknown connector. State is keyed on charge point id in Postgres, never
  on the websocket.
- **Verification** on every `MeterValues`: verdicts `ok / over / under /
  phase_mismatch / pending / no_limit`. `under` or `phase_mismatch` for
  `DIVERGENCE_SAMPLES` samples ⇒ the profile is re-sent once; if the verdict
  still does not change ⇒ `limit_divergence`. A lost profile comes back after
  the re-send; a nearly full car does not — that is the separator.
- **Verified pause:** `amps: 0` is issued as `limit: 0`; the verdict is `ok`
  only while current is ≈ 0.
- **Liveness is message age:** `responsive` = last message younger than
  2 × heartbeat interval, regardless of TCP.
- **Reconnects are per connection:** a stale socket's cleanup never removes
  a newer live connection for the same id (a superseded socket is closed).
- **One outstanding OCPP call per charge point**; calls queue.
- **Capabilities are read, not configured:** `GetConfiguration` at boot, and
  5 s after a connect without `BootNotification` (Dawn reconnects that way).
- **Raw wire log** of every message, both directions, in `ocpp.wire_log`.

## The safety net (dead-man schedule) — unverified on hardware

`TxDefaultProfile` is a no-op on our boxes, so the only protection the
hardware offers against a dead ocpp-rest is that a profile *survives* us and
that the box *ticks a multi-period schedule by itself* (both verified).
With `SAFETY_NET=on` every issued TxProfile is therefore:

```json
"chargingProfileKind": "Absolute", "chargingSchedule": {
  "startSchedule": "<now>", "chargingRateUnit": "A",
  "chargingSchedulePeriod": [
    {"startPeriod": 0,   "limit": 16, "numberPhases": 3},
    {"startPeriod": 600, "limit": 6,  "numberPhases": 1}]}
```

ocpp-rest re-issues every active profile every `REFRESH_INTERVAL_S` (120 s),
restarting the window, so the fallback never triggers while it is alive. If
ocpp-rest dies, every car drops to 6 A single-phase within ten minutes with
nobody alive to order it. The refresh deliberately skips boxes that are not
`responsive` (a call to a box that lost its 4G link only times out), so a box
that is unreachable for longer than the window falls back too — the balancer
should count an unresponsive box at its issued limit only until then. `Absolute` with `startSchedule = now` is required:
a `Relative` schedule would count from the *transaction* start, not from the
last refresh.

**What has been verified:** a single-period `Relative` TxProfile controls
current and phases on Aura and Dawn, survives server death, and the same
profile id replaces. **What has not:** that the boxes honour a two-period
`Absolute` TxProfile on a running transaction, how they treat `startSchedule`
against their own clock, and that re-issuing the same id every two minutes
is harmless over hours (`MaxChargingProfilesInstalled` is 24 on Aura; the id is
reused, but this is exactly the kind of thing a box misreports). The simulator
implements the intended semantics, so the tests prove the gateway's side
only. **Verify on one box before relying on it** (underlag §7.1 is the lab
plan); until then, `SAFETY_NET=off` gives the v0.1 profiles that are known
to work, and the balancer's TTL is the only automatic fallback.

## Database

Schema `ocpp`, migrated from `ocpp_rest/migrations/*.sql` at startup,
versions recorded in `ocpp.schema_version`. Tables:

`chargepoints` (admission, claim, last boot/capabilities, first/last seen,
remote address), `connectors` (last `StatusNotification` per connector, so an
offline box still lists them), `transaction_counter`, `transactions`,
`desired_limits`, `issued_limits`, `authorizations`, `events`, `wire_log`. `ocpp.transactions` and `ocpp.events` are documented cross-service
reads; everything else is internal.

```sql
select id, remote_address, first_seen_at, boot->>'charge_point_model' from ocpp.chargepoints where not claimed;
select seq, ts, chargepoint_id, connector_id, transaction_id, event,
       data - 'raw' from ocpp.events order by seq desc limit 20;
select * from ocpp.transactions where stopped_at is null;
select ts, direction, left(message, 120) from ocpp.wire_log
 where chargepoint_id = 'SIM-AURA-6' order by id desc limit 50;
```

## Deployment

TLS is terminated by a reverse proxy; ocpp-rest speaks plain `ws://` and
`http://` behind it. The boxes are configured with the endpoint **without**
the charge point id (`wss://ocpp.example.com/OCPP16`); they append it.

Apache (`proxy_wstunnel` loaded, as on storboxen):

```apache
<VirtualHost *:443>
    ServerName ocpp.example.com
    SSLEngine on
    SSLCertificateFile    /etc/letsencrypt/live/ocpp.example.com/fullchain.pem
    SSLCertificateKeyFile /etc/letsencrypt/live/ocpp.example.com/privkey.pem
    ProxyPreserveHost On
    ProxyPass        /OCPP16 ws://127.0.0.1:9000/OCPP16
    ProxyPassReverse /OCPP16 ws://127.0.0.1:9000/OCPP16
    ProxyTimeout 3600
    # REST only for your own network / VPN:
    <Location /api/>
        Require ip 10.10.10.0/24
        ProxyPass        http://127.0.0.1:8080/
        ProxyPassReverse http://127.0.0.1:8080/
    </Location>
</VirtualHost>
```

Caddy:

```
ocpp.example.com {
    handle /OCPP16* {
        reverse_proxy 127.0.0.1:9000
    }
    handle_path /api/* {
        @internal remote_ip 10.10.10.0/24
        reverse_proxy @internal 127.0.0.1:8080
    }
}
```

Set `OCPP_REST_API_KEY` and, when you claim a charge point, an `auth_key`
(`PUT /chargers/{id}`) equal to the `AuthorizationKey` configured in the box
(OCPP security profile 1: Basic Auth over TLS). A box without `auth_key` is
admitted on its id alone (profile 0) — fine while commissioning, not
afterwards. A public endpoint runs `open` by default; the two limits keep
strangers to a bounded list of unclaimed rows, and `OCPP_ADMISSION=closed` is
there if you want none at all.
Systemd or pm2 (`ecosystem.config.js`) keeps it running; the process is
stateless apart from Postgres. Every restart costs the Auras ~3 minutes of
reconnect backoff, so deploy rarely.

## What the hardware taught us (carried over from v0.1)

- **The only lever is a `TxProfile` with the running `transactionId`.**
  `TxDefaultProfile`, `AssignedCurrent`, `AssignedPhase` are accepted, stored,
  and ignored. Without a profile both boxes hold the car at the pilot
  minimum (Aura 6 A, Dawn 5 A).
- **`stackLevel` must be the box's max** (Aura 7, Dawn 32). The lab left
  profiles at stackLevel 4 on Dawn's transaction; ours at 2 was `Accepted`
  and silently shadowed. The verification loop caught it (`phase_mismatch`);
  at 32 the phase switch took in under 90 s.
- **The same profile id can be replaced** — verified 16 → 10 A on Aura and
  1-phase → 3-phase on Dawn.
- **`numberPhases` switches phases mid-session** on both; the contactor
  change takes 20–40 s. A 1-phase session runs on the box's L1, and the box's
  L1 is not the station's L1 (phase rotation is site data, owned by core).
- **Profiles survive the server dying and die with their transaction.**
- **`GetCompositeSchedule` → `NotSupported`**; the gateway must keep its own
  books and verify them against `MeterValues`.
- **Aura reconnects with ~3 min backoff, Dawn in 35 s; Dawn sends no
  `BootNotification` on reconnect.** Neither summarises anything: running
  transactions must be learned from `MeterValues`.
- **A 4G box looks connected for a quarter of an hour after it died.** Dawn
  came back from a new IP while the old socket was open; the old one reported
  its close eight minutes later.
- **`GetConfigurationMaxKeys` is 3 on Aura, 128 on Dawn.** Asking for *all*
  keys works on both. Capabilities differ on every key we care about, so they
  are read at boot, never configured per model.
- **`RemoteStopTransaction` works, `RemoteStartTransaction` works without
  RFID, connector 0 is the box** — three community-reported quirks that do not
  apply to fw 155.
- **Asked 16 A, the Tesla took 14.9 A on three phases and the Leaf 15.97 A on
  one.** The limit is a ceiling, not a forecast.

## Testing

```bash
uv run pytest            # ~1 min; needs postgresql:///cpms_test, nothing else
```

The suite drops and recreates the `ocpp` schema in `cpms_test`, starts the
gateway in-process on random ports, and drives it with `tools/simbox.py` over
real websockets and HTTP. It covers remote start with automatic TxProfile,
limit changes and pause, TTL expiry, learned transactions and id persistence,
the safety-net fallback (simulator drops to the second period when nobody
refreshes) and the refresh loop keeping it open, Basic Auth accept/reject,
open admission (observe, claim, delete, the two spam limits, offline snapshot
with connectors) and closed-mode rejection, authorization Accepted/Invalid/Expired/scope,
call serialisation, silent-link liveness and superseding connections,
reconnect without `BootNotification`, divergence re-send and event, event
paging and the wire log.

`tests/test_replay.py` feeds recorded traffic from `tests/fixtures/` through
the message router with a fake connection: the 2026-08-26 wire log (fake boxes
quoting stale transaction ids after three server restarts) and csms.py state
snapshots carrying the real Aura's and Dawn's `sampledValue` lists verbatim
(Dawn's learned transaction at the 5 A pilot minimum, the Leaf's `under` →
re-send → `ok` recovery, Dawn's single-phase switch on L1).

### The simulator

`tools/simbox.py` is an importable, N-connector ChargeAmps-like box with all
the quirks above plus a control API (`SIMBOX_CTL_PORT`, default 9100):
`POST /plug {connector, id_tag?}`, `POST /unplug`, `POST /car {connector,
max_amps, phases, full_after_wh}`, `POST /drop-link {mode: silent|close}`,
`POST /restore-link`, `GET /state`. Env: `SIMBOX_CONNECTORS`,
`SIMBOX_AUTH_KEY`, `SIMBOX_SKIP_BOOT_ON_RECONNECT`, `SIMBOX_RESUME_TX`,
`SIMBOX_METER_INTERVAL`, `SIMBOX_MAX_PROFILES`, `SIMBOX_MAX_STACK_LEVEL`.
Its `MaxChargingProfilesInstalled` behaviour (Rejected beyond the limit) is an
assumption; the real boxes have not been driven to 24.

## Testing against hardware

Coordinate first — others lab live against the boxes. Then, on the machine
the boxes can reach (storboxen: Auras via the WireGuard tunnel, Dawn from the
internet through the port forward):

```bash
cd ocpp-rest && uv sync
DATABASE_URL=postgresql:///cpms OCPP_PORTS=9000,8011 REST_PORT=8080 \
  OCPP_REST_API_KEY=… SAFETY_NET=off uv run ocpp-rest
```

1. Point the box at `ws://10.10.10.1:9000/OCPP16` (Aura web UI, OCPP tab) or
   `wss://…/OCPP16` behind the proxy. Nothing to type on the server side.
   Then `curl -s 'localhost:8080/chargers?claimed=false' | jq` — the box
   should be there with `remote_address`, `first_seen_at`, `boot` and its
   connectors, or `/events` shows why not (`unknown_chargepoint` with
   `admitted: false` and a `reason`). Check `capabilities` and `responsive`.
2. Claim it: `PUT /chargers/SIM-AURA-6 {"name":"SBG-6"}` (add `auth_key`
   once the box has an `AuthorizationKey` and talks `wss://`).
3. Push a tag: `PUT /authorizations/LABB {}`. Start: `POST …/connectors/1/start
   {"id_tag":"LABB","amps":16,"phases":3,"ttl_s":0}`. Watch `limit_sent`,
   then `meter_values` and the verdict in `GET /chargers/{id}`.
4. Change the limit and the phases; watch `limit_verification`. Try
   `{"amps":0}` — the pause is untested on hardware (underlag §7.2).
5. Only then `SAFETY_NET=on` with a short window (`SAFETY_WINDOW_S=180
   REFRESH_INTERVAL_S=60`), a running session, and the energy meter as the
   independent witness: stop ocpp-rest and watch whether the car drops to
   6 A / 1-phase after three minutes. That single experiment decides whether
   the safety net is real.

The lab's admin trick still works: `POST /chargers/{id}/ocpp/{Action}` sends
any call, and `ClearChargingProfile {"id": N}` is the (destructive) probe for
whether a profile exists.

## Files

```
ocpp_rest/
  main.py         entrypoint, logging, signals
  app.py          Service: DB + REST + one websocket listener per port; admission on the handshake
  chargepoint.py  OCPP handlers; learns from traffic
  gateway.py      commands, TxProfile building, limits/TTL, verification, background loops, snapshots
  store.py        all SQL
  db.py           psycopg pool, migration runner
  events.py       event catalogue and emitter
  verify.py       MeterValues parsing and verdicts
  auth.py         scrypt hashing, Basic/Bearer parsing
  rest.py         aiohttp routes
  config.py       Settings from env
  migrations/     0001_initial.sql, 0002_open_admission.sql
tools/simbox.py   simulated charge point (importable)
web/index.html    status page
tests/            unit, end-to-end, replay (+ fixtures/)
```

## Status

v0.2 (2026-09-01): implements ARCHITECTURE §4 in full against the simulator
and the recorded traffic, including the open-admission rewrite of §4.2
(observe, then claim). Not yet run against hardware: the safety net (above),
verified pause, Basic Auth with a real `AuthorizationKey`, `UnlockConnector`,
and long sessions. Known limits: `Idempotency-Key` is logged, not enforced;
`GET /transactions/{id}` can be ambiguous for ids learned from two different
boxes (use `?chargepoint_id=`); the wire log costs one insert per message.

License: not chosen yet. It is to be more permissive than LeanCPMS's
AGPL (decided 2026-10-07). The repository stays private until the gateway
runs unattended on real hardware.
