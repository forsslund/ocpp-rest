# Vendored browser assets

Third-party files served by the gateway as they are. Nothing here is built
or edited in this repository.

| File | What | Version | License | Source |
|---|---|---|---|---|
| `swagger-ui-bundle.js` | Swagger UI, the OpenAPI renderer behind `/docs` | 5.36.0 (published 2026-11-23) | Apache-2.0 (`swagger-ui.LICENSE`, `swagger-ui.NOTICE`); the libraries bundled inside it are listed in `swagger-ui-bundle.js.LICENSE.txt` (MIT, BSD-3-Clause, and DOMPurify under Apache-2.0/MPL-2.0) | `swagger-ui-bundle.js` in <https://registry.npmjs.org/swagger-ui-dist/-/swagger-ui-dist-5.36.0.tgz> |
| `swagger-ui.css` | its stylesheet | same | same | `swagger-ui.css` in the same tarball |

SHA-256:

- `swagger-ui-bundle.js`:
  `b164c5a22535e40dae08c00271674a67e437ec195098c55fcedf8ffac7ac3c88`
- `swagger-ui.css`:
  `7eb9f5a125e4bc9b3f0b71869b66d1a3d7c501f972f53d44ef91c2ae6c5bda5e`

(`tests/test_docs.py` checks both, so the files cannot change unnoticed.)

The rest of the package is left out on purpose: the page uses the plain
layout, so it needs no `swagger-ui-standalone-preset.js`, and it has no
favicon. The script that starts Swagger UI with this project's settings is
ours and lives outside this directory: `web/swagger-initializer.js`.

## Updating Swagger UI

```bash
curl -sO https://registry.npmjs.org/swagger-ui-dist/-/swagger-ui-dist-<version>.tgz
tar xzf swagger-ui-dist-<version>.tgz
cp package/swagger-ui-bundle.js package/swagger-ui-bundle.js.LICENSE.txt package/swagger-ui.css web/vendor/
cp package/LICENSE web/vendor/swagger-ui.LICENSE
cp package/NOTICE web/vendor/swagger-ui.NOTICE
sha256sum web/vendor/swagger-ui-bundle.js web/vendor/swagger-ui.css   # into this file and tests/test_docs.py
```

Prefer a version that has been out for a few weeks, and open `/docs` in a
browser afterwards with the console open: the page's Content-Security-Policy
(`web/docs.html`) may need to follow what the new version does.
