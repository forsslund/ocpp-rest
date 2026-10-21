# ocpp-rest

OCPP 1.6J ⇄ REST gateway with an append-only event log. One process,
asyncio, no framework beyond aiohttp, no ORM, no database server: state is
one SQLite file, the raw wire log is files. Everything it knows is
inspectable with `curl`, `sqlite3` and `jq`.

```
charge point ──ws://host:9000/OCPP16/<id>──▶ [ocpp-rest] ──http://127.0.0.1:8080──▶ balancer / core / curl
                                              │      │
                               ocpp-rest.sqlite3    wire/<id>/<date>.jsonl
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
admission, authorization, TTLs and the safety net; v0.3 moves storage to
SQLite and adds `--sim` mode, and has run on an Aura at a public station
since 2026-10-20. See "Status" at the end.

## Features

*(verified on hardware)* marks what has run on a real ChargeAmps box (Aura
fw 155 or Dawn fw 1.7.5; `LOGBOOK.md`, "What the hardware taught us"). The
rest is covered by the test suite against the simulator.

**Charging control**

- Remote start and stop over REST *(verified on hardware)*.
- Current and phase limits per connector, sent as a TxProfile on the
  running transaction, with 1 ⇄ 3 phase switching *(verified on hardware)*.
- Pause at 0 A and resume *(verified on hardware)*.
- Every transaction gets a profile at once; limits carry a TTL and fall back
  to a safe default when it lapses, so a dead balancer means slow charging.
- A profile is sent only when it changes; after a changed limit the gateway
  asks the box for a fresh meter reading (`TriggerMessage`).
- Each limit is checked against `MeterValues`; a profile that did not take
  is re-sent once, then reported as `limit_divergence`.
- Running transactions are re-learned from `MeterValues` after a restart or
  a reconnect without `BootNotification`.
- Tag authorization from a list kept over REST, with expiry and per-box scope.

**Observability**

- Append-only event log with a gap-free sequence number, read with
  `GET /events?since=`.
- Raw wire log of every OCPP message, both directions, as daily JSONL files.
- State in one SQLite file, no database server; a small status page at `/`.
- Raw OCPP calls to any box over REST, for debugging.

**Security**

- Charge points authenticate with HTTP Basic Auth over TLS behind a reverse
  proxy: OCPP 1.6 security profile 2 *(verified on hardware)*.
- Keys are generated here and given over OCPP (`ChangeConfiguration
  AuthorizationKey`); nobody sees one, only its scrypt hash is stored *(verified on hardware)*.
- Rotation in one call, `POST /chargers/{id}/auth/rotate` (`cpms chargepoints
  rekey` in LeanCPMS) *(verified on hardware)*.
- The key never appears in the event log, the wire log or the process logs.
- The REST API requires a bearer key when `OCPP_REST_API_KEY` is set.
- A plain HTTP request gets 426 before admission and leaves no row and no event.
- Limits on unclaimed boxes and on new ids per remote address per hour.
- Closed admission with a time-limited open window for commissioning
  (`POST /admission/open`), in memory, closed by itself.
- An alarm when two parties use one charge point id and keep superseding
  each other (`superseded`, `suspicious`).
- Safety net: every profile is a dead-man schedule, so a box drops to 6 A on
  one phase by itself if the gateway goes away *(verified on hardware)*.

**Development**

- `--sim` mode: simulated ChargeAmps-like boxes inside the gateway, driven
  over REST.
- A test suite that needs nothing but `uv`, with replays of recorded traffic.

## Run

Requires Python ≥ 3.12 and [`uv`](https://docs.astral.sh/uv/), nothing else.
The SQLite file (`DATABASE_PATH`, default `./ocpp-rest.sqlite3`) and the wire
log directory (`WIRE_LOG_DIR`, default `./wire`) are created and migrated at
startup.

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

To develop a consumer without any box or simulator of your own, run the
gateway in sim mode (see "Sim mode" below):

```bash
uv run ocpp-rest --sim examples/sim.yaml
curl -s -X POST localhost:8080/sim/SIM-AURA-1/connectors/1/plug -d '{"max_amps":16,"phases":3}'
```

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_PATH` | `./ocpp-rest.sqlite3` | the SQLite file (WAL mode); created and migrated at startup. `DATABASE_URL` from v0.2 is ignored with a warning |
| `WIRE_LOG_DIR` | `./wire` | raw OCPP traffic, `<dir>/<chargepoint>/<YYYY-MM-DD>.jsonl` (UTC date) |
| `OCPP_REST_SIM` | – | path to a scenario file; same as `--sim` (see "Sim mode") |
| `OCPP_HOST` / `OCPP_PORTS` | `0.0.0.0` / `9000` | websocket listeners, comma-separated ports (Auras 9000 via tunnel, Dawn 8011 via 4G in the lab) |
| `REST_HOST` / `REST_PORT` | `127.0.0.1` / `8080` | REST API + event log + status page |
| `OCPP_REST_API_KEY` | – | bearer token required on every REST path except `/health` and `/`. Unset ⇒ no auth, warning at startup |
| `OCPP_ADMISSION` | `open` | `open`: unknown charge points are admitted unclaimed and observed; `closed`: only claimed boxes are admitted; unknown ids and unclaimed rows get 404, except while an admission window is open (`POST /admission/open`). See "Admission" below. (`OCPP_ACCEPT_UNKNOWN` `true`/`false` is the deprecated alias) |
| `OCPP_ADMISSION_WINDOW_MAX_S` | `3600` | closed mode: the longest admission window `POST /admission/open` accepts |
| `OCPP_MAX_UNCLAIMED` | `200` | open mode: total unclaimed rows before further unknown boxes get 429 |
| `OCPP_NEW_IDS_PER_IP_PER_HOUR` | `10` | open mode: new ids admitted per remote address per hour (sliding window, in memory) |
| `TRUSTED_PROXIES` | – | comma-separated addresses of reverse proxies (e.g. Apache terminating `wss://`) whose `X-Forwarded-For` gives the box's real address; without it every box behind the proxy shares the proxy's address and its per-address limit, and the supersede alarm cannot tell two parties apart. An `X-Forwarded-For` from an address not listed is ignored with a warning (once per address) |
| `SUPERSEDE_WINDOW_S` | `3600` | how far back the supersede alarm looks (see "Two parties with one id") |
| `SUPERSEDE_ALARM_RETURNS` | `2` | returns within `SUPERSEDE_WINDOW_S` that make a `superseded` event `suspicious` |
| `OCPP_ACCEPT_ALL_TAGS` | `false` | dev: every `Authorize`/`StartTransaction` is `Accepted` |
| `DEFAULT_AMPS` / `DEFAULT_PHASES` | `6` / `3` | limit issued when no desired limit exists |
| `DEFAULT_LIMIT_TTL_S` | `300` | TTL of a `PUT …/limit` without `ttl_s` (`ttl_s: 0` = never expires) |
| `SAFETY_NET` | `on` | `off` ⇒ single-period Relative TxProfiles (v0.1 behaviour) |
| `SAFETY_WINDOW_S` | `900` | first period of the dead-man schedule |
| `SAFETY_FALLBACK_AMPS` / `SAFETY_FALLBACK_PHASES` | `6` / `1` | second period, forever |
| `REFRESH_INTERVAL_S` | `600` | re-issue an active profile when it is this old; must be `< SAFETY_WINDOW_S` (checked every quarter of it) |
| `METER_TRIGGER_DELAY_S` | `20` | after a changed limit is `Accepted` on a running transaction, send `TriggerMessage(MeterValues)` for that connector this many seconds later (the car has ramped by then); `0` = never. Only to boxes whose `SupportedFeatureProfiles` include `RemoteTrigger`; a refresh of an unchanged, already `Accepted` limit never triggers |
| `DIVERGENCE_SAMPLES` | `3` | consecutive `under`/`phase_mismatch` samples before the one re-send, and again before `limit_divergence` |
| `HEARTBEAT_INTERVAL_S` | `60` | sent in `BootNotification.conf`; `responsive` = last message younger than 2× this |
| `CALL_TIMEOUT` | `60` | seconds to wait for a box to answer a call |
| `CAPABILITIES_DELAY_S` | `5` | read `GetConfiguration` this long after a connect without `BootNotification` |
| `EXPIRY_CHECK_INTERVAL_S` | `5` | TTL sweep interval |
| `WIRE_LOG_RETENTION_DAYS` | `90` | wire log day files older than this are deleted hourly |
| `REMOTE_START_GRACE_S` | `120` | an `id_tag` used in a REST start is auto-accepted this long |
| `AUTH_KEY_CLOSE_AFTER_S` | `30` | after `auth/rotate`, a box still on its old connection this long is disconnected so it reconnects with the new key |
| `AUTH_KEY_CONFIRM_S` | `600` | how long a new key may stay pending before the gateway settles it: dropped if the box is connected without it (`unused`), every key dropped if the box has been refused this long (`released`) |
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
| GET | `/admission` | `{default, effective, window, window_max_s}` — `default` is `OCPP_ADMISSION`; `effective` is `open` in open mode or while a window is open, else `closed`; `window` is `null` or `{opened_at, until, for_s, remaining_s, caller, admitted}` (`admitted`: ids let in during it). See "Admission window" |
| POST | `/admission/open` | `{for_s}` (required, seconds, `0 < for_s ≤ OCPP_ADMISSION_WINDOW_MAX_S`, else 400) — admit unknown ids as in open mode until then. Opening an open window moves its end (either way) and keeps its `admitted`. 409 in open mode. → same shape as `GET` |
| POST | `/admission/close` | close the window now; idempotent (no window, no event). → same shape as `GET`, plus `closed`: the window this call closed (`{opened_at, until, for_s, admitted}`) or `null` |
| GET | `/chargers` | every row of `ocpp.chargepoints` merged with live state (shape in ARCHITECTURE §4.4). `?claimed=false` lists the boxes that connected on their own and nobody has claimed yet |
| GET | `/chargers/{id}` | one; 404 if unknown. Offline boxes keep `boot`, `remote_address`, `first_seen_at`, `last_seen_at` and the last known `connectors`. Key fields as in `auth/rotate`: `auth_key_status` is `none`, `pending` or `active` |
| PUT | `/chargers/{id}` | `{name?, allowed?, auth_key?}` — upsert admission **and claim** (`claimed: true`, always). `auth_key` is scrypt-hashed, never returned (`has_auth_key`); `null` clears it and a pending key (always allowed); a key while one is pending is 409. `allowed:false` closes a live connection. Idempotent |
| POST | `/chargers/{id}/auth/rotate` | give the connected box a new key over OCPP (see *Keys over OCPP*). → `{box_status, has_auth_key, auth_key_status, auth_key_pending_since}`; 409 if not connected or a key is already pending. The key is never returned |
| DELETE | `/chargers/{id}` | forget the box; a live connection is closed. In `open` mode it is re-admitted unclaimed the next time it connects; in `closed` mode it gets 404 |
| POST | `/chargers/{id}/connectors/{n}/start` | `{id_tag?, amps?, phases?, ttl_s?}` → `RemoteStartTransaction`. `amps` is stored as the desired limit. `id_tag` defaults to `OCPP-REST` and is auto-accepted for `REMOTE_START_GRACE_S` |
| POST | `/chargers/{id}/connectors/{n}/stop` | `RemoteStopTransaction` on the active transaction; 409 if none |
| PUT | `/chargers/{id}/connectors/{n}/limit` | `{amps, phases, ttl_s?, reason?, set_by?}` — `amps` 0 (pause) or 6–32 (float ok), `phases` 1\|3. Applied now if a transaction runs, else at the next start. Idempotent: the same amps/phases as already issued renews the TTL without re-sending the profile (`note` says so) |
| DELETE | `/chargers/{id}/connectors/{n}/limit` | drop the desired limit → default applies (issued immediately if a transaction runs) |
| POST | `/chargers/{id}/connectors/{n}/unlock` | `UnlockConnector` (untested on hardware) |
| POST | `/chargers/{id}/ocpp/{Action}` | raw call, body = kwargs of `ocpp.v16.call.{Action}` in snake_case. The debugging tool from the lab. `ChangeConfiguration` of `AuthorizationKey` is refused (400): it goes through `auth/rotate` |
| GET | `/transactions/{tx_id}` | record (§4.5); `?chargepoint_id=` disambiguates ids learned from different boxes |
| GET | `/transactions?active=true` | active transactions; without `active` the 200 most recent (`?chargepoint_id=`, `?limit=`) |
| PUT | `/authorizations/{id_tag}` | `{expires_at?, chargepoint_ids?, parent_id_tag?, note?}` — `chargepoint_ids` null = valid everywhere |
| DELETE | `/authorizations/{id_tag}` | revoke |
| GET | `/authorizations` | list |
| GET | `/events?since={seq}&limit={n}` | `seq > since`, ascending, default 500, max 5000; `?chargepoint_id=`, `?event=` filters. Response `{events, latest_seq}` |
| GET | `/events/{seq}` | one event |
| GET | `/wire?chargepoint_id=&since_ts=&limit=` | raw wire log, both directions, for support: `{wire: [{ts, chargepoint_id, direction, message}]}`, oldest first, read from the files |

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

`OCPP_ADMISSION=closed` is the strict list: only **claimed** boxes are
admitted. Unknown ids get 404 and `unknown_chargepoint {admitted: false,
reason: "closed"}`; a row that exists but was never claimed (created by a
stranger while the gateway ran `open`, or let in by an earlier window)
gets 404 and `reason: "unclaimed"`. Use it for a hosted instance where
every box is provisioned in advance and an unexpected id is itself the
signal. In both modes `allowed: false` means 404
(`reason: "not_allowed"`) and a live connection is closed.

A plain HTTP request (no `Upgrade: websocket`) gets 426 before admission and leaves no row and no event: on a public host, scanners probe every path within minutes of a certificate appearing.

### Admission window

On a public endpoint, `open` lets anyone who can guess or read a serial
number create a row, and bots do. `closed` stops that, but then commissioning
a new box needs its id typed in somewhere first. The window gives both:
run `closed`, and while a box is being installed open admission for a
bounded time:

```bash
curl -s -X POST localhost:8080/admission/open -d '{"for_s": 900}' | jq   # 15 minutes
curl -s localhost:8080/admission | jq '.window'                          # who got in so far
curl -s -X POST localhost:8080/admission/close                           # done early
```

- While the window is open, unknown ids are admitted **exactly as in `open`
  mode**, spam limits included (`OCPP_MAX_UNCLAIMED`,
  `OCPP_NEW_IDS_PER_IP_PER_HOUR`); `unknown_chargepoint` says
  `admitted: true, reason: "window"`. Existing unclaimed rows are admitted
  too while it is open (no event; they are listed in `admitted`). Claimed,
  `allowed` boxes are admitted as always, window or not.
- It closes by itself at `until` (`admission {change: "expired"}`), or on
  `POST /admission/close` (`change: "closed"`). Both events carry the ids
  admitted during the window. `for_s` is capped by
  `OCPP_ADMISSION_WINDOW_MAX_S` (an hour by default); open it again for more.
- A box admitted during the window keeps its row (`claimed: false`). When
  the window closes or expires, a connection it already has is **left
  alone** (no disconnect: a box being commissioned should not drop
  mid-session because the clock ran out); its next handshake is refused
  with `reason: "unclaimed"` unless it has been claimed (`PUT`) or a window
  is open again. `DELETE` forgets it.
- **The window lives in memory.** A restart closes it; that is
  deliberate (a forgotten window does not survive a deploy). On the next
  start the gateway emits `admission {change: "lost"}` if the last
  `admission` event was an `opened`, so a consumer following the events is
  never left believing a window is open. `GET /admission` is the truth.
- In `open` mode a window changes nothing; `POST /admission/open` is 409.

### Two parties with one id

A new connection for an id **supersedes** the live one, and the old socket
is closed: real boxes come back over a fresh socket while the old one is
half-open (Dawn returned from a new 4G address while its dead socket stayed
open for eight minutes). That stays. But it also means anyone presenting a
box's id takes the box's place, and the box takes it back on its next
reconnect: two parties kicking each other out.

Every supersede emits `superseded` with the old and new remote addresses
(behind a proxy only if it is in `TRUSTED_PROXIES`; otherwise both are the
proxy's address), how long the old connection had been silent, the box's
`auth_key_status`, whether the new connection presented a valid key
(`has_auth_key`), and two counts over the last `SUPERSEDE_WINDOW_S` (an
hour): `recent`, the supersedes of this id, and `returns`, strict
ping-pong: supersedes whose new address is the one the *previous*
supersede pushed out (A→B, then B→A). Supersedes within one address (A→A)
are skipped when finding the previous one. `suspicious` is
`returns ≥ SUPERSEDE_ALARM_RETURNS` (2), and is logged as a warning.

Why these numbers: a 4G box whose address changes makes A→B, later B→C —
no returns, and neither does one rotating through addresses and coming
back to an old one (A→B, B→C, C→A, A→B). A half-open socket makes A→A — no
return. A carrier that hands the previous address straight back once makes
one return, below the threshold. Two parties make one return per round:
R→X, X→R (1), R→X (2) alarms on the third supersede; an impostor that
changes address every time (R→X1, X1→R, R→X2, X2→R) alarms on the fourth.
Aura reconnects within about three minutes, so an impostor that keeps
trying is flagged within minutes; one that tries every twenty minutes
still within the hour. The history is in memory and per id; a restart
forgets it.

Limits: an impostor that strikes less often than once per
`SUPERSEDE_WINDOW_S` never makes two returns inside the window and never
alarms; each strike still shows as a `superseded` event (and in LeanCPMS
as a superseded connection for a day).

A box with an active key (Basic Auth) is already protected: a party without
the key gets 401 and never supersedes it. The alarm fires regardless of
`auth_key_status`, because a ping-pong with the key means the key has
leaked (or two boxes were given the same id). Two parties behind one
address (or behind a proxy missing from `TRUSTED_PROXIES`) look like
half-open sockets and are not flagged; the `superseded` events still show.

Per-box Basic Auth is opt-in and comes after the claim, so "does it connect
at all?" never competes with "is the key right?". Either set a key the box
already has (`PUT {auth_key}`), or let the gateway give it one:

### Keys over OCPP

`POST /chargers/{id}/auth/rotate` generates a key (20 ASCII letters and
digits), stores its hash as *pending* and sends the box
`ChangeConfiguration(AuthorizationKey, hex(key))`, the encoding Aura takes
(see the hardware notes). Nobody types or sees the key: it exists in the
gateway's memory and in the box, and only its scrypt hash is stored. The
event log and the wire files show `"<redacted>"` instead of the value; the
raw endpoint refuses to set `AuthorizationKey`, since a key set behind the
gateway's back locks out a box that has one. One key is pending at a time.

- `Rejected` or `NotSupported`: the pending key is dropped and nothing
  changes (`auth_key {change: "rejected"}`).
- Anything else (`Accepted`, `RebootRequired`, a timeout, a malformed
  answer): the box may hold the key, so it stays pending
  (`change: "pending"`, `box_status` says what the box answered).
  Admission accepts it besides the old key (or, with no old key, any
  handshake). Aura closes the socket and reconnects with the key at once;
  a box still on the old connection after `AUTH_KEY_CLOSE_AFTER_S` is
  disconnected, so its next handshake shows which key it has. Not after
  `RebootRequired`: that box uses the key after a reboot
  (`POST …/ocpp/Reset`), and the key stays pending until then. The first
  handshake with the new key makes it *the* key (`change: "active"`),
  required from then on.
- Still pending after `AUTH_KEY_CONFIRM_S`, and the box has connected since
  the key was given, without it: it did not take it. The key is dropped
  and the old requirement stays (`change: "unused"`).
- Still pending, and the box has been refused again and again for
  `AUTH_KEY_CONFIRM_S` (at least three times, the last within half of
  it): it may have stored the key wrongly and be locked out, so every key
  is dropped and it is admitted on its id alone (`change: "released"`). Fail open and say so, rather than a dark station.
  Until it gets a key again, anyone presenting its id is admitted — and a
  newer connection supersedes the box's own — so look at it, then rotate.
- A box that is simply away keeps the key pending until it is back: it may
  well hold it, and dropping the old key would let anyone with its id in.
  A stray wrong handshake does not start the clock; someone who knows the
  id and keeps knocking for ten minutes while the box is away with a key
  pending does — narrow, and the `released` event says it happened.
- `PUT {auth_key: null}` drops every key, pending or not, at any time: the
  manual way out.

Known limits (unchanged by design so far; the project lead decides):

- While a box's *first* key is pending (it had no key before), the gateway
  still admits a handshake without a key, since the box may not have taken
  the key. Anyone presenting the box's id in that time gets in, and if they
  are the one connected when the gateway settles the key, it is dropped as
  `unused`: the box stays without a key until it is rotated again.
- While a rotation is pending and the box is away, someone who presents the
  box's id with wrong keys again and again for `AUTH_KEY_CONFIRM_S` makes
  the gateway release every key (`released`, fail-open), after which the id
  alone is enough.
- Closed admission does not help against either: the box's id is known
  (claimed), and the attacker only needs its serial number.

### Authorization

`Authorize` and `StartTransaction` are answered from `ocpp.authorizations`:
`Accepted` if the tag exists, is not expired and the charge point is in its
scope; `Expired` if expired; otherwise `Invalid`. Every decision is an
`authorize` event. Core pushes tokens before it calls `start`; Aura has
`AuthorizeRemoteTxRequests: true`, so a remote start *does* go through this
path. A `StartTransaction` with a rejected tag is still recorded
(`authorized: false`) and still gets a TxProfile — the box stops it itself.

## Event log

`events(seq, ts, chargepoint_id, connector_id, transaction_id, event, data)`,
append-only, `seq` strictly increasing and gap-free (one writer). Every `data` field listed is always
present (`null` when unknown).

| event | data |
|---|---|
| `connected` | `{remote_address}` |
| `boot` | `{vendor, model, firmware, serial, meter_type, capabilities}` — also after the capability read on a reconnect without `BootNotification` |
| `disconnected` | `{reason}` |
| `unknown_chargepoint` | `{remote_address, path, admitted, reason}` — a box we had no row for connected. `admitted: true` (row created unclaimed; `reason` is `null` in open mode, `"window"` during an admission window) or `false` with `reason` ∈ `closed` (unknown id, closed mode), `unclaimed` (a row that was never claimed, closed mode without a window), `max_unclaimed, rate_limited, not_allowed, missing_id` |
| `superseded` | `{old_remote_address, new_remote_address, old_connected_at, old_silence_s, auth_key_status, has_auth_key, recent, returns, suspicious}` — a new connection for this id replaced a live one, which is closed (no `disconnected` follows for it); `connected` follows. `recent`: supersedes of this id within `SUPERSEDE_WINDOW_S`, this one included; `returns`: those whose new address is the one the previous supersede pushed out (strict ping-pong); `suspicious`: `returns ≥ SUPERSEDE_ALARM_RETURNS`, two parties using one id. `auth_key_status` (`none`, `pending`, `active`) is the box's at that moment; `has_auth_key` is true when the new connection presented a valid key (the active one, or a pending one, which it thereby made active). See "Two parties with one id" |
| `admission` | `{change, until, for_s, caller, admitted}` — the admission window, `chargepoint_id` null. `change` ∈ `opened` (also when an open window is moved; `until`, `for_s`, `caller` = `X-Caller`), `closed` (`POST /admission/close`; `caller`), `expired` (it ran out), `lost` (emitted at startup: the gateway stopped while it was open). `admitted`: ids admitted during the window (`closed`, `expired`), else `null` |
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
| `command` | `{action, args, result, caller}` — an `AuthorizationKey` value in `args` is `"<redacted>"`; every REST-initiated OCPP call (start/stop/unlock/raw), and the gateway's own `TriggerMessage` after a limit change (`caller: "ocpp-rest"`, with `connector_id` and `transaction_id`; a rejection or timeout shows in `result` and has no other effect); limits are covered by `limit_sent` |
| `auth_key` | `{change, box_status}` — `change` ∈ `pending` (the box may hold a new key from `auth/rotate`; `box_status` is its answer), `rejected` (it said `Rejected` or `NotSupported`), `active` (it connected with the new key, which is now required), `unused` (it got in without the new key within `AUTH_KEY_CONFIRM_S`; the old requirement stays), `released` (it was refused that long; no key is required any more), `set`, `cleared` (`PUT auth_key`) |
| `error` | `{where, message}` — failed handshake auth, failed `GetConfiguration`, connector error codes |

Consumers poll `GET /events?since=<cursor>` and are idempotent on `seq`.
`refresh` `limit_sent` events arrive about every `REFRESH_INTERVAL_S` per active
session; filter on `reason` if you only want changes. A limit that did not
change is not sent and produces no `limit_sent`.

## Sim mode

`ocpp-rest --sim scenario.yaml` (or `OCPP_REST_SIM=scenario.yaml`) runs the
scenario's simulated boxes inside the gateway process, so a consumer such as
LeanCPMS can be built and run without hardware and without starting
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
never mix with real ones. These driver endpoints exist **only in sim mode**
(404 otherwise) and use the same bearer token:

| Method | Path | Body / notes |
|---|---|---|
| GET | `/sim` | `{boxes: [state]}` — each box's simulator state: `cp_id`, `connected`, `link`, `profiles`, `connectors: {"1": {status, tx_id, plugged, car, energy_wh, session_wh, effective, currents}}`, … |
| GET | `/sim/{id}` | one box's state |
| POST | `/sim/{id}/connectors/{n}/plug` | `{id_tag?, max_amps?, phases?, full_after_wh?}` — a car is plugged in (status `Preparing`). With `id_tag` it is an RFID swipe: `Authorize` + `StartTransaction`; without, start it with `POST /chargers/{id}/connectors/{n}/start`. The car fields set what the car takes (default 32 A, 3 phases); `full_after_wh` ramps the current down after that many Wh. Returns the connector state |
| POST | `/sim/{id}/connectors/{n}/unplug` | the driver leaves: `StopTransaction(EVDisconnected)` if a session runs, then `Available` |
| POST | `/sim/{id}/connectors/{n}/car` | `{max_amps?, phases?, full_after_wh?}` — change the car mid-session (`full_after_wh: 0` = full now, `null` = never) |
| POST | `/sim/{id}/drop-link` | `{mode?}` — `silent` (default): TCP stays open, the box goes mute, as real 4G loss looks; `close`: the socket closes and the box stays away |
| POST | `/sim/{id}/restore-link` | the box talks again (reconnects after `close`) |

This deviates from the wording of architecture §5 ("no websocket
involved"): the websocket is there, but internal to the process. It is the
smallest way to keep sim and hardware behaviour identical.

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
  an unknown connector. State is keyed on charge point id in the database,
  never on the websocket.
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
  a newer live connection for the same id (a superseded socket is closed,
  and `superseded` says so; two parties alternating are flagged
  `suspicious`).
- **One outstanding OCPP call per charge point**; calls queue.
- **Capabilities are read, not configured:** `GetConfiguration` at boot, and
  5 s after a connect without `BootNotification` (Dawn reconnects that way).
- **A profile is sent only when it changes.** Every `SetChargingProfile`
  makes an Aura (fw 155) flap Charging ↔ SuspendedEVSE for ~6 s (lab,
  2026-09-02: ~25 % of the energy lost), so a `PUT …/limit`, `DELETE …/limit`
  or TTL expiry that leaves amps, phases, stack level and safety window as
  issued (and last `Accepted`) sends nothing. The safety-net refresh and the
  divergence re-send are the only re-sends of an unchanged profile.
- **A fresh reading after a limit change.** The car follows a new limit
  within seconds, but a box reports `MeterValues` only every
  `MeterValueSampleInterval` (30 s on Aura). A balancer comparing a site
  meter with the boxes' readings would count our own car's new current as
  somebody else's load for that long (seen live on an Aura, 2026-10-20). So
  `METER_TRIGGER_DELAY_S` (20 s) after a changed, `Accepted` limit the
  gateway sends `TriggerMessage(MeterValues, connectorId)` — only to boxes
  advertising `RemoteTrigger`, once after the last of a burst of changes,
  never for a refresh. The reading arrives as an ordinary `meter_values`
  event. Best effort: a failed trigger is only logged and recorded.
- **Raw wire log** of every message, both directions, in
  `WIRE_LOG_DIR/<chargepoint>/<date>.jsonl`, the replay fixtures' format.

## The safety net (dead-man schedule) — verified on an Aura

Verified 2026-10-20 on an Aura (fw 155) with a 1-phase car at 24 A,
`SAFETY_WINDOW_S=180`: with ocpp-rest stopped, the station meter showed the
car drop to 6 A exactly one window after the last profile (a ~10 s pause for
the phase switch), stay there for six minutes, and keep charging; the box
reconnected by itself when ocpp-rest came back (LOGBOOK).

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

The defaults were 600/120 s until v0.3. Each re-send costs a ~6 s flap on
Aura, so a refresh every two minutes spent ~5 % of the charging time
flapping; 900/600 s re-sends a quarter as often. The price is five more
minutes at the last limit if the gateway dies. The 300 s between refresh
and window cover a refresh that times out (`CALL_TIMEOUT`, 60 s) and its
retry one check (150 s) later. A profile sent recently, for a limit change,
is not refreshed again until it is due. The refresh deliberately skips boxes that are not
`responsive` (a call to a box that lost its 4G link only times out), so a box
that is unreachable for longer than the window falls back too — the balancer
should count an unresponsive box at its issued limit only until then. `Absolute` with `startSchedule = now` is required:
a `Relative` schedule would count from the *transaction* start, not from the
last refresh.

**What has been verified:** a single-period `Relative` TxProfile controls
current and phases on Aura and Dawn, survives server death, and the same
profile id replaces. On an Aura (fw 155, 2026-10-20, above) the box honoured
the two-period `Absolute` TxProfile on a running transaction and fell back
exactly one window after the last refresh, so its clock and `startSchedule`
agreed. **What has not:** the two-period schedule on a Dawn, and that
re-issuing the same id every ten minutes is harmless over hours
(`MaxChargingProfilesInstalled` is 24 on Aura; the id is reused, but this is
exactly the kind of thing a box misreports). `SAFETY_NET=off` gives the v0.1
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

Postgres support was dropped in v0.3 rather than kept optional: one
storage path to test and operate, and ocpp-rest's needs (one process, one
writer, mostly appends) are exactly SQLite's (architecture §4.3). The
v0.2 Postgres schema is not migrated.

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

Set `OCPP_REST_API_KEY`, and give every claimed charge point a key once it
is connected over `wss://` (Basic Auth over TLS, OCPP security profile 2):
`POST /chargers/{id}/auth/rotate`, or `PUT {auth_key}` with the
`AuthorizationKey` configured in the box. A box without a key is admitted on
its id alone (profile 0) — fine while commissioning, not afterwards. Over
plain `ws://` the key would cross the network in the clear. A public endpoint runs `open` by default; the two limits keep
strangers to a bounded list of unclaimed rows, and `OCPP_ADMISSION=closed` is
there if you want none at all. Once every real box is claimed, run `closed`
and open an admission window (`POST /admission/open`) while commissioning
a new one. `closed` refuses the unclaimed rows strangers created while the
gateway ran `open` (`reason: "unclaimed"`), but they still count against
`OCPP_MAX_UNCLAIMED` during a window and would be let in by one, so delete
the ones you do not recognise (`GET /chargers?claimed=false`, `DELETE`)
when you switch. Behind a proxy, set `TRUSTED_PROXIES` to its address: without
it, every box has the proxy's address, the per-address limit counts them as
one, and the supersede alarm is blind.
Systemd or pm2 (`ecosystem.config.js`) keeps it running; the process is
stateless apart from its SQLite file. Every restart costs the Auras ~3 minutes of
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
- **Aura (fw 155) has no clock-aligned meter values.** It accepts
  `ClockAlignedDataInterval=900` but rejects every value of
  `MeterValuesAlignedData` (`Energy.Active.Import.Register`, `.Interval`,
  `Current.Import`; `MeterValuesAlignedDataMaxLength` is 1), and sent nothing
  at the quarter, with or without a running transaction (2026-10-21, Leaf on
  SBG-6: samples at 09:14:49 and 09:15:19, nothing at 09:15:00). Quarter-hour
  energy comes from the 30 s samples. The interval is set back to 0.
- **Aura takes `AuthorizationKey` over OCPP, hex-encoded, and sends the
  decoded bytes as the Basic Auth password** (2026-10-21, SBG-6, fw 155,
  `SecurityProfile` left at 0). A 24-character plain key was `Rejected`; 40
  hex characters were `Accepted`, after which the box closed the socket
  (1001) and reconnected with Basic Auth at once. Random hex bytes failed
  here ("basic auth failed": the password is read as UTF-8); a key whose
  bytes are ASCII letters and digits, sent as its hex encoding, with the
  plain key as `auth_key`, connected. So: pick an ASCII key, send
  `hex(key)` to the box, claim with `key`; `auth/rotate` does exactly this.
  The admin page's "Authorization key" field is the same setting.

## Testing

```bash
uv run pytest            # ~30 s; needs nothing but uv
```

Every test gets its own SQLite file and wire log directory under pytest's
`tmp_path`. The suite starts the gateway in-process on random ports and
drives it with the simulator over real websockets and HTTP. It covers remote start with automatic TxProfile,
limit changes and pause, TTL expiry, learned transactions and id persistence,
the safety-net fallback (simulator drops to the second period when nobody
refreshes) and the refresh loop keeping it open, Basic Auth accept/reject,
open admission (observe, claim, delete, the two spam limits, offline snapshot
with connectors) and closed-mode rejection, authorization Accepted/Invalid/Expired/scope,
call serialisation, silent-link liveness and superseding connections,
reconnect without `BootNotification`, divergence re-send and event, an
unchanged limit not being re-sent, the refresh leaving recent profiles alone,
a `TriggerMessage(MeterValues)` after a changed limit (one per burst, none
for refreshes, none without `RemoteTrigger` or with `METER_TRIGGER_DELAY_S=0`),
the admission window (unknown ids admitted with the spam limits, expiry,
close, a moved end, `lost` after a restart) and the supersede alarm
(an address change and same-address reconnects stay quiet; two simulated
boxes with one id ping-pong and alarm on the third supersede, also with a
leaked key, while a box without the key gets 401),
event paging and the wire log, the SQLite store (types, gap-free sequence
across a restart), and sim mode (scenario parsing, plug/unplug/car/drop-link
driving a session end to end).

`tests/test_replay.py` feeds recorded traffic from `tests/fixtures/` through
the message router with a fake connection: the 2026-08-26 wire log (fake boxes
quoting stale transaction ids after three server restarts) and csms.py state
snapshots carrying the real Aura's and Dawn's `sampledValue` lists verbatim
(Dawn's learned transaction at the 5 A pilot minimum, the Leaf's `under` →
re-send → `ok` recovery, Dawn's single-phase switch on L1).

### The simulator

`ocpp_rest/simbox.py` (run it as `uv run python tools/simbox.py SIM-1
ws://127.0.0.1:9000/OCPP16`) is an importable, N-connector ChargeAmps-like
box with all the quirks above plus a control API (`SIMBOX_CTL_PORT`, default 9100):
`POST /plug {connector, id_tag?}`, `POST /unplug`, `POST /car {connector,
max_amps, phases, full_after_wh}`, `POST /drop-link {mode: silent|close}`,
`POST /restore-link`, `GET /state`. `SimBoxConfig.extra_headers` adds
handshake headers (an `X-Forwarded-For` plays a box behind a proxy). Env: `SIMBOX_CONNECTORS`,
`SIMBOX_AUTH_KEY`, `SIMBOX_SKIP_BOOT_ON_RECONNECT`, `SIMBOX_RESUME_TX`,
`SIMBOX_METER_INTERVAL`, `SIMBOX_MAX_PROFILES`, `SIMBOX_MAX_STACK_LEVEL`.
`TriggerMessage(MeterValues)` makes it send one `MeterValues` (context
`Trigger`) for the requested connector; `SimBoxConfig.feature_profiles` sets
`SupportedFeatureProfiles` (drop `RemoteTrigger` to model a box without it).
Its `MaxChargingProfilesInstalled` behaviour (Rejected beyond the limit) is an
assumption; the real boxes have not been driven to 24.

## Testing against hardware

Coordinate first — others lab live against the boxes. Then, on the machine
the boxes can reach (storboxen: Auras via the WireGuard tunnel, Dawn from the
internet through the port forward):

```bash
cd ocpp-rest && uv sync
DATABASE_PATH=./ocpp-rest.sqlite3 OCPP_PORTS=9000,8011 REST_PORT=8080 \
  OCPP_REST_API_KEY=… SAFETY_NET=off uv run ocpp-rest
```

1. Point the box at `ws://10.10.10.1:9000/OCPP16` (Aura web UI, OCPP tab) or
   `wss://…/OCPP16` behind the proxy. Nothing to type on the server side.
   Then `curl -s 'localhost:8080/chargers?claimed=false' | jq` — the box
   should be there with `remote_address`, `first_seen_at`, `boot` and its
   connectors, or `/events` shows why not (`unknown_chargepoint` with
   `admitted: false` and a `reason`). Check `capabilities` and `responsive`.
2. Claim it: `PUT /chargers/SIM-AURA-6 {"name":"SBG-6"}`. Once it talks
   `wss://`, `POST /chargers/SIM-AURA-6/auth/rotate` gives it a key.
3. Push a tag: `PUT /authorizations/LABB {}`. Start: `POST …/connectors/1/start
   {"id_tag":"LABB","amps":16,"phases":3,"ttl_s":0}`. Watch `limit_sent`,
   then `meter_values` and the verdict in `GET /chargers/{id}`.
4. Change the limit and the phases; watch `limit_verification`. Try
   `{"amps":0}`: on an Aura the car goes to `SuspendedEVSE` and charges
   again about 2 s after the limit is raised (LOGBOOK 2026-10-20). Repeat
   a `PUT` with the same values: no `limit_sent` should follow, and the
   session should not flap to `SuspendedEVSE`.
5. Only then `SAFETY_NET=on` with a short window (`SAFETY_WINDOW_S=180
   REFRESH_INTERVAL_S=60`), a running session, and the energy meter as the
   independent witness: stop ocpp-rest and watch whether the car drops to
   6 A / 1-phase after three minutes. That single experiment decides whether
   the safety net is real (on an Aura it was, 2026-10-20).

The lab's admin trick still works: `POST /chargers/{id}/ocpp/{Action}` sends
any call, and `ClearChargingProfile {"id": N}` is the (destructive) probe for
whether a profile exists.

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
  rest.py         aiohttp routes (+ /sim in sim mode)
  config.py       Settings from env
  sim.py          --sim: scenario file, in-process simulated boxes
  simbox.py       simulated charge point (importable)
  migrations/     0001_initial.sql (SQLite)
tools/simbox.py   command-line entry for the simulator
examples/sim.yaml example scenario
web/index.html    status page
tests/            unit, store, end-to-end, replay (+ fixtures/), sim
```

## Status

v0.2 (2026-09-01): implements ARCHITECTURE §4 in full against the simulator
and the recorded traffic, including the open-admission rewrite of §4.2
(observe, then claim).

v0.3 (2026-10-19): SQLite instead of Postgres (fresh schema, no migration
of v0.2 data), the wire log as files, `--sim` mode, and a profile is sent
only when it changes (defaults `SAFETY_WINDOW_S` 900, `REFRESH_INTERVAL_S`
600). REST API and event-log shapes are unchanged; the `/sim` endpoints are
new and exist only in sim mode. Added since: 426 for plain HTTP and
`TRUSTED_PROXIES` (2026-10-19), `TriggerMessage(MeterValues)` after a
changed limit (2026-10-20), keys over OCPP with `auth/rotate` (2026-10-21),
the admission window and the supersede alarm (2026-10-21, simulator only).

Run against hardware since 2026-10-20, on an Aura (fw 155) at a public
station (`LOGBOOK.md`):

- limit and phase changes and the verified pause (`amps: 0`), 2026-10-20.
  With a 3-phase profile a changed current does not pause the car; with a
  1-phase profile every profile sent, changed or not, pauses it for ~7 s;
- the safety net, 2026-10-20 (see its section);
- Basic Auth with a real `AuthorizationKey`, and a key given and rotated
  over OCPP, 2026-10-21, over `wss://` through the public endpoint and its
  TLS proxy.

Not yet run against hardware: `UnlockConnector`, the safety net on a Dawn,
and long sessions (hours of the safety-net refresh re-issuing the same
profile id). Known limits: `Idempotency-Key` is logged, not enforced;
`GET /transactions/{id}` can be ambiguous for ids learned from two different
boxes (use `?chargepoint_id=`).

License: not chosen yet. It is to be more permissive than LeanCPMS's
AGPL (decided 2026-10-07). The repository stays private until the gateway
runs unattended on real hardware.
