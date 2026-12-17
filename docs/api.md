# REST API and event log

[`openapi.yaml`](../openapi.yaml) describes every route, field, error and
event. Read it at <https://forsslund.github.io/ocpp-rest/> or at `/docs` on a
running gateway. This page is the short version.

- JSON in and out. Errors are `{"error": "..."}`: `404` unknown id, `409` box
  not connected, `502` the box answered with an error, `504` the box did not
  answer.
- With `OCPP_REST_API_KEY` set, send `Authorization: Bearer <key>`. Only
  `/health`, `/` and the documentation are open.
- `X-Caller` on a request is recorded in the event log.

| Path | |
|---|---|
| `/chargers`, `/chargers/{id}` | boxes with live state; `PUT` claims, `DELETE` forgets |
| `/chargers/{id}/connectors/{n}/start`, `stop`, `unlock` | charging |
| `/chargers/{id}/connectors/{n}/limit` | `{amps, phases?, ttl_s?}`: 0 (pause) or 6–32 A, 1 or 3 phases, `ttl_s: 0` never expires |
| `/chargers/{id}/auth/rotate` | [give the box a key](admission.md#keys-over-ocpp) |
| `/chargers/{id}/ocpp/{Action}` | any OCPP call, for debugging |
| `/transactions` | charging sessions |
| `/authorizations` | [tags that may charge](admission.md#authorization) |
| `/admission` | [the admission window](admission.md#admission-window) |
| `/events` | the event log |
| `/wire` | raw OCPP traffic |
| `/sim` | [simulated boxes](simulator.md), only in sim mode |

## Event log

Everything the gateway sees or does is an event with a sequence number,
`seq`, that only increases and has no gaps. Follow it by polling:

```bash
curl -s 'localhost:8080/events?since=0&limit=100' | jq '.events[-1].seq'   # the next cursor
curl -s 'localhost:8080/events?since=41&event=session_end' | jq '.events[].data'
```

- Continue from the `seq` of the **last event you got**, not from
  `latest_seq`, which can be ahead of the page.
- Ignore event types and fields you do not know.
- `limit_sent` with reason `refresh` is the
  [safety net](behaviour.md#the-safety-net) being renewed, not a change.

## Rendered documentation

`/docs` on a gateway is [Swagger UI](https://github.com/swagger-api/swagger-ui),
bundled, so it works without internet. "Try it out" calls that gateway: with
real boxes, it controls real boxes. The published page is the same one, for
reading only.
