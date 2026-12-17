# Contributing

Issues and pull requests are welcome, in English. Reports of how other
charge points behave are especially useful.

- **Open an issue before a larger change.** The gateway is kept small on
  purpose: sites, prices, users and load balancing belong in what is built
  on top of it.
- **Run the tests** with `uv run pytest`. They need no hardware and no other
  services ([docs/development.md](docs/development.md)).
- **`openapi.yaml` is the contract.** The tests hold it to the code. Say so
  clearly in the pull request if a change touches it.
- **Never include real serial numbers, box ids, keys or RFID tags** in code,
  tests, logs or issues. Use `SIM-*`. Wire logs contain all of these.
- Say which box and firmware a hardware claim was measured on.

Contributions are accepted under the project's [MIT license](LICENSE). There
is no separate contributor agreement.
