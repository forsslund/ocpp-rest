# Admission, keys and authorization

## Open, observe, claim

By default (`OCPP_ADMISSION=open`) an unknown box is let in unclaimed, so
you can see that it connected before you configure anything. Then claim it:

```bash
curl -s 'localhost:8080/chargers?claimed=false' | jq '.chargers[] | {id, remote_address, boot}'
curl -s -X PUT localhost:8080/chargers/SIM-AURA-1 -d '{"name":"Garage 1"}'
```

Any `PUT` claims the box; `DELETE` forgets it. Every unknown box gives an
`unknown_chargepoint` event with `admitted` and, if refused, a `reason`.

Two limits keep strangers out of the database: `OCPP_MAX_UNCLAIMED` in total
and `OCPP_NEW_IDS_PER_IP_PER_HOUR` per address. Beyond them the box gets 429
and may retry.

With `OCPP_ADMISSION=closed` only claimed boxes get in; others get 404. Use
it on a public address. `allowed: false` shuts a box out in both modes.

## Admission window

To install a new box under `closed`, open admission for a while:

```bash
curl -s -X POST localhost:8080/admission/open -d '{"for_s": 900}'   # 15 minutes
curl -s localhost:8080/admission
curl -s -X POST localhost:8080/admission/close                      # done early
```

- Unknown and unclaimed boxes are let in as in `open` mode, with the same
  two limits.
- A box that connected during the window stays connected when it ends, but
  must be claimed to get in again.
- A restart closes the window.

## Superseded connections

A new connection for an id replaces the live one and gives a `superseded`
event with both addresses. Boxes do this themselves when their old
connection died. It also means that anyone who knows the id of a box without
a key can take its place, so give every box a key.

## Keys over OCPP

`POST /chargers/{id}/auth/rotate` generates a key and gives it to the box.
Nobody sees it: only a hash is stored, and the logs show `<redacted>`. If
the box already has a key you know, set it with `PUT {auth_key}` instead.
Rotate only over `wss://`.

The new key is `pending` until the box connects with it. The `auth_key`
event says how it went:

| `change` | Meaning |
|---|---|
| `pending` | sent; the box may have it. After `RebootRequired`, reboot the box |
| `active` | the box connected with it; required from now on |
| `rejected` | the box refused it; nothing changed |
| `unused` | the box connected without it for `AUTH_KEY_CONFIRM_S`; dropped |
| `released` | the box was refused repeatedly for `AUTH_KEY_CONFIRM_S`; all keys are dropped so it is not locked out. Look at it, then rotate |

`PUT {"auth_key": null}` drops all keys by hand. `connected` events carry
the current `auth_key_status`.

Known limits, for someone who knows the box's id:

- While a box's *first* key is pending, it can still be impersonated without
  a key.
- While a rotation is pending and the box is away, repeated attempts with
  wrong keys for `AUTH_KEY_CONFIRM_S` cause `released`.

## Authorization

A tag may charge if it is in the list (`/authorizations`), has not expired
and covers the box. Each decision is an `authorize` event. A tag used in a
REST start is accepted for `REMOTE_START_GRACE_S` without being in the list.
