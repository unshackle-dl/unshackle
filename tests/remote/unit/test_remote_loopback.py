"""The real remote client against the real server routes, over HTTP on a loopback port."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Semaphore, Thread
from types import SimpleNamespace
from typing import Any

import aiohttp
import click
import pytest
import requests
from aiohttp import web
from langcodes import Language

from tests.remote.sessions import stub_service_build
from tests.remote.unit.test_tunnel import wait_until
from unshackle.core import remote_channel, remote_service
from unshackle.core.api import handlers, routes, session_store
from unshackle.core.api.client_presence import LEFT_LIMIT
from unshackle.core.api.errors import APIError
from unshackle.core.api.handlers import api_key_authentication
from unshackle.core.api.routes import cors_middleware, no_5xx_middleware, setup_routes
from unshackle.core.cdm import client_relay
from unshackle.core.config import config
from unshackle.core.console import console, qr_text
from unshackle.core.remote_channel import WebSocketChannel
from unshackle.core.remote_protocol import CHANNEL_ROUTE, SESSION_ROUTE, TITLES_ROUTE, APIErrorCode, ClientErrorKind
from unshackle.core.remote_service import RemoteError, RemoteService
from unshackle.core.service import Service
from unshackle.core.session import RnetSession, record_requests
from unshackle.core.title_source import TitleSource
from unshackle.core.titles.movie import Movie, Movies
from unshackle.core.tracks import Audio, Chapters, Tracks
from unshackle.core.tracks.track import Track
from unshackle.core.utilities import close_debug_logger, init_debug_logger

pytestmark = pytest.mark.unit

KEY = "loopback-key"
OTHER_KEY = "other-key"
CODE = "1234"


class StubService:
    """The server side of the remote session: a login that asks for a code, three titles, one audio track each.

    A test puts extra service work in ``hooks``: "titles" runs inside get_titles, on the service thread.
    """

    logins = 0
    hooks: dict[str, Callable[[StubService], None]] = {}

    def __init__(self, beats: Semaphore) -> None:
        self.beats = beats
        self.log = logging.getLogger("stub-server")
        self.session = requests.Session()
        self.cache = None
        self._input_bridge: Any = None
        StubService.logins += 1
        self.login = StubService.logins
        if hook := self.hooks.get("init"):
            hook(self)

    def authenticate(self, cookies: Any, credential: Any) -> None:
        if self._input_bridge.request_input("Enter the EXAMPLE code") != CODE:
            raise ValueError("wrong code")
        self.log.info(f"Logged in to EXAMPLE, login {self.login}")

    def get_titles(self) -> Movies:
        if hook := self.hooks.get("titles"):
            hook(self)
        return Movies(
            [Movie(id_=f"example-{n}", service=StubService, name=f"Example {n}", year=2024) for n in (1, 2, 3)]
        )

    def get_tracks(self, title: Movie) -> Tracks:
        """Answer after the route sent its first heartbeat, so every tracks call outlasts one interval."""
        assert self.beats.acquire(timeout=10), "the tracks route sent no heartbeat"
        if title.id == "example-3":
            raise ValueError("No tracks for OTHER region")
        audio = Audio(
            url=f"https://cdn.example/{title.id}.m4a",
            language=Language.get("en"),
            descriptor=Track.Descriptor.URL,
            codec=Audio.Codec.AAC,
            bitrate=128_000,
            channels=2,
            id_=f"{title.id}-login{self.login}",
        )
        return Tracks([audio])

    def get_chapters(self, title: Movie) -> Chapters:
        return Chapters()

    def decrypts_samples(self, track: Any) -> bool:
        return False

    def get_widevine_license(self, *, challenge: bytes, title: Movie, track: Any, **_: Any) -> bytes:
        """Make one call on the client's CDM, as a service with a CDM-based licence step does."""
        return json.dumps(self._input_bridge.request_cdm({"op": "close", "session": "EXAMPLE"})).encode()

    fairplay_bridge = TitleSource.fairplay_bridge


@pytest.fixture
def server(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Iterator[SimpleNamespace]:
    """The real route table and API key middleware on a loopback port, with the stub as the only service.

    A test parametrized with ``server=False`` gets a gateway in front of it that answers the channel upgrade with 502.
    """
    refuse = not getattr(request, "param", True)
    beats = Semaphore(0)
    seen: list[tuple[str, str, int]] = []
    bodies: list[tuple[str, bytes]] = []

    class CountedHeartbeat(web.StreamResponse):
        """Count the first heartbeat of each tracks request; aiohttp calls prepare again when the handler returns."""

        async def prepare(self, request: web.BaseRequest) -> Any:
            first = not self.prepared
            writer = await super().prepare(request)
            if first and request.path.endswith("/tracks"):
                beats.release()
            return writer

    @web.middleware
    async def record(request: web.Request, handler: Any) -> web.StreamResponse:
        if refuse and request.path.endswith("/channel"):
            seen.append((request.method, request.path, 502))
            return web.Response(status=502, text="Bad gateway")
        try:
            response = await handler(request)
        except web.HTTPException as e:
            seen.append((request.method, request.path, e.status))
            raise
        seen.append((request.method, request.path, response.status))
        if isinstance(response, web.Response) and response.body is not None:
            bodies.append((request.path, bytes(response.body)))  # type: ignore[arg-type]
        return response

    StubService.logins = 0
    monkeypatch.setattr(StubService, "hooks", {})
    monkeypatch.setattr(routes, "HEARTBEAT_INTERVAL", 0.02)
    monkeypatch.setattr(routes.web, "StreamResponse", CountedHeartbeat)
    monkeypatch.setattr(remote_channel, "AUTH_POLL_INTERVAL", 0.01)
    monkeypatch.setattr(remote_service, "REOPEN_WAIT", 5.0)
    monkeypatch.setattr(session_store, "session_store", None)
    monkeypatch.setattr(config, "serve", {"session_ttl": 1.5})
    monkeypatch.setattr(config, "credentials", {})
    monkeypatch.setattr(config.directories, "cache", tmp_path / "cache")
    monkeypatch.setattr(config.directories, "cookies", tmp_path / "cookies")
    monkeypatch.setattr(handlers, "validate_service", lambda service, request=None: service)
    monkeypatch.setattr(handlers, "resolve_handler_proxy", lambda *args: (None, []))
    monkeypatch.setattr(handlers, "server_account_for", lambda *args: False)
    monkeypatch.setattr(handlers.Services, "load", lambda service: StubService)
    stub_service_build(monkeypatch, lambda: StubService(beats))

    app = web.Application(middlewares=[record, cors_middleware, no_5xx_middleware, api_key_authentication])
    app["config"] = {"users": [KEY, OTHER_KEY]}
    setup_routes(app, remote_only=True)

    async def close_store(_: web.Application) -> None:
        await session_store.get_session_store().close()

    app.on_cleanup.append(close_store)
    loop = asyncio.new_event_loop()
    runner = web.AppRunner(app)
    loop.run_until_complete(runner.setup())
    site = web.TCPSite(runner, "127.0.0.1", 0)
    loop.run_until_complete(site.start())
    thread = Thread(target=loop.run_forever, daemon=True)
    thread.start()
    host, port = runner.addresses[0][:2]
    try:
        yield SimpleNamespace(url=f"http://{host}:{port}", loop=loop, seen=seen, bodies=bodies)
    finally:
        asyncio.run_coroutine_threadsafe(runner.cleanup(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(10)
        loop.close()


def make_client(url: str, cdm: Any = None) -> RemoteService:
    """A client whose first candidate header is not the one the server reads, so it must move to the second."""
    obj = SimpleNamespace(cdm=cdm, cdm_entry=False, proxy_providers=[])
    parent = click.Context(click.Command("dl"), obj=obj)
    parent.params = {"no_proxy": True}
    ctx = click.Context(click.Command("EXAMPLE"), parent=parent, obj=obj)
    service = RemoteService(ctx, "EXAMPLE", "example-1", url, KEY, {"_auth_headers": ["X-Api-Key", "X-Secret-Key"]})
    service._input_bridge = SimpleNamespace(request_input=lambda prompt, qr=None: CODE)
    return service


def forget(server: SimpleNamespace, session_id: str) -> None:
    """Drop the session on the server, as a restart does."""
    store = session_store.get_session_store()
    asyncio.run_coroutine_threadsafe(store.delete(session_id), server.loop).result(10)


def on_loop(server: SimpleNamespace, coroutine: Any) -> Any:
    return asyncio.run_coroutine_threadsafe(coroutine, server.loop).result(10)


def count(server: SimpleNamespace, method: str, route: str, session_id: str | None = None) -> int:
    """The requests the server saw for one route; without a session id, for any session."""
    if session_id is None:
        prefix, _, suffix = route.partition("{session_id}")
        return len(
            [
                s
                for s in server.seen
                if s[0] == method
                and s[1].startswith(prefix)
                and s[1].endswith(suffix)
                and "/" not in s[1][len(prefix) : len(s[1]) - len(suffix) or None]
            ]
        )
    return len([s for s in server.seen if s[:2] == (method, route.format(session_id=session_id))])


def polled(server: SimpleNamespace) -> list[tuple[str, str, int]]:
    """The requests to a prompt or logs route, which the server no longer has and the client never sends."""
    return [s for s in server.seen if s[1].endswith(("/prompt", "/logs"))]


def example_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    """What the client logged as the service's own lines, which the server relayed."""
    return [r.getMessage() for r in caplog.records if r.name == "EXAMPLE"]


def test_a_remote_session_runs_end_to_end_over_the_channel(
    server: SimpleNamespace, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Create, a login prompt, titles, tracks, a licence that calls the client's CDM and a lost session: none polls."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(session_store.SessionStore, "_expired", lambda self, entry: False)
    monkeypatch.setattr(client_relay, "answer_cdm_call", lambda cdm, call, sessions: {"op": call["op"]})
    asked: list[str] = []
    service = make_client(server.url, cdm=SimpleNamespace())
    service._input_bridge = SimpleNamespace(request_input=lambda prompt, qr=None: asked.append(prompt) or CODE)
    try:
        service.authenticate()
        first = service._session_id
        assert first
        assert server.seen[0] == ("POST", "/api/session/create", 401)
        assert asked == ["Enter the EXAMPLE code"]
        assert isinstance(service.channel, WebSocketChannel) and service.channel.connected.is_set()
        assert any(r.name == "EXAMPLE" and r.message == "Logged in to EXAMPLE, login 1" for r in caplog.records)

        titles = service.get_titles()
        assert [str(t.id) for t in titles] == ["example-1", "example-2", "example-3"]
        m1, m2, m3 = titles
        (audio,) = service.get_tracks(m1).audio
        assert str(audio.id) == "example-1-login1"
        assert service.get_widevine_license(challenge=b"EXAMPLE", title=m1, track=audio) == b'{"op": "close"}'

        forget(server, first)
        assert [str(t.id) for t in service.get_tracks(m2).audio] == ["example-2-login2"]
        assert service._session_id not in (None, first)
        assert "The remote session was lost, opening a new one" in caplog.messages
        assert asked == ["Enter the EXAMPLE code"] * 2

        with pytest.raises(RemoteError) as late:
            service.get_tracks(m3)
        assert late.value.kind not in (APIErrorCode.SESSION_NOT_FOUND, "UNKNOWN")
        assert not late.value.session_broke
        assert [s for s in server.seen if s[1].endswith("/tracks")][-1][2] == 200
    finally:
        second = service._session_id
        service.close()
    assert service.channel is None
    assert ("DELETE", SESSION_ROUTE.format(session_id=second), 200) in server.seen
    assert not session_store.get_session_store()._sessions
    assert polled(server) == []


@pytest.mark.parametrize(
    "server,channel",
    [(False, "refused"), (True, "failed")],
    ids=["refused-upgrade", "failed-connect"],
    indirect=["server"],
)
def test_a_channel_that_cannot_open_stops_the_client_with_one_line(
    server: SimpleNamespace, channel: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(remote_channel, "RECONNECT_DELAY", 0.05)
    if channel == "failed":

        async def unreachable(self: Any, url: str, **kwargs: Any) -> Any:
            raise aiohttp.ClientConnectionError("EXAMPLE connect failed")

        monkeypatch.setattr(aiohttp.ClientSession, "_ws_connect", unreachable)
    service = make_client(server.url)
    try:
        with pytest.raises(RemoteError) as stopped:
            service.authenticate()
    finally:
        service.close()
    if channel == "refused":
        assert stopped.value.message == f"The remote server at {server.url} refused the session channel: HTTP 502"
        assert stopped.value.kind == ClientErrorKind.UNKNOWN
    else:
        assert stopped.value.message == f"Could not open the session channel to {server.url}: EXAMPLE connect failed"
        assert stopped.value.kind == ClientErrorKind.CONNECT
    assert count(server, "GET", TITLES_ROUTE) == 0 and polled(server) == []
    assert wait_until(lambda: not session_store.get_session_store()._sessions, 5)
    assert count(server, "GET", CHANNEL_ROUTE) == (2 if channel == "refused" else 0)


@pytest.mark.parametrize(("status", "opens"), [(429, True), (422, False)])
def test_the_first_channel_open_tries_once_more_after_a_rate_limit_answer(
    server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, status: int, opens: bool
) -> None:
    monkeypatch.setattr(remote_channel, "RECONNECT_DELAY", 0.05)
    channel_handler = routes.session_channel_handler
    answered: list[int] = []

    async def once(session_id: str, request: web.Request) -> web.StreamResponse:
        if not answered:
            answered.append(status)
            return web.Response(status=status, headers={"Retry-After": "0"})
        return await channel_handler(session_id, request)

    monkeypatch.setattr(routes, "session_channel_handler", once)
    service = make_client(server.url)
    try:
        if opens:
            service.authenticate()
            assert isinstance(service.channel, WebSocketChannel) and service.channel.connected.is_set()
        else:
            with pytest.raises(RemoteError, match=f"refused the session channel: HTTP {status}$"):
                service.authenticate()
    finally:
        service.close()
    assert answered == [status]


def test_a_qr_code_reaches_the_client_terminal_with_its_prompt(
    server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = "https://login.example/scan?code=EXAMPLE"

    def authenticate(self: StubService, cookies: Any, credential: Any) -> None:
        if self._input_bridge.request_input("Scan the EXAMPLE code, then press Enter", qr=payload) != CODE:
            raise ValueError("wrong code")

    monkeypatch.setattr(StubService, "authenticate", authenticate)
    printed: list[Any] = []
    asked: list[str] = []
    monkeypatch.setattr(console, "print", lambda *a, **k: printed.extend(a))
    monkeypatch.setattr(console, "input", lambda prompt: asked.append(str(prompt)) or CODE)
    service = make_client(server.url)
    service._input_bridge = None
    try:
        service.authenticate()
        assert isinstance(service.channel, WebSocketChannel)
    finally:
        service.close()
    assert [p.plain for p in printed if hasattr(p, "plain")] == [qr_text(payload).plain]
    assert len(asked) == 1 and "Scan the EXAMPLE code" in asked[0]


def test_a_qr_code_to_approve_reaches_the_client_with_its_log_line(
    server: SimpleNamespace, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO)
    payload = "https://login.example/approve?code=EXAMPLE"
    printed: list[Any] = []
    monkeypatch.setattr(console, "print", lambda *a, **k: printed.extend(a))

    expected = qr_text(payload).plain

    def drawn() -> bool | None:
        return any(getattr(p, "plain", None) == expected for p in printed) or None

    def authenticate(self: StubService, cookies: Any, credential: Any) -> None:
        Service.wait_for_approval(self, "Scan the EXAMPLE code", drawn, 10, 0.01, payload)

    monkeypatch.setattr(StubService, "authenticate", authenticate)
    service = make_client(server.url)
    service._input_bridge = None
    try:
        service.authenticate()
        assert isinstance(service.channel, WebSocketChannel)
    finally:
        service.close()
    assert "Scan the EXAMPLE code" in example_messages(caplog)
    assert [p.plain for p in printed if hasattr(p, "plain")] == [qr_text(payload).plain]


def test_the_session_channel_carries_what_the_server_starts(
    server: SimpleNamespace, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(client_relay, "answer_cdm_call", lambda cdm, call, sessions: {"op": call["op"]})
    answers: list[Any] = []
    release = Event()

    def titles(stub: StubService) -> None:
        stub.log.info("Listing EXAMPLE titles")
        assert release.wait(10)
        answers.append(stub._input_bridge.request_cdm({"op": "close", "session": "EXAMPLE"}))
        answers.append(stub._input_bridge.request_input("Pick an EXAMPLE profile"))

    StubService.hooks["titles"] = titles
    service = make_client(server.url, cdm=SimpleNamespace())
    store = session_store.get_session_store()
    try:
        service.authenticate()
        first = service._session_id
        assert first
        assert isinstance(service.channel, WebSocketChannel) and service.channel.connected.is_set()
        assert "Logged in to EXAMPLE, login 1" in example_messages(caplog)

        listed: list[Any] = []
        listing = Thread(target=lambda: listed.append(service.get_titles()), daemon=True)
        listing.start()
        assert wait_until(lambda: "Listing EXAMPLE titles" in example_messages(caplog), 10)
        assert listing.is_alive(), "the log record must arrive while its call still runs"
        release.set()
        listing.join(10)
        assert [str(t.id) for t in listed[0]] == ["example-1", "example-2", "example-3"]
        assert answers == [{"op": "close"}, CODE]
        assert service.get_tracks(listed[0][0]).audio

        forget(server, first)
        assert wait_until(lambda: not service.channel.connected.is_set(), 5)
        assert [str(t.id) for t in service.get_tracks(listed[0][1]).audio] == ["example-2-login2"]
        second = service._session_id
        assert second not in (None, first)
        assert isinstance(service.channel, WebSocketChannel) and service.channel.connected.is_set()
        assert wait_until(lambda: store.peek(second).channel.attached, 5)

        info = count(server, "GET", SESSION_ROUTE, second)
        server.loop.call_soon_threadsafe(store.start_drain)
        assert wait_until(lambda: service.channel.draining_now, 5)
        assert count(server, "GET", SESSION_ROUTE, second) == info
        assert wait_until(lambda: session_store.DRAIN_WARNING in example_messages(caplog), 5)
        assert service.server_draining()
        server.loop.call_soon_threadsafe(store.stop_drain)
        assert wait_until(lambda: not store.draining, 5)
        assert wait_until(lambda: not service.server_draining(), 5)
        assert polled(server) == []
    finally:
        release.set()
        service.close()


class Origin(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_: Any) -> None:
        pass

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")


def test_server_request_records_never_reach_the_remote_client(
    server: SimpleNamespace,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The http_request entries of the service's requests stay in the server's JSONL, out of the session log."""
    caplog.set_level(logging.DEBUG)
    origin = ThreadingHTTPServer(("127.0.0.1", 0), Origin)
    origin.daemon_threads = True
    Thread(target=origin.serve_forever, daemon=True).start()
    base = f"127.0.0.1:{origin.server_address[1]}"
    monkeypatch.setattr(config, "debug_requests", True)
    debug_log = tmp_path / "server.jsonl"
    init_debug_logger(log_path=debug_log, enabled=True)

    def fetch(step: str) -> None:
        plain = requests.Session()
        record_requests(plain)
        plain.get(f"http://{base}/v1/{step}?access_token=EXAMPLE")
        RnetSession().get(f"http://{base}/v1/{step}-rnet?access_token=EXAMPLE")

    def init(stub: StubService) -> None:
        fetch("init")
        logging.getLogger("StubService").info("EXAMPLE init done")

    def titles(stub: StubService) -> None:
        fetch("titles")
        stub.log.info("EXAMPLE titles fetched")

    StubService.hooks.update(init=init, titles=titles)
    service = make_client(server.url)
    try:
        service.authenticate()
        assert len(service.get_titles()) == 3
        assert wait_until(lambda: {"EXAMPLE init done", "EXAMPLE titles fetched"} <= set(example_messages(caplog)), 10)
        (entry,) = session_store.get_session_store()._sessions.values()
        buffered = [r["message"] for r in entry.log_buffer.since(0)]
    finally:
        service.close()
        origin.shutdown()
        origin.server_close()
        close_debug_logger()

    assert {"EXAMPLE init done", "EXAMPLE titles fetched"} <= set(buffered)
    sent = [*buffered, *example_messages(caplog), *(body.decode("utf-8", "replace") for _, body in server.bodies)]
    for text in sent:
        assert "http_request" not in text and base not in text and "/v1/" not in text
    records = [json.loads(line) for line in debug_log.read_text(encoding="utf-8").splitlines()]
    entries = [e for e in records if e.get("operation") == "http_request"]
    assert {"/v1/init", "/v1/init-rnet", "/v1/titles", "/v1/titles-rnet"} <= {e["request"]["path"] for e in entries}
    server_host = server.url.split("://")[1].rstrip("/")
    assert all("body" not in e["response"] for e in entries)
    own = [e for e in entries if e["request"]["host"] == server_host and e["request"]["path"].endswith("/titles")]
    assert own and all((tmp_path / "server" / e["response"]["body_file"]).is_file() for e in own)


def test_an_open_channel_keeps_the_session_alive(server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    ttl = 0.3
    monkeypatch.setitem(config.serve, "session_ttl", ttl)
    service = make_client(server.url)
    store = session_store.get_session_store()
    try:
        service.authenticate()
        session_id = service._session_id
        entry = store.peek(session_id)
        assert wait_until(lambda: entry.channel.attached, 5)
        assert wait_until(lambda: entry.idle_seconds > 3 * ttl, 10)
        assert on_loop(server, store.cleanup_expired()) == 0
        assert store.peek(session_id) is entry
        assert count(server, "GET", SESSION_ROUTE, session_id) == 0
        assert polled(server) == []

        monkeypatch.setitem(config.serve, "session_ttl", 300)
        service.lifetime.close_channel()
        assert wait_until(lambda: not entry.channel.attached, 5)
        assert on_loop(server, store.cleanup_expired()) == 0
        entry.presence.seen_at -= LEFT_LIMIT + 1
        assert on_loop(server, store.cleanup_expired()) == 1
        assert store.peek(session_id) is None
        assert count(server, "GET", SESSION_ROUTE, session_id) == 0
    finally:
        service.close()


def gate_channel(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """Make the channel route refuse while the returned event is set, as a gateway that drops WebSockets does."""
    monkeypatch.setattr(remote_channel, "RECONNECT_DELAY", 0.05)
    refuse = threading.Event()
    channel_handler = routes.session_channel_handler

    async def gated(session_id: str, request: web.Request) -> web.StreamResponse:
        if refuse.is_set():
            raise APIError(APIErrorCode.SERVICE_UNAVAILABLE, "The EXAMPLE channel is down")
        return await channel_handler(session_id, request)

    monkeypatch.setattr(routes, "session_channel_handler", gated)
    return refuse


def test_a_dropped_channel_reconnects_and_nothing_polls_meanwhile(
    server: SimpleNamespace, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO)
    refuse = gate_channel(monkeypatch)
    StubService.hooks["titles"] = lambda stub: stub.log.info("Listing EXAMPLE titles")
    service = make_client(server.url)
    store = session_store.get_session_store()
    try:
        service.authenticate()
        session_id = service._session_id
        entry = store.peek(session_id)
        channel = service.channel
        assert isinstance(channel, WebSocketChannel)
        assert wait_until(lambda: entry.channel.attached, 5)

        refuse.set()
        on_loop(server, entry.channel.ws.close())
        assert wait_until(lambda: not channel.connected.is_set(), 5)
        titles = service.get_titles()
        assert "Listing EXAMPLE titles" not in example_messages(caplog)
        assert count(server, "GET", SESSION_ROUTE, session_id) == 0 and polled(server) == []

        refuse.clear()
        assert wait_until(lambda: channel.connected.is_set() and entry.channel.attached, 10)
        assert wait_until(lambda: "Listing EXAMPLE titles" in example_messages(caplog), 5)
        assert service.get_tracks(titles[0]).audio
        assert example_messages(caplog).count("Listing EXAMPLE titles") == 1
        assert count(server, "GET", SESSION_ROUTE, session_id) == 0 and polled(server) == []
    finally:
        service.close()


def test_a_cdm_call_made_while_the_channel_is_down_waits_for_the_reconnect(
    server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse = gate_channel(monkeypatch)
    monkeypatch.setattr(client_relay, "answer_cdm_call", lambda cdm, call, sessions: {"op": call["op"]})
    service = make_client(server.url, cdm=SimpleNamespace())
    store = session_store.get_session_store()
    answers: list[Any] = []

    def titles(stub: StubService) -> None:
        refuse.set()
        entry = store.peek(service._session_id)
        asyncio.run_coroutine_threadsafe(entry.channel.ws.close(), server.loop).result(5)
        assert wait_until(lambda: not service.channel.connected.is_set() and not entry.channel.attached, 5)
        refuse.clear()
        answers.append(stub._input_bridge.request_cdm({"op": "close", "session": "EXAMPLE"}))

    StubService.hooks["titles"] = titles
    try:
        service.authenticate()
        assert isinstance(service.channel, WebSocketChannel)
        service.get_titles()
        assert answers == [{"op": "close"}]
        assert polled(server) == []
    finally:
        service.close()


def test_a_prompt_the_client_cannot_answer_fails_the_login_at_once(server: SimpleNamespace) -> None:
    def refuse(prompt: str, qr: str | None = None) -> str:
        raise RuntimeError("the EXAMPLE caller left")

    service = make_client(server.url)
    service._input_bridge = SimpleNamespace(request_input=refuse)
    failed: list[BaseException] = []

    def login() -> None:
        try:
            service.authenticate()
        except BaseException as e:
            failed.append(e)

    try:
        thread = Thread(target=login, daemon=True)
        thread.start()
        thread.join(10)
        assert not thread.is_alive(), "the login waited for an answer that cannot come"
        assert isinstance(failed[0], RemoteError)
        assert "the EXAMPLE caller left" in failed[0].message
    finally:
        service.close()
