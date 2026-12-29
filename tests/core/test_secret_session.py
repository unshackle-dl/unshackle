"""No client of a server that the user configures sends its API key or its request body to another host on a redirect.

A vault is the exception: its address can forward to another host.

Two loopback servers stand for the two hosts: ``127.0.0.1`` is the configured one, and ``localhost`` the other one.
"""

from __future__ import annotations

import asyncio
import copy
import threading
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import pytest
import requests
from aiohttp import web
from requests.adapters import HTTPAdapter
from yarl import URL

from unshackle.core.cdm.custom_remote_cdm import CustomRemoteCDM
from unshackle.core.cdm.decrypt_labs_remote_cdm import DecryptLabsRemoteCDM
from unshackle.core.cdm.unprobed_remote_cdm import UnprobedPlayReadyRemoteCdm, UnprobedWidevineRemoteCdm
from unshackle.core.config import config
from unshackle.core.remote_channel import ServerMessages, WebSocketChannel
from unshackle.core.remote_service import RemoteClient, RemoteError
from unshackle.core.secret_session import is_other_host
from unshackle.core.tunnel import TunnelClient
from unshackle.vaults.HTTP import HTTP

pytestmark = pytest.mark.unit

KEY = "EXAMPLE-key"
KID = "00112233445566778899aabbccddeeff"
REFUSED = r"^[^\n]*Refused a redirect to another host, from http://127\.0\.0\.1:\d+ to http://localhost:\d+[^\n?]*$"


class Hosts:
    """Any host answers ``/moved``, and redirects each other path to its ``next`` query value, else to ``location``."""

    def __init__(self) -> None:
        self.status = 307
        self.location = ""
        self.location_header = "Location"
        self.needs_key = False
        self.moved: list[tuple[str, bytes]] = []
        self.loop = asyncio.new_event_loop()
        self.runners: list[web.AppRunner] = []
        self.home, self.other = (self.loop.run_until_complete(self.start()) for _ in range(2))
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    async def start(self) -> int:
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.answer)
        runner = web.AppRunner(app, shutdown_timeout=1)
        self.runners.append(runner)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        return int(runner.addresses[0][1])

    async def answer(self, request: web.Request) -> web.StreamResponse:
        body = await request.read()
        if request.path != "/moved":
            location = request.query.get("next", self.location)
            return web.Response(status=self.status, headers={self.location_header: location})
        self.moved.append((str(dict(request.headers)), body))
        if self.needs_key and KEY not in self.moved[-1][0]:
            return web.json_response({"message": "Secret Key is Invalid."}, status=401)
        if request.headers.get("Upgrade", "").lower() != "websocket":
            return web.json_response({})
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"id": "tunnel-1"})
        async for _ in ws:
            pass
        return ws

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.home}"

    def redirect(self, status: int, same_host: bool) -> None:
        self.status = status
        self.location = f"{self.url}/moved" if same_host else f"http://localhost:{self.other}/moved?token=EXAMPLE"

    async def stop(self) -> None:
        for runner in self.runners:
            await runner.cleanup()

    def close(self) -> None:
        asyncio.run_coroutine_threadsafe(self.stop(), self.loop).result(5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


@pytest.fixture
def hosts() -> Iterator[Hosts]:
    hosts = Hosts()
    yield hosts
    hosts.close()


def remote(url: str) -> requests.Session:
    return RemoteClient(url, KEY).session


def remote_next_header(url: str) -> requests.Session:
    client = RemoteClient(url, KEY, ["X-Example-Key", "x-other-key"])
    session = client.session
    assert client.next_auth_header()
    return session


def decrypt_labs(url: str) -> requests.Session:
    return DecryptLabsRemoteCDM(KEY, url)._http_session


def custom(url: str) -> requests.Session:
    auth = {"type": "header", "header_name": "X-Example-Key", "key": KEY}
    return CustomRemoteCDM(url, auth=auth)._http_session


def custom_headers(url: str) -> requests.Session:
    return CustomRemoteCDM(url, auth={"type": "body", "custom_headers": {"X-Example-Key": KEY}})._http_session


def native_widevine(url: str) -> requests.Session:
    return UnprobedWidevineRemoteCdm("ANDROID", 4464, 3, url, KEY, "dev")._RemoteCdm__session


def native_playready(url: str) -> requests.Session:
    return UnprobedPlayReadyRemoteCdm(3000, url, KEY, "dev")._RemoteCdm__session


each_client = pytest.mark.parametrize(
    "make",
    [
        remote,
        remote_next_header,
        decrypt_labs,
        custom,
        custom_headers,
        native_widevine,
        native_playready,
    ],
)


@each_client
@pytest.mark.parametrize("method, status", [("GET", 307), ("POST", 302)])
def test_a_redirect_to_another_host_drops_the_key(
    make: Callable[[str], requests.Session], method: str, status: int, hosts: Hosts
) -> None:
    hosts.redirect(status, same_host=False)
    make(hosts.url).request(method, hosts.url, data=b"login" if method == "POST" else None, timeout=5)
    ((headers, body),) = hosts.moved
    assert KEY not in headers
    assert body == b""


@each_client
@pytest.mark.parametrize("status", [307, 308])
def test_a_body_never_goes_to_another_host(make: Callable[[str], requests.Session], status: int, hosts: Hosts) -> None:
    hosts.redirect(status, same_host=False)
    with pytest.raises(requests.RequestException, match=REFUSED):
        make(hosts.url).post(hosts.url, json={"login": "EXAMPLE"}, timeout=5)
    assert hosts.moved == []


@each_client
@pytest.mark.parametrize("status", [307, 308])
def test_a_same_host_redirect_keeps_the_key_and_the_body(
    make: Callable[[str], requests.Session], status: int, hosts: Hosts
) -> None:
    hosts.redirect(status, same_host=True)
    assert make(hosts.url).post(hosts.url, data=b"login", timeout=5).ok
    ((headers, body),) = hosts.moved
    assert KEY in headers
    assert body == b"login"


def test_an_https_upgrade_of_the_same_host_keeps_the_key_and_the_body(hosts: Hosts) -> None:
    """The adapter stands for the default ports: ``http://127.0.0.1`` redirects, and ``https`` is the second server."""
    ports = {"http": hosts.home, "https": hosts.other}

    class DefaultPorts(HTTPAdapter):
        def send(self, request: requests.PreparedRequest, *args: Any, **kwargs: Any) -> requests.Response:
            wire = request.copy()
            parts = urlsplit(str(request.url))
            wire.url = f"http://127.0.0.1:{ports[parts.scheme]}{parts.path}"
            response = super().send(wire, *args, **kwargs)
            response.request, response.url = request, str(request.url)
            return response

    hosts.status, hosts.location = 308, "https://127.0.0.1/moved"
    client = RemoteClient("http://127.0.0.1", KEY)
    for scheme in ports:
        client.session.mount(f"{scheme}://", DefaultPorts())
    assert client.post("/api/session/create", {"login": "EXAMPLE"}) == {}
    ((headers, body),) = hosts.moved
    assert KEY in headers
    assert b"EXAMPLE" in body


@pytest.mark.parametrize("debug_requests", [False, True])
def test_the_remote_client_names_the_refused_redirect(
    debug_requests: bool, hosts: Hosts, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "debug_requests", debug_requests)
    hosts.redirect(307, same_host=False)
    with pytest.raises(RemoteError, match=REFUSED):
        RemoteClient(hosts.url, KEY).post("/api/session/create", {"credentials": "EXAMPLE"})
    assert hosts.moved == []


def test_a_server_that_moved_is_named_and_the_key_is_not_blamed(hosts: Hosts) -> None:
    hosts.needs_key = True
    hosts.redirect(308, same_host=False)
    client = RemoteClient(hosts.url, KEY)
    with pytest.raises(RemoteError, match=r"redirects to http://localhost:\d+, which gets no API key \(HTTP 401\)$"):
        client.get("/api/services")
    assert len(hosts.moved) == 1
    hosts.redirect(308, same_host=True)
    assert client.get("/api/services") == {}


def test_a_redirect_to_a_port_that_is_no_port_is_another_host() -> None:
    assert is_other_host("http://127.0.0.1", "http://127.0.0.1:99999")


@pytest.mark.parametrize("status", [307, 308])
def test_a_vault_follows_a_redirect_to_another_host_with_its_key(status: int, hosts: Hosts) -> None:
    hosts.redirect(status, same_host=False)
    assert HTTP("EXAMPLE", hosts.url, api_key=KEY, api_mode="decrypt_labs").get_key(KID, "EXAMPLE") is None
    with pytest.raises(ValueError, match="API returned an error"):
        HTTP("EXAMPLE", hosts.url, password=KEY, api_mode="json").get_key(KID, "EXAMPLE")
    (labs_headers, labs_body), (_, json_body) = hosts.moved
    assert KEY in labs_headers and KID.encode() in labs_body
    assert KEY.encode() in json_body and KID.encode() in json_body


def test_a_call_that_follows_no_redirect_still_gets_the_redirect_answer(hosts: Hosts) -> None:
    hosts.redirect(307, same_host=False)
    assert remote(hosts.url).post(hosts.url, data=b"login", allow_redirects=False, timeout=5).status_code == 307
    assert hosts.moved == []


def open_tunnel(url: str, header: str = "X-Secret-Key") -> None:
    client = TunnelClient(url, {header: KEY})
    try:
        assert client.start(5) == "tunnel-1"
    finally:
        client.stop()


def open_session_channel(url: str, header: str = "X-Secret-Key") -> None:
    lifetime = SimpleNamespace(require_session=lambda: "session-1", require_open=lambda: None)
    service: Any = SimpleNamespace(
        client=RemoteClient(url, KEY, [header]), lifetime=lifetime, service_tag="EXAMPLE", local_cdm=None
    )
    channel = WebSocketChannel(ServerMessages(service))
    try:
        channel.open(5)
    finally:
        channel.close()


each_websocket = pytest.mark.parametrize("connect", [open_tunnel, open_session_channel])


@each_websocket
def test_a_websocket_never_follows_a_redirect_to_another_host(connect: Callable[[str], None], hosts: Hosts) -> None:
    hosts.redirect(307, same_host=False)
    with pytest.raises((ConnectionError, RemoteError), match=REFUSED):
        connect(hosts.url)
    assert hosts.moved == []


@each_websocket
def test_a_websocket_keeps_the_key_on_a_same_host_redirect(connect: Callable[[str], None], hosts: Hosts) -> None:
    hosts.redirect(307, same_host=True)
    connect(hosts.url)
    ((headers, _),) = hosts.moved
    assert KEY in headers


@pytest.fixture
def every_origin(hosts: Hosts, monkeypatch: pytest.MonkeyPatch) -> Hosts:
    """One server that answers the WebSocket client for every host, port and scheme, with no TLS on the wire."""

    class EveryOrigin(aiohttp.TCPConnector):
        async def connect(self, req: aiohttp.ClientRequest, *args: Any, **kwargs: Any) -> Any:
            wire = copy.copy(req)
            wire.url = URL(hosts.url)
            return await super().connect(wire, *args, **kwargs)

    monkeypatch.setattr("aiohttp.client.TCPConnector", EveryOrigin)
    return hosts


@each_websocket
@pytest.mark.parametrize("header", ["Authorization", "X-Secret-Key"])
def test_a_websocket_keeps_the_key_on_an_https_upgrade_of_the_same_host(
    connect: Callable[[str, str], None], header: str, every_origin: Hosts
) -> None:
    every_origin.location = "https://server.example/moved"
    connect("http://server.example", header)
    ((headers, _),) = every_origin.moved
    assert KEY in headers


@each_websocket
@pytest.mark.parametrize(
    "url, location",
    [
        ("http://server.example", "https://other.example/moved"),
        ("http://server.example", "http://server.example:8080/moved"),
        ("http://server.example", "https://server.example:8443/moved"),
        ("https://server.example", "http://server.example/moved"),
    ],
)
def test_a_websocket_sends_no_key_to_another_origin(
    connect: Callable[[str, str], None], url: str, location: str, every_origin: Hosts
) -> None:
    every_origin.location = location
    with pytest.raises((ConnectionError, RemoteError), match="Refused a redirect to another host"):
        connect(url, "Authorization")
    assert every_origin.moved == []


@each_websocket
@pytest.mark.parametrize(
    "status, location_header, target",
    [
        (301, "Location", "http://server.example/moved"),
        (302, "Location", "http://server.example/moved"),
        (303, "Location", "http://server.example/moved"),
        (307, "Location", "HTTP://server.example/moved"),
        (307, "URI", "http://server.example/moved"),
        (308, "Location", "http://server.example/moved"),
    ],
)
def test_a_websocket_refuses_a_step_from_https_back_to_http(
    connect: Callable[[str], None], status: int, location_header: str, target: str, every_origin: Hosts
) -> None:
    every_origin.status, every_origin.location_header = status, location_header
    every_origin.location = f"https://server.example/?next={target}"
    with pytest.raises((ConnectionError, RemoteError), match="from https://server.example to http://server.example"):
        connect("http://server.example")
    assert every_origin.moved == []


@each_websocket
def test_a_websocket_follows_a_relative_redirect_on_https(connect: Callable[[str], None], every_origin: Hosts) -> None:
    every_origin.location = "https://server.example/?next=/moved"
    connect("http://server.example")
    ((headers, _),) = every_origin.moved
    assert KEY in headers


@each_websocket
@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("location", ["", "http://[", "http:/moved"])
def test_a_websocket_stops_at_a_redirect_on_https_with_no_usable_location(
    connect: Callable[[str], None], location: str, every_origin: Hosts
) -> None:
    every_origin.location = f"https://server.example/?next={location}"
    with pytest.raises((ConnectionError, RemoteError)):
        connect("http://server.example")
    assert every_origin.moved == []
