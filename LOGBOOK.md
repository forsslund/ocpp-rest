# Logbook

Newest entry last. Entries before 2026-12-16 are in the git history.

## 2026-12-16 — prepared for publication (PR, not merged)

MIT license, shorter documentation in `docs/`, internal names and a real
serial number removed. The deploy job needs the repository variable
`DEPLOY_REPO`. No behaviour changed.

## 2026-12-16 — a hung remote start is released (#20)

An Aura can leave a connector in `Preparing` for good when both connectors
are started remotely and no cable comes. The gateway now releases it with
`ChangeAvailability`; see `docs/behaviour.md`. New setting
`HUNG_START_MARGIN_S`, new table `operative_owed`. Tested against the
simulator only.

## 2026-12-20 — the event `no_current` (draft PR, not merged)

When a ChargeAmps box accepts a limit but stays in `SuspendedEVSE`, the
gateway asks it why (`DataTransfer` ChargingLimitations) and logs the answer
as the new event `no_current`; see `docs/behaviour.md`. New setting
`NO_CURRENT_AFTER_S`, new simulator option `cable_fault`. `openapi.yaml`: the
new event only.

Measured on an Aura (fw 155): in a failed charge every limit was 6 A or more
except `Cable Limit`, 0. A free connector also shows 0. Open: what it shows in
a normal charge. Until that is measured the cause `cable` is a reading, not a
fact, and the PR stays a draft. The gateway's own asking has run against the
simulator only.
