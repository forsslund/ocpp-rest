# Working in ocpp-rest

Read `README.md` first, then the latest entries in `LOGBOOK.md`. The logbook has the newest entry last: read the end of the file, not the beginning.

ocpp-rest is the gateway between OCPP 1.6J charge points and REST, with an
append-only event log. It is a component of LeanCPMS
(github.com/forsslund/leancpms) but lives in its own repository, because it
is meant to be adopted more widely than the CPMS.

## Rules

- **Keep it minimal and policy-free.** It knows charge points, connectors
  and transactions. It does not know organizations, sites, fuse groups or
  prices, and it does not balance load. Do not move logic into it; the
  control surface per outlet is current limit, number of phases, and phase
  selection where the hardware supports it.
- **The hardware is the truth, not the specification.** Nothing a box says
  is trusted until it shows up in measured values. The lab notes the code
  cites as "underlag §n" are `ocpp-rest-underlag.md` in the lab repository
  `ocpplab`.
- **Never use real serial numbers or box ids** in code, tests, fixtures or
  docs. Simulated boxes are `SIM-*`; the replay fixtures use `SIM-AURA-6`
  and `SIM-DAWN-1`.
- **Every test passes without hardware and without other services.** Run
  them with `uv run pytest`. Use `uv`, never global pip.
- **The lab server (storboxen) is Jonas's own** and free to use during
  development, also as the server for LeanCPMS. Look at what is running
  before restarting anything there.
- **Ask before doing anything against real boxes at the stations.** Real
  drivers charge and pay there. Tests against `tools/simbox.py` need no
  permission.
- **Simplicity first.** Build the smallest thing that solves today's need;
  leave the rest until someone needs it.
- **`openapi.yaml` is the contract** for the REST API and the event log,
  with LeanCPMS and anyone else; `tests/test_openapi.py` holds it to the
  code. Propose changes to it to Jonas and wait.
- **Review.** Before the first release, small changes may go straight to
  `main`; larger changes go as a pull request. After the first release,
  every change is a pull request that Jonas approves.
- **License is not chosen.** It is to be more permissive than LeanCPMS's
  AGPL. Do not add license headers or a LICENSE file until it is decided.
  The repository is private until the gateway runs unattended on real
  hardware.

## Conventions

Code, comments, commit messages, pull request titles and descriptions,
docs and `LOGBOOK.md` in English (the logbook from 2026-10-20; older
entries stay in Swedish; pull requests from 2026-11-18).
After a substantial day's work, append a dated entry to `LOGBOOK.md`: what
was done, what was measured, what it means, what is open.

When `LOGBOOK.md` passes about 1,500 lines, or at the turn of the year, move the oldest entries unchanged to `LOGBOOK-<year>.md` and leave a line at the top saying where they went, so the current file can always be read in one go.

The project lead (Jonas) decides direction but does not review code line by
line, and agents do most of the maintenance. Established choices need no
defence. An unfamiliar choice must be explained: what it is, who else does
it, and what has not been thought through.
