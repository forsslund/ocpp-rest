# Hardware

Tested with ChargeAmps Aura (firmware 155) and, more briefly, ChargeAmps
Dawn (firmware 1.7.5). Other boxes that speak OCPP 1.6J may work; please
report what you find.

What these boxes do, and the gateway is built around:

- **Only a `TxProfile` with the running `transactionId` sets a limit.**
  `TxDefaultProfile` and the boxes' own current and phase settings are
  accepted and ignored. Without a profile the car gets 5–6 A.
- **`Accepted` proves nothing.** The box cannot be asked which limit applies
  (`GetCompositeSchedule` is not supported), so limits are checked against
  `MeterValues`.
- **The highest `stackLevel` wins.** A lower one is accepted and has no
  effect, so the box's maximum is used.
- **Every `SetChargingProfile` pauses an Aura for about 6 s.** Profiles are
  sent only when needed.
- **A reconnecting box does not say what is running.** It shows in the next
  `MeterValues`. Dawn also skips `BootNotification`.
- **A dead 4G connection can look open for many minutes.** Liveness is the
  age of the last message.
- **Two remote starts can hang an Aura connector.** If the second connector is
  started within `ConnectionTimeOut` of the first and no cable is plugged in,
  the first stays in `Preparing`. The gateway
  [releases it](behaviour.md#hung-remote-starts).
- **An Aura can say why it gives no current,** if asked while it happens:
  `DataTransfer` with `vendorId` `com.chargeamps` and `messageId`
  `ChargingLimitations` lists each connector's limits. In a failed charge
  every limit was 6 A or more except `Cable Limit`, which was 0. Not verified:
  a free connector also shows `Cable Limit` 0, and the value in a normal
  charge has not been measured. The gateway
  [asks by itself](behaviour.md#no-current).
- **Phases are in the box's own order.** If the installer rotated them, the
  box's L1 is another phase in the building.
- **Aura wants `AuthorizationKey` hex-encoded.** `auth/rotate` does that.

Not tried on hardware: `UnlockConnector`, the safety net on a Dawn, and the
gateway's own release of a hung connector (the two calls were tried by hand).

To find out what another box does, send it any OCPP call with
`POST /chargers/{id}/ocpp/{Action}` and read the traffic in `/wire`.
