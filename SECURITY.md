# Security

Please report vulnerabilities privately, with **Report a vulnerability**
under the repository's Security tab, not in a public issue.

Fixes are made on `main`; there are no maintained older versions yet.

When running the gateway: put it behind a reverse proxy with TLS, set
`OCPP_REST_API_KEY`, and give every box a key
([docs/deployment.md](docs/deployment.md)). Known limits of box
authentication are listed in
[docs/admission.md](docs/admission.md#keys-over-ocpp).
