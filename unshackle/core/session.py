"""Session utilities for creating HTTP sessions with TLS fingerprinting through wreq (Rust/BoringSSL)."""

from __future__ import annotations

import http
import json
import logging
import math
import mimetypes
import random
import re
import string
import sys
import time
from collections.abc import Iterable, Iterator, MutableMapping
from copy import copy
from datetime import UTC, datetime, timedelta
from email.message import Message
from email.utils import parsedate_to_datetime
from http.cookiejar import Cookie, CookieJar
from pathlib import PurePosixPath
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, urlencode, urlparse, urlsplit, urlunparse

import wreq
from requests import HTTPError, PreparedRequest, Request, RequestException, Response, Session
from requests.adapters import BaseAdapter
from requests.cookies import create_cookie
from requests.hooks import default_hooks, dispatch_hook
from requests.structures import CaseInsensitiveDict
from wreq.blocking import Client, WebSocket
from wreq.cookie import Jar
from wreq.redirect import Policy

from unshackle.core.config import config
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.utilities import get_debug_logger, log_event
from unshackle.core.utils import run_proxy
from unshackle.core.utils.redact import mask_proxy

# wreq's only distinguishing role is TLS fingerprinting; retry, backoff,
# pooling, and timeouts must match the plain-requests path. Both WreqSession
# (below) and Service.get_session import these so the two can't drift.
# The unified downloader keeps its own copies (downloaders/requests.py) by design.

MAX_RETRIES = 5
BACKOFF_FACTOR = 0.2
MAX_BACKOFF = 60.0  # shared backoff cap (WreqSession max_backoff == requests Retry backoff_max)
MAX_REDIRECTS = 9  # the tenth redirect fails
STATUS_FORCELIST = [429, 500, 502, 503, 504]
RETRY_METHODS = frozenset({"GET", "POST", "HEAD", "OPTIONS", "PUT", "DELETE", "TRACE"})
# pool_block=True means a pool smaller than the in-flight request count stalls threads
POOL_MAX_SIZE = 64  # wreq pool_max_idle_per_host == requests pool_maxsize/pool_connections
CONNECT_TIMEOUT = 10
READ_TIMEOUT = 30


DEFAULT_IMPERSONATE = wreq.Profile.Chrome131


def resolve_impersonate(browser: str) -> wreq.Profile:
    """Change a browser string to a wreq.Profile preset.

    Accepts exact wreq preset names (e.g. "Chrome131", "OkHttp4_12", "Edge101").
    See https://github.com/0x676e67/wreq-python for the full list of available presets.
    """
    preset = getattr(wreq.Profile, browser, None)
    if preset is not None:
        return preset
    raise ValueError(f"Unknown impersonate preset {browser!r}, expected a wreq.Profile name such as 'Chrome131'")


class Emulation(wreq.Emulation):  # type: ignore[misc]
    """A wreq.Emulation that keeps its arguments, for which wreq has no getter.

    It takes the place of wreq.Emulation, so boltcutter can read the option that a service builds.
    """

    def __init__(
        self,
        profile: wreq.Profile = wreq.Profile.Chrome100,
        platform: wreq.Platform = wreq.Platform.MacOS,
        http2: bool = True,
        headers: bool = True,
    ) -> None:
        self.profile = profile
        self.platform = platform
        self.http2 = http2
        self.headers = headers


wreq.Emulation = wreq.emulation.Emulation = Emulation  # type: ignore[misc]


PRESET_HEADERS = {
    "Chrome152": "sec-ch-ua sec-ch-ua-mobile sec-ch-ua-platform accept-language upgrade-insecure-requests user-agent "
    "accept sec-fetch-site sec-fetch-mode sec-fetch-user sec-fetch-dest accept-encoding priority",
    "Chrome|Edge|Opera": "sec-ch-ua sec-ch-ua-mobile sec-ch-ua-platform upgrade-insecure-requests user-agent accept "
    "sec-fetch-site sec-fetch-mode sec-fetch-user sec-fetch-dest accept-encoding accept-language priority",
    "Firefox": "user-agent accept accept-language accept-encoding upgrade-insecure-requests sec-fetch-dest "
    "sec-fetch-mode sec-fetch-site sec-fetch-user priority te",
    "OkHttp": "accept accept-language user-agent accept-encoding",
    "Safari15": "user-agent accept accept-language accept-encoding",
    "Safari(Ios)?1[67]": "accept sec-fetch-site accept-encoding sec-fetch-mode user-agent accept-language "
    "sec-fetch-dest",
    "Safari": "sec-fetch-dest user-agent accept sec-fetch-site sec-fetch-mode accept-language priority accept-encoding",
}
"""The header names of each preset family in the order that the preset sends them; the first pattern that matches wins.

wreq sends lowercase names on HTTP/1.1 unless it gets a list of names, that list also sets the order of the headers,
and wreq has no getter for the headers of a preset.
"""

ACCEPT_ENCODING = "gzip, br, zstd, deflate"
"""The Accept-Encoding of a session with no preset headers."""

URL_PARTS = re.compile(r"([^:/?#]+://[^/\\?#]*)([^?#]*)(\?[^#]*)?")
PATH_SAFE = "!#$%&'()*+,/:;=?@[\\]^|"
QUERY_SAFE = "!#$%&()*+,/:;=?@[\\]^`{|}"

PROXY_SCHEMES = ("http", "https", "socks4", "socks4a", "socks5", "socks5h")

SENT_LAST = (
    "referer",
    "cookie",
    "accept-encoding",
    "authorization",
    "proxy-authorization",
    "host",
    "content-length",
    "transfer-encoding",
)
HANDSHAKE_HEADERS = ["sec-websocket-version", "upgrade", "connection", "sec-websocket-key"]

REQUEST_OPTIONS = frozenset(
    (
        "auth",
        "basic_auth",
        "bearer_auth",
        "body",
        "cookies",
        "form",
        "interface",
        "json",
        "local_address",
        "multipart",
        "proxy",
        "read_timeout",
        "timeout",
        "version",
    )
)
"""The request keywords that go to wreq as they are. wreq raises TypeError on one it does not know."""


def preset_headers(preset: Any) -> list[str]:
    """The names of the headers that ``preset`` sends, in its order: none for no preset or one with headers=False."""
    if isinstance(preset, Emulation):
        preset = preset.profile if preset.headers else None
    name = str(preset).removeprefix("Profile.")
    return next((names.split() for family, names in PRESET_HEADERS.items() if re.match(family, name)), [])


def header_options(
    preset: Any, headers: Any, added: list[str], defaults: Iterable[tuple[str, Any]] = ()
) -> dict[str, Any]:
    """The wreq options that send ``headers`` over ``defaults`` and the preset, with Title-Case names on HTTP/1.1.

    The names go out in this order: ``headers``, the ``added`` ones that wreq sets itself, the preset, ``defaults``.
    """
    own = {name.lower(): value for name, value in dict(headers or {}).items()}
    rest = {name.lower(): value for name, value in defaults if name.lower() not in added}
    names = preset_headers(preset)
    order = dict.fromkeys((*own, *added, *names, *rest, *SENT_LAST))
    values = rest | own
    if not names:
        values.setdefault("accept-encoding", ACCEPT_ENCODING)
    return {"headers": values, "orig_headers": [string.capwords(name, "-") for name in order]}


def wire_url(url: str) -> str:
    """``url`` as the WHATWG URL Standard serialises it (dot segments, percent-encoding, no fragment), which wreq leaves out."""
    parts = URL_PARTS.match(re.sub(r"[\t\r\n]", "", url.strip()))
    if not parts:
        return url
    base, path, query = parts.groups("")
    kept: list[str] = []
    segments = path.replace("\\", "/").split("/")[1:]
    name = ""
    for segment in segments:
        name = segment.lower().replace("%2e", ".")
        if name == "..":
            kept[-1:] = []
        elif name != ".":
            kept.append(segment)
    if name in (".", ".."):
        kept.append("")
    return f"{base}/{quote('/'.join(kept), safe=PATH_SAFE)}{quote(query, safe=QUERY_SAFE)}"


def wreq_proxy(uri: str) -> wreq.Proxy:
    """The wreq proxy at ``uri``, which is an http one when it names no scheme.

    wreq connects direct, with no error, when it does not know the scheme of a proxy, so this refuses such a proxy.
    """
    uri = uri.strip()
    scheme, _, rest = (uri if "://" in uri else f"http://{uri}").partition("://")
    if scheme.lower() in PROXY_SCHEMES:
        try:
            return wreq.Proxy.all(f"{scheme.lower()}://{rest}")
        except wreq.BuilderError:
            pass
    shown = mask_proxy(f"{scheme}://{rest}", mask_host=True, allow_debug=False)
    raise coded(ValueError(f"Invalid proxy {shown}"), APIErrorCode.INVALID_PROXY)


def seconds(options: dict[str, Any], *keys: str) -> None:
    """Change each number of seconds under ``keys`` to the timedelta that wreq takes; 0 sets no limit."""
    for key in keys:
        if value := options.pop(key, None):
            options[key] = timedelta(seconds=value)


def client_options(kwargs: dict[str, Any]) -> dict[str, Any]:
    """The wreq client options of the client keywords of a WreqSession."""
    options = {k: v for k, v in kwargs.items() if v is not None}
    seconds(
        options,
        "timeout",
        "connect_timeout",
        "read_timeout",
        "pool_idle_timeout",
        "tcp_keepalive",
        "tcp_keepalive_interval",
    )
    for key, name in (("impersonate", "emulation"), ("verify", "tls_verify")):
        if key in options:
            options[name] = options.pop(key)
    return options


METHOD_MAP: dict[str, wreq.Method] = {
    "GET": wreq.Method.GET,
    "POST": wreq.Method.POST,
    "PUT": wreq.Method.PUT,
    "DELETE": wreq.Method.DELETE,
    "HEAD": wreq.Method.HEAD,
    "OPTIONS": wreq.Method.OPTIONS,
    "PATCH": wreq.Method.PATCH,
    "TRACE": wreq.Method.TRACE,
}


class WreqResponseHeaders(MutableMapping):
    """Read-only str-based view over wreq's bytes-based HeaderMap."""

    def __init__(self, header_map: Any) -> None:
        self._map = header_map

    def decode(self, val: Any) -> str:
        return str(val, "utf-8", "replace") if isinstance(val, (bytes, bytearray, memoryview)) else str(val)

    def __getitem__(self, key: str) -> str:
        val = self._map[key]
        return self.decode(val)

    def __setitem__(self, key: str, value: str) -> None:
        raise TypeError("Response headers are read-only")

    def __delitem__(self, key: str) -> None:
        raise TypeError("Response headers are read-only")

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        return self._map.contains_key(key)

    def __iter__(self) -> Iterator[str]:
        yield from dict.fromkeys(name for name, _ in self.items())

    def __len__(self) -> int:
        return self._map.keys_len()

    def get(self, key: str, default: str | None = None) -> str | None:  # type: ignore[override]
        val = self._map.get(key)
        if val is None:
            return default
        return self.decode(val)

    def items(self) -> list[tuple[str, str]]:  # type: ignore[override]
        return [(self.decode(k), self.decode(v)) for k, v in self._map]


class WreqResponse:
    """Wraps wreq.blocking.Response with a requests-compatible API.

    A ``with`` block gives this response and closes it at the end. Read a ``stream=True`` body inside the block:
    a body left unread cannot be read after it.
    """

    def __init__(self, resp: Any) -> None:
        self._resp = resp
        self._headers: WreqResponseHeaders | None = None
        self._content: bytes | None = None
        self._text: str | None = None
        self._streamed = False

    @property
    def status_code(self) -> int:
        return int(str(self._resp.status)[:3])

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    @property
    def headers(self) -> WreqResponseHeaders:
        if self._headers is None:
            self._headers = WreqResponseHeaders(self._resp.headers)
        return self._headers

    @property
    def url(self) -> str:
        return str(self._resp.url)

    @property
    def content_length(self) -> int | None:
        return self._resp.content_length or 0

    @property
    def content(self) -> bytes:
        if self._content is None:
            self._content = bytes(self._resp.bytes())
            self.close()
        return self._content

    @property
    def text(self) -> str:
        if self._text is None:
            content_type = Message()
            content_type["Content-Type"] = self.headers.get("content-type") or ""
            self._text = self.content.decode(content_type.get_content_charset() or "utf-8", errors="replace")
        return self._text

    @property
    def reason(self) -> str:
        try:
            return http.HTTPStatus(self.status_code).phrase
        except ValueError:
            return "Unknown"

    @property
    def cookies(self) -> Any:
        return self._resp.cookies

    @property
    def version(self) -> str:
        """Get the HTTP version used for the response as a string (e.g. 'HTTP/2', 'HTTP/1.1')."""
        try:
            v_str = str(self._resp.version)
            if "HTTP_2" in v_str:
                return "HTTP/2"
            elif "HTTP_11" in v_str:
                return "HTTP/1.1"
            elif "HTTP_3" in v_str:
                return "HTTP/3"
            elif "HTTP_10" in v_str:
                return "HTTP/1.0"
            elif "HTTP_09" in v_str:
                return "HTTP/0.9"
            return v_str.replace("Version.", "").replace("_", "/")
        except Exception:
            return "HTTP/1.1"

    def json(self, **kwargs: Any) -> Any:
        import json as _json

        return _json.loads(self.content)

    def raise_for_status(self) -> None:
        if not self.ok:
            raise HTTPError(
                f"{self.status_code} {self.reason}: {self.url}",
                response=self,  # type: ignore[arg-type]
            )

    def iter_content(self, chunk_size: int | None = None) -> Iterator[bytes]:
        """Re-chunk wreq's variable-size data, or the body already read, into fixed-size pieces."""
        if chunk_size is None or chunk_size <= 0:
            yield from self.stream()
            return

        buf = bytearray()
        for chunk in self.stream():
            buf.extend(chunk)
            while len(buf) >= chunk_size:
                yield bytes(buf[:chunk_size])
                buf = buf[chunk_size:]
        if buf:
            yield bytes(buf)

    def stream(self) -> Iterator[bytes]:
        """The chunks of wreq's native ``stream()`` iterator without its trailers, or the body already read."""
        self._streamed = True
        if self._content is not None:
            yield self._content
            return
        for chunk in self._resp.stream():
            if not isinstance(chunk, wreq.HeaderMap):
                yield bytes(chunk)

    def close(self) -> None:
        """Release the body, whose connection wreq reuses only after a full read; its own close() always drops it."""
        try:
            self._resp.__exit__(None, None, None)
        except Exception:
            pass

    def __enter__(self) -> WreqResponse:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def utf8_text(res: Response | WreqResponse) -> str:
    """Return the response text, decoded as UTF-8 unless the server sent a charset.

    With no charset, requests assumes ISO-8859-1 for a `text/*` type and runs charset detection
    on the full body for any other type. Use this only for a format that is UTF-8 by
    specification, such as M3U8.
    """
    if isinstance(res, Response) and "charset" not in res.headers.get("content-type", "").lower():
        res.encoding = "utf-8"
    return res.text


class WreqSessionHeaders(CaseInsensitiveDict):
    """The default headers of a WreqSession, which go out with each request."""

    def update(self, __m: Any = None, **kwargs: Any) -> None:
        super().update(__m or (), **kwargs)

    def pairs(self) -> list[tuple[str, Any]]:
        """The headers as a list, in one step, because another thread can change them."""
        return list(self._store.values())  # type: ignore[attr-defined]


class WreqCookieAdapter(MutableMapping):
    """Cookie adapter that bridges requests-style cookie access to wreq.

    One store keyed by (domain, path, name) holds every cookie set through this class or by a
    response, in write order. ``wire`` is the cookie jar that wreq sends from. Same-name cookies on
    different paths stay apart on the wire, and the latest write through this class answers a lookup by name.
    """

    def __init__(self, session: WreqSession | None = None) -> None:
        self.wire = Jar()
        self._session = session
        self._store: dict[tuple[str, str, str], Cookie] = {}
        self._from_jar: set[tuple[str, str, str]] = set()
        self._from_server: set[tuple[str, str, str]] = set()

    @staticmethod
    def client_url(cookie: Cookie) -> str:
        """The URL wreq stores *cookie* under; a domain-less cookie goes to localhost."""
        host = (cookie.domain or "").lstrip(".")
        return f"https://{host}" if host else "https://localhost"

    @staticmethod
    def to_wreq(cookie: Cookie) -> wreq.Cookie:
        """The wreq form of *cookie*.

        A leading dot marks a cookie for subdomains too, as in a Netscape cookie file; without
        one the cookie stays on its own host. Expiry stays out, so no layer drops a cookie the
        cookie loader deliberately kept.
        """
        domain = cookie.domain or ""
        return wreq.Cookie(
            cookie.name,
            cookie.value or "",
            domain=domain if domain.startswith(".") else None,
            path=cookie.path or "/",
            secure=bool(cookie.secure),
        )

    def push(self, cookie: Cookie) -> None:
        """Put *cookie* in the wreq cookie jar in place of the one with its host, path and name.

        wreq keeps a host-only cookie and a domain cookie apart, and would send both.
        """
        url = self.client_url(cookie)
        try:
            fresh = self.to_wreq(cookie)
            held = self.wire.get(cookie.name, url + (cookie.path or "/"))
            if held is not None and (held.domain is None) != (fresh.domain is None):
                self.wire.remove(cookie.name, url + (cookie.path or "/"))
            self.wire.add(fresh, url)
        except Exception:
            pass

    @staticmethod
    def key(cookie: Cookie) -> tuple[str, str, str]:
        """The store key of *cookie*."""
        return (cookie.domain or "", cookie.path or "/", cookie.name)

    @staticmethod
    def covers(host: str, domain: str) -> bool:
        """True when a cookie for *domain* reaches *host*: the same host or a subdomain."""
        bare = domain.lstrip(".")
        return host == bare or host.endswith("." + bare)

    @classmethod
    def domain_ok(cls, host: str, domain: str) -> bool:
        """True when *host* may set a cookie for *domain*: no bare top-level domain or IP suffix (RFC 6265 5.1.3)."""
        if domain == host:
            return True
        return "." in domain and cls.covers(host, domain) and not host.rsplit(".", 1)[-1].isdigit()

    def add(self, cookie: Cookie, from_jar: bool = False, from_server: bool = False) -> None:
        """Store *cookie* as the latest write for its (domain, path, name).

        A cookie only a response set is already in the wreq cookie jar and stays out of lookups
        by name; any other goes to the wreq cookie jar.
        """
        key = self.key(cookie)
        self._store.pop(key, None)
        self._store[key] = cookie
        if from_jar:
            self._from_jar.add(key)
        if from_server:
            self._from_server.add(key)
            return
        self._from_server.discard(key)
        self.push(cookie)

    def snapshot(self) -> list[Cookie]:
        """Every live stored cookie, oldest write first. Download threads write the store, so read a copy."""
        return [c for k, c in list(self._store.items()) if not (k in self._from_server and c.is_expired())]

    def named(self) -> list[Cookie]:
        """The stored cookies that a lookup by name sees: those not set by a response alone."""
        return [c for k, c in list(self._store.items()) if k not in self._from_server]

    def client_urls(self, domain: str | None = None, name: str | None = None) -> list[str]:
        """URLs the wreq cookie jar could hold a cookie under.

        wreq removes a cookie only at its exact host and path, and its list of cookies does not
        name the host of a host-only one. So a removal names every host this class has set a cookie on, every origin the
        HTTP session has requested, and every stored path of the cookie *name*.
        """
        cookies = self.snapshot()
        hosts = {self.client_url(c) for c in cookies} | {"https://localhost"}
        if self._session is not None:
            hosts |= set(self._session._origins)
        if domain is not None:
            host = domain.lstrip(".")
            hosts = {url for url in hosts if (urlparse(url).hostname or "") == host} | {f"https://{host}"}
        paths = {c.path for c in cookies if c.path and c.path != "/" and (name is None or c.name == name)}
        return sorted(hosts | {url + path for url in hosts for path in paths})

    def remove_cookie_on_client(self, name: str, domain: str | None = None) -> None:
        """Drop a cookie from the wreq cookie jar; call it before the store forgets the cookie's paths.

        The wreq cookie jar keeps its own copy of each cookie a server set. Dropping it from the
        store alone leaves it going out on the wire.
        """
        for url in self.client_urls(domain, name):
            self.wire.remove(name, url)

    def root_cookies(self, origin: str) -> list[wreq.Cookie]:
        """The root-path cookies that a request to *origin* carries, the cookie of its own host last."""
        parsed = urlsplit(origin)
        host = parsed.hostname or ""
        held = [c for c in self.wire.get_all() if c.path == "/"]
        own = [self.wire.get(name, f"{origin}/") for name in dict.fromkeys(c.name for c in held)]
        wide = [c for c in held if c.domain and c.domain != host and self.covers(host, c.domain)]
        return [c for c in (*wide, *own) if c is not None and (parsed.scheme == "https" or not c.secure)]

    def absorb(self, response: Any) -> None:
        """Take the cookies a response set, so a cookie save and a remote client keep them.

        A server cookie replaces each stored cookie of the same name and path that covers the
        response host, and an expired one drops it. A path cookie that replaces none goes in with its
        own path, expiry and domain, outside :attr:`jar`; a root-path one is left to
        :meth:`WreqSession.export_origin_cookies`, so no copy of it goes out twice.
        """
        server_cookies = response.cookies
        if not server_cookies:
            return
        parsed = urlparse(response.url)
        host = parsed.hostname or ""
        if not host:
            return
        default_path = (parsed.path[: parsed.path.rfind("/")] or "/") if parsed.path.startswith("/") else "/"
        now = datetime.now(UTC)
        cookies = self.snapshot()
        for server_cookie in server_cookies:
            path = server_cookie.path if (server_cookie.path or "").startswith("/") else default_path
            expires, max_age = server_cookie.expires, server_cookie.max_age
            if expires is not None and expires.tzinfo is None:
                expires = expires.replace(tzinfo=UTC)
            expired = (max_age is not None and max_age.total_seconds() <= 0) or (expires is not None and expires <= now)
            stored = False
            for cookie in cookies:
                domain = cookie.domain or ""
                if cookie.name != server_cookie.name or cookie.path != path or not domain:
                    continue
                if host != domain.lstrip(".") and not (domain.startswith(".") and host.endswith(domain)):
                    continue
                stored = True
                if expired:
                    self.clear(domain=domain, path=path, name=cookie.name)
                elif cookie.value != server_cookie.value:
                    fresh = copy(cookie)
                    fresh.value = server_cookie.value
                    self.add(fresh, from_server=self.key(cookie) in self._from_server)
            attr = (server_cookie.domain or "").lower().lstrip(".")
            if stored or expired or path == "/" or (attr and not self.domain_ok(host, attr)):
                continue
            if max_age is not None:
                expires = now + max_age
            self.add(
                create_cookie(
                    server_cookie.name,
                    server_cookie.value,
                    domain=f".{attr}" if attr else host,
                    path=path,
                    secure=bool(server_cookie.secure),
                    expires=int(expires.timestamp()) if expires is not None else None,
                ),
                from_server=True,
            )

    @property
    def jar(self) -> CookieJar:
        """Return a CookieJar of the cookies that arrived as a CookieJar (requests compat).

        ``login.save_cookies`` uses this to write cookies back to disk, so it carries a value
        the server rotated for one of those cookies but not the cookies set by name.
        """
        jar = CookieJar()
        for key, cookie in list(self._store.items()):
            if key in self._from_jar:
                jar.set_cookie(cookie)
        return jar

    def update(self, other: Any = None, /, **kwargs: Any) -> None:
        if other is None:
            other = {}
        if isinstance(other, (CookieJar, list)):
            for cookie in other:
                self.add(cookie, from_jar=True)
        elif hasattr(other, "items"):
            for name, value in other.items():
                self.add(create_cookie(name, str(value)))
        for name, value in kwargs.items():
            self.add(create_cookie(name, str(value)))

    def get(  # type: ignore[override]
        self, name: str, default: str | None = None, domain: str | None = None, path: str | None = None
    ) -> str | None:
        """The latest value of *name*."""
        for cookie in reversed(self.named()):
            if cookie.name == name and domain in (None, cookie.domain) and path in (None, cookie.path):
                return cookie.value
        return default

    def set(self, name: str, value: str, domain: str = "localhost", path: str = "/", **kwargs: Any) -> None:
        self.add(create_cookie(name, value, domain=domain, path=path, **kwargs))

    def flat(self) -> dict[str, str]:
        """Each cookie name with its latest value."""
        return {cookie.name: cookie.value or "" for cookie in self.named()}

    def __getitem__(self, name: str) -> str:
        return self.flat()[name]

    def __setitem__(self, name: str, value: str) -> None:
        self.set(name, value)

    def __delitem__(self, name: str) -> None:
        self.clear(name=name)

    def __contains__(self, name: object) -> bool:
        return any(cookie.name == name for cookie in self.named())

    def __iter__(self) -> Iterator:
        return iter(self.flat())

    def __len__(self) -> int:
        return len(self.flat())

    def __bool__(self) -> bool:
        return len(self._store) > len(self._from_server)

    def get_dict(self, domain: str | None = None, path: str | None = None) -> dict[str, str]:
        """Return cookies as a plain dict (requests RequestsCookieJar compat), filtered by exact domain and path."""
        return {c.name: c.value or "" for c in self.named() if domain in (None, c.domain) and path in (None, c.path)}

    def clear(self, domain: str | None = None, path: str | None = None, name: str | None = None) -> None:
        """Remove cookies (requests RequestsCookieJar compat).

        - ``clear()`` removes all cookies.
        - ``clear(domain=..., path=..., name=...)`` removes the cookies that match every given filter.
        """
        if domain is None and path is None and name is None:
            self._store.clear()
            self._from_jar.clear()
            self._from_server.clear()
            self.wire.clear()
            return

        def hit(cookie: Cookie) -> bool:
            return domain in (None, cookie.domain) and path in (None, cookie.path) and name in (None, cookie.name)

        names = {name} if name is not None else {c.name for c in self.snapshot() if hit(c)}
        for each in names:
            self.remove_cookie_on_client(each, domain)
        self._store = {key: c for key, c in list(self._store.items()) if not hit(c)}
        self._from_jar &= self._store.keys()
        self._from_server &= self._store.keys()
        # removal from the wreq cookie jar is by host and name, so put back what a path filter spared
        for cookie in self.snapshot():
            if cookie.name in names:
                self.push(cookie)

    def items(self) -> list[tuple[str, str]]:  # type: ignore[override]
        return list(self.flat().items())

    def keys(self) -> list[str]:  # type: ignore[override]
        return list(self.flat().keys())

    def values(self) -> list[str]:  # type: ignore[override]
        return list(self.flat().values())


class WreqProxyDict(dict):
    """Dict-like proxy config that syncs to the wreq client.

    Accepts ``{"all": url}``, ``{"https": url}``, or ``{"http": url}``. A new proxy drops the client, because wreq
    cannot change the proxy of a live one; the next request makes another, and the HTTP session keeps the cookies.
    """

    def __init__(self, session: WreqSession) -> None:
        super().__init__()
        self._session = session
        self._synced: str | None = None

    def sync(self) -> None:
        proxy = self.get("all") or self.get("https") or self.get("http")
        if proxy != self._synced:
            self._session._client_kwargs["proxies"] = [wreq_proxy(proxy)] if proxy else None
            self._session._client = None
            self._synced = proxy

    def update(self, __m: Any = None, **kwargs: Any) -> None:
        super().update(__m or {}, **kwargs)
        self.sync()

    def __setitem__(self, key: str, value: str) -> None:
        super().__setitem__(key, value)
        self.sync()


class MaxRetriesError(Exception):
    def __init__(self, message: str, cause: Exception | None = None) -> None:
        super().__init__(message)
        self.__cause__ = cause


WREQ_ERROR_TEXT_RE = re.compile(r', (?:error|message|source|reason): (?:"([^"]+)"|(\w+)(?= \}))')
"""The innermost error of wreq's wreq::Error debug text: a quoted text, or a bare kind that ends its struct."""

NETWORK_ERRORS = (
    wreq.ConnectionError,
    wreq.ConnectionResetError,
    wreq.ProxyConnectionError,
    wreq.TimeoutError,
    wreq.RequestError,
    wreq.BodyError,
)
STATUS_CODES = {429: APIErrorCode.RATE_LIMITED, 503: APIErrorCode.SERVICE_UNAVAILABLE}
CUT_BODY = "netty::Error("


def error_text(exc: BaseException) -> str:
    """The message of an exception, without the connection state in a wreq one, which has words such as proxy and auth."""
    return str(exc).partition(", connect_info: ")[0]


def failure_response(exc: BaseException) -> Any:
    """The HTTP response of a status failure, or None.

    WreqSession wraps a forcelist HTTPError in MaxRetriesError as ``__cause__``, so this unwraps one level.
    """
    response = getattr(exc, "response", None)
    return response if response is not None else getattr(exc.__cause__, "response", None)


def failure_reason(exc: BaseException) -> str:
    """Name a request failure without its URL, which can carry signed tokens.

    Gives the HTTP status of a status failure, else the exception class and, for a wreq error,
    its innermost error text.
    """
    inner = exc.__cause__ or exc
    response = failure_response(exc)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return f"{status} {getattr(response, 'reason', '') or ''}".strip()
    texts = WREQ_ERROR_TEXT_RE.findall(error_text(inner))
    return f"{type(inner).__name__} ({''.join(texts[-1])})" if texts else type(inner).__name__


def failure_code(exc: BaseException) -> APIErrorCode | None:
    """The API error code of a request failure: 429, 503 or a wreq transport error, else None.

    wreq raises DecodingError for a cut body and for a broken content encoding, or RequestError with no URI when the
    client has a read timeout, so only a body that its transport failed to read is a network fault. A proxy failure
    stays uncoded, so that categorize_exception reports it as INVALID_PROXY.
    """
    status = getattr(failure_response(exc), "status_code", None)
    if isinstance(status, int):
        return STATUS_CODES.get(status)
    text = str(exc)
    if isinstance(exc, (wreq.DecodingError, wreq.RequestError)) and "uri: " not in text:
        return APIErrorCode.NETWORK_ERROR if CUT_BODY in text else None
    if isinstance(exc, wreq.ProxyConnectionError) or not isinstance(exc, NETWORK_ERRORS):
        return None
    return APIErrorCode.NETWORK_ERROR


MANIFEST_SUFFIXES = (".mpd", ".m3u8")
BODY_EXTENSIONS = {"dash+xml": ".mpd", "mpegurl": ".m3u8", "json": ".json", "javascript": ".js", "xml": ".xml"}

record_bodies = True
"""False in a server process (``serve`` and its download job worker): it writes no body file."""


def body_extension(content_type: str, path: str) -> str:
    """The file extension of a body from its content type: a manifest keeps .mpd or .m3u8, an unknown type is .bin."""
    kind = content_type.partition(";")[0].strip().lower()
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in MANIFEST_SUFFIXES and "json" not in kind:
        return suffix
    for marker, extension in BODY_EXTENSIONS.items():
        if marker in kind:
            return extension
    return mimetypes.MimeTypes().guess_extension(kind) or ".bin"


def sent_body(content_type: str, data: Any, encoding: str | None = None) -> bytes:
    """The bytes of a sent request body: a string as UTF-8, bytes with their Content-Encoding undone when it decodes.

    A multipart, file or iterator body has none.
    """
    if isinstance(data, str):
        return data.encode("utf-8")
    if isinstance(data, bytes) and "multipart/" not in content_type.lower():
        if encoding:
            from unshackle.core.api.compression import decode_body

            try:
                return decode_body(data, encoding.strip().lower())
            except Exception:
                return data
        return data
    return b""


def wreq_sent(options: dict[str, Any]) -> tuple[str, Any] | None:
    """The content type and body in the wreq options of a request, for its request body file."""
    if "json" in options:
        return "application/json", json.dumps(options["json"])
    if "form" in options:
        return "application/x-www-form-urlencoded", urlencode(options["form"])
    if "body" not in options:
        return None
    return options["headers"].get("content-type", ""), options["body"]


def record_request(
    method: str,
    url: str,
    attempt: int | None,
    *,
    duration: float | None = None,
    response: Any = None,
    status: int | None = None,
    error: BaseException | None = None,
    body: bool = False,
    sent: tuple[Any, ...] | None = None,
) -> None:
    """Write one ``http_request`` debug-log entry for an HTTP attempt, through the debug-log sanitisation.

    ``sent`` (content type, body) and, with ``body`` set, the response body each go to a body file as they are,
    except in a server process; the entry names the files. A body read that fails writes ``body_error``, and the
    entry then raises a requests read error again, because a second read of a cut chunked body returns what arrived
    without an error. The duration stops at the response headers.
    """
    debug_logger = get_debug_logger()
    if not debug_logger or not debug_logger.enabled:
        return
    parts = urlsplit(url)
    host = parts.netloc.rpartition("@")[2]
    number = 0

    def save(data: bytes, content_type: str, *marker: str) -> dict[str, Any]:
        nonlocal number
        number = number or debug_logger.body_number()
        limit = config.debug_requests_body_limit
        cut = bool(limit) and len(data) > limit
        name_parts = [method, host, PurePosixPath(parts.path).stem, *marker]
        name = debug_logger.write_body(
            number, name_parts, body_extension(content_type, parts.path), data[:limit] if cut else data
        )
        if name is None:
            return {}
        return {"body_file": name, **({"body_size": len(data), "body_cut": True} if cut else {})}

    sent_fields: dict[str, Any] = {}
    if sent is not None and record_bodies:
        try:
            if data := sent_body(*sent):
                sent_fields = save(data, sent[0], "request")
        except Exception as e:
            sent_fields = {"body_error": failure_reason(e)}
    size: Any = None
    received: dict[str, Any] = {}
    read_error: RequestException | None = None
    if response is not None:
        status = response.status_code
        content_type = response.headers.get("content-type") or ""
        size = response.headers.get("content-length")
        if body and record_bodies and "event-stream" not in content_type.lower():
            try:
                data = response.content
            except Exception as e:
                data = b""
                received = {"body_error": failure_reason(e)}
                if isinstance(e, RequestException):
                    read_error = e
            if data:
                received = save(data, content_type)
                if not str(size).isdigit():
                    size = len(data)
    log_event(
        "http_request",
        request={
            "method": method,
            "host": host,
            "path": parts.path or "/",
            "query": parts.query or None,
            "attempt": attempt,
            **sent_fields,
        },
        response={"status": status, "size": int(size) if str(size).isdigit() else None, **received},
        duration_ms=None if duration is None else round(duration * 1000, 1),
        failure=failure_reason(error) if error is not None else None,
    )
    if read_error is not None:
        raise read_error


class RecordedAdapter:
    """Wrap a transport adapter so that each send writes an ``http_request`` debug-log entry.

    urllib3 retries inside one send, so the attempts before the last come from its retry history, with no
    duration or size. A failed send records only its last failure. Attributes read through to the adapter,
    but a write stays on the wrapper: change ``session.adapters`` instead.
    """

    def __init__(self, adapter: BaseAdapter) -> None:
        self.adapter = adapter

    def __getattr__(self, name: str) -> Any:
        if name == "adapter":
            raise AttributeError(name)
        return getattr(self.adapter, name)

    def send(self, request: PreparedRequest, **kwargs: Any) -> Response:
        method, url = request.method or "", request.url or ""
        sent = (request.headers.get("Content-Type") or "", request.body, request.headers.get("Content-Encoding"))
        started = time.monotonic()
        try:
            response = self.adapter.send(request, **kwargs)
        except Exception as e:
            record_request(method, url, None, duration=time.monotonic() - started, error=e, sent=sent)
            raise
        history = getattr(getattr(response.raw, "retries", None), "history", None) or ()
        for attempt, past in enumerate(history, 1):
            record_request(method, url, attempt, status=past.status, error=past.error)
        record_request(
            method,
            url,
            len(history) + 1,
            duration=time.monotonic() - started,
            response=response,
            body=not kwargs.get("stream"),
            sent=sent,
        )
        return response


class RecordedSession(Session):
    """A requests.Session that writes an ``http_request`` debug-log entry for each request and redirect hop.

    ``record_request = False`` turns it off.
    """

    record_request = True

    def get_adapter(self, url: str) -> BaseAdapter:
        adapter = super().get_adapter(url)
        return RecordedAdapter(adapter) if self.record_request and config.debug_requests else adapter  # type: ignore[return-value]


def record_requests(session: Any) -> None:
    """With debug_requests on, make a requests.Session write an ``http_request`` debug-log entry per request.

    The session gets a subclass made at run time, so it no longer pickles. Only the HTTP sessions that core builds
    call this: a service's own extra requests.Session writes no entry.
    """
    if config.debug_requests and isinstance(session, Session) and not isinstance(session, RecordedSession):
        cls: type = type(session)
        if cls not in RECORDED_CLASSES:
            RECORDED_CLASSES[cls] = type(cls.__name__, (RecordedSession, cls), {})
        session.__class__ = RECORDED_CLASSES[cls]


RECORDED_CLASSES: dict[type, type] = {}


def unrecorded_view(session: Session) -> Session:
    """A shallow copy of a requests ``session`` that writes no debug_requests entry.

    copy() would keep only ``Session.__attrs__`` and drop the attributes that a subclass sets.
    """
    view = object.__new__(type(session))
    view.__dict__.update(session.__dict__)
    view.record_request = False  # type: ignore[attr-defined]
    return view


def unrecorded(session: Any, method: str, url: str, **kwargs: Any) -> Any:
    """Call ``session.<method>(url)`` with no debug_requests debug-log entry, for a range read or probe of media bytes."""
    if isinstance(session, WreqSession):
        kwargs["record_request"] = False
    elif isinstance(session, RecordedSession):
        session = unrecorded_view(session)
    return getattr(session, method)(url, **kwargs)


class WreqSession:
    """TLS-fingerprinted HTTP session powered by wreq (Rust/BoringSSL).

    Drop-in replacement for CurlSession with requests-compatible API.
    Supports browser impersonation (Chrome, Firefox, Edge, Safari, OkHttp),
    retry with exponential backoff, cookie persistence, and proxies.

    unshackle makes the client lazily on the first request, so you can
    configure headers, cookies, and proxies freely before it opens any
    connection. ``hooks`` holds response hooks in the requests shape; see request().
    """

    def __init__(
        self,
        max_retries: int = MAX_RETRIES,
        backoff_factor: float = BACKOFF_FACTOR,
        max_backoff: float = MAX_BACKOFF,
        status_forcelist: list[int] | None = None,
        allowed_methods: set[str] | None = None,
        catch_exceptions: tuple[type[Exception], ...] | None = None,
        **session_kwargs: Any,
    ) -> None:
        self.max_retries = max_retries
        self.backoff_factor = backoff_factor
        self.max_backoff = max_backoff
        self.status_forcelist = status_forcelist or list(STATUS_FORCELIST)
        self.allowed_methods = allowed_methods or set(RETRY_METHODS)
        self.catch_exceptions = catch_exceptions or (*NETWORK_ERRORS, wreq.DecodingError)
        self.log = logging.getLogger(self.__class__.__name__)

        client_kwargs: dict[str, Any] = {}
        for key in (
            "impersonate",
            "timeout",
            "connect_timeout",
            "read_timeout",
            "verify",
            "pool_idle_timeout",
            "pool_max_idle_per_host",
            "pool_max_size",
            "tcp_keepalive",
            "tcp_keepalive_interval",
            "tcp_keepalive_retries",
            "http1_only",
            "http2_only",
            "tcp_nodelay",
        ):
            if key in session_kwargs:
                client_kwargs[key] = session_kwargs.pop(key)
        proxy_url = session_kwargs.pop("proxy", None)

        self.verify: bool = client_kwargs.get("verify", True)

        self._client_kwargs = dict(client_kwargs)
        self._client: Client | None = None
        self._origins: set[str] = set()

        self._headers = WreqSessionHeaders()
        self.cookies = WreqCookieAdapter(self)
        self.proxies = WreqProxyDict(self)
        self.proxy_exempt = False  # True: this HTTP session goes direct on purpose, so the proxy check skips it
        self.hooks = default_hooks()

        if "headers" in session_kwargs:
            self.headers.update(session_kwargs.pop("headers"))
        if "cookies" in session_kwargs:
            self.cookies.update(session_kwargs.pop("cookies"))
        if "proxies" in session_kwargs:
            self.proxies.update(session_kwargs.pop("proxies"))
        if proxy_url:
            self.proxies.update({"all": proxy_url})

    @property
    def headers(self) -> WreqSessionHeaders:
        return self._headers

    @headers.setter
    def headers(self, value: Any) -> None:
        headers = WreqSessionHeaders()
        headers.update(value)
        self._headers = headers

    def ensure_client(self) -> Client:
        """Lazily make the wreq client on first use."""
        client = self._client
        if client is None:
            client = self._client = Client(cookie_provider=self.cookies.wire, **client_options(self._client_kwargs))
        return client

    @staticmethod
    def parse_cookie_header(header: str) -> Iterator[tuple[str, str]]:
        """The ``(name, value)`` pairs of a ``name=value; ...`` header string."""
        for pair in header.split(";"):
            name, separator, value = pair.partition("=")
            if separator:
                yield name.strip(), value.strip()

    def export_origin_cookies(self) -> dict[str, str]:
        """Cookie headers of the wreq cookie jar, one per origin this HTTP session has requested.

        wreq does not name the host of a host-only cookie, so this covers the origins already
        requested and no others, at the root path only.
        """
        exported: dict[str, str] = {}
        for origin in list(self._origins):
            if cookies := self.cookies.root_cookies(origin):
                exported[origin] = "; ".join(f"{c.name}={c.value}" for c in cookies)
        return exported

    def scoped_cookies(self) -> CookieJar:
        """Every cookie this HTTP session sends, each scoped to its domain.

        The wreq cookie jar's root-path cookies of each requested origin come first, then the
        cookies stored in :attr:`cookies` with their own paths.
        """
        jar = CookieJar()
        hosts: dict[str, set[str]] = {}
        for origin, header in self.export_origin_cookies().items():
            host = urlparse(origin).hostname or ""
            for name, value in self.parse_cookie_header(header):
                jar.set_cookie(create_cookie(name, value, domain=host))
                hosts.setdefault(name, set()).add(host)
        for cookie in self.cookies.snapshot():
            live = any(WreqCookieAdapter.covers(h, cookie.domain or "") for h in hosts.get(cookie.name, ()))
            if not (live and cookie.path in ("", "/")):
                jar.set_cookie(cookie)
        return jar

    def import_origin_cookies(self, exported: dict[str, str]) -> None:
        """Load cookie headers from :meth:`export_origin_cookies` into this HTTP session."""
        for origin, header in exported.items():
            for name, value in self.parse_cookie_header(header):
                self.cookies.wire.add(wreq.Cookie(name, value), origin)

    def build_url(self, url: str, params: Any | None = None) -> str:
        """Encode params into the URL (wreq has no params kwarg).

        Accepts the same shapes as requests: a mapping, a sequence of pairs, or a
        pre-built query string/bytes. This method appends a string verbatim (already
        encoded). urlencode() would raise TypeError on it.
        """
        if not params:
            return url
        if isinstance(params, bytes):
            extra = params.decode("utf-8")
        elif isinstance(params, str):
            extra = params
        else:
            extra = urlencode(params, doseq=True)
        parsed = urlparse(url)
        separator = "&" if parsed.query else ""
        query = parsed.query + separator + extra if parsed.query else extra
        return urlunparse(parsed._replace(query=query))

    def get_sleep_time(self, response: WreqResponse | None, attempt: int) -> float | None:
        if response:
            retry_after = response.headers.get("Retry-After")
            if retry_after:
                wait: float | None = None
                try:
                    wait = float(retry_after)
                except ValueError:
                    try:
                        retry_date = parsedate_to_datetime(retry_after)
                        if retry_date.tzinfo is None:
                            retry_date = retry_date.replace(tzinfo=UTC)
                        wait = (retry_date - datetime.now(UTC)).total_seconds()
                    except Exception:
                        # parsedate_to_datetime itself raises ValueError on malformed dates
                        # (Python >= 3.10); an unusable header must not escape the retry loop
                        wait = None
                if wait is not None and math.isfinite(wait):
                    # a hostile Retry-After (e.g. 86400) would otherwise park the caller for a day
                    return min(wait, self.max_backoff)

        if attempt == 0:
            return 0.0

        backoff_value = self.backoff_factor * (2 ** (attempt - 1))
        jitter = backoff_value * 0.1
        sleep_time = backoff_value + random.uniform(-jitter, jitter)
        return min(sleep_time, self.max_backoff)

    def absorb_cookies(self, response: WreqResponse) -> WreqResponse:
        """Store the cookies a response set; a cookie fault must never fail the request."""
        try:
            self.cookies.absorb(response)
        except Exception:  # nosec B110 - the store keeps its old value, the wreq cookie jar still has the new one
            pass
        return response

    def keep_cookies(self, url: str, jar: CookieJar) -> None:
        """Take the cookies that a response from outside this HTTP session set, as its own requests take them."""
        parsed = urlsplit(url)
        self._origins.add(f"{parsed.scheme}://{parsed.netloc}")
        cookies = [WreqCookieAdapter.to_wreq(cookie) for cookie in jar]
        for cookie in cookies:
            self.cookies.wire.add(cookie, url)
        self.cookies.absorb(SimpleNamespace(url=url, cookies=cookies))

    def send_attempt(
        self,
        client: Any,
        wreq_method: Any,
        method: str,
        url: str,
        attempt: int,
        record: bool,
        read: bool,
        sent: tuple[str, Any] | None,
        kwargs: dict[str, Any],
    ) -> WreqResponse:
        """Send one HTTP attempt. With debug_requests on, log it, and when ``record`` is set write its debug-log entry.

        ``read`` reads the whole body of a 2xx response in the attempt, so a body cut short fails the attempt, and
        writes the body to a body file. Any other response keeps its status and a lazy body. ``sent`` writes the
        request body.
        """
        started = time.monotonic()
        try:
            response = self.absorb_cookies(WreqResponse(client.request(wreq_method, url, **kwargs)))
            headers_at = time.monotonic()
            if read and response.ok:
                _ = response.content
        except Exception as e:
            if record:
                record_request(method, url, attempt, duration=time.monotonic() - started, error=e, sent=sent)
            raise
        if config.debug_requests:
            parsed_url = urlsplit(url)
            port_str = f":{parsed_url.port}" if parsed_url.port else ""
            if not port_str:
                port_str = ":443" if parsed_url.scheme == "https" else ":80"
            host_url = f"{parsed_url.scheme}://{parsed_url.hostname}{port_str}"
            path_and_query = parsed_url.path + (f"?{parsed_url.query}" if parsed_url.query else "")
            if not path_and_query:
                path_and_query = "/"
            content_length = response.headers.get("content-length") or response.content_length

            log_msg = (
                f'{host_url} "{method} {path_and_query} {response.version}" {response.status_code} {content_length}'
            )
            self.log.debug(log_msg)
        if record:
            record_request(method, url, attempt, duration=headers_at - started, response=response, body=read, sent=sent)
        return response

    def request_options(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        """The wreq options of a request: its own keywords, the headers of the HTTP session and the redirect rule."""
        options = {k: v for k, v in kwargs.items() if k in REQUEST_OPTIONS and v is not None}
        seconds(options, "timeout", "read_timeout")
        limit = kwargs.get("max_redirects")
        limit = MAX_REDIRECTS if limit is None else max(limit - 1, 0)
        options["redirect"] = Policy.limited(limit) if kwargs.get("allow_redirects", True) else Policy.none()
        if isinstance(options.get("proxy"), str):
            options["proxy"] = wreq_proxy(options["proxy"])
        headers = dict(kwargs.get("headers") or {})
        added = ["content-type"] if "json" in options or "form" in options else []
        if options.keys() & {"auth", "basic_auth", "bearer_auth"}:
            added.append("authorization")
            headers = {name: value for name, value in headers.items() if name.lower() != "authorization"}
        return options | header_options(self._client_kwargs.get("impersonate"), headers, added, self.headers.pairs())

    def request(self, method: str, url: str, **kwargs: Any) -> WreqResponse:
        """Send a request, retrying on the status forcelist and on the caught exception types.

        This method retries only the methods in allowed_methods. Any other method gets one try.
        A max_retries kwarg overrides the HTTP session retry budget for this call alone, where 0
        means one try with no retries. Once the budget is spent, this method raises
        MaxRetriesError with the last failure as its cause, and with its API error code when it
        retried. With max_retries=0 the caller owns the retries and the code. A record_request=False kwarg keeps
        this call out of the debug_requests debug-log entries.

        No local keeps a caught error past its attempt, because a cycle through its traceback would keep the track of
        the caller in memory.

        The hooks in hooks["response"] run once on the response that this method returns, in order and with no
        keyword arguments, as requests runs them; a hook that returns a response replaces it. wreq follows redirects
        inside the client, so a hook sees only the final response.
        """
        client = self.ensure_client()
        method_upper = method.upper() if isinstance(method, str) else str(method).upper()

        max_retries = kwargs.pop("max_retries", None)
        if max_retries is None:
            max_retries = self.max_retries

        url = self.build_url(url, kwargs.pop("params", None))
        url = wire_url(self.build_url(url, kwargs.pop("query", None)))

        parsed_origin = urlparse(url)
        if run_proxy.watched and not self.proxy_exempt and not self._client_kwargs.get("proxies"):
            try:
                run_proxy.check(parsed_origin.hostname, sys._getframe(1))
            except Exception:  # nosec B110 - the proxy check only warns, it must never fail a request
                pass
        if parsed_origin.scheme and parsed_origin.netloc:
            self._origins.add(f"{parsed_origin.scheme}://{parsed_origin.netloc}")

        read = not kwargs.pop("stream", None)

        data = kwargs.pop("data", None)
        if data is not None:
            if isinstance(data, dict):
                kwargs["form"] = list(data.items())
            elif isinstance(data, (str, bytes)):
                kwargs["body"] = data
            else:
                kwargs["body"] = data

        wreq_method = METHOD_MAP.get(method_upper)
        if wreq_method is None:
            raise ValueError(f"Unsupported HTTP method: {method}")

        record = kwargs.pop("record_request", True) and config.debug_requests
        options = self.request_options(kwargs)
        sent = wreq_sent(options) if record else None

        if method_upper not in self.allowed_methods:
            once = self.send_attempt(client, wreq_method, method_upper, url, 1, record, read, sent, options)
            return dispatch_hook("response", self.hooks, once)

        response: WreqResponse | None = None

        for attempt in range(max_retries + 1):
            last_exception: Exception | None = None
            try:
                response = self.send_attempt(
                    client, wreq_method, method_upper, url, attempt + 1, record, read, sent, options
                )
            except self.catch_exceptions as e:
                last_exception = e
                response = None
                failure = failure_reason(e)
            else:
                if not self.retries(method_upper, response.status_code):
                    return dispatch_hook("response", self.hooks, response)
                last_exception = HTTPError(
                    f"Received status code: {response.status_code}",
                    response=response,  # type: ignore[arg-type]
                )
                failure = failure_reason(last_exception)

            if attempt < max_retries:
                self.log.warning(f"{failure}({urlparse(url).path}). Retrying... ({attempt + 1}/{max_retries})")
                if sleep_duration := self.get_sleep_time(response, attempt + 1):
                    if sleep_duration > 0:
                        time.sleep(sleep_duration)
            else:
                break

        attempts = f" after {max_retries + 1} attempts" if max_retries else ""
        error = MaxRetriesError(
            f"{method_upper} {parsed_origin.hostname} failed{attempts}: {failure}", cause=last_exception
        )
        code = failure_code(last_exception) if max_retries and last_exception else None
        try:
            raise coded(error, code) if code else error
        finally:
            del error, last_exception

    def retries(self, method: str, status: int) -> bool:
        """Whether request() retries a response of this method and status, so its hooks do not see it."""
        return method in self.allowed_methods and status in self.status_forcelist

    def get(self, url: str, **kwargs: Any) -> WreqResponse:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> WreqResponse:
        return self.request("POST", url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> WreqResponse:
        return self.request("PUT", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> WreqResponse:
        return self.request("DELETE", url, **kwargs)

    def head(self, url: str, **kwargs: Any) -> WreqResponse:
        return self.request("HEAD", url, **kwargs)

    def options(self, url: str, **kwargs: Any) -> WreqResponse:
        return self.request("OPTIONS", url, **kwargs)

    def patch(self, url: str, **kwargs: Any) -> WreqResponse:
        return self.request("PATCH", url, **kwargs)

    def websocket(self, url: str, headers: dict[str, Any] | None = None) -> WebSocket:
        """Open a websocket at a ``ws://`` or ``wss://`` URL, with the TLS profile and the proxy of this HTTP session.

        A new wreq client makes the handshake with ``headers`` alone, so the cookies of the HTTP session stay out of it.
        """
        if run_proxy.watched and not self.proxy_exempt and not self._client_kwargs.get("proxies"):
            try:
                run_proxy.check(urlparse(url).hostname, sys._getframe(1))
            except Exception:  # nosec B110 - the proxy check only warns, it must never fail a handshake
                pass
        record = config.debug_requests
        started = time.monotonic()
        try:
            options = header_options(self._client_kwargs.get("impersonate"), headers, HANDSHAKE_HEADERS)
            socket = Client(**client_options(self._client_kwargs)).websocket(wire_url(url), **options)
        except Exception as error:
            if record:
                record_request("GET", url, 1, duration=time.monotonic() - started, error=error)
            raise
        if record:
            record_request("GET", url, 1, duration=time.monotonic() - started, status=socket.status.as_int())
        return socket

    def prepare_request(self, req: Request) -> Request:
        """Compatibility shim for services using prepared requests."""
        # Merge session headers into request headers
        if req.headers:
            merged = dict(self.headers)
            merged.update(req.headers)
            req.headers = merged
        else:
            req.headers = dict(self.headers)
        return req

    def send(self, req: Request, **kwargs: Any) -> WreqResponse:
        """Compatibility shim for services using prepared requests."""
        method = req.method or "GET"
        url = req.url or ""

        send_kwargs: dict[str, Any] = {}
        if req.headers:
            send_kwargs["headers"] = dict(req.headers)
        if req.data:
            send_kwargs["data"] = req.data
        if req.json:
            send_kwargs["json"] = req.json

        send_kwargs.update(kwargs)
        return self.request(method, url, **send_kwargs)

    def mount(self, prefix: str, adapter: Any) -> None:
        """No-op. wreq does TLS and connection pooling natively."""
        pass

    def close(self) -> None:
        """No-op. wreq manages its own resources."""
        pass


AnySession = Session | WreqSession

# Services outside the repo import these two older names.
RnetSession = WreqSession
RnetResponse = WreqResponse


def session(
    browser: str | None = None,
    browser_headers: bool = True,
    **kwargs: Any,
) -> WreqSession:
    """
    Make a WreqSession with TLS fingerprinting (browser/app impersonation).

    Args:
        browser: Exact wreq.Profile preset name. Examples:
                 "Chrome131", "OkHttp4_12", "Edge101", "Firefox135",
                 "Safari18", "OkHttp5", "Opera118"
                 Uses the configured default from config if not specified.
                 See wreq.Profile for all available presets.
        browser_headers: False sends the TLS ClientHello of the preset without its browser headers, as an app does.
                 An ``impersonate`` keyword replaces both.
        **kwargs: Additional arguments passed to WreqSession constructor.

    Returns:
        WreqSession configured with browser impersonation and retry behaviour.

    Examples:
        session()                               # Default browser from config
        session("OkHttp4_12")                   # OkHttp 4.12 fingerprint
        session("Chrome131")                    # Chrome 131
        session("Edge101", max_retries=3)       # Edge 101 with custom retry
        session("SafariIos26", browser_headers=False)  # an iOS app: the TLS of Safari, no Safari headers
    """
    if browser is None:
        browser = config.network.get("browser", "Chrome131")

    impersonate = resolve_impersonate(browser)

    session_kwargs: dict[str, Any] = {
        "impersonate": impersonate if browser_headers else Emulation(impersonate, headers=False)
    }
    # optional client knobs, see docs/reference/configuration/network.md
    for key in (
        "http1_only",
        "http2_only",
        "pool_max_idle_per_host",
        "pool_max_size",
        "tcp_nodelay",
        "connect_timeout",
        "read_timeout",
        "timeout",
        "pool_idle_timeout",
        "tcp_keepalive",
        "tcp_keepalive_interval",
        "tcp_keepalive_retries",
    ):
        if key in config.network:
            session_kwargs[key] = config.network[key]
    session_kwargs.update(kwargs)

    # Connection-pool / timeout defaults applied only when neither config.network nor the caller set them.
    # connect_timeout + read_timeout mirror the requests-path default timeout (CONNECT_TIMEOUT, READ_TIMEOUT)
    # so an unset config still gets a bounded connect and read like requests; pool_idle_timeout stays under
    # the typical ~60s CDN idle kill; pool_max_idle_per_host follows POOL_MAX_SIZE, sized above the worker
    # cap because hedge racers and tail-boost parts push in-flight requests past it; tcp_keepalive keeps
    # long idle segments warm.
    session_kwargs.setdefault("connect_timeout", CONNECT_TIMEOUT)
    session_kwargs.setdefault("read_timeout", READ_TIMEOUT)
    session_kwargs.setdefault("pool_idle_timeout", 55)
    session_kwargs.setdefault("pool_max_idle_per_host", POOL_MAX_SIZE)
    session_kwargs.setdefault("tcp_keepalive", 30)

    session_obj = WreqSession(**session_kwargs)
    session_obj.headers.update(config.headers)
    return session_obj
