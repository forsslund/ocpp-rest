# Vendored browser assets

Third-party files served by the gateway as they are. Nothing here is built
or edited in this repository.

| File | What | Version | License | Source |
|---|---|---|---|---|
| `swagger-ui-bundle.js` | Swagger UI, the OpenAPI renderer behind `/docs` | 5.34.1 (published 2026-10-30) | Apache-2.0 (`swagger-ui.LICENSE`, `swagger-ui.NOTICE`); the libraries bundled inside it are listed in `swagger-ui-bundle.js.LICENSE.txt` (MIT, BSD-3-Clause, and DOMPurify under Apache-2.0/MPL-2.0) | `swagger-ui-bundle.js` in <https://registry.npmjs.org/swagger-ui-dist/-/swagger-ui-dist-5.34.1.tgz> |
| `swagger-ui.css` | its stylesheet | same | same | `swagger-ui.css` in the same tarball |

SHA-256:

- `swagger-ui-bundle.js`:
  `36eeb4d5640b9c036b1d0f854499af1cceebbdb260b790a03a18be5e8488fbf5`
- `swagger-ui.css`:
  `c3cfe8248c4b0b89673600fb829924eafbac6de4bc4b2b06f5f5243483074d0a`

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
