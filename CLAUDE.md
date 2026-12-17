# Working in ocpp-rest

Read `README.md` first, then the end of `LOGBOOK.md` (newest entry last).
`CONTRIBUTING.md` applies to agents too.

## Rules

- **Keep it minimal and policy-free.** It knows charge points, connectors
  and transactions, not organizations, sites, fuse groups or prices, and it
  does not balance load. The control surface per outlet is current limit,
  number of phases, and phase selection where the hardware supports it.
- **The hardware is the truth, not the specification.** Nothing a box says
  is trusted until it shows in measured values. What is known is in
  `docs/hardware.md`; keep it to what a user needs, without measurement logs.
- **This repository is public.** Commits, branches, pull requests, issues,
  comments and workflow logs are visible to everyone at once. Write nothing
  about operators, customers, stations, drivers, servers or production.
- **Never use real serial numbers or box ids** in code, tests, fixtures or
  docs. Simulated boxes are `SIM-*`; check every field of a recording.
- **Every test passes without hardware and without other services.** Run
  them with `uv run pytest`. Use `uv`, never global pip.
- **Ask before doing anything against real boxes.** Real drivers charge
  there. Tests against the simulator need no permission.
- **Simplicity first.** Build the smallest thing that solves today's need.
- **`openapi.yaml` is the contract** for the REST API and the event log.
  Propose changes to it to the maintainer and wait.
- **Every change is a pull request** that the maintainer approves.

## Conventions

Everything is written in English. After a substantial day's work, append a
dated entry to `LOGBOOK.md`: what was done, what was measured, what it
means, what is open. No operator, customer or station names. At about 1,500
lines, or at the turn of the year, move the oldest entries unchanged to
`LOGBOOK-<year>.md`.

The maintainer decides direction but does not review line by line.
Established choices need no defence; an unfamiliar choice must be explained:
what it is, who else does it, and what has not been thought through.
