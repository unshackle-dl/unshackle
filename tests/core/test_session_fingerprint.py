"""What an RnetSession puts on the wire: the TLS ClientHello and the header names of a preset."""

from __future__ import annotations

import hashlib
import socket
import string
import struct
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
import wreq
from wreq.blocking import Client

from unshackle.core.api.errors import categorize_exception
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.session import MaxRetriesError, RnetSession, session

pytestmark = pytest.mark.unit

TLS_VERSIONS = {0x0303: "12", 0x0304: "13"}


def read_exactly(conn: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            raise EOFError(f"the client closed after {len(data)} of {size} bytes")
        data += chunk
    return data


def client_hello(preset: str) -> bytes:
    """The ClientHello bytes that ``session(preset)`` sends to a loopback listener, which then closes."""
    hellos: list[bytes] = []

    def answer(listener: socket.socket) -> None:
        conn, _ = listener.accept()
        with conn:
            conn.settimeout(10)
            hellos.append(read_exactly(conn, struct.unpack(">3xH", read_exactly(conn, 5))[0]))

    with socket.create_server(("127.0.0.1", 0)) as listener:
        thread = threading.Thread(target=answer, args=(listener,), daemon=True)
        thread.start()
        with pytest.raises(MaxRetriesError):
            session(preset, verify=False, max_retries=0).get(f"https://localhost:{listener.getsockname()[1]}/")
        thread.join(10)
    return hellos[0]


def words(data: bytes) -> list[int]:
    """The 16-bit values of ``data`` without the GREASE ones (RFC 8701), which are random."""
    return [
        value for (value,) in struct.iter_unpack(">H", data) if value & 0x0F0F != 0x0A0A or value >> 8 != value & 255
    ]


def fingerprints(hello: bytes) -> tuple[str, str]:
    """The JA3 and the JA4 hash of a ClientHello."""
    version = struct.unpack(">H", hello[4:6])[0]
    at = 38
    at += 1 + hello[at]
    size = struct.unpack(">H", hello[at : at + 2])[0]
    ciphers = words(hello[at + 2 : at + 2 + size])
    at += 2 + size
    at += 1 + hello[at] + 2
    bodies: dict[int, bytes] = {}
    while at < len(hello):
        kind, size = struct.unpack(">HH", hello[at : at + 4])
        bodies[kind] = hello[at + 4 : at + 4 + size]
        at += 4 + size
    extensions = words(b"".join(struct.pack(">H", kind) for kind in bodies))

    parts = (ciphers, extensions, words(bodies[10][2:]), list(bodies[11][1:]))
    ja3 = ",".join([str(version), *("-".join(map(str, part)) for part in parts)])

    def digest(values: list[int], *more: str) -> str:
        text = "_".join([",".join(f"{value:04x}" for value in values), *more])
        return hashlib.sha256(text.encode()).hexdigest()[:12]

    protocol = bodies[16][3 : 3 + bodies[16][2]].decode()
    head = f"t{TLS_VERSIONS[max(words(bodies[43][1:]))]}{'d' if 0 in bodies else 'i'}"
    head += f"{len(ciphers):02}{len(extensions):02}{protocol[0]}{protocol[-1]}"
    signatures = ",".join(f"{value:04x}" for value in words(bodies[13][2:]))
    hashed = digest(sorted(set(extensions) - {0, 16}), signatures)
    return hashlib.md5(ja3.encode()).hexdigest(), f"{head}_{digest(sorted(ciphers))}_{hashed}"


def test_the_ios_26_preset_sends_the_client_hello_of_a_tvos_26_device() -> None:
    """Both hashes come from a capture of a real device on tvOS 26.4 and 27.2."""
    assert fingerprints(client_hello("SafariIos26")) == (
        "ecdf4f49dd59effc439639da29186671",
        "t13d2013h2_a09f3c656075_7f0f34a4126d",
    )


Lines = list[tuple[str, str]]


class Wire:
    """A loopback HTTP/1.1 server that keeps the first line and the header lines of each request as they came."""

    def __init__(self, answer: bytes = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n") -> None:
        self.answer = answer
        self.first: list[str] = []
        self.heads: list[Lines] = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}"
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self) -> None:
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            with conn, conn.makefile("rb") as stream:
                lines = [line.decode("latin-1").rstrip("\r\n") for line in iter(stream.readline, b"\r\n")]
                self.first.append(lines[0])
                self.heads.append([(name, value) for name, _, value in (line.partition(": ") for line in lines[1:])])
                conn.sendall(self.answer)

    def sent(self, name: str) -> list[str]:
        """The values of header ``name`` in the last request."""
        return [value for sent, value in self.heads[-1] if sent == name]


@pytest.fixture
def wire() -> Iterator[Wire]:
    server = Wire()
    yield server
    server.listener.close()


def test_every_preset_keeps_its_own_headers_and_order_under_title_case_names(wire: Wire) -> None:
    """wreq is the reference: it sends the headers of a preset in the order of the browser, with lowercase names."""
    last = {"accept-encoding", "host"}
    wrong = {}
    for name in (name for name in dir(wreq.Profile) if name[0].isupper()):
        Client(emulation=getattr(wreq.Profile, name)).get(wire.url)
        RnetSession(impersonate=getattr(wreq.Profile, name)).get(wire.url)
        plain, ours = wire.heads[-2:]
        same = {k.lower(): v for k, v in plain} == {k.lower(): v for k, v in ours}
        order = [k for k, _ in plain if k not in last] == [k.lower() for k, _ in ours if k.lower() not in last]
        if not (same and order and all(k == string.capwords(k, "-") for k, _ in ours)):
            wrong[name] = (plain, ours)
    assert wrong == {}


def test_a_session_with_no_preset_headers_sends_only_what_the_caller_set(wire: Wire) -> None:
    http = RnetSession(impersonate=wreq.Emulation(wreq.Profile.OkHttp5, headers=False), http1_only=True)
    http.headers["X-Session"] = "1"
    http.get(wire.url, headers={"X-Own": "2"})
    assert [name for name, _ in wire.heads[-1]] == ["X-Own", "X-Session", "Accept-Encoding", "Host"]


@pytest.mark.parametrize(
    ("headers", "request_kwargs", "name", "value"),
    [
        ({"Authorization": "session"}, dict(headers={"authorization": "own"}), "Authorization", "own"),
        ({"Authorization": "session"}, dict(bearer_auth="own"), "Authorization", "Bearer own"),
        ({"Content-Type": "text/plain"}, dict(json={"a": 1}), "Content-Type", "application/json"),
        ({"Content-Type": "text/plain"}, dict(data=b"a"), "Content-Type", "text/plain"),
        ({"user-agent": "mine"}, {}, "User-Agent", "mine"),
        ({"User-Agent": "mine"}, dict(headers={"User-Agent": "own"}), "User-Agent", "own"),
    ],
    ids=["own", "auth-keyword", "json", "body", "preset", "own-over-preset"],
)
def test_one_header_wins_and_goes_out_once(
    headers: dict[str, str], request_kwargs: dict[str, Any], name: str, value: str, wire: Wire
) -> None:
    http = RnetSession(impersonate=wreq.Profile.Chrome131)
    http.headers.update(headers)
    http.post(wire.url, **request_kwargs)
    assert wire.sent(name) == [value]


@pytest.mark.parametrize(
    ("sent", "target"),
    [
        ("/a/../\u00e9/x?q=\u00fc%20b", "/%C3%A9/x?q=%C3%BC%20b"),
        ("?q=\u00e9", "/?q=%C3%A9"),
        ("/.//x", "//x"),
        ("/a/%2e%2e/b/.", "/b/"),
        ("/a\\b{c}/'?'\"{}", "/a/b%7Bc%7D/'?%27%22{}"),
        ("/a?#part", "/a?"),
    ],
)
def test_a_url_goes_out_in_its_standard_form(sent: str, target: str, wire: Wire) -> None:
    RnetSession().get(wire.url + sent)
    with pytest.raises(wreq.UpgradeError):
        RnetSession().websocket(wire.url.replace("http", "ws", 1) + sent)
    assert wire.first == [f"GET {target} HTTP/1.1"] * 2


def test_a_closed_response_that_was_read_leaves_its_connection_to_the_next_request() -> None:
    """wreq gives the connection back in the background, so a request that comes too soon can open one more."""
    ports: list[int] = []

    class KeepAlive(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            ports.append(self.client_address[1])
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), KeepAlive) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        http = RnetSession()
        while len(ports) < 20 and len(set(ports)) == len(ports):
            with http.get(f"http://127.0.0.1:{server.server_port}/") as response:
                assert response.content == b"ok"
        server.shutdown()
        http._client = None
    assert len(set(ports)) < len(ports)


def test_a_stream_gives_bytes_and_no_trailers() -> None:
    server = Wire(
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nTrailer: X-Sum\r\n\r\n4\r\nbody\r\n0\r\nX-Sum: 1\r\n\r\n"
    )
    with server.listener:
        response = RnetSession().get(server.url, stream=True)
        chunks = list(response.iter_content(65536))
        assert (chunks, type(chunks[0])) == ([b"body"], bytes)
        assert type(RnetSession().get(server.url).content) is bytes


@pytest.mark.parametrize(
    "open_it",
    [
        lambda http: http.get("http://cdn.example/x"),
        lambda http: http.websocket("ws://cdn.example/x"),
        lambda http: http.ensure_client().get("http://cdn.example/x"),
    ],
    ids=["request", "websocket", "client"],
)
def test_a_connection_goes_through_the_session_proxy(open_it: Callable[[RnetSession], Any], wire: Wire) -> None:
    """The name of the host does not resolve, so only the proxy can see it."""
    http = RnetSession(max_retries=0, proxy=wire.url)
    try:
        open_it(http)
    except wreq.UpgradeError:
        pass
    assert "cdn.example" in wire.first[-1]


def test_a_new_proxy_takes_the_next_request_and_keeps_the_cookies(wire: Wire) -> None:
    http = RnetSession(max_retries=0)
    http.cookies.set("sid", "1", domain="cdn.example")
    http.get(wire.url)
    http.proxies["all"] = wire.url
    http.get("http://cdn.example/x")
    assert wire.first[-1] == "GET http://cdn.example/x HTTP/1.1"
    assert wire.sent("Cookie") == ["sid=1"]


@pytest.mark.parametrize("form", ["{address}", "me:hunter2@{address}", "HTTP://{address}"])
def test_a_proxy_with_no_scheme_or_a_capital_one_is_an_http_proxy(form: str, wire: Wire) -> None:
    proxy = form.format(address=wire.url.removeprefix("http://"))
    RnetSession(max_retries=0, proxy=proxy).get("http://cdn.example/x")
    assert wire.first[-1] == "GET http://cdn.example/x HTTP/1.1"


@pytest.mark.parametrize(
    "proxy", ["socks://me:hunter2@127.0.0.1:9", "ftp://me:hunter2@127.0.0.1:9", "http://me:hunter2@"]
)
def test_a_proxy_that_wreq_cannot_use_is_refused_and_no_request_goes_direct(proxy: str, wire: Wire) -> None:
    calls = [lambda: RnetSession(proxy=proxy), lambda: RnetSession().get(wire.url, proxy=proxy)]
    for call in calls:
        with pytest.raises(ValueError, match="Invalid proxy") as refused:
            call()
        assert "hunter2" not in str(refused.value)
        assert categorize_exception(refused.value).error_code == APIErrorCode.INVALID_PROXY
    assert wire.first == []


def test_headers_can_be_assigned_as_on_a_requests_session(wire: Wire) -> None:
    http = RnetSession()
    http.headers = {"X-New": "1"}
    http.get(wire.url)
    assert wire.sent("X-New") == ["1"]
