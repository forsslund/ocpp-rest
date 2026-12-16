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

**API documentation.** The REST API and the event log are specified in
[`openapi.yaml`](openapi.yaml). Read it as a page (Swagger UI):

- `/docs` on a running gateway, for the version that runs there;
- <https://forsslund.github.io/ocpp-rest/>, for the code on `main`. That
  address is live only once this repository is public; it is private
  today, so until then use `/docs` or the file.

It is **tenant-unaware and site-unaware**: it knows charge points by OCPP id,
connectors by number, transactions by id, and reports phase currents in the
box's own labels. Organizations, sites, fuse groups and phase rotation live in
LeanCPMS; allocation policy lives in its balancer. The seams were first
fixed in §4 of `ARCHITECTURE.md` in the lab repository (`ocpplab`); this
README is now the component's own documentation, and
[`openapi.yaml`](openapi.yaml) is the contract for its REST API and event
log; a running gateway shows it as a readable page at `/docs`.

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
- A connector the box leaves hanging in `Preparing` after a remote start is
  released (`ChangeAvailability`).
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
  (`POST /admission/open`): a deadline in memory.
- A `superseded` event, with both addresses, whenever a new connection
  replaces a box's live one.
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
verdicts, event tail, start/stop/limit buttons) for debugging, and
`http://127.0.0.1:8080/docs` the API documentation. Copy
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
| `OCPP_HOST` / `OCPP_PORTS` | `0.0.0.0` / `9000` | websocket listeners, comma-separated ports. In production `127.0.0.1` behind a proxy that terminates `wss://` (see `TRUSTED_PROXIES`) |
| `REST_HOST` / `REST_PORT` | `127.0.0.1` / `8080` | REST API + event log + status page |
| `OCPP_REST_API_KEY` | – | bearer token required on every REST path except `/health`, `/` and the documentation (`/docs`, `/openapi.yaml`). Unset ⇒ no auth, warning at startup |
| `OCPP_ADMISSION` | `open` | `open`: unknown charge points are admitted unclaimed and observed; `closed`: only claimed boxes are admitted; unknown ids and unclaimed rows get 404, except while an admission window is open (`POST /admission/open`). See "Admission" below. (`OCPP_ACCEPT_UNKNOWN` `true`/`false` is the deprecated alias) |
| `OCPP_ADMISSION_WINDOW_MAX_S` | `3600` | closed mode: the longest admission window `POST /admission/open` accepts |
| `OCPP_MAX_UNCLAIMED` | `200` | open mode: total unclaimed rows before further unknown boxes get 429 |
| `OCPP_NEW_IDS_PER_IP_PER_HOUR` | `10` | open mode: new ids admitted per remote address per hour (sliding window, in memory) |
| `TRUSTED_PROXIES` | – | comma-separated addresses of reverse proxies (e.g. Apache terminating `wss://`) whose `X-Forwarded-For` gives the box's real address; without it every box behind the proxy shares the proxy's address and its per-address limit, and `superseded` shows the proxy as both addresses. An `X-Forwarded-For` from an address not listed is ignored with a warning (once per address) |
| `OCPP_ACCEPT_ALL_TAGS` | `false` | dev: every `Authorize`/`StartTransaction` is `Accepted` |
| `DEFAULT_AMPS` / `DEFAULT_PHASES` | `6` / `3` | limit issued when no desired limit exists; `DEFAULT_PHASES` also fills in a `PUT …/limit` without `phases` |
| `DEFAULT_LIMIT_TTL_S` | `300` | TTL of a `PUT …/limit` without `ttl_s` (`ttl_s: 0` = never expires) |
| `SAFETY_NET` | `on` | `off` ⇒ single-period Relative TxProfiles (v0.1 behaviour) |
| `SAFETY_WINDOW_S` | `900` | first period of the dead-man schedule |
| `SAFETY_FALLBACK_AMPS` / `SAFETY_FALLBACK_PHASES` | `6` / `1` | second period, forever |
| `REFRESH_INTERVAL_S` | `600` | re-issue an active profile when it is this old; must be `< SAFETY_WINDOW_S` (checked every quarter of it) |
| `METER_TRIGGER_DELAY_S` | `20` | after a changed limit is `Accepted` on a running transaction, send `TriggerMessage(MeterValues)` for that connector this many seconds later (the car has ramped by then); `0` = never. Only to boxes whose `SupportedFeatureProfiles` include `RemoteTrigger`; a refresh of an unchanged, already `Accepted` limit never triggers |
| `HUNG_START_MARGIN_S` | `30` | a connector still `Preparing` without a transaction this many seconds after the box's own `ConnectionTimeOut` has passed for a remote start is released with `ChangeAvailability` `Inoperative`, then `Operative`; `0` = never. See "What it does on its own" |
| `DIVERGENCE_SAMPLES` | `3` | consecutive `under`/`phase_mismatch` samples before the one re-send, and again before `limit_divergence` |
| `HEARTBEAT_INTERVAL_S` | `60` | sent in `BootNotification.conf`; `responsive` = last message younger than 2× this |
| `CALL_TIMEOUT` | `60` | seconds to wait for a box to answer a call |
| `CAPABILITIES_DELAY_S` | `5` | read `GetConfiguration` this long after a connect without `BootNotification` |
| `EXPIRY_CHECK_INTERVAL_S` | `5` | TTL sweep interval; also how often pending keys and hung remote starts are looked at |
| `WIRE_LOG_RETENTION_DAYS` | `90` | wire log day files older than this are deleted hourly |
| `REMOTE_START_GRACE_S` | `120` | an `id_tag` used in a REST start is auto-accepted this long |
| `AUTH_KEY_CLOSE_AFTER_S` | `30` | after `auth/rotate`, a box still on its old connection this long is disconnected so it reconnects with the new key |
| `AUTH_KEY_CONFIRM_S` | `600` | how long a new key may stay pending before the gateway settles it: dropped if the box is connected without it (`unused`), every key dropped if the box has been refused this long (`released`) |
| `LOG_LEVEL` | `INFO` | |

## REST API

**[`openapi.yaml`](openapi.yaml) (OpenAPI 3.1) is the contract** with
LeanCPMS and anyone else: every route, parameter, request and response
field, error and event type is there, with examples. `tests/test_openapi.py`
holds it to the code (routes both ways, event types and their fields, real
responses against the schemas), so it cannot quietly drift. Read it as a
page at `/docs` on a running gateway (see "Rendered documentation" below),
or feed the file to a client generator. This section is an
overview; the sections after it explain the behaviour behind the routes.

- JSON in and out. Errors from the handlers are `{"error": "..."}`: a
  CALLERROR from the box is `502` with the box's error text, a box that does
  not answer is `504`, a known but disconnected box is `409` (also when its
  connection closes or is superseded during the call), an unknown id
  is `404`. Not every response is JSON, though: a path that matches no route
  gets aiohttp's plain-text `404: Not Found` (so does every `/sim` path
  outside sim mode), a wrong method a plain-text `405`, `/` is the HTML
  status page, and the documentation is HTML, YAML, scripts and a
  stylesheet.
- With `OCPP_REST_API_KEY` set, every path except `/health`, `/` and the
  documentation (`/docs`, its scripts and stylesheet under `/docs/`,
  `/openapi.yaml`)
  needs `Authorization: Bearer <key>`, else `401`.
- `{id}` is the OCPP charge point id, `{n}` a connector, 1 or more (0 is the
  box itself and is refused; the number is not checked against the box's
  connectors). Optional headers on every request: `X-Caller` (recorded in
  `command` and `admission` events) and `Idempotency-Key` (accepted and
  logged, not yet enforced).

What is there:

- `/health` and `/`, public.
- `/docs` and `/openapi.yaml`, public: the documentation page and the spec
  itself.
- `/admission`: the admission mode and window (see "Admission window").
- `/chargers`, `/chargers/{id}`: every box with its live state; `PUT` is
  the claim, `DELETE` forgets the box. `POST /chargers/{id}/auth/rotate`
  gives a box a key (see "Keys over OCPP").
- `/chargers/{id}/connectors/{n}/start`, `stop`, `limit`, `unlock`:
  charging control. A limit is `{amps, phases?, ttl_s?}`: `amps` 0 (pause)
  or 6–32, `phases` 1 or 3 (default `DEFAULT_PHASES`), `ttl_s` default
  `DEFAULT_LIMIT_TTL_S` (0 = never expires).
- `/chargers/{id}/ocpp/{Action}`: any OCPP call, raw, for debugging.
- `/transactions`, `/transactions/{tx_id}`.
- `/authorizations`, `/authorizations/{id_tag}`: the tag list (see
  "Authorization"). A `PUT` replaces the whole record.
- `/events`, `/events/{seq}`: the event log (see "Event log").
- `/wire`: the raw wire log, for support.
- `/sim/…`: the simulated boxes, only in sim mode (see "Sim mode").

```bash
curl -H "Authorization: Bearer $OCPP_REST_API_KEY" -X PUT localhost:8080/chargers/SIM-AURA-6 \
     -d '{"name":"SBG-6","allowed":true,"auth_key":"AuthorizationKey-from-the-box"}'
curl -X PUT localhost:8080/authorizations/DRPABCDEFGHIJKLMNOPQ \
     -d '{"expires_at":"2026-09-01T12:10:00Z","chargepoint_ids":["SIM-AURA-6"]}'
curl -X POST localhost:8080/chargers/SIM-AURA-6/ocpp/ClearChargingProfile -d '{"id":101}'
curl -X POST localhost:8080/chargers/SIM-AURA-6/ocpp/GetConfiguration -d '{"key":["ChargeProfileMaxStackLevel"]}'
```

### Rendered documentation

| Path | What |
|---|---|
| `/openapi.yaml` | the contract, the file as it is in the checkout that runs |
| `/docs` | a page that renders it ([Swagger UI](https://github.com/swagger-api/swagger-ui)), with a filter box and a link per operation |
| `/docs/swagger-ui-bundle.js`, `/docs/swagger-ui.css` | Swagger UI itself |
| `/docs/swagger-initializer.js` | the page's settings |

So the page always describes the version that answers. Behind a reverse
proxy prefix the paths move with it (`/api/docs`, `/api/openapi.yaml`); the
page uses relative addresses.

- **No key needed.** All of them are readable without the bearer key, like
  `/health` and `/`. They are static files with nothing secret in them:
  the spec is the published contract. Put them behind your proxy's access
  rules if you do not want to show which version runs.
- **"Try it out" calls this gateway.** On a gateway the page has Swagger
  UI's "Try it out" on every operation, and requests go to the gateway that
  served the page (also on another port or behind a proxy prefix). Paste
  the value of `OCPP_REST_API_KEY` under "Authorize" first; the key stays
  in the page's memory, is not stored, and is sent nowhere else. With
  `--sim` this is a safe way to get to know the API. On a gateway with
  real charge boxes the same buttons control those boxes.
- **Read-only where there is no gateway.** Published on GitHub Pages the
  same page has neither "Try it out" nor "Authorize", and a note at the
  bottom says so. `web/swagger-initializer.js` decides by the address: a
  gateway serves the page at `/docs`. The documentation routes themselves
  answer `GET` only.
- **Nothing from other hosts.** Swagger UI is two files in this repository
  (`web/vendor/`, version, checksums and licences in its `README.md`), not
  a CDN link, so the page works on a station computer without internet and
  a reader's browser contacts nobody else. The page's
  Content-Security-Policy enforces it: scripts, the stylesheet and the spec
  from the page's own origin only, nothing inline, and `data:` images for
  the icons inside Swagger UI's stylesheet.

**On GitHub, at the public release.** The same page and spec are prepared
for GitHub Pages in `.github/workflows/pages.yml`. While the repository is
private that workflow skips its only job, so nothing is published. To
switch it on once the repository is public:

1. Settings → Pages → Build and deployment → Source: **GitHub Actions**.
2. Actions → **pages** → Run workflow, on `main`, once.

The documentation is then at `https://forsslund.github.io/ocpp-rest/`, and
is republished whenever `openapi.yaml` or the page changes on `main`. It
shows `main`, which can be ahead of a gateway you run; that gateway's own
`/docs` is the one that matches it.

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
curl -s localhost:8080/admission | jq '.window'                          # until when
curl -s 'localhost:8080/events?event=unknown_chargepoint' | jq '.events[] | select(.data.reason == "window")'
curl -s -X POST localhost:8080/admission/close                           # done early
```

- The window is one deadline in memory. Admission compares with it; there
  is no timer.
- While the window is open, unknown ids are admitted **exactly as in `open`
  mode**, spam limits included (`OCPP_MAX_UNCLAIMED`,
  `OCPP_NEW_IDS_PER_IP_PER_HOUR`); `unknown_chargepoint` says
  `admitted: true, reason: "window"`, which is how to see what a window let
  in. Existing unclaimed rows are admitted too while it is open, with the
  same event. Claimed,
  `allowed` boxes are admitted as always, window or not.
- It ends at `until` without an event (the `opened` event carries
  `until`), or on `POST /admission/close` (`admission {change: "closed"}`).
  `for_s` is capped by `OCPP_ADMISSION_WINDOW_MAX_S` (an hour by default);
  open it again for more, which moves the end either way.
- A box admitted during the window keeps its row (`claimed: false`). When
  the window ends, a connection it already has is **left alone** (no
  disconnect: a box being commissioned should not drop mid-session because
  the clock ran out); its next handshake is refused with
  `reason: "unclaimed"` unless it has been claimed (`PUT`) or a window is
  open again. `DELETE` forgets it.
- **A restart closes the window**, without an event; that is deliberate (a
  forgotten window does not survive a deploy). `GET /admission` is the
  truth.
- In `open` mode a window changes nothing; `POST /admission/open` is 409.

### Superseded connections

A new connection for an id **supersedes** the live one, and the old socket
is closed: real boxes come back over a fresh socket while the old one is
half-open (Dawn returned from a new 4G address while its dead socket stayed
open for eight minutes). Every supersede emits `superseded` with the old
and new remote addresses (behind a proxy only if it is in
`TRUSTED_PROXIES`; otherwise both are the proxy's address), how long the
old connection had been silent, and the box's `auth_key_status`.

This also means that anyone presenting a box's id takes its place. A box
with an active key (Basic Auth) is protected from that: a party without the
key gets 401 and never supersedes it, so with `auth_key_status: "active"`
the new connection presented the key. The gateway raises no alarm of its
own; the `superseded` events carry what a consumer needs to spot two
parties replacing each other.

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
- Anything else (`Accepted`, `RebootRequired`, a CALLERROR, a timeout, a
  malformed answer): the box may hold the key, so it stays pending
  (`change: "pending"`, the event's `box_status` says what the box
  answered). A CALLERROR or timeout still fails the REST call with the
  usual `502`/`504` `{error}`, a connection that closes during the call
  with `409`, and the event says `box_status: "error: …"`.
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
- `PUT {auth_key: null}` (or `""`) drops every key, pending or not, at any
  time: the manual way out.

Every `connected` event carries the box's `auth_key_status` as the gateway
holds it at that connection. A consumer that keeps the key's state from the
`auth_key` events should take it from `connected` too: a key whose hash
reached the database without an event (put there by hand when a box is
moved between gateways, or under an event log that was started anew) is in
no `auth_key` event, and the box's next connection then says it. The status
is read and written under the same lock as the `auth_key` events, so it
agrees with those before it in the log: the handshake that makes a pending
key the key gives `auth_key {change: "active"}` and then `connected` with
`active`. Only `pending` can show in `connected` first, since its
`auth_key` event waits for the box's answer. Events logged before the
gateway had the field (2026-12-06) lack it.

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

The event log is how a consumer follows the boxes: everything the gateway
sees or does is an event, so LeanCPMS reads `GET /events?since=` instead of
polling state. Each event is `{seq, ts, chargepoint_id, connector_id,
transaction_id, event, data}`; the log is append-only, and `seq` is strictly
increasing, gap-free and never reused (one writer). Every `data` field of a
type is always present (`null` when unknown). The event types and their
`data` fields are in `openapi.yaml` (the `Event` schema, one per type; the
contract test holds them to `ocpp_rest/events.py`). Tolerate fields and
types you do not know.

The types, roughly: connections and admission (`connected`, `boot`,
`disconnected`, `unknown_chargepoint`, `superseded`, `admission`),
connectors and sessions (`status_change`, `authorize`, `session_start`,
`session_learned`, `session_end`, `meter_values`), limits (`limit_sent`,
`limit_verification`, `limit_expired`, `limit_divergence`), and the rest
(`command`, `auth_key`, `error`).

Consumers poll `GET /events?since=<cursor>` and are idempotent on `seq`.
**Advance the cursor to the `seq` of the last event returned, never to
`latest_seq`.** `latest_seq` is the highest `seq` in the whole log: it
ignores the `chargepoint_id` and `event` filters, and it is read after the
page, so an event written in between can make it newer than the page
without being in it. `limit` (default 500) is clamped to 1..5000 and a
negative `since` counts as 0.

```bash
curl -s 'localhost:8080/events?since=0&limit=100' | jq '.events[-1].seq'   # the next cursor
curl -s 'localhost:8080/events?since=41&event=session_end' | jq '.events[].data'
```

`refresh` `limit_sent` events arrive about every `REFRESH_INTERVAL_S` per
active session; filter on `reason` if you only want changes. A limit that
did not change is not sent and produces no `limit_sent`.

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
curl -s -X POST localhost:8080/sim/SIM-AURA-1/connectors/1/plug -d '{"id_tag":"LABB","max_amps":16,"phases":1}' | jq
curl -s -X POST localhost:8080/sim/SIM-AURA-1/connectors/1/car -d '{"full_after_wh":0}'
curl -s -X POST localhost:8080/sim/SIM-AURA-1/drop-link -d '{"mode":"silent"}'
```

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
  and `superseded` says so).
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
- **A hung remote start is released.** An Aura (fw 155) given a remote start
  on each connector, the second within `ConnectionTimeOut` of the first and
  no cable in, leaves the *first* connector in `Preparing` for good (see
  "What the hardware taught us"). When a remote start over REST has not been
  refused, and `HUNG_START_MARGIN_S` (30 s) after `ConnectionTimeOut` the
  connector is still `Preparing` with no transaction, the gateway sends
  `ChangeAvailability` `Inoperative` and, a second later, `Operative`. Both
  are `command` events with `caller: "ocpp-rest"`, and a consumer sees the
  connector go `Preparing` → `Unavailable` → `Available` within seconds.
  - *Never early.* `ConnectionTimeOut` is read from the box again just
    before; if it cannot be read, or is not a positive number, nothing is
    done. Nothing is done either while another remote start on the same box
    is still within its time: what a release does to the other connector's
    timer is not known. A newer start on the connector replaces the older
    one's check.
  - *Once per start.* With a cable in and no transaction the box is right to
    go back to `Preparing`.
  - *Never left `Inoperative`.* The box may keep that setting for good, so
    the gateway notes in the database that it owes the connector an
    `Operative` before it sends `Inoperative`, and strikes it out when the
    box has accepted `Operative`. If the gateway stops, the box goes away or
    a call gets no answer in between, `Operative` is sent when both are back,
    and again every minute until it is accepted, also with
    `HUNG_START_MARGIN_S=0`.
  - *Somebody else's `Inoperative` stands.* One sent through
    `POST /chargers/{id}/ocpp/ChangeAvailability` and accepted by the box
    cancels both the check and the debt; sent during a release, it waits and
    goes out after it.
  - The starts themselves are kept in memory: one that was pending when the
    gateway restarted is not followed up.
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
`desired_limits`, `issued_limits`, `authorizations`, `events`,
`operative_owed` (connectors the gateway has set `Inoperative` itself and not
yet `Operative` again). Consumers read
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
one, and `superseded` cannot tell the old address from the new.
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
- **Two remote starts on one Aura can hang the first.** (fw 155, 2026-12-16)
  Both connectors started, no cable in, the second start within
  `ConnectionTimeOut` of the first: the connector started *first* stays in
  `Preparing` for good, the second goes back to `Available` after exactly
  `ConnectionTimeOut`. 4 of 4 times with 40 s between the starts, in both
  connector orders; not with 160 s between them and a timeout of 150 s. In
  the field (2026-12-14, timeout 60 s) a connector was still `Preparing`
  about 26 hours later, and `TriggerMessage(StatusNotification)` said the
  same. Probably one timer shared by the connectors (a guess).
  `ChangeAvailability` `Inoperative` then `Operative` on that connector
  releases it at once: 2 of 2, with about 1 s and with 15 s between the
  calls, the other connector `Available` and no cable in. A new remote start
  also does, after a full timeout, but restarts the timer and could start a
  charge nobody asked for.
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
uv run pytest            # about two minutes; needs nothing but uv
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
a hung remote start (the fault in the simulator, its release, an ordinary
timeout and a late cable left alone, the other connector's start waited for,
a changed or unreadable `ConnectionTimeOut`, a release interrupted by the box
or by a gateway restart made good, somebody else's `Inoperative` kept),
the admission window (unknown ids admitted with the spam limits, the
deadline, close, a moved end, a restart, claimed-only under `closed`),
`superseded` (both addresses behind a simulated proxy, the key presented,
a party without the key refused with 401, racing registrations kept in
order), the key's status in `connected` (a key no event told of, the
handshake that activates a key, a key change in progress),
event paging and the wire log, the SQLite store (types, gap-free sequence
across a restart), and sim mode (scenario parsing, plug/unplug/car/drop-link
driving a session end to end).

`tests/test_openapi.py` holds `openapi.yaml` to the code: the spec is valid
OpenAPI 3.1, it lists exactly the routes the app registers (the `/sim` ones
marked sim-only), the public paths and the event types with their fields,
its examples match its schemas, and real responses from an in-process
gateway and every event they produce match it. `tests/test_docs.py` covers
the documentation routes: served without a key, `GET` only, the page asks
for nothing outside the gateway, "Try it out" is off, and the vendored
Swagger UI is the recorded files.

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
A remote start on an empty connector plugs a car in; with
`SIMBOX_AUTO_PLUG=false` the connector waits in `Preparing` for a `plug`
until `ConnectionTimeOut` instead, with the Aura's fault that a second start
hangs the first (`SimBoxConfig.one_start_timer`). `ChangeAvailability` works
per connector and for the whole box, and is kept across reconnects.
Its `MaxChargingProfilesInstalled` behaviour (Rejected beyond the limit) is an
assumption; the real boxes have not been driven to 24.

## Testing against hardware

Coordinate first — others lab live against the boxes. Then, on the machine
the boxes can reach (normally through the reverse proxy's `wss://`):

```bash
cd ocpp-rest && uv sync
DATABASE_PATH=./ocpp-rest.sqlite3 OCPP_PORTS=9000 REST_PORT=8080 \
  OCPP_REST_API_KEY=… SAFETY_NET=off uv run ocpp-rest
```

1. Point the box at `wss://<host>/OCPP16` behind the proxy, or at
   `ws://<server>:9000/OCPP16` on a LAN. Nothing to type on the server side.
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
  rest.py         aiohttp routes (+ /sim in sim mode), /docs and /openapi.yaml
  config.py       Settings from env
  sim.py          --sim: scenario file, in-process simulated boxes
  simbox.py       simulated charge point (importable)
  migrations/     the SQLite schema, 000N_name.sql
openapi.yaml      the contract: OpenAPI 3.1 for the REST API and event log (tests/test_openapi.py holds it to the code)
tools/simbox.py   command-line entry for the simulator
examples/sim.yaml example scenario
web/index.html    status page
web/docs.html     the documentation page (/docs, and GitHub Pages at release)
web/swagger-initializer.js  the page's settings (read-only, relative spec URL)
web/vendor/       Swagger UI, the renderer behind /docs, vendored (see its README.md)
.github/workflows/  test.yml (tests, then deploy); pages.yml (docs on GitHub Pages, skipped while private)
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
the admission window and the `superseded` event (2026-10-21, simulator only),
`openapi.yaml` as the contract for the REST API and event log
(2026-10-22; until then the README's tables were), and `auth_key_status`
in the `connected` event (2026-12-06).

Run against hardware since 2026-10-20, on an Aura (fw 155) at a public
station (`LOGBOOK.md`):

- limit and phase changes and the verified pause (`amps: 0`), 2026-10-20.
  With a 3-phase profile a changed current does not pause the car; with a
  1-phase profile every profile sent, changed or not, pauses it for ~7 s;
- the safety net, 2026-10-20 (see its section);
- Basic Auth with a real `AuthorizationKey`, and a key given and rotated
  over OCPP, 2026-10-21, over `wss://` through the public endpoint and its
  TLS proxy.

Not yet run against hardware: the release of a hung remote start by the
gateway (2026-12-16; the two calls were tried by hand on an Aura, see "What
the hardware taught us"), `UnlockConnector`, the safety net on a Dawn,
and long sessions (hours of the safety-net refresh re-issuing the same
profile id). Known limits: `Idempotency-Key` is logged, not enforced;
`GET /transactions/{id}` can be ambiguous for ids learned from two different
boxes (use `?chargepoint_id=`).

License: not chosen yet. It is to be more permissive than LeanCPMS's
AGPL (decided 2026-10-07). The repository stays private until the gateway
runs unattended on real hardware.
