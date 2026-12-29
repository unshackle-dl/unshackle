"""Run each download batch through the native boltcutter binary.

unshackle runs the boltcutter binary from the scripts folder of this environment, where uv sync installs it, else from
the binaries folders or PATH; a missing binary, or one of another job protocol, fails the run. boltcutter keeps the
.!dev partial and resume, the range verdicts, the retry budget and the proxy, and splits a large single URL into
ranged parallel parts. A batch keeps the submission window, races a slow or stalled segment with a second request,
hands its last big segments to ranged parts on idle workers and runs more requests per worker for small segments when
the worker count is the default. With adaptive on, a batch and the parts of a single URL follow the worker target. The
connections above the workers of each come from one budget of the run, which this process splits among the running
batches and files in parts. A process stays with its HTTP session and runs the next batch on the connections of the
last one. Under a speed limit it asks this process for byte grants from the one TokenBucket.
requests prepares the requests of a requests session, one for the segments of a folder when only their URL and Range
differ, so the URL, headers, auth, cookies and proxy are the ones requests would send; a redirect follows the limit and
the cookie jar of the session kind. An HTTP session setting boltcutter cannot copy fails the batch (Uncopyable).
boltcutter sends events and this module writes the debug-log records from them.
"""

from __future__ import annotations

import contextlib
import email.message
import functools
import http.client
import importlib
import io
import itertools
import json
import logging
import netrc
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import urllib.request
import weakref
from collections.abc import Callable, Generator, Iterable, Iterator, MutableMapping
from http import cookiejar
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import click
import rnet
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from cryptography.x509.oid import PublicKeyAlgorithmOID
from requests import HTTPError, PreparedRequest, Request, Response, Session
from requests.auth import HTTPBasicAuth, HTTPProxyAuth, _basic_auth_str
from requests.cookies import MockRequest, MockResponse, RequestsCookieJar, get_cookie_header
from requests.exceptions import SSLError
from requests.hooks import default_hooks
from requests.sessions import merge_setting
from requests.structures import CaseInsensitiveDict
from requests.utils import NETRC_FILES, get_netrc_auth, select_proxy
from urllib3 import HTTPHeaderDict, HTTPResponse
from urllib3.util.ssl_ import create_urllib3_context

from unshackle.core import binaries
from unshackle.core.constants import DOWNLOAD_CANCELLED, DownloadCancelled
from unshackle.core.downloaders.ranges import has_range_header
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.session import (
    ImpersonateOption,
    RecordedSession,
    RnetCookieAdapter,
    RnetResponse,
    failure_reason,
    failure_response,
    unrecorded_view,
)
from unshackle.core.utilities import log_event
from unshackle.core.utils import run_proxy, sslciphers
from unshackle.core.utils.sslciphers import SSLCiphers

log = logging.getLogger("boltcutter")
# the package re-exports a requests() function under the submodule's name
dl = importlib.import_module("unshackle.core.downloaders.requests")
PROTOCOL = 9
# rnet 2.4.2 stops at its tenth redirect, so its client follows nine
RNET_REDIRECTS = 9


@functools.cache
def protocol(path: Path) -> int | None:
    """The job protocol of the binary at path, or None for a binary older than the protocol check."""
    first = (binaries.probe_output(path, ["--protocol"]) or "").split()[:1]
    return int(first[0]) if first and first[0].isdigit() else None


def locate() -> Path | None:
    """The boltcutter binary in the scripts folder of this environment, else in the binaries folders or on PATH.

    A binary of the job protocol wins over one found earlier, so a local build can stand in for the installed one.
    """
    scripts = shutil.which("boltcutter", path=sysconfig.get_path("scripts"))
    first = Path(scripts) if scripts else None
    if first and protocol(first) == PROTOCOL:
        return first
    other = binaries.find("boltcutter")
    return other if other and (first is None or protocol(other) == PROTOCOL) else first


def binary() -> Path:
    """The boltcutter binary; raises a one-line ClickException when it is missing or speaks another job protocol."""
    path = locate()
    if path is None:
        message = f"No boltcutter binary in {sysconfig.get_path('scripts')}, the binaries folders or PATH"
    elif (spoken := protocol(path)) != PROTOCOL:
        says = "gives no job protocol" if spoken is None else f"speaks job protocol {spoken}"
        message = f"boltcutter {path} {says}, unshackle needs {PROTOCOL}"
    else:
        return path
    raise coded(click.ClickException(message), APIErrorCode.DOWNLOAD_ERROR)


ITEM_KEYS = {"url", "headers", "proxies"}


def emulation_name(preset: str | None) -> str | None:
    """An rnet preset name (Safari17_4_1) as the wreq-util profile name (safari_17.4.1)."""
    if not preset:
        return None
    name = re.sub(r"(?<=[a-z])(?=[A-Z0-9])", "_", preset).lower().replace("ok_http", "okhttp")
    return re.sub(r"(?<=\d)_(?=\d)", ".", name)


STATIC_AUTH = (HTTPBasicAuth, HTTPProxyAuth)


class MergeRefused(Exception):
    """boltcutter cannot merge or decrypt a segment of the batch with certainty; the track goes back to the merge of
    unshackle."""


class Uncopyable(click.ClickException):
    """A setting of the HTTP session that boltcutter cannot send as the session would; it fails the batch in one line."""

    error_code = APIErrorCode.DOWNLOAD_ERROR


def session_spec(
    session: Any | None,
    headers: MutableMapping[str, str | bytes] | None = None,
    cookies: MutableMapping[str, str] | CookieJar | None = None,
    proxy: str | None = None,
    urls: list[Any] | None = None,
) -> dict[str, Any]:
    """The job settings of the HTTP session for a batch of urls; raises Uncopyable for a setting boltcutter cannot send.

    No HTTP session means the requests.Session that requests() builds from headers, cookies and proxy. An item with a
    request argument other than its headers and proxies is Uncopyable too.
    """
    try:
        extra = next((set(u) - ITEM_KEYS for u in urls or () if isinstance(u, dict) and set(u) - ITEM_KEYS), None)
        if extra:
            raise Uncopyable(f"an item passes {', '.join(sorted(extra))}")
        if session is None:
            session = dl.plain_session(headers, cookies, proxy)
        if dl.is_requests_session(session):
            return requests_spec(session, urls)
        if dl.is_rnet_session(session):
            return rnet_spec(session)
        raise Uncopyable(f"{type(session).__name__} is not a requests or rnet session")
    except Uncopyable as e:
        raise Uncopyable(f"boltcutter cannot run the batch: {e}") from None


REQUESTS_SEND_PATH = (
    "send", "request", "get", "get_adapter", "rebuild_auth", "rebuild_proxies", "rebuild_method", "should_strip_auth",
    "get_redirect_target", "resolve_redirects",
)  # fmt: skip
RNET_SEND_PATH = ("send", "request", "get", "send_attempt", "get_adapter")


def refuse_send_path(session: Any, names: tuple[str, ...], copied: tuple[type, ...]) -> None:
    """Refuses an HTTP session whose instance or whose own subclass replaces a method on the way a request is sent."""
    for name in names:
        if name in vars(session):
            raise Uncopyable(f"the HTTP session replaces {name}()")
    for cls in type(session).__mro__:
        if cls in copied or cls is object or not any(issubclass(cls, c) for c in copied):
            continue
        for name in names:
            if name in vars(cls):
                raise Uncopyable(f"the HTTP session {cls.__name__} overrides {name}()")


def requests_spec(session: Session, urls: list[Any] | None = None) -> dict[str, Any]:
    """The settings of a requests session that are the same for each request; build_job prepares each request.

    An auth other than a static one stays only when it hands back each request of the batch as it got it.
    """
    from unshackle.core.service import TimeoutSession

    refuse_send_path(session, REQUESTS_SEND_PATH, (Session, TimeoutSession, RecordedSession))
    identity = client_identity(session.cert) if session.cert else None
    suites: dict[SSLCiphers, tuple[str, str] | None] = {}
    for prefix, adapter in session.adapters.items():
        if dl.rebuildable_adapter(adapter):
            continue
        if type(adapter) is not SSLCiphers:
            raise Uncopyable(f"the adapter {type(adapter).__name__} on {prefix} cannot be copied")
        context: Any = adapter._ssl_context
        own = context.identity
        if context.client_cert and own is None:
            raise Uncopyable(f"cannot copy the client certificate of the SSLCiphers adapter on {prefix}")
        if own and identity and own != identity:
            raise Uncopyable(
                f"the SSLCiphers adapter on {prefix} loads a client certificate other than the session one"
            )
        if own:
            refuse_key(own, f"the SSLCiphers adapter on {prefix}")
        suites[adapter] = own
    # build_job prepares each request once, so an auth must give the same header on every call
    batch = {str(u["url"] if isinstance(u, dict) else u) for u in urls or ()}
    auth = session.auth
    if auth is not None and not isinstance(auth, tuple) and type(auth) not in STATIC_AUTH:
        if not batch:
            raise Uncopyable(f"no batch URL to check the auth {type(auth).__name__} on")
        requests_of = {
            (str(u["url"]), tuple(sorted((u.get("headers") or {}).items()))) if isinstance(u, dict) else (str(u), ())
            for u in urls or ()
        }
        jar = session.cookies.copy()
        cookies: tuple[RequestsCookieJar, set[str], dict[tuple[Any, ...], str | None]] = (
            jar,
            {c.path for c in jar},
            {},
        )
        if not all(is_guard(auth, session, url, dict(headers), cookies) for url, headers in requests_of):
            raise Uncopyable(f"the auth {type(auth).__name__} changes the request for a URL of the batch")
    probe = session.prepare_request(Request("GET", min(batch, default="https://example.invalid/")))
    settings = session.merge_environment_settings(probe.url, {}, True, None, None)
    verify = settings["verify"]
    return dict(
        kind="requests",
        session=session,
        verify=verify is not False,
        ca=verify if isinstance(verify, str) else None,
        identity=identity,
        suites=suites,
        http1_only=True,
        read_timeout=dl.READ_TIMEOUT,
        cookies=session.cookies,
        max_redirects=session.max_redirects,
        level=create_urllib3_context().security_level,
        hooks=probe.hooks["response"],
        hook_kwargs=dict(settings, timeout=(dl.CONNECT_TIMEOUT, dl.READ_TIMEOUT)),
    )


def is_guard(
    auth: Any,
    session: Session,
    url: str,
    headers: dict[str, Any] | None = None,
    cookies: tuple[RequestsCookieJar, set[str], dict[tuple[Any, ...], str | None]] | None = None,
) -> bool:
    """Whether auth only checks the request for url with the item headers and the cookies of the session: it hands it
    back with its URL, headers, body and hooks as they were, so a request that build_job prepares once is the one each
    try would send. cookies is a copy of the jar with the arguments of cookie_header, shared over a batch.
    """
    if cookies is None:
        jar = session.cookies.copy()
        cookies = (jar, {c.path for c in jar}, {})
    probe = PreparedRequest()
    try:
        probe.prepare(
            method="GET",
            url=url,
            headers=merge_setting(headers or {}, session.headers, dict_class=CaseInsensitiveDict),
            hooks=default_hooks(),
        )
        if len(cookies[0]) and "Cookie" not in probe.headers:
            cookie, _ = cookie_header(cookies[0], probe, cookies[1], cookies[2])
            if cookie is not None:
                probe.headers["Cookie"] = cookie
    except Exception:
        return False

    def state() -> tuple[Any, ...]:
        return probe.url, dict(probe.headers), probe.body, {k: list(v) for k, v in probe.hooks.items()}

    before = state()
    return auth(probe) is probe and state() == before


def client_identity(cert: str | tuple[str, str]) -> tuple[str, str]:
    """The PEM certificate chain and PKCS#8 private key of a requests cert: one file with both, or a pair of files."""
    cert_file, key_file = cert if isinstance(cert, (tuple, list)) else (cert, cert)
    try:
        identity = sslciphers.client_identity(cert_file, key_file)
    except (OSError, ValueError, TypeError) as e:
        raise Uncopyable(
            f"cannot read the client certificate {cert_file}: {getattr(e, 'strerror', None) or e}"
        ) from None
    refuse_key(identity, f"the client certificate {cert_file}")
    return identity


BORINGSSL_CURVES = {"secp256r1", "secp384r1", "secp521r1"}


@functools.cache
def unusable_key(identity: tuple[str, str]) -> str | None:
    """The kind of the client key of identity when BoringSSL cannot load it, else None. BoringSSL loads RSA keys in a
    certificate that is not RSA-PSS, ECDSA keys on P-256, P-384 and P-521, and Ed25519 keys.
    """
    chain, pem = identity
    key = serialization.load_pem_private_key(pem.encode(), None)
    if isinstance(key, ec.EllipticCurvePrivateKey):
        return None if key.curve.name in BORINGSSL_CURVES else key.curve.name
    leaf = x509.load_pem_x509_certificate(chain.encode())
    if isinstance(key, rsa.RSAPrivateKey) and leaf.public_key_algorithm_oid != PublicKeyAlgorithmOID.RSASSA_PSS:
        return None
    return None if isinstance(key, ed25519.Ed25519PrivateKey) else type(key).__name__


def refuse_key(identity: tuple[str, str], where: str) -> None:
    kind = unusable_key(identity)
    if kind is not None:
        raise Uncopyable(f"boltcutter cannot use the {kind} client key of {where}")


def rnet_spec(session: Any) -> dict[str, Any]:
    """The client settings of an RnetSession that change a request; pool and socket settings change none."""
    from unshackle.core.session import RnetSession

    refuse_send_path(session, RNET_SEND_PATH, (RnetSession,))
    kwargs = session._client_kwargs
    preset = kwargs.get("impersonate")
    options: dict[str, Any] = {}
    if isinstance(preset, ImpersonateOption):
        os_name = preset.impersonate_os
        options = dict(
            platform=str(os_name).rsplit(".", 1)[-1].lower() if os_name is not None else None,
            skip_http2=bool(preset.skip_http2),
            skip_headers=bool(preset.skip_headers),
        )
        preset = preset.impersonate
    elif preset is not None and not isinstance(preset, rnet.Impersonate):
        raise Uncopyable(f"the impersonate setting {type(preset).__name__} keeps no readable preset")
    verify = kwargs.get("verify", True)
    if not isinstance(verify, (bool, str, os.PathLike)):
        raise Uncopyable(f"verify is a {type(verify).__name__}")
    hooks = session.hooks.get("response") or []
    return dict(
        kind="rnet",
        session=session,
        impersonate=str(preset).rsplit(".", 1)[-1] if preset is not None else None,
        headers=dict(session.headers),
        cookies=session.scoped_cookies(),
        proxy=run_proxy.proxy_of(session),
        verify=verify is not False,
        ca=None if isinstance(verify, bool) else os.fspath(verify),
        http1_only=bool(kwargs.get("http1_only")),
        http2_only=bool(kwargs.get("http2_only")),
        timeout=kwargs.get("timeout"),
        connect_timeout=kwargs.get("connect_timeout"),
        max_redirects=RNET_REDIRECTS,
        hooks=[hooks] if callable(hooks) else list(hooks),
        hook_kwargs={},
        **options,
    )


def tuning() -> dict[str, Any]:
    """The retry, timeout, hedge, adaptive, tail-boost and fan-out constants of requests.py, as they are now."""
    from unshackle.core.session import MAX_BACKOFF

    return dict(
        max_attempts=dl.MAX_ATTEMPTS,
        outage_attempts=dl.OUTAGE_ATTEMPTS,
        retry_wait=float(dl.RETRY_WAIT),
        max_backoff=float(MAX_BACKOFF),
        max_resumes=dl.MAX_RESUMES,
        min_resume_progress=dl.MIN_RESUME_PROGRESS,
        request_chunk_size=dl.REQUEST_CHUNK_SIZE,
        min_request_chunk=dl.MIN_REQUEST_CHUNK,
        connect_timeout=float(dl.CONNECT_TIMEOUT),
        read_timeout=float(dl.rnet_read_timeout()),
        progress_window=float(dl.PROGRESS_WINDOW),
        range_parallel_min_size=dl.RANGE_PARALLEL_MIN_SIZE,
        range_parallel_min_part_size=dl.RANGE_PARALLEL_MIN_PART_SIZE,
        range_parallel_part_size=dl.RANGE_PARALLEL_PART_SIZE,
        probe_drain_limit=dl.PROBE_DRAIN_LIMIT,
        hedge_factor=float(dl.HEDGE_FACTOR),
        hedge_min_wait=float(dl.HEDGE_MIN_WAIT),
        hedge_stall_wait=float(dl.HEDGE_STALL_WAIT),
        submission_window=dl.submission_window(1),
        adaptive_tick=float(dl.ADAPTIVE_TICK),
        adaptive_min=dl.ADAPTIVE_MIN,
        adaptive_error_burst=dl.ADAPTIVE_ERROR_BURST,
        adaptive_gain=float(dl.ADAPTIVE_GAIN),
        adaptive_wait=float(dl.ADAPTIVE_WAIT),
        tail_boost_max_per_cycle=dl.TAIL_BOOST_MAX_PER_CYCLE,
        tail_boost_min_segment_size=dl.TAIL_BOOST_MIN_SEGMENT_SIZE,
        tail_boost_part_size=dl.TAIL_BOOST_PART_SIZE,
        fan_bytes=dl.FAN_BYTES,
        fan_max_h2=dl.FAN_MAX_H2,
        fan_max_h1=dl.FAN_MAX_H1,
        shared_writer_min_runners=dl.SHARED_WRITER_MIN_RUNNERS,
    )


def grant_size(rate: float) -> int:
    """Bytes per grant at a speed limit of rate bytes/s: a tenth of a second of it, from 16 KiB to 1 MiB.

    The helper asks for one grant at a time and writes a large read in grant-sized slices, so a grant it holds and has
    not written yet is the most the limit can run ahead by. The floor keeps a slow limit from a grant per small read.
    """
    return min(1 << 20, max(16 << 10, int(rate / 10)))


def parts_may_write(save: Path) -> bool:
    """Whether ranged parts may write save, by the files on disk that boltcutter reads.

    A save with no .!dev beside it is a finished file, and a .!dev with bytes and no save is a sequential partial that
    resumes. A save beside its .!dev is the leftover of a cancelled or killed ranged download, which starts over. Parts
    would write through a link at save, which the sequential start removes.
    """
    if save.is_symlink():
        return False
    partial = save.with_name(save.name + ".!dev")
    if save.exists():
        return partial.exists()
    try:
        return partial.stat().st_size == 0
    except OSError:
        return True


def build_job(
    items: list[dict[str, Any]],
    spec: dict[str, Any],
    workers: int,
    segmented: bool,
    adaptive: bool = False,
    default_workers: bool = False,
    merge: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The JSON job for the items: each has url and save_path, and may have headers or proxies.

    Only the HTTP session gives headers, cookies and the proxy, each cookie scoped to its own domain. The headers
    of an rnet HTTP session go once at job level; a segment carries only its own headers and Cookie. A segment of
    a requests session carries the whole request that requests prepares for it. One URL of more than one worker, with no Range
    header and a save path that parts_may_write allows, gets ranged parts; a speed limit asks for grants instead. The cookies of the
    HTTP session also go to the jar of the helper, which sends them on a redirect to another host. A requests session
    also sends the netrc login of each host, which the helper puts on a redirect hop to that host.
    """
    tune = tuning()
    for key in ("connect_timeout", "read_timeout"):
        if spec.get(key) is not None:
            tune[key] = float(spec[key])
    requests_kind = spec.get("kind") == "requests"
    suites: dict[SSLCiphers, tuple[str, str] | None] = spec.get("suites") or {}
    index = {a: i for i, a in enumerate(suites)}
    mounts: list[tuple[str, int | None]] = []
    if requests_kind:
        session = spec["session"]
        mounts = [(p, index.get(a)) for p, a in session.adapters.items()]
        segments = prepared(session, items)
        logins = netrc_logins(session)
        base: dict[str, Any] = {}
    else:
        base, segments = rnet_segments(items, spec)
        logins = {}
    limiter = dl.speed_limiter
    if limiter is not None:
        # at most a quarter second of the limit in flight per batch, as the bodies arrive ahead of the grants; not
        # divided by workers, as boltcutter keeps its connections only for a job of equal tuning
        tune["fan_bytes"] = min(tune["fan_bytes"], int(limiter.rate / dl.default_max_workers() / 4))
    first = items[0]
    ranged = (
        len(items) == 1
        and not segmented
        and workers > 1
        and limiter is None
        and not has_range_header(first)
        and parts_may_write(Path(first["save_path"]))
    )
    return dict(
        workers=workers,
        ceiling=dl.ceiling_of(workers, default_workers),
        adaptive=adaptive,
        default_workers=default_workers,
        ranged=ranged,
        grant=grant_size(limiter.rate) if limiter is not None else 0,
        emulation=emulation_name(spec.get("impersonate")),
        platform=spec.get("platform"),
        skip_http2=bool(spec.get("skip_http2")),
        skip_headers=bool(spec.get("skip_headers")),
        verify=spec.get("verify", True) is not False,
        ca=spec.get("ca"),
        identity=spec.get("identity"),
        timeout=spec.get("timeout"),
        prepared=requests_kind,
        cookies=jar_cookies(spec.get("cookies") or (), requests_kind),
        max_redirects=spec.get("max_redirects", RNET_REDIRECTS),
        level=spec.get("level", 0),
        ciphers=[
            [
                ":".join(c["name"] for c in a._ssl_context.get_ciphers()),
                a._ssl_context.security_level,
                own,
            ]
            for a, own in suites.items()
        ],
        mounts=mounts,
        http1_only=bool(spec.get("http1_only")),
        http2_only=bool(spec.get("http2_only")),
        segmented=segmented,
        hooks=bool(spec.get("hooks")),
        netrc=logins,
        headers=header_list(base, requests_kind),
        tuning=tune,
        segments=segments,
        **({"merge": merge} if merge else {}),
    )


def netrc_logins(session: Session) -> dict[str, str]:
    """The Authorization of each host of the netrc file, as rebuild_auth sets it on a redirect hop to that host.

    The file and the login are the ones get_netrc_auth picks; a default entry has the name "default". A file that cannot
    be read or parsed gives no logins. An entry that Basic auth cannot encode in Latin-1 gives an empty login, so that its
    host takes neither its own login nor the default one.
    """
    if not session.trust_env:
        return {}
    places = [os.environ["NETRC"]] if "NETRC" in os.environ else [f"~/{name}" for name in NETRC_FILES]
    path = next((p for p in map(os.path.expanduser, places) if os.path.exists(p)), None)
    if path is None:
        return {}
    try:
        hosts = netrc.netrc(path).hosts
    except (netrc.NetrcParseError, OSError, ValueError):
        return {}
    logins = {}
    for host, (login, account, password) in hosts.items():
        try:
            logins[host] = _basic_auth_str(login or account, password)
        except UnicodeEncodeError:
            logins[host] = ""
    return logins


PLAIN = r"[\w.~!$&'()*+,;=:@-]++|%2[0-9A-CF]|%3[A-F]"
PLAIN_URL = re.compile(
    rf"(https?://[^/?#]+/(?:[^?#]*/)?)(?!\.)(?:{PLAIN})*+(?:(\?)(?:{PLAIN}|[/?])++|(\?[^#]+))?", re.ASCII
).fullmatch
PLAIN_RANGE = re.compile(r"bytes=[0-9]+-[0-9]*").fullmatch


def shared_key(item: dict[str, Any]) -> tuple[Any, ...] | None:
    """What the items of one folder share when only their file name, query and Range differ.

    None for a URL whose file name may need quoting, or a header value that is not text. A query that may need quoting is
    in the shared part, and so is a Range header of an unusual form. The params of an HTTP session join a URL with a query
    in a different way.
    """
    match = PLAIN_URL(str(item["url"]))
    own = dict(item.get("headers") or {})
    if match is None or not all(type(text) is str for text in (*own, *own.values())):
        return None
    if PLAIN_RANGE(own.get("Range", "")):
        own["Range"] = None
    return *match.groups(), tuple(own.items()), tuple((item.get("proxies") or {}).items())


def with_range(headers: list[list[str]], item: dict[str, Any]) -> list[list[str]]:
    """The shared headers with the Range of the item."""
    byte_range = (item.get("headers") or {}).get("Range")
    return [[k, byte_range if k == "Range" else v] for k, v in headers] if byte_range else headers


def prepared(session: Session, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each segment as requests sends it: its URL with params, headers with auth and cookies, and proxy.

    requests prepares one request for the items of one shared_key, when it only adds params to the URL and each path of
    the folder gets the same cookies. An own prepare_request or a custom auth of the HTTP session runs for each item.

    The netrc auth and the environment proxies are read once per host for the whole batch, not once per request:
    prepare_request runs on a view with trust_env off, so requests does not read netrc again for each segment. The view
    has an empty cookie jar, and cookie_header gives each request the Cookie header of the jar of the HTTP session.
    """
    view = unrecorded_view(session)
    view.trust_env = False
    view.cookies = RequestsCookieJar()
    # a copy: the cookie policy drops the expired cookies from the jar it reads
    jar = session.cookies.copy()
    paths = {c.path for c in jar}
    headers_of: dict[tuple[Any, ...], str | None] = {}
    netrc = session.trust_env and not session.auth
    auths: dict[str, Any] = {}
    proxy_maps: dict[tuple[Any, ...], Any] = {}
    steady = (
        "prepare_request" not in vars(session)
        and type(session).prepare_request is Session.prepare_request
        and (session.auth is None or type(session.auth) in (tuple, *STATIC_AUTH))
    )
    shared: dict[tuple[Any, ...], tuple[str, list[list[str]], str | None]] = {}
    segments = []
    for index, item in enumerate(items):
        key = shared_key(item) if steady else None
        if key in shared:
            params, headers, proxy = shared[key]
            url, headers = str(item["url"]) + params, with_range(headers, item)
            segments.append(dict(index=index, url=url, path=str(item["save_path"]), headers=headers, proxy=proxy))
            continue
        own = dict(item.get("headers") or {})
        if not any(str(k).lower() == "accept-encoding" for k in own):
            own["Accept-Encoding"] = "identity"
        host = urlsplit(item["url"]).netloc
        auth = None
        if netrc:
            if host not in auths:
                auths[host] = get_netrc_auth(item["url"])
            auth = auths[host]
        request = view.prepare_request(Request("GET", item["url"], headers=own, auth=auth))
        whole_folder = True
        if len(jar) and "Cookie" not in request.headers:
            cookie, whole_folder = cookie_header(jar, request, paths, headers_of)
            if cookie is not None:
                # requests adds the Cookie header after the merged headers and before those that the auth adds
                merged = {k.lower() for k in merge_setting(own, session.headers, dict_class=CaseInsensitiveDict)}
                pairs = list(request.headers.items())
                request.headers = CaseInsensitiveDict(
                    [p for p in pairs if p[0].lower() in merged]
                    + [("Cookie", cookie)]
                    + [p for p in pairs if p[0].lower() not in merged]
                )
        url = str(request.url)
        own_proxies = dict(item.get("proxies") or {})
        proxy_key = (host, tuple(sorted(own_proxies.items())))
        if proxy_key not in proxy_maps:
            proxy_maps[proxy_key] = session.merge_environment_settings(url, own_proxies, True, None, None)["proxies"]
        headers = header_list(dict(request.headers), True)
        proxy = select_proxy(url, proxy_maps[proxy_key])
        if key and whole_folder and url.startswith(str(item["url"])):
            shared[key] = url[len(str(item["url"])) :], headers, proxy
        segments.append(dict(index=index, url=url, path=str(item["save_path"]), headers=headers, proxy=proxy))
    return segments


def cookie_header(
    jar: RequestsCookieJar, request: PreparedRequest, paths: set[str], known: dict[tuple[Any, ...], str | None]
) -> tuple[str | None, bool]:
    """The Cookie header that requests gives request from jar, and whether each path in its folder gets the same one.

    The jar is read once for each scheme, host and folder of the path. The cookie policy reads only the scheme, the
    host and the path of a request. Each path in one folder matches the same cookie paths, except a cookie path that
    goes on past the folder: for such a folder, each request reads the jar again.
    """
    split = urlsplit(str(request.url))
    path = cookiejar.request_path(MockRequest(request))  # type: ignore[attr-defined]
    folder = path[: path.rfind("/") + 1]
    if any(p and p.startswith(folder) and len(p) > len(folder) for p in paths):
        return get_cookie_header(jar, request), False
    key = (split.scheme, split.netloc, folder, request.headers.get("Host"))
    if key not in known:
        known[key] = get_cookie_header(jar, request)
    return known[key], True


def rnet_segments(items: list[dict[str, Any]], spec: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The job headers and the segments of an rnet session: the session headers once, a Cookie per segment."""
    jar = RequestsCookieJar()
    for cookie in spec.get("cookies") or ():
        jar.set_cookie(cookie)
    # a session-level Accept-Encoding becomes identity; only a per-request one stays
    base = {str(k): v for k, v in (spec.get("headers") or {}).items() if str(k).lower() != "accept-encoding"}
    base_cookie = any(k.lower() == "cookie" for k in base)
    session_proxy = spec.get("proxy") or None
    paths = {c.path for c in jar}
    headers_of: dict[tuple[Any, ...], str | None] = {}
    shared: dict[tuple[Any, ...], tuple[list[list[str]], str | None]] = {}
    segments = []
    for index, item in enumerate(items):
        url = item["url"]
        key = shared_key(item)
        if key in shared:
            headers, proxy = shared[key]
            headers = with_range(headers, item)
        else:
            own = {str(k): v for k, v in (item.get("headers") or {}).items()}
            cookie, whole_folder = None, True
            if paths:
                cookie, whole_folder = cookie_header(jar, Request("GET", url).prepare(), paths, headers_of)
            if cookie and not base_cookie and not any(k.lower() == "cookie" for k in own):
                own["Cookie"] = cookie
            headers = header_list(own)
            proxy = select_proxy(url, item.get("proxies")) or session_proxy
            if key and whole_folder:
                shared[key] = headers, proxy
        segments.append(dict(index=index, url=url, path=str(item["save_path"]), headers=headers, proxy=proxy))
    return base, segments


def jar_cookies(cookies: Iterable[Cookie], requests_kind: bool) -> list[list[str]]:
    """Each cookie as the URL and the Set-Cookie value that put it in the jar of the helper.

    For an rnet session a cookie whose domain starts with a dot goes to the subdomains too, any other one only to its
    own host, as RnetSession.to_rnet sets it. For a requests session, as its cookie policy sends them: an expired
    cookie stays out, a named domain goes to its subdomains, a domain <host>.local also to a <host> with no dot, and a
    cookie with no domain goes to every host, with an empty URL.
    """
    pairs = []
    for cookie in cookies:
        if requests_kind and cookie.is_expired():
            continue
        host = (cookie.domain or "").lstrip(".")
        if not host:
            if requests_kind:
                pairs.append(["", f"{cookie.name}={cookie.value or ''}"])
            continue
        path = cookie.path or "/"
        value = f"{cookie.name}={cookie.value or ''}; Path={path}" + ("; Secure" if cookie.secure else "")
        scheme = "https" if cookie.secure else "http"
        domain = (cookie.domain or "").startswith(".") or (
            requests_kind and "." in host and not host.replace(".", "").isdigit()
        )
        pairs.append([f"{scheme}://{host}{path}", f"{value}; Domain={host}" if domain else value])
        stem = host.removesuffix(".local")
        if requests_kind and stem != host and "." not in stem:
            pairs.append([f"{scheme}://{stem}{path}", value])
    return pairs


def header_list(headers: dict[str, Any], requests_kind: bool = False) -> list[list[str]]:
    """Headers as the [name, value] pairs of the job, without the unset ones.

    boltcutter sends a value of a requests session as Latin-1, so a bytes value of one is read as Latin-1.
    """
    encoding = "latin-1" if requests_kind else "utf-8"
    return [[k, v.decode(encoding) if isinstance(v, bytes) else str(v)] for k, v in headers.items() if v is not None]


def failure(event: dict[str, Any], url: str | None = None) -> Exception:
    """The exception of the helper's error event on url."""
    kind = event.get("kind")
    message = str(event.get("message") or "segment download failed")
    exc: Exception
    text = f"{message} for url: {url}" if url and kind != "disk" else message
    if kind == "status":
        response = Response()
        response.status_code = int(event["status"])
        response.reason = message.partition(" ")[2]
        response.url = url or ""
        exc = HTTPError(text, response=response)
    elif kind == "disk":
        code = event.get("errno")
        exc = OSError(code if code in dl.LOCAL_DISK_ERRNOS else dl.LOCAL_DISK_ERRNOS[0], message)
        coded(exc, APIErrorCode.DOWNLOAD_ERROR)
    elif kind == "tls":
        exc = SSLError(text)
        coded(exc, APIErrorCode.NETWORK_ERROR)
    elif kind == "header":
        exc = ValueError(text)
    else:
        exc = OSError(text)
    if event.get("note"):
        exc.add_note(str(event["note"]))
    return exc


class Unsent(io.BytesIO):
    """The body of a response that the head event does not carry; it records a read."""

    touched = False

    def read(self, size: int | None = -1, /) -> bytes:
        self.touched = True
        return b""

    read1 = read


def rnet_head(url: str, raw: HTTPResponse) -> SimpleNamespace:
    """The rnet response at url, as RnetResponse reads it, from the urllib3 response of a head event.

    The event carries each header byte as one char, and rnet reads a header value as UTF-8. rnet decodes a body with a
    content coding and drops its Content-Encoding and Content-Length, so this does too.
    """
    encoded = dl.is_content_encoded(raw.headers.get("Content-Encoding"))
    headers = rnet.HeaderMap()
    for name, value in raw.headers.items():
        if not (encoded and name.lower() in ("content-encoding", "content-length")):
            headers.append(name, value.encode("latin-1").decode("utf-8", "replace"))
    jar = CookieJar()
    jar.extract_cookies(MockResponse(raw.headers), urllib.request.Request(url))  # type: ignore[arg-type]
    content_type = email.message.Message()
    content_type["Content-Type"] = raw.headers.get("Content-Type", "")
    length = raw.headers.get("Content-Length", "")
    return SimpleNamespace(
        status_code=raw.status,
        ok=200 <= raw.status < 300,
        headers=headers,
        url=url,
        content_length=0 if encoded else int(length) if length.isdigit() else None,
        encoding=content_type.get_content_charset() or "utf-8",
        cookies=[RnetCookieAdapter.to_rnet(c) for c in jar],
        bytes=raw.read,
        stream=lambda: iter((raw.read(),)),
        close=raw.close,
    )


def hook_verdict(event: dict[str, Any], spec: dict[str, Any]) -> tuple[str, Exception | None]:
    """The verdict of the response hooks of the HTTP session on the head event of a response, with its exception.

    The hooks run as dispatch_hook runs them, on the Response that the adapter would build for the request that
    boltcutter sent, or for an rnet session on the RnetResponse that RnetSession.request() would return. A hook that
    raises gives retry; a hook that returns a new response or
    reads a body the event does not carry gives stop. A status that an RnetSession retries gives go with no hook run,
    as RnetSession.request() raises on it before its hooks.
    """
    status = int(event["status"])
    body = event.get("body")
    fp = Unsent() if body is None else io.BytesIO(body.encode("latin-1"))
    session = spec["session"]
    raw = HTTPResponse(
        body=fp,
        headers=HTTPHeaderDict(event["headers"]),
        status=status,
        reason=http.client.responses.get(status, ""),
        preload_content=False,
        decode_content=True,
    )
    response: Any
    if spec["kind"] == "rnet":
        if session.retries("GET", status):
            return "go", None
        response = RnetResponse(rnet_head(event["url"], raw))
    else:
        request = PreparedRequest()
        request.method, request.url = "GET", event["url"]
        request.headers = CaseInsensitiveDict({k: v for k, v in event["request_headers"]})
        response = session.get_adapter(event["url"]).build_response(request, raw)
        response.cookies.extract_cookies(MockResponse(raw.headers), MockRequest(request))  # type: ignore[arg-type]
    host = urlsplit(event["url"]).netloc
    for hook in spec["hooks"]:
        name = getattr(hook, "__qualname__", type(hook).__name__)
        raised: Exception | None = None
        got = None
        try:
            got = hook(response, **spec["hook_kwargs"])
        except Exception as e:
            raised = e
        if isinstance(fp, Unsent) and fp.touched:
            unsent = (
                "longer than the 1 MiB that boltcutter sends" if status >= 400 else "which boltcutter does not send"
            )
            exc = OSError(f"the response hook {name} reads the body of a {status} response from {host}, {unsent}")
            return "stop", coded(exc, APIErrorCode.DOWNLOAD_ERROR)
        if raised is not None:
            return "retry", raised
        if got is not None and got is not response:
            exc = OSError(f"the response hook {name} returns a new response for {host}")
            return "stop", coded(exc, APIErrorCode.DOWNLOAD_ERROR)
    return "go", None


def keep_cookies(session: Any, url: str, values: list[str]) -> None:
    """Store the Set-Cookie values of a helper response in the HTTP session, as its own response would store them."""
    message = email.message.Message()
    for value in values:
        message["Set-Cookie"] = value
    jar = session.cookies if dl.is_requests_session(session) else CookieJar()
    jar.extract_cookies(MockResponse(message), urllib.request.Request(url))  # type: ignore[arg-type]
    if not dl.is_requests_session(session):
        session.keep_cookies(url, jar)


class Process:
    """A boltcutter process that runs one job after another, so a job reuses the connections of the jobs before it.

    It runs in its own process group, so a Ctrl+C reaches it only as the end of its stdin, which cancels its job.
    """

    def __init__(self, path: Path) -> None:
        group: dict[str, Any] = dict(start_new_session=True)
        if sys.platform == "win32":
            group = dict(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        self.path = path
        self.lock = threading.Lock()
        self.stderr = tempfile.TemporaryFile()
        try:
            self.proc = subprocess.Popen(  # noqa: S603 - the binary path comes from the operator's environment
                [str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr, **group
            )
        except BaseException:
            self.stderr.close()
            raise

    def send(self, line: dict[str, Any]) -> None:
        """Write a line to stdin: the run thread of the job and the budget of other batches both write."""
        assert self.proc.stdin is not None
        with self.lock:
            self.proc.stdin.write(json.dumps(line).encode() + b"\n")
            self.proc.stdin.flush()

    def tell(self, line: dict[str, Any]) -> None:
        """Send a line to the running job; a process that has died takes no line, and its job fails on its own."""
        with contextlib.suppress(OSError):
            self.send(line)

    def close(self) -> str:
        """End the process: the end of stdin cancels its job and ends it, a kill ends one that does not stop.

        Nobody reads its events any more, so stdout closes too: a write that waits on a full pipe then fails.
        Returns how it exited, with the last line it wrote to stderr.
        """
        with contextlib.suppress(OSError):
            assert self.proc.stdin is not None
            self.proc.stdin.close()
        with contextlib.suppress(OSError):
            assert self.proc.stdout is not None
            self.proc.stdout.close()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.stderr.seek(0)
        detail = self.stderr.read().decode("utf-8", "replace").strip().splitlines()
        self.stderr.close()
        return f"exited with {self.proc.returncode}: {detail[-1] if detail else 'no output'}"


MERGE_EVENTS: dict[str, Callable[[dict[str, Any]], tuple[dict[str, Any]]]] = {
    "merged": lambda event: (dict(merged=(event["cursor"], event["length"])),),
    "kids": lambda event: (dict(kids=(event["index"], event["kids"])),),
}
"""The events that a merge job still sends after a cancel, as the download loop gets them."""


def merged_after_cancel(worker: Process, lines: Iterable[bytes]) -> Iterator[dict[str, Any]]:
    """The merged and kids events of a cancelled merge job: the end of stdin stops the job, and its writer then reports
    the bytes the output holds, so the next download keeps them. It trusts no decrypted segment without its KIDs."""
    with contextlib.suppress(OSError):
        assert worker.proc.stdin is not None
        worker.proc.stdin.close()
    timer = threading.Timer(5, worker.proc.kill)
    timer.start()
    try:
        for line in lines:
            event = json.loads(line)
            kind = event.get("ev")
            if kind in MERGE_EVENTS:
                yield from MERGE_EVENTS[kind](event)
            elif kind == "done":
                break
    finally:
        timer.cancel()


idle: weakref.WeakKeyDictionary[Any, list[Process]] = weakref.WeakKeyDictionary()
idle_lock = threading.Lock()
job_ids = itertools.count(1)
# the running jobs that hold a share of the run budget: job id to process and the most the job can use
sharing: dict[int, tuple[Process, int]] = {}
budget_lock = threading.Lock()


def spare(job: dict[str, Any]) -> int:
    """The connections a job may run above its workers: none for a batch that neither fans out nor adapts, or for a
    single file that may not get ranged parts or does not adapt. It mirrors Job::fans and Job::adapts of boltcutter."""
    fans = job["segmented"] and job["default_workers"] and not (job["hooks"] and job["timeout"] is not None)
    adapts = job["adaptive"] and (job["segmented"] or job["ranged"]) and not job["grant"]
    if not (fans or adapts):
        return 0
    return int(job["ceiling"]) - int(job["workers"])


def share_out(new: int | None = None) -> int:
    """Split the budget of the run equally among the batches in sharing, the remainder to the oldest, and tell each
    running batch its share. Gives the share of the job new, which has not started yet.

    The budget is the largest spare of the running batches, which is the same for every batch of a run.
    """
    pool = max((most for _, most in sharing.values()), default=0)
    mine = 0
    for rank, job_id in enumerate(sorted(sharing)):
        worker, most = sharing[job_id]
        share = min(most, pool // len(sharing) + (rank < pool % len(sharing)))
        if job_id == new:
            mine = share
        else:
            worker.tell(dict(id=job_id, extra=share))
    return mine


def start(worker: Process, path: Path, line: dict[str, Any]) -> Process:
    """Send the job line to worker, or to a new process when the idle one died after take() looked at it.

    A send that fails for any reason closes its process.
    """
    try:
        worker.send(line)
        return worker
    except OSError:
        worker.close()
    except BaseException:
        worker.close()
        raise
    worker = Process(path)
    try:
        worker.send(line)
    except OSError:
        raise OSError(f"boltcutter {worker.close()}") from None
    except BaseException:
        worker.close()
        raise
    return worker


def close_all(processes: list[Process]) -> None:
    """End the idle processes of an HTTP session that nothing holds any more, or of each one at interpreter exit."""
    while processes:
        processes.pop().close()


def take(session: Any, path: Path) -> Process:
    """The last used idle process of the HTTP session that still runs, whose connections are open, else a new one."""
    with idle_lock:
        kept = idle.get(session, []) if session is not None else []
        for worker in [w for w in reversed(kept) if w.path == path]:
            kept.remove(worker)
            if worker.proc.poll() is None:
                return worker
            worker.close()
    return Process(path)


def give(session: Any, worker: Process) -> None:
    """Keep the process of a job that ended cleanly for the next job of the HTTP session."""
    if session is None:
        worker.close()
        return
    with idle_lock:
        kept = idle.get(session)
        if kept is None:
            kept = idle[session] = []
            weakref.finalize(session, close_all, kept)
        kept.append(worker)


def run(job: dict[str, Any], spec: dict[str, Any] | None = None) -> Generator[dict[str, Any], None, None]:
    """Run the job on an idle helper process of the HTTP session of spec, else a new one, and turn its events into
    downloader events; the HTTP session keeps its cookies, and its response hooks answer the head events.

    Closing the stdin of the process, or the death of this process, cancels the job.
    A process goes back to the HTTP session only after a job that ended cleanly.
    """
    path = binary()
    session = (spec or {}).get("session")
    format_speed = dl.format_speed
    paths = [Path(s["path"]) for s in job["segments"]]

    def url_of(event: dict[str, Any]) -> str | None:
        return job["segments"][event["index"]]["url"] if "index" in event else None

    job_id = next(job_ids)
    worker = take(session, path)
    most = spare(job)
    # a single file takes its share once it is in ranged parts
    shares = most > 0 and job["segmented"]
    # under the lock, so that no share line for this job reaches its process before the job
    with budget_lock:
        try:
            if shares:
                sharing[job_id] = (worker, most)
            job["extra"] = share_out(job_id) if shares else 0
            worker = start(worker, path, dict(id=job_id, job=job))
        except BaseException:
            if sharing.pop(job_id, None) is not None:
                share_out()
            raise
        if shares:
            sharing[job_id] = (worker, most)
    assert worker.proc.stdout is not None
    # a line cut by the death of the helper ends the events: its exit says why
    stdout = itertools.takewhile(lambda line: line.endswith(b"\n"), worker.proc.stdout)
    error: Exception | None = None
    ok: bool | None = None
    exited = ""
    files: set[int] = set()
    raised: dict[int | None, Exception] = {}
    rest: Iterable[bytes] | None = None
    unknown: set[str] = set()
    Events = tuple[dict[str, Any], ...]

    def give_back() -> None:
        with budget_lock:
            if sharing.pop(job_id, None) is not None:
                share_out()

    def on_file(event: dict[str, Any]) -> Events:
        files.add(event["index"])
        if "merge" in job:
            return (dict(written=event["written"], index=event["index"], advance=1),)
        downloaded = dict(file_downloaded=paths[event["index"]], written=event["written"])
        return (downloaded, dict(advance=1)) if job["segmented"] else (downloaded,)

    def on_refused(event: dict[str, Any]) -> None:
        nonlocal error
        if error is None:
            error = MergeRefused(f"{event['reason']}: {event['message']}")

    def on_total(event: dict[str, Any]) -> Events:
        if most > 0 and event.get("parts", 0) > job["workers"]:
            with budget_lock:
                sharing[job_id] = (worker, most)
                share_out()
        return (dict(total=event["n"]),)

    def on_want(event: dict[str, Any]) -> None:
        if dl.speed_limiter is not None:
            dl.speed_limiter.consume(event["n"])
        if not DOWNLOAD_CANCELLED.is_set():
            worker.tell(dict(id=job_id, grant=event["n"]))

    def on_rate(event: dict[str, Any]) -> Events:
        return (dict(downloaded=format_speed(event["bps"])),) if event["bps"] > 0 else ()

    def on_head(event: dict[str, Any]) -> None:
        nonlocal error, rest
        verdict, exc = hook_verdict(event, spec or {})
        answer = dict(id=job_id, head=event["n"], verdict=verdict)
        if verdict == "stop":
            error = error or exc
        elif exc is not None:
            raised[event["n"]] = exc
            if (failed := failure_response(exc)) is not None and failed.headers.get("Retry-After"):
                answer["retry_after"] = str(failed.headers["Retry-After"])
        if DOWNLOAD_CANCELLED.is_set():
            rest = stdout
        else:
            worker.tell(answer)

    def on_retry(event: dict[str, Any]) -> None:
        hook = raised.pop(event.get("head"), None)
        reason = failure_reason(hook) if hook is not None else event["message"]
        log_event(
            "segment_retry",
            message=f"{reason}, retry {event['tries']}/{event['limit'] - 1} in {event['delay']:.1f}s",
            context={"file": event["file"], "failures": event["failures"], "resumes": event["resumes"]},
        )

    def on_workers(event: dict[str, Any]) -> None:
        dl.log_worker_target(event["old"], event["new"], event["speed_bps"], event["reason"])

    def on_ranged_failed(event: dict[str, Any]) -> None:
        give_back()
        exc = raised.pop(event.get("head"), None) or failure(event, url_of(event))
        dl.log_ranged_failure(exc, dl.permanent_status(exc))

    def on_cookie(event: dict[str, Any]) -> None:
        if session is not None:
            keep_cookies(session, event["url"], event["values"])

    def on_error(event: dict[str, Any]) -> None:
        nonlocal error
        if error is None:
            error = raised.pop(event.get("head"), None)
            if error is None:
                error = failure(event, url_of(event))
            elif event.get("note"):
                error.add_note(str(event["note"]))

    def on_fatal(event: dict[str, Any]) -> None:
        nonlocal error
        error = OSError(f"boltcutter: {event['message']}")

    def on_done(event: dict[str, Any]) -> None:
        nonlocal ok
        ok = event["ok"]

    handlers: dict[str, Callable[[dict[str, Any]], Events | None]] = {
        "file": on_file,
        **MERGE_EVENTS,
        "aes": lambda event: (dict(aes=(event["index"], event["note"], event["bytes"], event["file"])),),
        "refused": on_refused,
        "total": on_total,
        "advance": lambda event: (dict(advance=event["n"]),),
        "want": on_want,
        "rate": on_rate,
        "head": on_head,
        "retry": on_retry,
        "workers": on_workers,
        "ranged_failed": on_ranged_failed,
        "cookie": on_cookie,
        "error": on_error,
        "fatal": on_fatal,
        "done": on_done,
    }
    try:
        for line in stdout:
            if DOWNLOAD_CANCELLED.is_set():
                rest = itertools.chain([line], stdout)
                break
            event = json.loads(line)
            ev = event.get("ev")
            handler = handlers.get(ev) if isinstance(ev, str) else None
            if handler is None:
                if (kind := repr(ev)) not in unknown:
                    unknown.add(kind)
                    log.debug("boltcutter sent an event of unknown kind %r", ev)
                continue
            yield from handler(event) or ()
            if ev == "done" or rest is not None:
                break
        if rest is not None and "merge" in job:
            yield from merged_after_cancel(worker, rest)
    finally:
        give_back()
        if ok and error is None:
            give(session, worker)
        else:
            exited = worker.close()
    if error is not None:
        try:
            raise error
        finally:
            error = None
    if DOWNLOAD_CANCELLED.is_set():
        return
    if ok is None:
        raise OSError(f"boltcutter stopped before the batch ended ({exited})")
    if not ok:
        raise OSError(f"boltcutter failed a batch of {len(paths)} files and gave no reason")
    if len(files) < len(paths):
        raise OSError(f"boltcutter ended a batch ok with {len(files)} of {len(paths)} files")


def requests(
    items: list[dict[str, Any]],
    spec: dict[str, Any],
    max_workers: int,
    segmented: bool,
    adaptive: bool = False,
    default_workers: bool = False,
    merge: dict[str, Any] | None = None,
    again: bool = False,
) -> Generator[dict[str, Any], None, None]:
    """A batch through the helper, with the events of requests(); each item has url and save_path.

    default_workers tells boltcutter that max_workers is the default, not a cap the user gave. A segmented batch ends
    with its average speed. A MergeRefused, or with again a network failure (raised as DownloadAgain), does not stop the
    other batches, because the track downloads again on its own. Any other failure of a segmented batch cancels the
    other tracks at once: the pool of dl does so only after the cleanup of the track, which waits for the segments in
    decryption. A single file sets no cancel here: an attachment downloads after the pool, where nothing clears it.
    """
    if DOWNLOAD_CANCELLED.is_set():
        raise DownloadCancelled()
    started = time.monotonic()
    total = 0
    try:
        job = build_job(items, spec, max_workers, segmented, adaptive, default_workers, merge)
        if again:
            # the floor of a single file in ranged parts; also without adaptive, as boltcutter keeps its connections
            # only for a job of equal tuning
            job["tuning"]["adaptive_min"] = max_workers
        for event in run(job, spec):
            total += event.get("written") or 0
            yield event
    except MergeRefused:
        raise
    except Exception as e:
        if again and dl.network_failure(e) and not DOWNLOAD_CANCELLED.is_set():
            from unshackle.core.drm.verify import DownloadAgain

            raise DownloadAgain(str(e)) from e
        if segmented:
            DOWNLOAD_CANCELLED.set()
        yield dict(downloaded="[red]FAILED")
        raise
    if DOWNLOAD_CANCELLED.is_set():
        raise DownloadCancelled()
    elapsed = time.monotonic() - started
    if segmented and elapsed > 0 and total > 0:
        yield dict(downloaded=dl.format_speed(total / elapsed))
