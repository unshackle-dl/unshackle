"""Reverse tunnel: a remote client's own network as the egress of its server-side service.

The client holds a WebSocket open on ``/api/tunnel`` before it creates its remote session. The server gives the
service a SOCKS5 proxy on loopback, and sends every connection that proxy accepts to the client, which
dials it from its own connection and relays the bytes. Only the client dials. TLS stays end to end between
the server and the service, so the client sees only ciphertext.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import ipaddress
import itertools
import json
import logging
import re
import secrets
import socket
import ssl
import struct
import threading
from collections.abc import Callable, Coroutine
from typing import Any
from urllib.parse import unquote, urlsplit

import aiohttp
import certifi
from aiohttp import WSCloseCode, WSMsgType, web
from multidict import CIMultiDict
from requests.models import REDIRECT_STATI
from yarl import URL

from unshackle.core.secret_session import RedirectRefused, is_other_host

log = logging.getLogger("tunnel")

PROXY_PORTS = {"http": 80, "https": 443, "socks5": 1080, "socks5h": 1080}
PROXY_TIMEOUT = 10
HOSTNAME = re.compile(r"[A-Za-z0-9_-]{1,63}(\.[A-Za-z0-9_-]{1,63})*\.?")

OPEN, OK, DATA, CLOSE = range(4)
HEADER = struct.Struct("!IB")  # stream id, frame kind
HEARTBEAT = 20
GRACE = 60
RELINK_WAIT = 10
OPEN_TIMEOUT = 15
LOCAL_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",  # CGNAT, also tailnets
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/29",  # DS-Lite endpoints on the user's router
        "192.0.0.9/32",  # port-control and TURN anycast, answered by the user's ISP or router
        "192.0.0.10/32",
        "192.168.0.0/16",
        "224.0.0.0/4",
        "255.255.255.255/32",
        "::/96",  # also IPv4-compatible addresses, which some stacks route to the embedded IPv4
        "::ffff:0:0:0/96",  # IPv4-translated
        "fc00::/7",
        "fe80::/10",
        "fec0::/10",
        "ff00::/8",
    )
)
NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))
# is_global counts these as global before Python 3.11.10; drop once requires-python is >=3.11.10
NOT_GLOBAL = (ipaddress.ip_network("192.0.0.0/24"), ipaddress.ip_network("2002::/16"))
MAX_TUNNELS = 4
MAX_STREAMS = 256
CHUNK = 65536
BACKLOG = 64
MAX_MESSAGE = 4 * CHUNK
ROUTE = "/api/tunnel"
CHECK_ROUTE = "/api/tunnel/check"


def frame(sid: int, kind: int, data: bytes = b"") -> bytes:
    return HEADER.pack(sid, kind) + data


def new_queue() -> asyncio.Queue[bytes | None]:
    return asyncio.Queue(maxsize=BACKLOG + 1)  # the extra slot always takes the end marker


class Link:
    """One WebSocket that carries many TCP connections, each with its own id."""

    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self.lock = asyncio.Lock()
        self.streams: dict[int, asyncio.Queue[bytes | None]] = {}

    async def send(self, sid: int, kind: int, data: bytes = b"") -> None:
        async with self.lock:
            await self.ws.send_bytes(frame(sid, kind, data))

    async def pump(self, sid: int, reader: asyncio.StreamReader) -> None:
        """Copy a socket into the WebSocket until either side closes."""
        try:
            while chunk := await reader.read(CHUNK):
                await self.send(sid, DATA, chunk)
        except (ConnectionError, RuntimeError):
            pass
        finally:
            await self.close_stream(sid)  # the peer does not echo CLOSE, so this also ends our drain

    async def drain(self, q: asyncio.Queue[bytes | None], writer: asyncio.StreamWriter) -> None:
        """Copy the bytes that the peer sends for one connection into a socket, then close the socket."""
        try:
            while (chunk := await q.get()) is not None:
                writer.write(chunk)
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    def end(self, sid: int) -> bool:
        """End one connection's drain; False when the connection was already gone."""
        if (q := self.streams.pop(sid, None)) is None:
            return False
        q.put_nowait(None)
        return True

    async def close_stream(self, sid: int) -> None:
        """End one connection here and tell the peer."""
        if self.end(sid) and not self.ws.closed:
            await self.send(sid, CLOSE)

    async def feed(self, sid: int, body: bytes) -> None:
        """Queue bytes for one connection; drop a connection whose socket has stopped reading them."""
        q = self.streams.get(sid)
        if q is None:
            return
        if q.qsize() < BACKLOG:
            q.put_nowait(body)
        else:
            await self.close_stream(sid)

    def end_all(self) -> None:
        for sid in list(self.streams):
            self.end(sid)

    async def relay(
        self, sid: int, q: asyncio.Queue[bytes | None], reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await asyncio.gather(self.pump(sid, reader), self.drain(q, writer))


TUNNELS: dict[str, Tunnel] = {}


class Tunnel:
    """The server side of one client's tunnel: a loopback SOCKS5 listener and the client's current link."""

    def __init__(self, owner: str | None, client: str | None = None) -> None:
        self.id = secrets.token_urlsafe(16)
        self.secret = secrets.token_urlsafe(24)
        self.owner = owner
        self.client = client
        self.link: Link | None = None
        self.pending: dict[int, asyncio.Future[bool]] = {}
        self.sids = itertools.count(1)
        self.listener: asyncio.Server | None = None
        self.expiry: asyncio.TimerHandle | None = None
        self.linked = asyncio.Event()
        self.closing: asyncio.Task[None] | None = None

    @property
    def port(self) -> int:
        assert self.listener is not None
        return int(self.listener.sockets[0].getsockname()[1])

    @property
    def proxy_uri(self) -> str:
        # without credentials, another API key could use this port as a raw socks5h://127.0.0.1 proxy
        return f"socks5h://{self.id}:{self.secret}@127.0.0.1:{self.port}"

    async def start(self) -> None:
        self.listener = await asyncio.start_server(self.accept, "127.0.0.1", 0)
        TUNNELS[self.id] = self
        log.info(f"Tunnel {self.id[:6]} opened on 127.0.0.1:{self.port}")

    async def close(self) -> None:
        if TUNNELS.pop(self.id, None):
            log.info(f"Tunnel {self.id[:6]} closed")
        if self.expiry:
            self.expiry.cancel()
        if self.listener:
            self.listener.close()
        await self.detach()

    async def detach(self) -> None:
        link, self.link = self.link, None
        self.linked.clear()
        for fut in self.pending.values():
            fut.cancel()
        self.pending.clear()
        if link:
            link.end_all()
            await link.ws.close()

    async def on_frame(self, link: Link, data: bytes) -> None:
        """Act on a frame from the client. An OPEN from the client is ignored: the server never dials for it."""
        if len(data) < HEADER.size:
            return
        sid, kind = HEADER.unpack_from(data)
        if kind == OK and (fut := self.pending.pop(sid, None)) and not fut.done():
            fut.set_result(True)
        elif kind == DATA:
            await link.feed(sid, data[HEADER.size :])
        elif kind == CLOSE:
            if (fut := self.pending.pop(sid, None)) and not fut.done():
                fut.set_result(False)
            link.end(sid)

    async def wait_link(self) -> Link | None:
        """The current link, waiting ``RELINK_WAIT`` seconds for a dropped one to come back."""
        if not self.link:
            try:
                await asyncio.wait_for(self.linked.wait(), RELINK_WAIT)
            except TimeoutError:
                pass
        return self.link

    async def accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Take one SOCKS5 CONNECT with this tunnel's username and password, and open it on the client."""

        def refuse(answer: bytes) -> None:
            writer.write(answer)
            writer.close()

        def reply(code: int) -> bytes:
            return bytes((5, code, 0, 1)) + bytes(6)

        try:
            version, methods = await reader.readexactly(2)
            if version != 5 or 2 not in await reader.readexactly(methods):
                return refuse(b"\x05\xff")
            writer.write(b"\x05\x02")
            auth_version = (await reader.readexactly(1))[0]
            user = await reader.readexactly((await reader.readexactly(1))[0])
            password = await reader.readexactly((await reader.readexactly(1))[0])
            if not (
                auth_version == 1
                and secrets.compare_digest(user, self.id.encode())
                and secrets.compare_digest(password, self.secret.encode())
            ):
                return refuse(b"\x01\x01")
            writer.write(b"\x01\x00")
            _, command, _, address_type = await reader.readexactly(4)
            if address_type == 1:
                host = socket.inet_ntop(socket.AF_INET, await reader.readexactly(4))
            elif address_type == 4:
                host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
            elif address_type == 3:
                host = (await reader.readexactly((await reader.readexactly(1))[0])).decode()
            else:
                return refuse(reply(8))  # address type not supported
            port = await reader.readexactly(2)
        except (asyncio.IncompleteReadError, ConnectionError, UnicodeDecodeError):
            writer.close()
            return
        if command != 1:
            return refuse(reply(7))  # command not supported
        link = await self.wait_link()
        if not link:
            return refuse(reply(5))
        sid = next(self.sids)
        fut = self.pending[sid] = asyncio.get_running_loop().create_future()
        q = link.streams[sid] = new_queue()
        ok = False
        try:
            await link.send(sid, OPEN, port + host.encode())
            ok = await asyncio.wait_for(fut, OPEN_TIMEOUT)
        except (TimeoutError, asyncio.CancelledError, ConnectionError, RuntimeError):
            pass
        if not ok:
            self.pending.pop(sid, None)
            await link.close_stream(sid)  # a client still dialling would relay into a dead stream
            return refuse(reply(5))  # connection refused
        writer.write(reply(0))
        await link.relay(sid, q, reader, writer)

    async def serve(self, ws: web.WebSocketResponse) -> None:
        """Make ``ws`` the tunnel's link until it closes, then wait ``GRACE`` seconds for a reconnect."""
        if self.expiry:
            self.expiry.cancel()
            self.expiry = None
        await self.detach()
        link = self.link = Link(ws)
        try:
            await ws.send_str(json.dumps({"id": self.id}))
            self.linked.set()
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    await self.on_frame(link, msg.data)
        finally:
            if self.link is link:
                self.link = None
                self.linked.clear()
                link.end_all()
                if ws.close_code == WSCloseCode.OK:
                    self.expire()
                elif self.id in TUNNELS:
                    self.expiry = asyncio.get_running_loop().call_later(GRACE, self.expire)

    def expire(self) -> None:
        self.closing = asyncio.ensure_future(self.close())  # held, so the loop cannot drop the task


def tunnel_proxy(tunnel_id: str, owner: str | None) -> str | None:
    """The loopback proxy URI for the tunnel ``tunnel_id`` that the caller owns, or None."""
    tunnel = TUNNELS.get(tunnel_id)
    return tunnel.proxy_uri if tunnel and tunnel.owner == owner else None


async def close_tunnels(_: web.Application) -> None:
    for tunnel in list(TUNNELS.values()):
        await tunnel.close()


def parse_ip(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(address.partition("%")[0])
    except ValueError:
        return None


def is_local_ip(address: str) -> bool:
    """True for an address on the client's own machine or LAN, or one that is not an address. An IPv4 address
    inside an IPv4-mapped or NAT64 address counts as itself."""
    ip = parse_ip(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif any(ip in prefix for prefix in NAT64):
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip is None or any(ip in network for network in LOCAL_NETWORKS)


def is_public_ip(address: str) -> bool:
    ip = parse_ip(address)
    return ip is not None and ip.is_global and not any(ip in n for n in NOT_GLOBAL) and not is_local_ip(address)


def is_ip_literal(host: str) -> bool:
    """True when the resolver reads ``host`` as a number, which includes short forms such as ``10.1``."""
    if parse_ip(host):
        return True
    try:
        socket.inet_aton(host)
    except (OSError, ValueError):
        return False
    return True


def dialled_itself(writer: asyncio.StreamWriter) -> bool:
    """True when the connection runs from one of the client's own addresses to the same address."""
    return parse_ip(str(writer.get_extra_info("sockname")[0])) == parse_ip(str(writer.get_extra_info("peername")[0]))


async def connect_public(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to the first allowed address of ``host``. The server picks the targets, so the client never dials
    its own machine or LAN. A name may resolve to any other address, because a VPN app's DNS can answer with a
    synthetic one (such as fake-IP DNS in a TUN) and map it back to the real host, which the client cannot
    check. An IP address from the server must be public."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = allowed_addresses(host, [str(info[4][0]) for info in infos])
    error: OSError = OSError(f"could not connect to {host}")
    for address in addresses:
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(address, port), 10)
        except (TimeoutError, OSError) as e:
            error = OSError(str(e))
            continue
        if not dialled_itself(writer):
            return reader, writer
        writer.close()
        error = PermissionError(f"{host} resolves to this machine ({address})")
    raise error


def allowed_addresses(host: str, resolved: list[str]) -> list[str]:
    """The addresses of ``host`` the client may dial for the server: public ones for an IP address, non-local
    ones for a name."""
    if is_ip_literal(host):
        if addresses := [a for a in resolved if is_public_ip(a)]:
            return addresses
        raise PermissionError(f"{host} is not a public address")
    if addresses := [a for a in resolved if not is_local_ip(a)]:
        return addresses
    raise PermissionError(f"{host} resolves only to local addresses ({', '.join(resolved)})")


async def check_proxied_target(host: str, port: int) -> None:
    """Refuse a target the exit proxy must not reach for the server: a malformed name, a non-public IP address,
    or a name that resolves here only to local addresses. The proxy resolves the name itself, so a name this
    machine cannot resolve passes."""
    if not (HOSTNAME.fullmatch(host) or parse_ip(host)):
        raise PermissionError("a malformed host name")
    name = host.lower().rstrip(".")
    if name == "localhost" or name.endswith(".localhost"):
        raise PermissionError(f"{host} is this machine")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        if is_ip_literal(host):
            raise PermissionError(f"{host} is not a public address") from None
        return
    allowed_addresses(host, [str(info[4][0]) for info in infos])


async def connect_proxied(proxy: str, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Connect to ``host`` through an http, https or socks5 proxy on the client's side. A failure raises, and
    never falls back to a direct connection."""
    await check_proxied_target(host, port)
    uri = urlsplit(proxy)
    scheme = uri.scheme.lower()
    user, password = unquote(uri.username or ""), unquote(uri.password or "")
    tls = tls_context() if scheme == "https" else None
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(
            uri.hostname, uri.port or PROXY_PORTS[scheme], ssl=tls, server_hostname=uri.hostname if tls else None
        ),
        PROXY_TIMEOUT,
    )
    handshake = socks5_handshake if scheme.startswith("socks5") else http_connect
    try:
        await asyncio.wait_for(handshake(reader, writer, host, port, user, password), PROXY_TIMEOUT)
    except BaseException as e:
        writer.close()
        if isinstance(e, asyncio.IncompleteReadError):
            raise OSError("the proxy closed the connection") from e
        raise
    return reader, writer


@functools.cache
def tls_context() -> ssl.SSLContext:
    return ssl.create_default_context(cafile=certifi.where())


async def http_connect(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, host: str, port: int, user: str, password: str
) -> None:
    target = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    auth = f"Proxy-Authorization: Basic {base64.b64encode(f'{user}:{password}'.encode()).decode()}\r\n" if user else ""
    writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{auth}\r\n".encode())
    status = await reader.readline()
    parts = status.split(maxsplit=2)
    if len(parts) < 2 or not parts[0].startswith(b"HTTP/") or not (parts[1].isdigit() and parts[1][:1] == b"2"):
        raise OSError(f"the proxy answered {status[:100].decode('latin-1').strip() or 'nothing'}")
    for _ in range(100):
        line = await reader.readline()
        if not line:
            raise OSError("the proxy closed the connection")
        if line in (b"\r\n", b"\n"):
            return
    raise OSError("the proxy sent too many headers")


async def socks5_handshake(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, host: str, port: int, user: str, password: str
) -> None:
    writer.write(b"\x05\x02\x00\x02" if user else b"\x05\x01\x00")
    version, method = await reader.readexactly(2)
    if version != 5:
        raise OSError("the proxy is not a SOCKS5 proxy")
    if method == 2 and user:
        name, secret = user.encode(), password.encode()
        writer.write(b"\x01" + bytes([len(name)]) + name + bytes([len(secret)]) + secret)
        if (await reader.readexactly(2))[1] != 0:
            raise OSError("the SOCKS5 proxy refused the login")
    elif method != 0:
        raise OSError("the SOCKS5 proxy accepts no login method this client has")
    ip = parse_ip(host)
    address = (
        (b"\x01" if ip.version == 4 else b"\x04") + ip.packed if ip else b"\x03" + bytes([len(host)]) + host.encode()
    )
    writer.write(b"\x05\x01\x00" + address + port.to_bytes(2, "big"))
    _, code, _, address_type = await reader.readexactly(4)
    if code != 0:
        raise OSError(f"the SOCKS5 proxy refused the connection (code {code})")
    length = {1: 4, 4: 16}.get(address_type) or (await reader.readexactly(1))[0]
    await reader.readexactly(length + 2)


def parse_retry_after(value: str | None) -> int | None:
    """Whole seconds, at least 1, from a delay-seconds Retry-After; None for an absent, HTTP-date or malformed one."""
    if not value or len(value) > 9 or not (value.isascii() and value.isdigit()):
        return None
    return max(1, int(value))


def retry_after(e: aiohttp.WSServerHandshakeError) -> int | None:
    """The Retry-After seconds of a rate-limit refusal, or None for any other refusal."""
    return parse_retry_after(CIMultiDict(e.headers or {}).get("Retry-After")) if e.status == 429 else None


def refusal(e: aiohttp.WSServerHandshakeError) -> str:
    """Why the server refused a tunnel. aiohttp drops the response body, so a 429 is told apart by its headers."""
    if e.status != 429:
        return f"HTTP {e.status}"
    if (wait := retry_after(e)) is not None:
        return f"HTTP 429, the API key is over its hourly request limit, retry in {wait}s"
    return "HTTP 429, the API key already has the maximum number of tunnels open"


def server_session(server_url: str, headers: dict[str, str]) -> aiohttp.ClientSession:
    """A client session that refuses a redirect to another host, where aiohttp would send the ``X-Secret-Key`` along.

    ``ws_connect`` cannot turn redirects off. The middleware runs for each hop, and on an https upgrade it puts back
    the ``Authorization`` of ``headers``, which aiohttp drops. It also refuses a redirect from https back to http.
    """

    async def guard(request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType) -> aiohttp.ClientResponse:
        old_url, new_url = str(URL(server_url)), str(request.url)
        if is_other_host(old_url, new_url):
            raise aiohttp.ClientError(str(RedirectRefused(old_url, new_url)))
        if request.url.scheme == "https":
            for name, value in headers.items():
                request.headers.setdefault(name, value)
        response = await handler(request)
        if request.url.scheme == "https" and response.status in REDIRECT_STATI:
            location = response.headers.get("Location") or response.headers.get("URI") or ""
            with contextlib.suppress(ValueError):
                target = URL(location)
                if target.scheme == "http":
                    response.close()
                    raise aiohttp.ClientError(str(RedirectRefused(new_url, str(target))))
        return response

    return aiohttp.ClientSession(headers=headers, middlewares=(guard,))


def run_loop(main: Callable[[], Coroutine[Any, Any, None]]) -> None:
    """Run ``main()`` on an event loop of its own, for a daemon thread that an atexit handler stops.

    Python 3.12.0 to 3.12.2 refuse a new thread from the start of interpreter shutdown, and asyncio.run starts one to
    shut its default executor down; loop.close shuts the executor down without one.
    """
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(main())
    finally:
        left = asyncio.all_tasks(loop)
        for task in left:
            task.cancel()
        if left:
            loop.run_until_complete(asyncio.gather(*left, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.close()


class TunnelClient:
    """The client side: a background thread that keeps the tunnel's WebSocket open and dials for the server."""

    def __init__(self, server_url: str, headers: dict[str, str], proxy: str | None = None) -> None:
        self.url = server_url.rstrip("/") + ROUTE
        self.headers = headers
        self.proxy = proxy
        self.proxy_failed = False
        self.id: str | None = None
        self.error: BaseException | None = None
        self.retry_after: int | None = None
        self.at_limit = False
        self.lost = False
        self.ready = threading.Event()
        self.relays: set[asyncio.Task[None]] = set()
        self.refused: set[str] = set()
        self.thread = threading.Thread(target=run_loop, args=(self.run,), name="tunnel", daemon=True)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.task: asyncio.Task[None] | None = None
        self.stopped = False

    def start(self, timeout: float = 20) -> str:
        """Open the tunnel and return its id."""
        self.thread.start()
        if not self.ready.wait(timeout) or not self.id:
            self.stop()  # or the thread opens the tunnel later and nobody uses it
            raise ConnectionError(str(self.error or "timed out"))
        return self.id

    def stop(self) -> None:
        """Close the tunnel and wait for its connections to end, so none is left pending at exit."""
        self.stopped = True
        if self.loop and self.task and self.thread.is_alive():
            with contextlib.suppress(RuntimeError):  # the loop closes before its thread ends
                self.loop.call_soon_threadsafe(self.task.cancel)
            self.thread.join(5)

    async def run(self) -> None:
        self.loop, self.task = asyncio.get_running_loop(), asyncio.current_task()
        if self.stopped:
            return
        try:
            await self.connect()
        except asyncio.CancelledError:
            pass
        finally:
            for t in self.relays:
                t.cancel()
            await asyncio.gather(*self.relays, return_exceptions=True)

    async def connect(self) -> None:
        backoff = 1
        async with server_session(self.url, self.headers) as http:
            while True:
                try:
                    url = f"{self.url}?id={self.id}" if self.id else self.url
                    async with http.ws_connect(url, heartbeat=HEARTBEAT, max_msg_size=MAX_MESSAGE) as ws:
                        hello = await ws.receive_json(timeout=15)
                        self.id = hello["id"]
                        self.ready.set()
                        backoff = 1
                        await self.serve(Link(ws))
                except aiohttp.WSServerHandshakeError as e:
                    self.error = ConnectionError(refusal(e))
                    self.retry_after = retry_after(e)
                    self.at_limit = e.status == 429 and self.retry_after is None
                    # a 404 means the tunnel expired or the server has no tunnel route; a 5xx is a proxy in between
                    if not self.id or e.status < 500:
                        if self.id:
                            self.lost = True
                            log.warning(f"The server closed the tunnel (HTTP {e.status}), so its requests now fail")
                        self.ready.set()
                        return
                except (TimeoutError, aiohttp.ClientError, ValueError, KeyError, TypeError) as e:
                    self.error = e
                    if not self.id:
                        self.ready.set()
                        return
                log.warning(f"The tunnel to the server dropped, reconnecting in {backoff}s")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    async def serve(self, link: Link) -> None:
        try:
            async for msg in link.ws:
                if msg.type != WSMsgType.BINARY or len(msg.data) < HEADER.size:
                    continue
                sid, kind = HEADER.unpack_from(msg.data)
                body = msg.data[HEADER.size :]
                if kind == OPEN:
                    if len(link.streams) >= MAX_STREAMS or sid in link.streams or len(body) < 3:
                        await link.send(sid, CLOSE)
                        continue
                    link.streams[sid] = new_queue()
                    host = body[2:].decode(errors="replace")
                    task = asyncio.ensure_future(self.open(link, sid, host, int.from_bytes(body[:2], "big")))
                    self.relays.add(task)
                    task.add_done_callback(self.relays.discard)
                elif kind == DATA:
                    await link.feed(sid, body)
                elif kind == CLOSE:
                    link.end(sid)
        finally:
            link.end_all()

    async def open(self, link: Link, sid: int, host: str, port: int) -> None:
        try:
            reader, writer = await (
                connect_proxied(self.proxy, host, port) if self.proxy else connect_public(host, port)
            )
        except PermissionError as e:
            if host not in self.refused:  # the server retries, so warn once per host
                self.refused.add(host)
                log.warning(f"Tunnel refused {e}")
            await link.close_stream(sid)
            return
        except (TimeoutError, OSError, ValueError) as e:  # the idna codec raises ValueError on a bad hostname
            if self.proxy and not self.proxy_failed:
                self.proxy_failed = True
                log.warning(f"Tunnel dial through the proxy failed: {str(e) or 'timed out'}")
            log.debug(f"Tunnel dial to {host}:{port} failed: {e}")
            await link.close_stream(sid)
            return
        if (q := link.streams.get(sid)) is None:  # the server gave up while we dialled
            writer.close()
            return
        await link.send(sid, OK)
        await link.relay(sid, q, reader, writer)
