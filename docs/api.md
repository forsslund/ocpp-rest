# REST API and event log

**[`openapi.yaml`](../openapi.yaml) (OpenAPI 3.1) is the contract**: every
route, parameter, request and response field, error and event type is there,
with examples. `tests/test_openapi.py` holds it to the code (routes both
ways, event types and their fields, real responses against the schemas), so
it cannot quietly drift. Read it as a page at `/docs` on a running gateway
(see "Rendered documentation" below), or feed the file to a client
generator. This page is an overview; [admission.md](admission.md) and
[behaviour.md](behaviour.md) explain the behaviour behind the routes.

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
- `/admission`: the admission mode and window (see [Admission
  window](admission.md#admission-window)).
- `/chargers`, `/chargers/{id}`: every box with its live state; `PUT` is the
  claim, `DELETE` forgets the box. `POST /chargers/{id}/auth/rotate` gives a
  box a key (see [Keys over OCPP](admission.md#keys-over-ocpp)).
- `/chargers/{id}/connectors/{n}/start`, `stop`, `limit`, `unlock`: charging
  control. A limit is `{amps, phases?, ttl_s?}`: `amps` 0 (pause) or 6–32,
  `phases` 1 or 3 (default `DEFAULT_PHASES`), `ttl_s` default
  `DEFAULT_LIMIT_TTL_S` (0 = never expires).
- `/chargers/{id}/ocpp/{Action}`: any OCPP call, raw, for debugging.
- `/transactions`, `/transactions/{tx_id}`.
- `/authorizations`, `/authorizations/{id_tag}`: the tag list (see
  [Authorization](admission.md#authorization)). A `PUT` replaces the whole
  record.
- `/events`, `/events/{seq}`: the event log (see "Event log").
- `/wire`: the raw wire log, for support.
- `/sim/…`: the simulated boxes, only in sim mode (see
  [simulator.md](simulator.md)).

```bash
curl -H "Authorization: Bearer $OCPP_REST_API_KEY" -X PUT localhost:8080/chargers/SIM-AURA-6 \
     -d '{"name":"Garage 6","allowed":true,"auth_key":"AuthorizationKey-from-the-box"}'
curl -X PUT localhost:8080/authorizations/DRPABCDEFGHIJKLMNOPQ \
     -d '{"expires_at":"2026-09-01T12:10:00Z","chargepoint_ids":["SIM-AURA-6"]}'
curl -X POST localhost:8080/chargers/SIM-AURA-6/ocpp/ClearChargingProfile -d '{"id":101}'
curl -X POST localhost:8080/chargers/SIM-AURA-6/ocpp/GetConfiguration -d '{"key":["ChargeProfileMaxStackLevel"]}'
```

## Event log

The event log is how a consumer follows the boxes: everything the gateway
sees or does is an event, so a consumer reads `GET /events?since=` instead of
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

## Rendered documentation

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

**On GitHub Pages.** `.github/workflows/pages.yml` publishes the same page
and spec at <https://forsslund.github.io/ocpp-rest/> whenever `openapi.yaml`
or the page changes on `main`. It shows `main`, which can be ahead of a
gateway you run; that gateway's own `/docs` is the one that matches it. In a
new repository it is switched on once: Settings → Pages → Source: **GitHub
Actions**, then Actions → **pages** → Run workflow on `main`. The job is
skipped in a private repository.
