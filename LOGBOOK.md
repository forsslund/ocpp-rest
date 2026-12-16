# Logbook

Newest entry last. Development before 2026-12-16 was logged privately; what
was learned about the hardware is in `docs/hardware.md`.

## 2026-12-16 — prepared for publication (PR, not merged)

- License: MIT.
- The README is an introduction; the reference moved to `docs/`.
- `docs/hardware.md` replaces the private lab notes the code cited.
- A real serial number in two recordings (`tests/fixtures/dawn1.jsonl`,
  `dawn2.jsonl`) is replaced by a `SIM-` value.
- The deploy job in `test.yml` runs only where the repository variable
  `DEPLOY_REPO` is set.

No behaviour changed: in `ocpp_rest/` only comments, docstrings and one
help text.
