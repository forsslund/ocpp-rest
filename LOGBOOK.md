# Logbook

Newest entry last. Development before 2026-12-16 was logged privately.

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
