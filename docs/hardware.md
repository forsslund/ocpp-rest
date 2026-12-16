# Hardware

What real charge points were measured to do. The gateway is built on this
rather than on the OCPP specification. Tested boxes, both OCPP 1.6J:

| | ChargeAmps Aura | ChargeAmps Dawn |
|---|---|---|
| Firmware | 155 | 1.7.5 |
| Connectors | 2 | 1 |

The Aura is the more thoroughly tested one. Nothing here is a claim about
other models or firmware.

## The one lever that works

Current and phases are controlled by a `TxProfile` carrying the running
`transactionId`, sent to the connector. Nothing else that was tried has any
effect.

- **Without a profile the car stays at the pilot minimum:** 6 A on Aura, 5 A
  on Dawn. Every transaction therefore needs a profile to charge properly.
- **`numberPhases` switches between one and three phases mid-session** on
  both. The contactor change takes 20–40 s including the car's ramp.
- A changed limit takes effect within 10 s.
- **`stackLevel` should be the box's `ChargeProfileMaxStackLevel`.** The
  highest level wins, and a lower one is `Accepted` and silently shadowed.
- **A profile with the same id replaces the old one**, on both boxes.
- **Profiles survive the server going away, and die with their
  transaction.**
- A limit is a ceiling, not a forecast. Asked for 16 A, one car took 14.9 A
  on three phases and another 15.97 A on one.

## `Accepted` does not mean applied

These are accepted, stored and can be read back, and do nothing on the Aura:

| Setting | Tried | Result |
|---|---|---|
| `TxDefaultProfile` | per connector and on connector 0, `Absolute` and `Relative`, running and new transactions | the car stayed at 6 A |
| `AssignedCurrent` | set and read back | no effect |
| `AssignedPhase` | set and read back | no effect |

`GetCompositeSchedule` answers `NotSupported`, so the box cannot be asked
which limit applies. The gateway keeps its own books and compares them with
`MeterValues`.

## Every new profile interrupts the Aura

Each `SetChargingProfile` makes the session flap `Charging` ↔
`SuspendedEVSE` for about 6 s, also when nothing changed. With a re-send
every 30–60 s about 25 % of the energy was lost. In a later test a changed
current did not pause the car with a three-phase profile, while with a
one-phase profile every profile paused it for about 7 s. The gateway sends a
profile only when it changes or must be refreshed.

`limit: 0` pauses the session (`SuspendedEVSE`) without ending the
transaction. The car charges again about 2 s after the limit is raised.

## After a reconnect

The box does not summarise anything. Running transactions show only as the
`transactionId` in the next `MeterValues`. Aura reconnects with about 3
minutes of backoff; Dawn in 35 s, and without a `BootNotification`.

## Dead connections

A box on 4G looks connected long after it is gone. A Dawn was silent for
sixteen minutes with the socket open, came back from a new address, and the
old socket reported its close eight minutes later. Liveness is therefore the
age of the last message, and cleanup is per connection, not per box.

## The models differ

Capabilities are read from the box, never configured per model:

| Key | Aura | Dawn |
|---|---|---|
| `GetConfigurationMaxKeys` | 3 | 128 |
| `ChargeProfileMaxStackLevel` | 7 | 32 |
| `ChargingScheduleMaxPeriods` | 8 | 100 |
| `MaxChargingProfilesInstalled` | 24 | 6400 |
| `LocalAuthListEnabled` | false | true |
| `LocalAuthorizeOffline` | false | true |

Asking for all keys at once works on both, whatever
`GetConfigurationMaxKeys` says.

## AuthorizationKey over OCPP

Aura takes `AuthorizationKey` hex-encoded and sends the decoded bytes as the
Basic Auth password. A 24-character plain key was `Rejected`; 40 hex
characters were `Accepted`, after which the box closed the socket and
reconnected with Basic Auth. Use a key of ASCII letters and digits and send
`hex(key)`; random bytes fail, since the password is read as UTF-8.
`auth/rotate` does this.

## Smaller things

- The box appends its own id to the configured endpoint.
- Connector 0 is the box itself.
- A remote start works without RFID. On Aura it triggers an `Authorize`
  first (`AuthorizeRemoteTxRequests: true`).
- On Dawn, `chargePointSerialNumber` is not the id it connects with.
- Phases are reported in the box's own order. If the installer rotated the
  phases, the box's L1 is another phase in the building, and a one-phase
  session runs on the box's L1. The gateway does not translate.
- Aura has no clock-aligned meter values: it accepts
  `ClockAlignedDataInterval`, rejects every `MeterValuesAlignedData`, and
  sends nothing at the quarter.
- `ClearChargingProfile` with an id answers `Accepted` or `Unknown`, which
  tells whether the profile existed, and removes it.

## Not tested

`UnlockConnector`, more than `MaxChargingProfilesInstalled` profiles, a car
plugged in while the gateway is down, and the two-period safety-net schedule
on a Dawn.

## Testing a box

Only on a box you may disturb, with nobody else charging.

1. Start the gateway with a key and `SAFETY_NET=off`, and point the box at
   `wss://<host>/OCPP16` behind the proxy, or `ws://<server>:9000/OCPP16` on
   a LAN. Check that it arrived:
   `curl -s 'localhost:8080/chargers?claimed=false' | jq`. If it did not,
   `/events` says why (`unknown_chargepoint` with a `reason`).
2. Claim it: `PUT /chargers/{id} {"name":"Garage 6"}`. Once it connects over
   `wss://`, `POST /chargers/{id}/auth/rotate` gives it a key.
3. `PUT /authorizations/TEST {}`, then `POST …/connectors/1/start
   {"id_tag":"TEST","amps":16,"phases":3,"ttl_s":0}`. Watch `limit_sent`,
   `meter_values` and the verdict in `GET /chargers/{id}`.
4. Change the current and the phases and watch `limit_verification`. Try
   `{"amps":0}`. Repeat a `PUT` with the same values: no `limit_sent` should
   follow.
5. Then the safety net: `SAFETY_NET=on SAFETY_WINDOW_S=180
   REFRESH_INTERVAL_S=60`, a running session, and an energy meter that does
   not depend on the box. Stop the gateway; after three minutes the car
   should drop to 6 A on one phase.

`POST /chargers/{id}/ocpp/{Action}` sends any OCPP call, for finding out
what a box does.
