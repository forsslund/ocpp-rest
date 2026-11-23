# Vendored browser assets

Third-party files served by the gateway as they are. Nothing here is built
or edited in this repository.

| File | What | Version | License | Source |
|---|---|---|---|---|
| `redoc.standalone.js` | Redoc, the OpenAPI renderer behind `/docs` | 2.5.4 (published 2026-09-10) | MIT (`redoc.LICENSE`); the libraries bundled inside it are listed in `redoc.standalone.js.LICENSE.txt` (MIT, and DOMPurify under Apache-2.0/MPL-2.0) | `bundles/redoc.standalone.js` in <https://registry.npmjs.org/redoc/-/redoc-2.5.4.tgz> |

SHA-256 of `redoc.standalone.js`:
`dcaf76612bc4a3fbcc923a8966dee2f6146a5f32e5ce1b6f02dd60cbbf89500b`
(`tests/test_docs.py` checks it, so the file cannot change unnoticed).

## Updating Redoc

```bash
curl -sO https://registry.npmjs.org/redoc/-/redoc-<version>.tgz
tar xzf redoc-<version>.tgz
cp package/bundles/redoc.standalone.js package/bundles/redoc.standalone.js.LICENSE.txt web/vendor/
cp package/LICENSE web/vendor/redoc.LICENSE
sha256sum web/vendor/redoc.standalone.js   # into this file and tests/test_docs.py
```

Prefer a version that has been out for a few weeks, and open `/docs` in a
browser afterwards: the page's Content-Security-Policy (`web/docs.html`)
may need to follow what the new version does.
