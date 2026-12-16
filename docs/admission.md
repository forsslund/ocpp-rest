# Admission, keys and authorization

## Open, observe, claim

When a box is installed, the first worry is always *has my box even
tried to connect?*, and the only thing an installer should need to type is
the right `wss://` address. So by default (`OCPP_ADMISSION=open`) an unknown
charge point is **admitted**, not rejected: it gets a row with
`allowed: true, claimed: false`, its `BootNotification` is `Accepted`, and
every `boot`, `status_change` and `meter_values` event flows. You then see
what the box calls itself and **claim** it:

```bash
curl -s 'localhost:8080/chargers?claimed=false' | jq '.chargers[] | {id, remote_address, first_seen_at, boot, connectors: [.connectors[].status]}'
curl -s -X PUT localhost:8080/chargers/SIM-AURA-6 -d '{"name":"Garage 6"}'       # claim
```

`PUT` is the claim (any `PUT` sets `claimed: true`); `DELETE` forgets the
box again. An unclaimed box can talk but cannot charge for anyone:
`Authorize` is still answered from the tag list only (see
[Authorization](#authorization)). Each admitted unknown emits
`unknown_chargepoint` with `admitted: true`, so a consumer can raise "new
box seen" without polling.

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

A plain HTTP request (no `Upgrade: websocket`) gets 426 before admission and
leaves no row and no event: on a public host, scanners probe every path
within minutes of a certificate appearing.

## Admission window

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

## Superseded connections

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

## Keys over OCPP

`POST /chargers/{id}/auth/rotate` generates a key (20 ASCII letters and
digits), stores its hash as *pending* and sends the box
`ChangeConfiguration(AuthorizationKey, hex(key))`, the encoding Aura takes
(see [hardware.md](hardware.md#authorizationkey-over-ocpp)). Nobody types or
sees the key: it exists in the gateway's memory and in the box, and only its
scrypt hash is stored. The event log and the wire files show `"<redacted>"`
instead of the value; the raw endpoint refuses to set `AuthorizationKey`,
since a key set behind the gateway's back locks out a box that has one. One
key is pending at a time.

- `Rejected` or `NotSupported`: the pending key is dropped and nothing
  changes (`auth_key {change: "rejected"}`).
- Anything else (`Accepted`, `RebootRequired`, a CALLERROR, a timeout, a
  malformed answer): the box may hold the key, so it stays pending (`change:
  "pending"`, the event's `box_status` says what the box answered). A
  CALLERROR or timeout still fails the REST call with the usual `502`/`504`
  `{error}`, a connection that closes during the call with `409`, and the
  event says `box_status: "error: …"`. Admission accepts it besides the old
  key (or, with no old key, any handshake). Aura closes the socket and
  reconnects with the key at once; a box still on the old connection after
  `AUTH_KEY_CLOSE_AFTER_S` is disconnected, so its next handshake shows
  which key it has. Not after `RebootRequired`: that box uses the key after
  a reboot (`POST …/ocpp/Reset`), and the key stays pending until then. The
  first handshake with the new key makes it *the* key (`change: "active"`),
  required from then on.
- Still pending after `AUTH_KEY_CONFIRM_S`, and the box has connected since
  the key was given, without it: it did not take it. The key is dropped and
  the old requirement stays (`change: "unused"`).
- Still pending, and the box has been refused again and again for
  `AUTH_KEY_CONFIRM_S` (at least three times, the last within half of it):
  it may have stored the key wrongly and be locked out, so every key is
  dropped and it is admitted on its id alone (`change: "released"`). Fail
  open and say so, rather than a dark station. Until it gets a key again,
  anyone presenting its id is admitted — and a newer connection supersedes
  the box's own — so look at it, then rotate.
- A box that is simply away keeps the key pending until it is back: it may
  well hold it, and dropping the old key would let anyone with its id in. A
  stray wrong handshake does not start the clock; someone who knows the id
  and keeps knocking for ten minutes while the box is away with a key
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
`auth_key` event waits for the box's answer. 

Known limits:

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

## Authorization

`Authorize` and `StartTransaction` are answered from the tag list
(`/authorizations`): `Accepted` if the tag exists, is not expired and the
charge point is in its scope; `Expired` if expired; otherwise `Invalid`.
Every decision is an `authorize` event. Push the tag before you call
`start`: Aura has `AuthorizeRemoteTxRequests: true`, so a remote start
*does* go through this path. A `StartTransaction` with a rejected tag is
still recorded (`authorized: false`) and still gets a TxProfile — the box
stops it itself.
