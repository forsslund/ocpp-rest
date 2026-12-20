# Configuration

Environment variables, all optional. `.env.example` lists them with the defaults.

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_PATH` | `./ocpp-rest.sqlite3` | the SQLite file (WAL mode); created and migrated at startup.  `DATABASE_URL` is ignored with a warning |
| `WIRE_LOG_DIR` | `./wire` | raw OCPP traffic, `<dir>/<chargepoint>/<YYYY-MM-DD>.jsonl` (UTC date) |
| `OCPP_REST_SIM` | – | path to a scenario file; same as `--sim` (see [simulator.md](simulator.md)) |
| `OCPP_HOST` / `OCPP_PORTS` | `0.0.0.0` / `9000` | websocket listeners, comma-separated ports. In production `127.0.0.1` behind a proxy that terminates `wss://` (see `TRUSTED_PROXIES`) |
| `REST_HOST` / `REST_PORT` | `127.0.0.1` / `8080` | REST API + event log + status page |
| `OCPP_REST_API_KEY` | – | bearer token required on every REST path except `/health`, `/` and the documentation (`/docs`, `/openapi.yaml`). Unset ⇒ no auth, warning at startup |
| `OCPP_ADMISSION` | `open` | `open`: unknown charge points are admitted unclaimed and observed; `closed`: only claimed boxes are admitted; unknown ids and unclaimed rows get 404, except while an admission window is open (`POST /admission/open`). See [admission.md](admission.md). (`OCPP_ACCEPT_UNKNOWN` `true`/`false` is the deprecated alias) |
| `OCPP_ADMISSION_WINDOW_MAX_S` | `3600` | closed mode: the longest admission window `POST /admission/open` accepts |
| `OCPP_MAX_UNCLAIMED` | `200` | open mode: total unclaimed rows before further unknown boxes get 429 |
| `OCPP_NEW_IDS_PER_IP_PER_HOUR` | `10` | open mode: new ids admitted per remote address per hour (sliding window, in memory) |
| `TRUSTED_PROXIES` | – | comma-separated addresses of reverse proxies (e.g. Apache terminating `wss://`) whose `X-Forwarded-For` gives the box's real address; without it every box behind the proxy shares the proxy's address and its per-address limit, and `superseded` shows the proxy as both addresses. An `X-Forwarded-For` from an address not listed is ignored with a warning (once per address) |
| `OCPP_ACCEPT_ALL_TAGS` | `false` | dev: every `Authorize`/`StartTransaction` is `Accepted` |
| `DEFAULT_AMPS` / `DEFAULT_PHASES` | `6` / `3` | limit issued when no desired limit exists; `DEFAULT_PHASES` also fills in a `PUT …/limit` without `phases` |
| `DEFAULT_LIMIT_TTL_S` | `300` | TTL of a `PUT …/limit` without `ttl_s` (`ttl_s: 0` = never expires) |
| `SAFETY_NET` | `on` | `off` ⇒ single-period Relative TxProfiles, no fallback in the box |
| `SAFETY_WINDOW_S` | `900` | first period of the dead-man schedule |
| `SAFETY_FALLBACK_AMPS` / `SAFETY_FALLBACK_PHASES` | `6` / `1` | second period, forever |
| `REFRESH_INTERVAL_S` | `600` | re-issue an active profile when it is this old; must be `< SAFETY_WINDOW_S` (checked every quarter of it) |
| `METER_TRIGGER_DELAY_S` | `20` | after a changed limit is `Accepted` on a running transaction, send `TriggerMessage(MeterValues)` for that connector this many seconds later (the car has ramped by then); `0` = never. Only to boxes whose `SupportedFeatureProfiles` include `RemoteTrigger`; a refresh of an unchanged, already `Accepted` limit never triggers |
| `HUNG_START_MARGIN_S` | `30` | a connector still `Preparing` without a transaction this many seconds after the box's `ConnectionTimeOut` has passed for a remote start is released (see [behaviour.md](behaviour.md#hung-remote-starts)); `0` = never |
| `NO_CURRENT_AFTER_S` | `30` | a connector in `SuspendedEVSE` this long although its transaction has a limit above 0 A: the box is asked why, and the answer is the event `no_current` (see [behaviour.md](behaviour.md#no-current)); `0` = never. Checked every `EXPIRY_CHECK_INTERVAL_S`; ChargeAmps only |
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
