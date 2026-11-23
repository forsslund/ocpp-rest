"""The documentation the gateway serves: /docs renders /openapi.yaml with a
vendored Redoc. The page, its script and the spec are public, read-only, and
the same files GitHub Pages publishes (.github/workflows/pages.yml)."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

import aiohttp
import yaml

from ocpp_rest import __version__

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "web" / "docs.html").read_text(encoding="utf-8")
SCRIPT = ROOT / "web" / "vendor" / "redoc.standalone.js"
# web/vendor/README.md says how to update the file and this value.
SCRIPT_SHA256 = "dcaf76612bc4a3fbcc923a8966dee2f6146a5f32e5ce1b6f02dd60cbbf89500b"


async def fetch(url: str, **kw):
    async with aiohttp.ClientSession() as s, s.get(url, **kw) as r:
        return r.status, r.headers, await r.read()


def test_vendored_script_is_the_one_recorded():
    assert hashlib.sha256(SCRIPT.read_bytes()).hexdigest() == SCRIPT_SHA256


def test_page_loads_nothing_from_other_hosts():
    urls = re.findall(r'(?:src|href|spec-url)="([^"]+)"', PAGE)
    assert sorted(set(urls)) == ["docs/redoc.standalone.js", "openapi.yaml"]
    # Relative, so the page also works behind a proxy prefix and on Pages.
    assert "default-src 'none'" in PAGE and "script-src 'self'" in PAGE
    assert "<script>" not in PAGE            # no inline script; the policy forbids it anyway


async def test_docs_are_served(service):
    base = service.rest_url
    status, headers, body = await fetch(base + "/docs")
    assert status == 200 and headers["Content-Type"] == "text/html; charset=utf-8"
    assert body.decode() == PAGE

    # The two URLs the page asks for, resolved the way a browser does from /docs.
    status, headers, body = await fetch(base + "/openapi.yaml")
    assert status == 200 and headers["Content-Type"] == "application/yaml; charset=utf-8"
    assert body == (ROOT / "openapi.yaml").read_bytes()
    assert yaml.safe_load(body)["info"]["version"] == __version__

    status, headers, body = await fetch(base + "/docs/redoc.standalone.js")
    assert status == 200 and headers["Content-Type"] == "text/javascript; charset=utf-8"
    assert hashlib.sha256(body).hexdigest() == SCRIPT_SHA256


async def test_docs_need_no_key_and_only_answer_get(service_factory):
    svc = await service_factory(api_key="secret-for-tests")
    for path in ("/docs", "/openapi.yaml", "/docs/redoc.standalone.js"):
        assert (await fetch(svc.rest_url + path))[0] == 200, path
        async with aiohttp.ClientSession() as s, s.post(svc.rest_url + path) as r:
            assert r.status == 405, path
    # Nothing else under /docs is public or served.
    assert (await fetch(svc.rest_url + "/docs/"))[0] == 401
    assert (await fetch(svc.rest_url + "/docs/../.env"))[0] == 401
    assert (await fetch(svc.rest_url + "/chargers"))[0] == 401
