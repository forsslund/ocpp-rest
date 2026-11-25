"""The documentation the gateway serves: /docs renders /openapi.yaml with a
vendored Swagger UI. The page, its assets and the spec are public, static,
and the same files GitHub Pages publishes (.github/workflows/pages.yml)."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

import aiohttp
import yaml

from ocpp_rest import __version__
from ocpp_rest.rest import DOCS_ASSETS

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
PAGE = (WEB / "docs.html").read_text(encoding="utf-8")
INITIALIZER = (WEB / "swagger-initializer.js").read_text(encoding="utf-8")
# web/vendor/README.md says how to update the files and these values.
VENDORED_SHA256 = {
    "swagger-ui-bundle.js": "b164c5a22535e40dae08c00271674a67e437ec195098c55fcedf8ffac7ac3c88",
    "swagger-ui.css": "7eb9f5a125e4bc9b3f0b71869b66d1a3d7c501f972f53d44ef91c2ae6c5bda5e",
}
ASSET_PATHS = ("/docs/swagger-ui-bundle.js", "/docs/swagger-ui.css", "/docs/swagger-initializer.js")


async def fetch(url: str, **kw):
    async with aiohttp.ClientSession() as s, s.get(url, **kw) as r:
        return r.status, r.headers, await r.read()


def test_vendored_files_are_the_ones_recorded():
    for name, sha in VENDORED_SHA256.items():
        assert hashlib.sha256((WEB / "vendor" / name).read_bytes()).hexdigest() == sha, name
    # Nothing else is vendored, and the licences are beside the files.
    assert sorted(p.name for p in (WEB / "vendor").iterdir()) == [
        "README.md", "swagger-ui-bundle.js", "swagger-ui-bundle.js.LICENSE.txt",
        "swagger-ui.LICENSE", "swagger-ui.NOTICE", "swagger-ui.css"]


def test_page_loads_nothing_from_other_hosts():
    urls = re.findall(r'(?:src|href)="([^"]+)"', PAGE)
    # Relative, so the page also works behind a proxy prefix and on Pages.
    # "data:," is the empty icon that keeps browsers from asking for /favicon.ico.
    assert sorted(set(urls)) == ["data:,", "docs/swagger-initializer.js", "docs/swagger-ui-bundle.js",
                                 "docs/swagger-ui.css", "openapi.yaml"]
    assert ('content="default-src \'none\'; script-src \'self\'; style-src \'self\'; connect-src \'self\'; '
            'img-src \'self\' data:; base-uri \'none\'; form-action \'none\'"') in PAGE
    # Nothing inline; the policy forbids it anyway.
    assert "<script>" not in PAGE and "<style" not in PAGE and " style=" not in PAGE
    # The page's assets are exactly the ones the gateway serves.
    assert tuple(DOCS_ASSETS) == ASSET_PATHS


def test_page_calls_only_its_own_gateway_and_is_read_only_elsewhere():
    assert 'url: "openapi.yaml"' in INITIALIZER             # relative, as in the page
    # A gateway serves the page at /docs: there "Try it out" is on and aimed
    # at that gateway. Elsewhere (GitHub Pages): no "Try it out", no Authorize.
    assert r'var onGateway = /\/docs$/.test(window.location.pathname);' in INITIALIZER
    assert 'supportedSubmitMethods: onGateway ? ["get", "put", "post", "delete", "patch"] : []' in INITIALIZER
    assert "plugins: [onGateway ? ThisGatewayAsServer : NoAuthorizeButton]" in INITIALIZER
    assert "persistAuthorization" not in INITIALIZER        # the key is not stored in the browser
    assert "validatorUrl: null" in INITIALIZER              # no badge from validator.swagger.io
    assert not re.search(r"https?://", INITIALIZER)
    assert 'id="read-only-note" hidden' in PAGE             # the note shows only where it is true


async def test_docs_are_served(service):
    base = service.rest_url
    status, headers, body = await fetch(base + "/docs")
    assert status == 200 and headers["Content-Type"] == "text/html; charset=utf-8"
    assert body.decode() == PAGE

    # The URLs the page asks for, resolved the way a browser does from /docs.
    status, headers, body = await fetch(base + "/openapi.yaml")
    assert status == 200 and headers["Content-Type"] == "application/yaml; charset=utf-8"
    assert body == (ROOT / "openapi.yaml").read_bytes()
    assert yaml.safe_load(body)["info"]["version"] == __version__

    status, headers, body = await fetch(base + "/docs/swagger-ui-bundle.js")
    assert status == 200 and headers["Content-Type"] == "text/javascript; charset=utf-8"
    assert hashlib.sha256(body).hexdigest() == VENDORED_SHA256["swagger-ui-bundle.js"]

    status, headers, body = await fetch(base + "/docs/swagger-ui.css")
    assert status == 200 and headers["Content-Type"] == "text/css; charset=utf-8"
    assert hashlib.sha256(body).hexdigest() == VENDORED_SHA256["swagger-ui.css"]

    status, headers, body = await fetch(base + "/docs/swagger-initializer.js")
    assert status == 200 and headers["Content-Type"] == "text/javascript; charset=utf-8"
    assert body.decode() == INITIALIZER
    assert headers["X-Content-Type-Options"] == "nosniff" and headers["Cache-Control"] == "no-cache"


async def test_docs_need_no_key_and_only_answer_get(service_factory):
    svc = await service_factory(api_key="secret-for-tests")
    for path in ("/docs", "/openapi.yaml", *ASSET_PATHS):
        assert (await fetch(svc.rest_url + path))[0] == 200, path
        async with aiohttp.ClientSession() as s, s.post(svc.rest_url + path) as r:
            assert r.status == 405, path
    # Nothing else under /docs is public or served.
    assert (await fetch(svc.rest_url + "/docs/"))[0] == 401
    assert (await fetch(svc.rest_url + "/docs/../.env"))[0] == 401
    assert (await fetch(svc.rest_url + "/docs/redoc.standalone.js"))[0] == 401
    assert (await fetch(svc.rest_url + "/chargers"))[0] == 401
