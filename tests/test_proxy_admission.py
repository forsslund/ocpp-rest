"""Admission on a public host behind a reverse proxy (2026-10-19: scanners
probed wss://ocpp.… for /.env and friends within a minute of the certificate
appearing, and every probe became an unclaimed charge point)."""

import aiohttp
import websockets

from ocpp_rest.app import client_address
from tests.conftest import Api


def test_client_address_trusts_only_configured_proxies():
    h = {"X-Forwarded-For": "203.0.113.9, 198.51.100.7"}
    assert client_address("10.10.10.1", h, frozenset({"10.10.10.1"})) == "198.51.100.7"
    assert client_address("10.10.10.1", h, frozenset()) == "10.10.10.1"
    assert client_address("192.0.2.1", h, frozenset({"10.10.10.1"})) == "192.0.2.1"
    assert client_address("10.10.10.1", {}, frozenset({"10.10.10.1"})) == "10.10.10.1"


async def test_plain_http_is_not_admitted(service):
    base = service.ocpp_url().replace("ws://", "http://")
    async with aiohttp.ClientSession() as s:
        for path in ("/.env", "/login", "/OCPP16/SIM-PLAIN"):
            async with s.get(base.rsplit("/OCPP16", 1)[0] + path) as r:
                assert r.status == 426
    api = await Api(service.rest_url, service.settings.api_key).open()
    try:
        st, body = await api.get("/chargers?claimed=false")
        assert st == 200 and body["chargers"] == []
        assert await api.events(event="unknown_chargepoint") == []
    finally:
        await api.close()


async def test_boxes_behind_a_trusted_proxy_are_counted_per_box(service_factory):
    """With one new id per address per hour, two boxes behind the proxy both get in."""
    svc = await service_factory(new_ids_per_ip_per_hour=1, trusted_proxies=frozenset({"127.0.0.1"}))
    url = svc.ocpp_url()
    for n in (1, 2):
        async with websockets.connect(f"{url}/SIM-FWD-{n}", subprotocols=["ocpp1.6"],
                                      additional_headers={"X-Forwarded-For": f"198.51.100.{n}"}) as ws:
            await ws.send('[2,"1","Heartbeat",{}]')
            assert (await ws.recv()).startswith("[3,")
    api = await Api(svc.rest_url, svc.settings.api_key).open()
    try:
        c = await api.charger("SIM-FWD-2")
        assert c["remote_address"] == "198.51.100.2"
    finally:
        await api.close()
