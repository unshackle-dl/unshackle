"""Remote service adapter for unshackle.

A ``TitleSource`` that relays authenticate, get_titles, get_tracks,
get_chapters, and license methods to a remote unshackle server.
Everything else (track selection, download, decrypt, mux) runs locally.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import math
import random
import re
import shlex
import sys
import time
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from copy import copy
from dataclasses import replace
from functools import partial
from http.cookiejar import CookieJar
from threading import Event, Lock, local
from typing import (
    TYPE_CHECKING,
    Any,
    TypeVar,
    cast,
)
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import click
import requests
import urllib3
from requests.adapters import HTTPAdapter, Retry
from rich.padding import Padding
from rich.rule import Rule
from rich.spinner import Spinner

from unshackle.core import login, plugins, process_exit
from unshackle.core.cdm.choice import SYSTEMS
from unshackle.core.config import config
from unshackle.core.console import SyncLive, console
from unshackle.core.constants import AnyTrack, DownloadCancelled, RunCancel
from unshackle.core.credential import Credential
from unshackle.core.drm import CustomDRM, custom_drm, real_kids
from unshackle.core.drm.cenc import PLACEHOLDER_KIDS
from unshackle.core.drm.discovery import track_pssh
from unshackle.core.launch import launch_keys
from unshackle.core.manifests.snapshot import match_track
from unshackle.core.proxies.resolve import is_loopback
from unshackle.core.remote_protocol import (
    BAD_KEY_ROUTE,
    DEVICE_FACT_TYPES,
    HEALTH_ROUTE,
    KEYS_ROUTE,
    LICENSE_ROUTE,
    NO_HELP,
    SEARCH_ROUTE,
    SEGMENT_FILTER_ROUTE,
    SEGMENTS_ROUTE,
    SERVICES_ROUTE,
    SESSION_CREATE_ROUTE,
    SESSION_ROUTE,
    TITLES_ROUTE,
    TRACKS_ROUTE,
    APIErrorCode,
    AuthStatus,
    BadKeyReport,
    ClientErrorKind,
    ClientLogin,
    ClientPlugin,
    LicenseReply,
    LicenseRequest,
    LicensingMode,
    SegmentFilterReply,
    SegmentFilterRequest,
    SegmentsRequest,
    SessionCreate,
    SessionCreated,
    TitlesReply,
    TrackKeys,
    TracksReply,
    TracksRequest,
    cap_note,
    coded,
    is_key_pair,
    is_preference,
)
from unshackle.core.run_plan import session_request
from unshackle.core.search_result import SearchResult
from unshackle.core.secret_session import RedirectRefused, SecretSession, changed_host, origin
from unshackle.core.session import MAX_BACKOFF, record_requests
from unshackle.core.title_source import HeldKeys, KeyArrival, KeyBatch, TitleSource
from unshackle.core.titles import Title_T, Titles_T, remap_titles
from unshackle.core.titles.episode import Episode, Series
from unshackle.core.titles.movie import Movies
from unshackle.core.titles.music import Song
from unshackle.core.tracks import Chapters, Tracks
from unshackle.core.tracks.track import Track
from unshackle.core.tunnel import PROXY_PORTS, TunnelClient, parse_retry_after
from unshackle.core.utilities import log_event
from unshackle.core.utils import run_proxy
from unshackle.core.utils.collections import ci_get, flatten
from unshackle.core.utils.redact import redact_path, redact_text, safe_display_url
from unshackle.core.utils.service_params import service_options
from unshackle.core.wire import apply_tracks_reply, build_chapters, build_music, build_title

if TYPE_CHECKING:
    from pywidevine import PSSH

    from unshackle.core.remote_channel import WebSocketChannel
    from unshackle.core.remote_lifetime import RemoteSessionLifetime

log = logging.getLogger("remote_service")

SENSITIVE_DATA_KEYS = ("credential", "credentials", "password", "token", "api_key")

DEFAULT_AUTH_HEADERS = ["X-Secret-Key", "X-Api-Key"]

# error kinds after which the remote session may be gone: the server restarted, or the tunnel it used closed
SESSION_LOST = (
    APIErrorCode.SESSION_NOT_FOUND,
    ClientErrorKind.CONNECT,
    ClientErrorKind.TIMEOUT,
    ClientErrorKind.TUNNEL_CLOSED,
)
# what a recovering call can meet on its way, so these log only once the recovery fails
RECOVERABLE = (*SESSION_LOST, APIErrorCode.SERVER_DRAINING)


def session_plugins(cdm_for: Callable[..., Any] | None) -> dict[str, ClientPlugin]:
    """Each DRM plugin of this machine for a remote session create: its version, and the facts of its device.

    A fact is the plain value of an attribute that the plugin names in ``device_facts``, never a path or a device file.
    """
    from unshackle.core.cdm.detect import plugin_device

    listed: dict[str, ClientPlugin] = {}
    for plugin in plugins.plugins().values():
        entry = ClientPlugin(version=plugin.version)
        if plugin.device_facts:
            try:
                device = plugin_device(cdm_for, plugin.id)
            except Exception as e:
                log.warning(f"The {plugin.label} device did not load: {e}")
                device = None
            if device is not None:
                entry["device"] = {
                    name: value
                    for name in plugin.device_facts
                    if isinstance(value := getattr(device, name, None), DEVICE_FACT_TYPES)
                }
        listed[plugin.id] = entry
    return listed


def cache_login(cache_files: dict[str, str]) -> ClientLogin:
    """The login entry for the cache files: ``cache_text`` up to ``TEXT_CACHE_BYTES`` of JSON, else ``cache``."""
    if len(json.dumps(cache_files, ensure_ascii=False).encode("utf-8")) <= TEXT_CACHE_BYTES:
        return {"cache_text": cache_files}
    return {
        "cache": {
            key: base64.b64encode(zlib.compress(text.encode("utf-8"))).decode("ascii")
            for key, text in cache_files.items()
        }
    }


def sendable_preferences(preferences: Any) -> dict[str, Any]:
    """The entries of the client's own ``preferences`` block that a remote server takes."""
    if not isinstance(preferences, dict):
        if preferences is not None:
            log.debug(f"Not sending preferences to the remote server: a {type(preferences).__name__}, not a mapping")
        return {}
    sent = {}
    for key, value in preferences.items():
        if is_preference(value):
            sent[key] = value
        else:
            log.debug(f"Not sending preferences.{key} to the remote server: a {type(value).__name__} value")
    return sent


RETRY_AFTER_MAX = 3600
RETRY_AFTER_LOCK = Lock()
RATE_LIMIT_TRIES = 3
TUNNEL_SLOT_POLL = 15
PROBE_TIMEOUT = 30.0
KEYS_TIMEOUT = 5.0
COMPRESS_MIN_BYTES = 4096
"""A smaller request body goes uncompressed: below about one TCP packet the codec saves no round trip."""
REQUEST_LEVEL = 4
"""The brotli level of a request body: the client pays this CPU, not the server."""
TEXT_CACHE_BYTES = 4 * 1024 * 1024
"""The largest cache that goes as ``cache_text``, as JSON; a larger one goes zlib-compressed per file, so the
body stays under the server's 8 MiB login limit."""
REOPEN_WAIT = 1800.0  # seconds a lost session waits for its server to come back; covers a deploy's whole drain
CANCEL_POLL = 0.5


def cancelled() -> bool:
    """Whether Ctrl+C or a stop of the process cancelled the run, so that no thread waits for the server or opens a remote session."""
    return RunCancel.pressed or process_exit.stopping()


def require_run() -> None:
    """Raise the error of a lost remote session when the run is cancelled."""
    if cancelled():
        raise RemoteError("The run was cancelled", APIErrorCode.SESSION_NOT_FOUND)


def pause(seconds: float, until: Event | None = None) -> bool:
    """Wait until ``until`` is set, the time ends or the run is cancelled. Return whether ``until`` is set."""
    deadline = time.monotonic() + seconds
    wait = until.wait if until else time.sleep
    while not (until and until.is_set()) and not cancelled() and (left := deadline - time.monotonic()) > 0:
        wait(min(CANCEL_POLL, left))
    return bool(until and until.is_set())


class _Mute(local):
    """This thread's RemoteError log state: inside ``session_call`` (``recovering``) and under ``quiet()``."""

    recovering = False
    quiet: Callable[[], bool] = staticmethod(cancelled)


_mute = _Mute()

T = TypeVar("T")


@contextlib.contextmanager
def recovering() -> Iterator[None]:
    """Mark this thread's remote calls as recoverable, so a RECOVERABLE error logs at debug level."""
    _mute.recovering = True
    try:
        yield
    finally:
        _mute.recovering = False


@contextlib.contextmanager
def malformed_answer(what: str) -> Iterator[None]:
    """Turn a server answer that does not decode into one RemoteError line instead of a traceback."""
    try:
        yield
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        raise RemoteError(f"The remote server sent malformed {what}: {e}", ClientErrorKind.UNKNOWN) from None


@contextlib.contextmanager
def quiet(when: Callable[[], bool] = lambda: True) -> Iterator[None]:
    """Log this thread's RemoteErrors at debug level, because the caller reports them; only while ``when`` is true."""
    before = _mute.quiet
    _mute.quiet = lambda: before() or when()
    try:
        yield
    finally:
        _mute.quiet = before


def redact_secrets(text: str, data: Mapping[str, Any] | None = None) -> str:
    """Mask URL userinfo and any request-payload secrets before unshackle writes the text to the log."""
    secrets = [v for k in SENSITIVE_DATA_KEYS if isinstance(v := (data or {}).get(k), str) and v]
    return redact_text(text, secrets) or ""


def wait_retry_after(seconds: int, reason: str = "Rate limited by the server") -> None:
    """Count down a wait on the console, as ``--slow`` does, so the caller can retry; one hour at most, the rate-limit window.

    Threads refused together share one countdown, each still waits out its own deadline. A cancel of the run ends every wait.
    """
    deadline = time.monotonic() + min(seconds, RETRY_AFTER_MAX)
    with RETRY_AFTER_LOCK:
        require_run()
        if deadline <= time.monotonic():
            return
        log.info(f"{reason}, retrying in {math.ceil(deadline - time.monotonic())}s")
        spinner = Spinner("dots")
        with SyncLive(Padding(spinner, (0, 5)), console=console, refresh_per_second=12.5, transient=True):
            while (left := deadline - time.monotonic()) > 0:
                spinner.update(text=f"{reason}, retrying in {math.ceil(left)} seconds...")
                time.sleep(min(CANCEL_POLL, left))
                require_run()


class RemoteError(SystemExit):
    """A remote call that failed: logged, then exits a CLI run like ``SystemExit(1)``.

    A serve relaying for a REST client catches it instead and answers with ``message``; ``kind`` is the
    remote server's ``APIErrorCode``, or a ``ClientErrorKind`` when the client failed on its own side.
    (Not ``code``: SystemExit's ``code`` is the exit status.)
    """

    def __init__(self, message: str, kind: str) -> None:
        from unshackle.core.api.sanitize import sanitize_log

        super().__init__(1)
        self.message = sanitize_log(message)
        self.kind = kind
        muted = _mute.quiet() or (_mute.recovering and kind in RECOVERABLE)
        (log.debug if muted else log.error)(self.message)

    def __str__(self) -> str:
        return self.message

    @property
    def session_broke(self) -> bool:
        """Whether the remote session itself is gone, not only this one call."""
        return self.kind in SESSION_LOST


class RemoteClient:
    """HTTP client for the unshackle serve API."""

    def __init__(
        self,
        server_url: str,
        api_key: str,
        auth_headers: list[str] | None = None,
        timeout: float | None = None,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.timeout = timeout or 120
        self.api_key = api_key
        self.auth_headers = list(auth_headers) if auth_headers else list(DEFAULT_AUTH_HEADERS)
        self._auth_header_index = 0
        self._auth_header_lock = Lock()
        self._auth_header_found = False
        self._session: requests.Session | None = None
        self.tunnel: TunnelClient | None = None

    @property
    def session(self) -> requests.Session:
        if self._session is None:
            from unshackle.core import __version__

            self._session = SecretSession()
            record_requests(self._session)
            self._session.headers["User-Agent"] = f"unshackle/{__version__}"
            if self.api_key:
                self._session.headers[self.auth_headers[self._auth_header_index]] = self.api_key
        return self._session

    def next_auth_header(self) -> bool:
        """Move the API key onto the next candidate header. False when no candidate header remains.

        Also False once a foreground call succeeded with the current header: a later 401 is about the API key itself.
        """
        session = self.session
        with self._auth_header_lock:
            if self._auth_header_found or not self.api_key or self._auth_header_index + 1 >= len(self.auth_headers):
                return False
            session.headers.pop(self.auth_headers[self._auth_header_index], None)
            self._auth_header_index += 1
            session.headers[self.auth_headers[self._auth_header_index]] = self.api_key
            return True

    def request(
        self,
        method: str,
        endpoint: str,
        data: Mapping[str, Any] | None = None,
        expect: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Send one request and return its JSON body; an error outside ``expect`` exits, one inside it returns.

        A 401, or a JSON 403, with no error code is a rejected API key; a 403 page is a gateway block, such as a WAF.
        """
        try:
            resp = self.send(method, endpoint, self.timeout, **self.json_payload(data))
        except requests.ConnectionError as e:
            if isinstance(e.args[0] if e.args else None, urllib3.exceptions.ReadTimeoutError):
                raise self.timed_out(endpoint) from None
            server_url = safe_display_url(self.server_url)
            raise RemoteError(f"Could not connect to remote server at {server_url}", ClientErrorKind.CONNECT) from None
        except requests.Timeout:
            raise self.timed_out(endpoint) from None
        except (requests.exceptions.ChunkedEncodingError, requests.exceptions.ContentDecodingError):
            raise RemoteError(
                f"The remote server's answer to {endpoint} was cut off", ClientErrorKind.CONNECT
            ) from None
        except requests.RequestException as e:
            reason = e if isinstance(e, RedirectRefused) else type(e).__name__
            raise RemoteError(
                f"Request to remote server failed on {endpoint}: {reason}", ClientErrorKind.UNKNOWN
            ) from None
        try:
            detail = resp.json()
        except ValueError:
            if resp.status_code < 400:
                raise RemoteError(
                    f"The remote server answered {endpoint} with a body that is not JSON", ClientErrorKind.UNKNOWN
                ) from None
            detail = {}
        if not isinstance(detail, dict):
            raise RemoteError(
                f"The remote server answered {endpoint} with JSON that is not an object", ClientErrorKind.UNKNOWN
            )
        late_error = detail.get("status") == "error" and "error_code" in detail
        if resp.status_code >= 400 or late_error:
            if "error_code" not in detail and (resp.status_code == 401 or (resp.status_code == 403 and detail)):
                server_url = safe_display_url(self.server_url)
                reason = (
                    f"redirects to {origin(resp.url)}, which gets no API key"
                    if changed_host(resp)
                    else "rejected the API key"
                )
                raise RemoteError(
                    f"Remote server {server_url} {reason} (HTTP {resp.status_code})", APIErrorCode.AUTH_FAILED
                )
            page_title = re.search(r"<title>(.*?)</title>", resp.text, re.S) if not detail else None
            fallback = f"HTTP {resp.status_code}: {page_title.group(1).strip()}" if page_title else resp.text
            error_msg = redact_secrets(str(detail.get("message", fallback)), data)
            # a gateway's own error page means the server behind it is down, as when it restarts
            error_code = detail.get("error_code") or (
                ClientErrorKind.CONNECT if resp.status_code >= 500 and not detail else ClientErrorKind.UNKNOWN
            )
            if error_code in expect:
                return detail
            if self.tunnel and self.tunnel.lost:
                raise RemoteError(
                    "The tunnel to the server closed",
                    ClientErrorKind.TUNNEL_CLOSED,
                )
            raise RemoteError(f"Server error [{error_code}]: {error_msg}", error_code)
        return detail

    @staticmethod
    def json_payload(data: Mapping[str, Any] | None) -> dict[str, Any]:
        """The requests arguments for a JSON body; a large one goes brotli-compressed, and the server inflates it."""
        if data is None:
            return {"json": data}
        try:
            raw = json.dumps(data, allow_nan=False, ensure_ascii=False).encode("utf-8")
        except ValueError:
            return {"json": data}
        if len(raw) < COMPRESS_MIN_BYTES:
            return {"json": data}
        from unshackle.core.api.compression import ENCODERS

        return {
            "data": ENCODERS["br"](raw, REQUEST_LEVEL),
            "headers": {"Content-Type": "application/json", "Content-Encoding": "br"},
        }

    def send(
        self, method: str, endpoint: str, timeout: float, background: bool = False, **kwargs: Any
    ) -> requests.Response:
        """Send one request and return the response; ``requests`` raises its own errors.

        A 401 moves the API key to the next candidate header, a gateway's error page goes once more, and a 429 with
        Retry-After waits on the console. A ``background`` call skips the 429 wait.
        """
        url = f"{self.server_url}{endpoint}"
        gateway_retried = False
        rate_waits = 0
        while True:
            resp = getattr(self.session, method)(url, timeout=timeout, **kwargs)
            # servers differ on which header carries the key, so retry the rest before giving up
            if resp.status_code == 401 and not changed_host(resp) and self.next_auth_header():
                continue
            if (
                not background
                and resp.status_code == 429
                and rate_waits < RATE_LIMIT_TRIES
                and (retry_after := parse_retry_after(resp.headers.get("Retry-After")))
            ):
                rate_waits += 1
                wait_retry_after(retry_after)
                continue
            # a proxy HTML page, not the server's JSON, means a dropped tunnel stream, which one retry gets past
            if (
                resp.status_code in (502, 503, 504)
                and not gateway_retried
                and "json" not in resp.headers.get("Content-Type", "")
            ):
                gateway_retried = True
                log.debug(f"HTTP {resp.status_code} from the proxy in front of the server on {endpoint}, retrying once")
                time.sleep(1)
                continue
            if not background and resp.status_code < 400:
                self._auth_header_found = True
            return resp

    def probe(self, endpoint: str, background: bool = True) -> dict[str, Any]:
        """GET a route with a short timeout: the JSON body, or an empty dict when the call fails. Never logs an error."""
        try:
            resp = self.send("get", endpoint, PROBE_TIMEOUT, background=background)
            body = resp.json() if resp.ok else {}
        except (requests.RequestException, ValueError) as e:
            log.debug(f"Probe of {endpoint} failed: {e}")
            return {}
        return body if isinstance(body, dict) else {}

    def timed_out(self, endpoint: str) -> RemoteError:
        return RemoteError(
            f"Request to remote server timed out after {self.timeout}s: {endpoint}",
            ClientErrorKind.TIMEOUT,
        )

    def post(self, endpoint: str, data: Mapping[str, Any], expect: tuple[str, ...] = ()) -> dict[str, Any]:
        return self.request("post", endpoint, data, expect=expect)

    def get(self, endpoint: str) -> dict[str, Any]:
        return self.request("get", endpoint)


def segment_uri_filter(uris: Iterable[Any]) -> Callable[[Any], bool]:
    """Return an HLS ``OnSegmentFilter`` that drops the segments with these URIs.

    A URI also matches without its query string, because a later fetch of the playlist can
    sign the same segment with a new one.
    """
    exact = {str(u) for u in uris}
    paths = {u.split("?")[0] for u in exact}

    def segment_filter(segment: Any) -> bool:
        uri = str(getattr(segment, "absolute_uri", "") or "")
        return bool(exact) and (uri in exact or uri.split("?")[0] in paths)

    return segment_filter


def title_key(title: Title_T) -> tuple:
    """What tells a title apart from the others in one listing, other than its id: a service may vary the id per listing.

    A movie and a song have their name in it, so a title with another name does not match on its year or track number.
    A song with a position has only its id: an edited playlist gives that number to another song.
    """
    if isinstance(title, Episode):
        return (title.season, title.number, title.part)
    if isinstance(title, Song):
        return (title.id,) if title.position else (title.artist, title.album, title.name, title.disc, title.track)
    return (title.name, title.year)


def ids_by_key(titles: Iterable[Title_T]) -> dict[tuple, list[str]]:
    """The ids of the titles under each ``title_key``."""
    ids: dict[tuple, list[str]] = {}
    for title in titles:
        ids.setdefault(title_key(title), []).append(str(title.id))
    return ids


def resolve_auth_headers(svc: dict, server_name: str) -> list[str]:
    """Configured header names first, then the defaults as fallbacks."""
    auth_headers = svc.get("auth_headers")
    if auth_headers is None:
        return list(DEFAULT_AUTH_HEADERS)
    if (
        not isinstance(auth_headers, list)
        or not auth_headers
        or not all(isinstance(h, str) and h.strip() for h in auth_headers)
    ):
        raise click.ClickException(f"Remote service '{server_name}': 'auth_headers' must be a list of header names")
    resolved = [h.strip() for h in auth_headers]
    seen = {h.lower() for h in resolved}
    resolved.extend(h for h in DEFAULT_AUTH_HEADERS if h.lower() not in seen)
    return resolved


ANNOUNCED_SERVERS: set[str] = set()


def resolve_server(server_name: str | None) -> tuple[str, str, dict]:
    """Find the server URL, the API key, and the per-service config in remote_services.

    The per-service config carries the ``_auth_headers`` candidate list for RemoteClient.
    """
    remote_services = config.remote_services
    if not remote_services:
        raise click.ClickException("No 'remote_services' in your unshackle.yaml")

    available = ", ".join(remote_services.keys())
    if server_name:
        name, svc = server_name, remote_services.get(server_name)
        if not svc:
            raise click.ClickException(f"Remote service '{server_name}' not found, available: {available}")
    elif len(remote_services) == 1:
        name, svc = next(iter(remote_services.items()))
        if name not in ANNOUNCED_SERVERS:
            ANNOUNCED_SERVERS.add(name)
            log.info(f"Using remote service: {name}")
    else:
        raise click.ClickException(f"Multiple remote services configured, pick one with --server: {available}")

    services = dict(svc.get("services") or {})
    services["_server_cdm"] = svc.get("server_cdm")
    services["_auth_headers"] = resolve_auth_headers(svc, name)
    services["_timeout"] = svc.get("timeout")
    return svc["url"], svc.get("api_key", ""), services


REMOTE_LIST_TTL = 300.0
REMOTE_LIST_FAILURE_TTL = 30.0
_remote_lists: dict[tuple[str | None, bool], tuple[float, list[dict] | str | None]] = {}
_remote_list_locks: dict[str | None, Lock] = {}


def remote_client(server_name: str | None) -> RemoteClient:
    """A RemoteClient for one ``remote_services`` server, with its auth headers and timeout."""
    url, api_key, services_config = resolve_server(server_name)
    return RemoteClient(url, api_key, services_config.get("_auth_headers"), services_config.get("_timeout"))


def remote_service_list(server_name: str | None, lean: bool = False) -> list[dict] | None:
    """The services a ``remote_services`` server offers, cached for ``REMOTE_LIST_TTL``; None when it is unreachable.

    With ``lean`` the list may leave out the help texts; a cached full list answers a lean call too.

    A server that rejects the API key raises a ClickException coded AUTH_FAILED. A failure is cached for
    ``REMOTE_LIST_FAILURE_TTL``, so a server that is down does not stall every caller for its timeout, and a blip
    does not hide its services for long. One caller fetches; the rest wait for it.
    """

    def cached() -> tuple[float, list[dict] | str | None] | None:
        for key in ((server_name, False), (server_name, True)):
            hit = _remote_lists.get(key)
            failed = hit is not None and not isinstance(hit[1], list)
            ttl = REMOTE_LIST_FAILURE_TTL if failed else REMOTE_LIST_TTL
            if hit and time.monotonic() - hit[0] < ttl and (lean or failed or key[1] is False):
                return hit
        return None

    def answer(listed: list[dict] | str | None) -> list[dict] | None:
        if isinstance(listed, str):
            raise coded(click.ClickException(listed), APIErrorCode.AUTH_FAILED)
        return listed

    if hit := cached():
        return answer(hit[1])
    with _remote_list_locks.setdefault(server_name, Lock()):
        if hit := cached():
            return answer(hit[1])
        services: list[dict] | str | None = None
        try:
            with quiet():
                route = f"{SERVICES_ROUTE}?{urlencode([NO_HELP])}" if lean else SERVICES_ROUTE
                services = remote_client(server_name).get(route).get("services") or []
        except (Exception, SystemExit) as e:
            if isinstance(e, RemoteError) and e.kind == APIErrorCode.AUTH_FAILED:
                services = e.message
            else:
                log.warning(f"Could not list the services of remote server '{server_name}': {e}")
        _remote_lists[(server_name, lean)] = (time.monotonic(), services)
        return answer(services)


def reset_remote_lists() -> None:
    """Forget every cached remote service list, for a config reload."""
    _remote_lists.clear()


def find_remote_service(services: list[dict], name: str) -> dict | None:
    """The remote service ``name`` means: a tag in any case first, then an alias, as local get_tag resolves one."""
    lowered = name.lower()
    return next((svc for svc in services if str(svc.get("tag", "")).lower() == lowered), None) or next(
        (svc for svc in services if lowered in (str(a).lower() for a in svc.get("aliases") or [])), None
    )


def remote_service_params(info: dict, data: dict[str, Any]) -> dict[str, Any]:
    """The remote service's cli options in ``data``, without None, and without False for an option off by default."""
    defaults = {p.get("name"): p.get("default") for p in info.get("cli_params") or [] if p.get("kind") == "option"}
    return {
        k: v
        for k, v in service_options(data, defaults).items()
        if v is not None and (v is not False or defaults[k] is not False)
    }


def make_remote_service(
    ctx: click.Context,
    server_name: str | None,
    service_tag: str,
    title_id: str,
    data: dict[str, Any],
    apply_overrides: bool = True,
) -> RemoteService:
    """A RemoteService for one ``remote_services`` server, set up the way ``dl --remote`` sets one up.

    ``apply_overrides`` False keeps the per-service ``remote_services.<name>.services`` overrides out of this
    process's global config.
    """
    url, api_key, services = resolve_server(server_name)
    own = ci_get(services, service_tag)
    tag = service_tag.lower()
    services_config = {k: v for k, v in services.items() if not (isinstance(k, str) and k.lower() == tag)}
    if isinstance(own, dict) and "server_cdm" in own:
        own = dict(own)
        services_config["_server_cdm"] = own.pop("server_cdm")
    if apply_overrides and own is not None:
        services_config[service_tag] = own
    info = next(
        (s for s in remote_service_list(server_name, lean=True) or [] if str(s.get("tag", "")).lower() == tag), {}
    )
    services_config["_server_accounts"] = info.get("server_accounts")
    services_config["_client_config"] = info.get("client_config")
    services_config["_anonymous_search"] = info.get("anonymous_search")
    params = remote_service_params(info, data)
    return RemoteService(ctx, service_tag, title_id, url, api_key, services_config, service_params=params)


def load_credentials_for_transport(service_tag: str, profile: str | None) -> dict[str, str] | None:
    credential = login.get_credentials(service_tag, profile)
    if credential:
        result: dict[str, str] = {"username": credential.username, "password": credential.password}
        if credential.extra:
            result["extra"] = credential.extra
        return result
    return None


def load_cookies_for_transport(service_tag: str, profile: str | None) -> str | None:
    import zlib

    cookie_path = login.get_cookie_path(service_tag, profile)
    if cookie_path and cookie_path.exists():
        return base64.b64encode(zlib.compress(cookie_path.read_bytes())).decode("ascii")
    return None


def resolve_proxy_arg(proxy_arg: str | None, providers: list | None = None) -> str | None:
    if not proxy_arg:
        return None

    from unshackle.core.proxies.resolve import initialize_proxy_providers, resolve_proxy

    try:
        return resolve_proxy(proxy_arg, initialize_proxy_providers() if providers is None else providers)
    except ValueError as e:
        raise click.ClickException(str(e)) from None


def resolve_remote_proxy_arg(proxy_arg: str, providers: list | None = None) -> str | None:
    """
    Get the proxy URI to send to a server for a --proxy value.

    Control D's proxy URI is a forwarder on this machine, so for a server it becomes the
    profile's resolver instead (`controld://`), and a bare region query skips Control D.
    """
    from unshackle.core.proxies.controld import ControlD
    from unshackle.core.proxies.resolve import find_provider, initialize_proxy_providers, resolve_proxy

    try:
        # the providers dl or a serve already loaded, which a serve leaves empty for a key without server_proxy
        providers = initialize_proxy_providers() if providers is None else providers
        provider, _, query = proxy_arg.partition(":")
        if provider.lower() == "surfsharkvpn" and "@" in query:
            return proxy_arg
        if provider.lower() == "controld" and query:
            controld = find_provider(providers, "controld")
            uri = controld.get_remote_proxy(query)
            if not uri:
                raise ValueError(f"Control D has no location for {query}")
            log.info(f"Using a Control D proxy in {query}, resolved by the server")
            return uri
        return resolve_proxy(proxy_arg, [x for x in providers if not isinstance(x, ControlD)])
    except ValueError as e:
        raise click.ClickException(str(e)) from None


def ws_headers(client: RemoteClient) -> dict[str, str]:
    """The headers of a WebSocket to the server, the API key under the header that the server reads among them."""
    return {k: str(v) for k, v in client.session.headers.items() if k.lower() != "connection"}


def start_tunnel(client: RemoteClient, proxy: str | None = None) -> TunnelClient:
    """Open a tunnel that sends the server's requests out through this machine's own connection, or through
    ``proxy`` from this machine.

    A health probe comes first, so the tunnel copies the auth header that the server reads.
    """
    if proxy and (scheme := urlsplit(proxy).scheme.lower()) not in PROXY_PORTS:
        raise click.ClickException(f"--local-proxy cannot use a {scheme} proxy")
    if not client._auth_header_found:
        client.probe(HEALTH_ROUTE)
    headers = ws_headers(client)
    slot_deadline = time.monotonic() + RETRY_AFTER_MAX
    rate_waits = 0
    while True:
        tunnel = client.tunnel = TunnelClient(client.server_url, headers, proxy)
        try:
            tunnel.start()
            break
        except ConnectionError as e:
            if tunnel.retry_after and rate_waits < RATE_LIMIT_TRIES:
                rate_waits += 1
                wait_retry_after(tunnel.retry_after)
            elif tunnel.at_limit and time.monotonic() < slot_deadline:
                wait_retry_after(TUNNEL_SLOT_POLL, "Every tunnel of this API key is in use")
            else:
                raise click.ClickException(f"--local-proxy could not open a tunnel to the server: {e}") from None
    return tunnel


def server_proxy_arg(params: dict[str, Any]) -> str:
    """The --proxy value to resolve for a server: the one typed when it resolved to a proxy on this machine."""
    proxy = params["proxy"]
    return (params.get("proxy_arg") or proxy) if is_loopback(proxy) else proxy


_CACHE_HEX_ID_RE = re.compile(r"[0-9a-f]{32,}", re.IGNORECASE)


def credential_cache_digests(credential: Credential) -> set[str]:
    """Hex digests a service may embed in cache filenames for this credential."""
    digests = set()
    for text in (credential.dumps(), credential.username, credential.password):
        for algo in ("md5", "sha1", "sha256"):
            digests.add(hashlib.new(algo, text.encode()).hexdigest())
    return digests


def _contains_name(stem: str, name: str) -> bool:
    """True when the stem contains the profile name as a separator-delimited run.

    Both sides casefold and normalise separators, so a profile named "us-east"
    matches "tokens_us-east" and "tokens_US_EAST".
    """
    norm = re.sub(r"[._-]", "_", stem.casefold())
    return f"_{re.sub(r'[._-]', '_', name.casefold())}_" in f"_{norm}_"


def cache_stem_is_relevant(
    stem: str, allowed_digests: set[str], active_profile: str, foreign_profiles: set[str]
) -> bool:
    """True when a cache filename provably belongs to the active remote session.

    A stem fails the check when it embeds a hex digest that the active credential
    does not produce, or another configured profile's name. A digest or profile
    name that matches the active credential takes priority over a foreign profile
    name, because region codes in cache filenames can collide with profile names.
    The exception is a longer foreign name that also matches, since the active
    name is then likely a prefix of it. A stem with no identity marker at all holds
    service-global state, so it passes. The check does not detect a digest cut
    to fewer than 32 characters.
    """
    digests = [d.lower() for d in _CACHE_HEX_ID_RE.findall(stem)]
    if any(d not in allowed_digests for d in digests):
        return False
    if digests:
        return True
    matched_foreign = [n for n in foreign_profiles if _contains_name(stem, n)]
    if _contains_name(stem, active_profile):
        return not any(len(n) > len(active_profile) for n in matched_foreign)
    return not matched_foreign


def cache_key_filter(service_tag: str, profile: str | None) -> Callable[[str], bool]:
    """Return a check for the cache keys that belong to the active credential or profile.

    The check runs :func:`cache_stem_is_relevant` on every path segment of a cache key,
    because a service may embed the credential digest or profile name in a directory name
    as well as in the basename. A profile with no credentials entry uses the default one.
    """
    credential = login.get_credentials(service_tag, profile)
    allowed = credential_cache_digests(credential) if credential else set()
    active = profile or "default"
    profiles = config.credentials.get(service_tag)
    if isinstance(profiles, dict) and profile and profile not in profiles:
        active = "default"
    foreign = set(profiles) - {active} if isinstance(profiles, dict) else set()

    def relevant(key: str) -> bool:
        return all(cache_stem_is_relevant(part, allowed, active, foreign) for part in key.split("/"))

    return relevant


def held_keys(keys: Mapping[str, str], vault_kids: set[str], **placement: Any) -> HeldKeys:
    """The content keys of a licence reply by KID; those whose KID is in ``vault_kids`` came from a server vault."""
    return HeldKeys(
        keys={UUID(hex=kid): key for kid, key in keys.items()},
        vault_kids=frozenset(UUID(hex=kid) for kid in keys if kid in vault_kids),
        **placement,
    )


def relayed_keys(reply: dict[str, Any]) -> dict[UUID, str]:
    """The content keys by KID that the service wrote in a licence relay ``reply``; ValueError when they are malformed."""
    keys = reply.get("keys", {})
    if not isinstance(keys, dict) or not all(is_key_pair(kid, key) for kid, key in keys.items()):
        raise ValueError("The content keys are malformed")
    return {UUID(hex=kid): key for kid, key in keys.items()}


def key_batch(reply: LicenseReply, tracks: Tracks, server_id: Callable[[Any], str], drm_type: str) -> KeyBatch:
    """The KeyBatch of a batch licence ``reply`` to a request for the video and audio of ``tracks``.

    A stub names the KIDs of the track's own DRM that have a content key, else every KID of the reply; the stub of a
    bridged track names its bridge KIDs. A track that ``drm_types`` gives a plugin DRM type gets that type as its
    ``system``, for a keys-only DRM, and the ``key_ivs`` of its stand-in KIDs that have a content key.
    """
    keys_by_track = reply.get("keys", {})
    file_keys = reply.get("file_keys", {})
    vault_kids = set(reply.get("vault_keys", []))
    server_type = reply.get("drm_type", drm_type)
    drm_types = reply.get("drm_types", {})
    bridge_kids = reply.get("bridge_kids", {})
    key_ivs = reply.get("key_ivs", {})
    answered = set(reply.get("clear_tracks", [])) | set(reply.get("capped_tracks") or {})
    asked_ids = {server_id(track.id) for track in tracks.videos + tracks.audio}
    entries: dict[str, HeldKeys] = {}
    unanswered: set[str] = set()
    for track in tracks:
        sid = server_id(track.id)
        track_keys = keys_by_track.get(sid, {})
        file_key = file_keys.get(sid)
        if not track_keys and sid in asked_ids and sid not in answered:
            unanswered.add(str(track.id))
        if not track_keys and file_key is None:
            continue
        if bridged := bridge_kids.get(sid):
            kids = [UUID(hex=kid) for kid in bridged]
        else:
            named = {kid.hex for drm in track.drm or [] for kid in real_kids(drm)} & track_keys.keys()
            kids = [UUID(hex=kid) for kid in sorted(named) or list(track_keys)]
        entries[str(track.id)] = held_keys(
            track_keys,
            vault_kids,
            system=drm_types.get(sid, server_type),
            kids=tuple(kids),
            bridged=bool(bridged),
            file_key=file_key,
            ivs={UUID(hex=kid): iv for kid, iv in key_ivs.get(sid, {}).items() if kid in track_keys},
        )
    return KeyBatch(entries, frozenset(unanswered))


class ServerVault:
    """The server's vaults as one content-key source for the client, which reports bad pairs to it and pushes proven ones.

    A content key the server's vaults supplied gets the same decode check as a local vault key, with this
    source on record in ``Vaults``. The client never learns which server vault answered and cannot read
    it. A bad verdict goes to the server at once, so its next licence skips the pair.
    """

    name = "server_cdm"
    label = "server vault"
    local = False
    report_now = True

    def __init__(self, service: RemoteService) -> None:
        self.service = service

    def __str__(self) -> str:
        return f"{self.name} {type(self).__name__}"

    def add_keys(self, service: str, kid_keys: dict[UUID | str, str], track: AnyTrack | None = None) -> int:
        """Post the pairs of ``track`` the server neither served nor accepted; always 0, as it does not say what it stored.

        It runs on the vault writer thread and is silent: it drops a failed post and logs nothing. The wait is
        short, as the server writes its local vaults before it answers and its other vaults after.
        """
        remote = self.service
        pairs = ((UUID(str(kid)), key) for kid, key in kid_keys.items())
        keys = {kid.hex: key for kid, key in pairs if (kid, key) not in remote.served_keys}
        session_id = remote._session_id
        if keys and track is not None and session_id:
            body = TrackKeys(track_id=remote.server_track_id(track.id), keys=keys)
            with contextlib.suppress(Exception):
                if remote.client.send(
                    "post", KEYS_ROUTE.format(session_id=session_id), KEYS_TIMEOUT, background=True, json=body
                ).ok:
                    remote.served_keys.update((UUID(hex=kid), key) for kid, key in keys.items())
        return 0

    def flag_bad_key(self, service: str, kid: UUID | str, key: str, source: str) -> None:
        self.service.report_bad_key(UUID(str(kid)), key)


class RemoteService(TitleSource):
    """The title source of a remote unshackle server: it relays titles, tracks, chapters and licences to it.

    It is not a Service, so it runs none of the proxy and geofence setup of ``Service.__init__``.
    """

    server_cdm_type: str = "widevine"
    lifetime: RemoteSessionLifetime
    licensing: LicensingMode | None = None
    """The server's answer to who licenses this remote session."""
    _server_cdm_request: bool | None = None
    """This client's own server CDM choice; None leaves it to the server."""
    _fairplay_bridge = False
    """The last tracks reply said the service on the server has the FairPlay bridge hook."""
    cdm_client: str | None = None
    """The ``cdm_client`` of the service on the server, from the last tracks reply."""

    @property
    def cdm_clients(self) -> tuple[str, ...]:
        """The client kinds of this run's own ``cdm`` entry, which bound the kind that a tracks reply names."""
        return tuple(getattr(getattr(self.ctx, "obj", None), "cdm_clients", ()))

    def __init__(
        self,
        ctx: click.Context,
        service_tag: str,
        title_id: str,
        server_url: str,
        api_key: str,
        services_config: dict,
        service_params: dict[str, Any] | None = None,
    ) -> None:
        from unshackle.core.remote_lifetime import RemoteSessionLifetime

        self.__class__.__name__ = service_tag
        console.print(Padding(Rule(f"[rule.text]Service: {service_tag} (Remote)"), (1, 2)))

        self.service_tag = service_tag
        self.title_id = title_id
        self.client = RemoteClient(
            server_url, api_key, services_config.get("_auth_headers"), services_config.get("_timeout")
        )
        self.ctx = ctx
        self._service_params = service_params or {}
        self.log = logging.getLogger(service_tag)
        self._titles: Titles_T | None = None
        self._first_ids: dict[tuple, list[str]] = {}
        self._tracks_by_title: dict[str, Tracks] = {}
        self._first_tracks: dict[str, list[AnyTrack]] = {}
        self._chapters_by_title: dict[str, list] = {}
        self.lifetime = RemoteSessionLifetime(self.client, self.save_session_cache)
        self.client_licensed: set[str] = set()  # track ids this machine's device licenses by challenge relay
        self.deferred_refusals: dict[str, str] = {}
        self.served_keys: set[tuple[UUID, str]] = set()
        self.server_vault = ServerVault(self)
        self._segment_filters: dict[str, Callable[[Any], bool]] = {}
        self._input_bridge: Any = None  # a serve relaying for a REST client sets one, as it does for a Service
        # what a login waiting on the user (a pair code, an approval link) last showed; None otherwise
        self.auth_notice: str | None = None
        self.auth_qr: str | None = None
        self._current_title: Title_T | None = None
        # client title and track id -> the id a reopened session gave the same title or track
        self._title_alias: dict[str, str] = {}
        self._moved_ids: set[str] = set()
        self._track_alias: dict[str, str] = {}

        self.session = requests.Session()
        self.session.headers.update(config.headers)
        self.session.mount(
            "https://",
            HTTPAdapter(
                max_retries=Retry(
                    total=5,
                    backoff_factor=0.2,
                    status_forcelist=[429, 500, 502, 503, 504],
                    retry_after_max=int(MAX_BACKOFF),
                ),
                pool_maxsize=64,
                pool_block=True,
            ),
        )
        self.session.mount("http://", self.session.adapters["https://"])
        record_requests(self.session)

        svc_config = services_config.get(service_tag, {})
        self._server_cdm_request = services_config.get("_server_cdm")
        self._server_accounts: dict | None = services_config.get("_server_accounts")
        self._anonymous_search = bool(services_config.get("_anonymous_search"))
        # read before apply_service_config merges the server's values into the same section
        own = ci_get(config.services, service_tag) or {}
        self._client_config = {
            k: own[k] for k in services_config.get("_client_config") or [] if k in own and k != "preferences"
        }
        self._client_preferences = sendable_preferences(own.get("preferences"))
        self.apply_service_config(svc_config)

    def apply_service_config(self, svc_config: dict) -> None:
        if not svc_config:
            return
        config_maps = {
            "cdm": ("cdm", self.service_tag),
            "decryption": ("decryption_map", self.service_tag),
        }
        for key, (attr, tag) in config_maps.items():
            if svc_config.get(key):
                target = getattr(config, attr, None)
                if target is None:
                    setattr(config, attr, {})
                    target = getattr(config, attr)
                target[tag] = svc_config[key]

        if svc_config.get("decryption"):
            config.decryption = svc_config["decryption"]

        extra = {k: v for k, v in svc_config.items() if k not in config_maps}
        if extra:
            existing = ci_get(config.services, self.service_tag) or {}
            for key, value in extra.items():
                if key in existing and isinstance(existing[key], dict) and isinstance(value, dict):
                    existing[key].update(value)
                else:
                    existing[key] = value
            config.services[self.service_tag] = existing

    @property
    def title(self) -> str:
        return self.title_id

    @property
    def _session_id(self) -> str | None:
        return self.lifetime.session_id

    @property
    def channel(self) -> WebSocketChannel | None:
        return self.lifetime.channel

    def search(self) -> Iterator[SearchResult]:
        """Search on the server, which logs in to the service itself with the login material sent here."""
        params = self.ctx.parent.params if self.ctx.parent else {}
        profile = params.get("profile")
        data: dict[str, Any] = {"service": self.service_tag, "query": self.title_id}
        if profile:
            data["profile"] = profile
        if not self._anonymous_search:
            data.update(self.client_login(profile))
        try:
            if params.get("no_proxy"):
                data["no_proxy"] = True
            elif params.get("local_proxy"):
                data["proxy"] = self.tunnel()
            elif params.get("proxy"):
                providers = getattr(self.ctx.obj, "proxy_providers", None)
                data["proxy"] = resolve_remote_proxy_arg(server_proxy_arg(params), providers)
                self.require_reachable_proxy(data["proxy"])
            response = self.client.post(SEARCH_ROUTE, data)
        finally:
            if self.client.tunnel:  # a search is one request, so its tunnel ends with it
                self.client.tunnel.stop()
        self.save_returned_cache(response.get("cache") or {}, profile)
        with malformed_answer("search results"):
            results = [
                SearchResult(
                    result["id"], result["title"], result.get("description"), result.get("label"), result.get("url")
                )
                for result in response.get("results") or []
            ]
        yield from results

    def client_login(self, profile: str | None) -> ClientLogin:
        """The credentials, cookies and cache to send, or nothing when the server manages the account."""
        login = ClientLogin()
        if self._server_accounts is not None:
            return login
        if credentials := load_credentials_for_transport(self.service_tag, profile):
            login["credentials"] = credentials
        if cookies := load_cookies_for_transport(self.service_tag, profile):
            login["cookies"] = cookies
        if cache_files := self.load_cache_files(profile):
            login.update(cache_login(cache_files))
        return login

    def require_reachable_proxy(self, proxy: str | None) -> None:
        """Refuse a proxy on this machine when the server is elsewhere: the server cannot reach it."""
        if proxy and is_loopback(proxy) and not is_loopback(self.client.server_url):
            raise click.ClickException("--remote cannot use a proxy on this machine without --local-proxy")

    def tunnel(self) -> str:
        """The ``tunnel:<id>`` proxy to send the server for ``--local-proxy``, opening the tunnel the first time."""
        if self._server_accounts is not None:
            raise click.ClickException(
                f"The server logs in to {self.service_tag} with its own account, so --local-proxy does not work with it."
            )
        tunnel = self.client.tunnel
        if tunnel is None:
            proxy = self.ctx.parent.params.get("proxy") if self.ctx.parent else None
            tunnel = start_tunnel(self.client, proxy)
            self.log.info(
                f"The server sends its requests through your {'proxy' if proxy else 'connection'} on this machine"
            )
        return f"tunnel:{tunnel.id}"

    def authenticate(self, cookies: CookieJar | None = None, credential: Credential | None = None) -> None:
        with self.lifetime.opening():
            self.open_session(credential)

    def open_session(self, credential: Credential | None) -> None:
        """Make the remote session and wait for its login; what it opens belongs to ``lifetime``.

        ``--cdm-only`` needs a local device, except in a run whose DRM plugin needs none: the server CDM licenses that run.
        """
        self.credential = credential
        params = self.ctx.parent.params if self.ctx.parent else {}
        profile = params.get("profile")
        proxy = params.get("proxy")
        no_proxy = params.get("no_proxy", False)
        login = self.client_login(profile)

        if self._server_accounts is not None:
            self.credential = None
            self.log.info(
                "The server manages the account for this service" + (" and ignores --profile" if profile else "")
            )

        client_region = None
        if not no_proxy:
            try:
                from unshackle.core.utils.ip_info import get_ip_info

                ip_info = get_ip_info(self.session, cached=True)
                if ip_info and ip_info.get("country"):
                    client_region = ip_info["country"].lower()
            except Exception:
                pass

        providers = getattr(self.ctx.obj, "proxy_providers", None)
        local = bool(params.get("local_proxy"))
        route: SessionCreate = {}
        if local:
            route["proxy"] = self.tunnel()
        elif not no_proxy and not proxy and self._server_accounts and not self._server_accounts.get("global"):
            regions = [str(r).lower() for r in self._server_accounts.get("regions") or []]
            if regions and client_region and client_region not in regions:
                try:
                    route["proxy"] = resolve_remote_proxy_arg(regions[0], providers)
                    route["proxy_region"] = regions[0]
                    self.log.info(f"Using a '{regions[0]}' proxy to match a server account ({', '.join(regions)})")
                except click.ClickException:
                    self.log.warning(
                        f"No local proxy for the server's account region ({', '.join(regions)}), "
                        f"you are in {client_region}"
                    )
        elif not no_proxy and proxy:
            resolved_proxy = resolve_remote_proxy_arg(server_proxy_arg(params), providers)
            if resolved_proxy:
                route["proxy"] = resolved_proxy
                query = launch_keys(self.ctx).get("proxy_query") or proxy
                country = re.match(r"^(?:[a-z]+:)?([a-z]{2})\d*(?:@.*)?$", query, re.IGNORECASE)
                if country:
                    route["proxy_region"] = country.group(1).lower()
        self.require_reachable_proxy(route.get("proxy"))
        local_proxy = None if no_proxy else proxy if local else proxy or route.get("proxy")
        if local_proxy:
            self.session.proxies["all"] = local_proxy
            run_proxy.pin(self.session)

        if not no_proxy and not proxy and client_region:
            route["client_region"] = client_region
        elif not no_proxy and not proxy and self._server_accounts and not self._server_accounts.get("global"):
            self.log.warning("Could not detect your region; pass --proxy <country> so the server can pick an account")

        # sent with the server CDM too: a capped server hands the tracks above its cap to this device
        cdm = self.local_cdm
        cdm_name = params.get("cdm_name")
        cdm_only = bool(params.get("cdm_only"))
        plugin_drm = getattr(self.ctx.obj, "plugin_drm", None)
        plugin = plugins.get(plugin_drm)
        no_device = f"--cdm-only over --remote needs a local CDM for {self.service_tag}"
        if cdm_only and cdm is None and (not plugin_drm or getattr(plugin, "licensing", None) == "local"):
            raise click.ClickException(no_device)
        expected = self.expected_server_cdm
        cdm_entry = cdm is not None and self.ctx.obj.cdm_entry and expected is None
        if not (cdm_entry or cdm_name or plugin_drm or expected is not None) and ci_get(config.cdm, self.service_tag):
            self.log.warning(
                f"The cdm entry for {self.service_tag} did not load a device for this remote session, "
                "so the server decides who licenses it"
            )
        if cdm is not None and (cdm_entry or cdm_name or cdm_only):
            self._server_cdm_request = expected = False

        create_data: SessionCreate = {
            "service": self.service_tag,
            "title_id": self.title_id,
            **login,
            **route,
            **session_request(params, self._service_params),
            "plugins": session_plugins(getattr(self.ctx.obj, "cdm_for", None) if cdm is not None else None),
        }
        if cdm is not None:
            from unshackle.core.cdm.detect import cdm_system

            if expected is False:
                create_data["server_cdm"] = False
            create_data["cdm_type"] = cdm_system(cdm) or "widevine"
            create_data["cdm_clients"] = list(getattr(self.ctx.obj, "cdm_clients", ()))
            if isinstance(level := getattr(cdm, "security_level", None), int):
                create_data["cdm_security_level"] = level
            if isinstance(system_id := getattr(cdm, "system_id", None), int):
                create_data["cdm_system_id"] = system_id
            if device_type := getattr(getattr(cdm, "device_type", None), "name", None):
                create_data["cdm_device_type"] = device_type
        elif plugin:
            create_data["cdm_type"] = plugin.id
        service_config = dict(self._client_config) if cdm is not None else {}
        if self._client_preferences:
            service_config["preferences"] = self._client_preferences
        if service_config:
            create_data["service_config"] = service_config

        from unshackle.core import __code_hash__, __version__

        secrets = [v for v in (create_data.get("credentials") or {}).values() if isinstance(v, str) and len(v) >= 4]
        # a serve relaying for a REST client names itself; its own argv is just the serve command
        client_argv = launch_keys(self.ctx).get("client_argv")
        argv = (redact_path(redact_text(client_argv or shlex.join(sys.argv[1:]), secrets)) or "")[:3000]
        create_data["client"] = {
            "version": __version__,
            "code_hash": __code_hash__ or None,
            "platform": sys.platform,
            "argv": argv,
        }

        create_data["session_id"] = self.lifetime.name()
        result = cast(SessionCreated, self.client.post(SESSION_CREATE_ROUTE, create_data))
        if result.get("session_id") != create_data["session_id"]:
            raise RemoteError("The remote server sent malformed session: another session_id", ClientErrorKind.UNKNOWN)
        self.lifetime.adopt(create_data["session_id"])
        answer = LicensingMode.from_created(result)
        if cdm_only and cdm is None and not answer.server_cdm:
            raise click.ClickException(no_device)
        self.adopt_session_cdm(
            replace(answer, server_vault=False, served=frozenset()) if cdm_only else answer, expected
        )
        lent = bool(self.licensing and self.licensing.server_device)
        if cdm_only and lent:
            raise click.ClickException(
                f"--cdm-only cannot license {self.service_tag}: the remote session runs on the server's device"
            )
        if cdm_entry and self.expected_server_cdm is False:
            self.log.info(
                f"The cdm config has an entry for {self.service_tag}, so your own device licenses "
                "this remote session and not the server CDM"
            )
        if lent:
            whose = "your vaults only" if self.local_vaults_only else "the server vault or yours"
            self.log.info(f"This session runs on the server's device: keys come from {whose}")

        from unshackle.core.remote_channel import open_channel

        channel = open_channel(self)
        if result.get("status", AuthStatus.AUTHENTICATED) == AuthStatus.AUTHENTICATING:
            channel.wait_auth()

    @property
    def local_cdm(self) -> Any:
        """The CDM device dl loaded on this machine, or None. dl may later swap its own copy for a stub."""
        return self.ctx.obj.cdm if self.ctx.obj else None

    @property
    def local_vaults_only(self) -> bool:
        """True for a remote session on the server's device whose API key cannot read the server vault."""
        return self.licensing is not None and self.licensing.local_vaults_only

    @property
    def expected_server_cdm(self) -> bool | None:
        """Whether the server gives this remote session its keys: the server's answer, else this client's request."""
        return self.licensing.keys_from_server if self.licensing else self._server_cdm_request

    def report_local_fallback(self) -> None:
        """Say the local CDM licenses because the server CDM is not granted.

        Only info when the service's own cdm entry loaded that device, since the entry is the configured fallback.
        """
        log = self.log.info if getattr(self.ctx.obj, "cdm_entry", False) else self.log.warning
        log(
            f"{self.service_tag} is not available for server CDM licensing with this API key, "
            "falling back to the local CDM"
        )

    def adopt_session_cdm(self, answer: LicensingMode, expected: bool | None) -> None:
        """Take the server's choice of who licenses this remote session, and say why when a cap made it.

        A remote session on the server's lent device keeps the server-CDM flow: dl checks the local vaults, then asks the
        server, which answers only from its vault. ``expected`` is False when the user picked the local device, so a
        server that keeps its own CDM gets a warning.
        """
        was_lent = self.licensing is not None and self.licensing.server_device
        self.licensing = answer
        if was_lent:
            return
        if answer.served:
            self.log.info(
                f"The server licenses only DRM plugin key tags of {self.service_tag} for this API key; "
                "your own device licenses the rest"
            )
        if expected is False and answer.server_cdm:
            self.log.warning("The server CDM licenses this remote session, so your own device is not used")
            return
        if expected and not answer.server_cdm and answer.max_height is None and not answer.served:
            self.report_local_fallback()
        if answer.max_height is None:
            return
        message = cap_note(answer.max_height)
        if not answer.server_cdm:
            message += "; licensing with your own device"
        elif self.local_cdm is not None:
            message += "; pass a higher -q to license above it with your own device"
        self.log.info(message)

    def session_call(self, call: Callable[[str | None], T]) -> T:
        """Run ``call`` with the session id, and once more on a new session when the server lost the old one.

        A nested call never waits for a reopen: it can come from the reopen, which holds the lifetime's ``reopen_lock``.
        """
        if _mute.recovering:
            return call(self._session_id or self.lifetime.require_session())
        session_id = self.live_session_id()
        try:
            with recovering():
                return call(session_id)
        except RemoteError as e:
            if not e.session_broke:
                raise
            lost = e
        if not self.recover(session_id, lost.kind):
            if not _mute.quiet():
                log.error(lost.message)
            raise lost
        del lost
        require_run()
        return call(self.live_session_id())

    def live_session_id(self) -> str:
        """The id of the open remote session; with none or during a reopen, wait for the reopen and raise when it leaves none.

        A reopen opens its remote session before it maps the old track ids, so a set id alone does not show its end.
        The id is read before ``locked()``: read after it, the id can be of a new remote session with no track ids mapped.
        """
        session_id = self._session_id
        if session_id is not None and not self.lifetime.reopen_lock.locked():
            return session_id
        with self.lifetime.reopen_lock:
            session_id = self.lifetime.require_session()
        require_run()
        return session_id

    def track_call(self, call: Callable[[str | None], T]) -> T:
        """:meth:`session_call` for a track: in a cancelled run the track did not fail, so it ends without an error line."""
        try:
            return self.session_call(call)
        except RemoteError:
            if cancelled():
                raise DownloadCancelled() from None
            raise

    def recover(self, session_id: str | None, kind: str) -> bool:
        """Whether a call that failed with ``kind`` can run again, on the same session or on a new one.

        The same session takes the call again only after a connect error, an answer cut off after its headers
        included, as a timed-out call may have run.
        """
        with self.lifetime.reopen_lock:
            if self._session_id != session_id:  # another thread already reopened it
                return self._session_id is not None
            if session_id is None or not self.wait_for_server(accepting=False):
                return False
            alive = kind != ClientErrorKind.TUNNEL_CLOSED and bool(
                self.client.probe(SESSION_ROUTE.format(session_id=session_id), background=False)
            )
            if cancelled():
                return False
            if alive:
                return kind == ClientErrorKind.CONNECT
            self.log.warning("The remote session was lost, opening a new one")
            self.lifetime.release(gone=kind == APIErrorCode.SESSION_NOT_FOUND)
            return self.reopen()

    def wait_for_server(self, accepting: bool) -> bool:
        """Wait until the server answers, and with ``accepting`` until it also takes new sessions.

        False on timeout, on a cancel of the run, and when the owner of the remote session has ended.
        """
        deadline = time.monotonic() + REOPEN_WAIT
        delay = 1.0
        warned = False
        while not (self.lifetime.ended or cancelled()):
            health = self.client.probe(HEALTH_ROUTE)
            if cancelled():
                break
            if health.get("status") == "ok" and not (accepting and health.get("draining")):
                return True
            if time.monotonic() >= deadline:
                return False
            if not warned:
                self.log.warning(f"Waiting for the remote server at {safe_display_url(self.client.server_url)}")
                warned = True
            # jittered, so the clients of a restarted server do not all log in again at the same moment
            pause(random.uniform(delay / 2, delay))  # nosec B311
            delay = min(delay * 2, 30.0)
        return False

    def licence_path(self) -> object:
        """Where this remote session takes its keys from, which a reopened session must keep.

        A lent-device session that loses the server vault goes on with the local vaults only.
        """
        licensing = self.licensing
        return (licensing.licensor, licensing.vault_first) if licensing else self._server_cdm_request

    def reopen(self) -> bool:
        """Open a new remote session after the release of the last one, and load the current title's tracks on it again.

        A title or track the new remote session gives another id keeps its old one here, and calls translate it.
        Titles match by their keys in the first listing, and tracks by their copies from it, as dl changes the title
        and track objects in place. A title or track with no match keeps its id, which the server then refuses.
        """
        grants = self.licence_path()
        self._segment_filters.clear()
        self._title_alias.clear()
        self._track_alias.clear()
        if not self.wait_for_server(accepting=True):
            return False
        try:
            with recovering():
                self.authenticate(credential=self.credential)
                listing = cast(TitlesReply, self.client.get(TITLES_ROUTE.format(session_id=self._session_id))).get(
                    "titles", []
                )
                with malformed_answer("titles"):
                    fresh_ids = ids_by_key(build_title(info, self.service_tag, self.title_id) for info in listing)
                kept = set(flatten(self._first_ids.values())) & set(flatten(fresh_ids.values()))
                for key, old in self._first_ids.items():
                    new = fresh_ids.get(key, [])
                    if len(old) == len(new) == 1 and kept.isdisjoint(old + new):
                        self._moved_ids.add(old[0])
                        self._title_alias[old[0]] = new[0]
                title = self._current_title
                require_run()
                if title is not None:
                    tracks_by_title, first_tracks = self._tracks_by_title, self._first_tracks
                    held = tracks_by_title.pop(str(title.id), None)
                    first = first_tracks.get(str(title.id), [])
                    try:
                        fresh = list(self.get_tracks(title))
                    finally:  # dl holds the old track objects, so the cache keeps them
                        if held is not None:
                            tracks_by_title[str(title.id)] = held
                            first_tracks[str(title.id)] = first
                    for track in first:
                        match = match_track(track, fresh)
                        if match is not None and str(match.id) != str(track.id):
                            self._track_alias[str(track.id)] = str(match.id)
        except RemoteError as e:
            if e.kind not in RECOVERABLE:
                raise
            return False
        if self.licence_path() != grants:
            raise RemoteError(
                "The new remote session licenses differently from the lost one", ClientErrorKind.GRANTS_CHANGED
            )
        return True

    def reopen_after_drain(self) -> None:
        """Release the remote session before the server's announced restart, so its drain can end, then open a new one."""
        with self.lifetime.reopen_lock:
            self.log.info("The remote server restarts for an update, reopening the session after it")
            self.lifetime.release()
            self._current_title = None
            if not self.reopen():
                raise RemoteError(
                    f"The remote server did not come back within {REOPEN_WAIT:.0f}s", ClientErrorKind.CONNECT
                )

    def server_draining(self) -> bool:
        """Whether the server announced a restart; asked once per title."""
        return bool(self._session_id and self.channel and self.channel.draining_now)

    def server_track_id(self, track_id: Any) -> str:
        """The id the current remote session knows the track with this client id by."""
        return self._track_alias.get(str(track_id), str(track_id))

    def get_titles(self) -> Titles_T:
        if self._titles is not None:
            return self._titles
        result = cast(TitlesReply, self.session_call(lambda sid: self.client.get(TITLES_ROUTE.format(session_id=sid))))
        with malformed_answer("titles"):
            titles_list = [build_title(t, self.service_tag, self.title_id) for t in result.get("titles") or []]
            self._first_ids = ids_by_key(titles_list)
        self.drop_aliases(set(flatten(self._first_ids.values())))
        first = titles_list[0] if titles_list else None
        if isinstance(first, Episode):
            self._titles = Series(titles_list)
        elif isinstance(first, Song):
            with malformed_answer("titles"):
                self._titles = build_music(titles_list, result.get("collection"))
        else:
            self._titles = Movies(titles_list)
        return self._titles

    def drop_aliases(self, listed: set[str]) -> None:
        """Drop the alias of each ``listed`` id, and the tracks and chapters of each that had one since its last listing.

        The alias goes before this replaces the caches, and :meth:`get_tracks` takes the caches before it reads the
        alias, so a call that still runs under the alias stores its tracks in the old ones. A reopen does the same.
        """
        back = self._moved_ids & listed
        if not back:
            return
        tracks, first_tracks = self._tracks_by_title.copy(), self._first_tracks.copy()
        chapters = self._chapters_by_title.copy()
        for title_id in back:
            self._title_alias.pop(title_id, None)
            self.forget_title(title_id, tracks, first_tracks, chapters)
        self._tracks_by_title, self._first_tracks, self._chapters_by_title = tracks, first_tracks, chapters
        self._moved_ids -= back

    def get_titles_cached(self, title_id: str | None = None) -> Titles_T:
        """Apply the client's local title_map to titles fetched from the remote server.

        Lets users rename titles for remote services they do not have installed locally.
        The server sends raw titles. The client's own ``services.<TAG>.title_map`` wins.
        """
        title_map = (ci_get(config.services, self.service_tag) or {}).get("title_map") or {}
        return remap_titles(self.get_titles(), title_map)

    def get_tracks(self, title: Title_T) -> Tracks:
        """Load the tracks of a title; a new title on a draining server reopens first.

        Not inside a reopen, which holds the lifetime's ``reopen_lock`` and loads its title on the draining server.
        """
        title_id = str(title.id)
        if title_id not in self._tracks_by_title and not _mute.recovering and self.server_draining():
            self.reopen_after_drain()
        self._current_title = title
        tracks_by_title, first_tracks, chapters = self._tracks_by_title, self._first_tracks, self._chapters_by_title
        if title_id in tracks_by_title:
            return tracks_by_title[title_id]
        result = self.session_call(
            lambda sid: self.client.post(
                TRACKS_ROUTE.format(session_id=sid),
                TracksRequest(title_id=self._title_alias.get(title_id, title_id)),
            )
        )
        with malformed_answer("tracks"):
            tracks = apply_tracks_reply(result, title, self.session)
        session_fields = cast(TracksReply, result)
        self.server_cdm_type = session_fields.get("server_cdm_type", "widevine")
        self._fairplay_bridge = bool(session_fields.get("fairplay_bridge"))
        served = self.licensing.served if self.licensing else frozenset()
        self.server_keyformats = frozenset(session_fields.get("carried_keyformats") or ()) | served
        self.LICENSE_FIRST = bool(session_fields.get("license_first"))
        self.cdm_client = kind if isinstance(kind := session_fields.get("cdm_client"), str) else None

        for track in [*tracks.videos, *tracks.audio, *tracks.subtitles]:
            if track.descriptor == Track.Descriptor.HLS:
                track.OnSegmentFilter = self.remote_segment_filter(str(track.id))
            if not track.url:
                track.resolve_url = partial(self.track_url, track)

        tracks_by_title[title_id] = tracks
        first_tracks[title_id] = [copy(track) for track in tracks]
        chapters[title_id] = result.get("chapters", [])

        return tracks

    def release_tracks(self, title: Title_T) -> None:
        self.forget_title(str(title.id), self._tracks_by_title, self._first_tracks, self._chapters_by_title)

    def forget_title(self, title_id: str, tracks: dict, first_tracks: dict, chapters: dict) -> None:
        """Drop the title from these caches, with the track aliases and segment filters of its tracks."""
        tracks.pop(title_id, None)
        chapters.pop(title_id, None)
        for track in first_tracks.pop(title_id, []):
            self._track_alias.pop(str(track.id), None)
            self._segment_filters.pop(str(track.id), None)

    def remote_segment_filter(self, track_id: str) -> Callable[[Any], bool]:
        """The server's ``OnSegmentFilter`` result for one HLS track, fetched on first use.

        The service keeps its filter; the client gets only the segment URIs to skip.
        """

        def segment_filter(segment: Any) -> bool:
            unwanted = self._segment_filters.get(track_id)
            if unwanted is None:
                try:
                    with quiet():
                        result = cast(
                            SegmentFilterReply,
                            self.track_call(
                                lambda sid: self.client.post(
                                    SEGMENT_FILTER_ROUTE.format(session_id=sid),
                                    SegmentFilterRequest(track_id=self.server_track_id(track_id)),
                                )
                            ),
                        )
                except RemoteError as e:
                    raise click.ClickException(e.message) from None
                unwanted = segment_uri_filter(result.get("unwanted") or [])
                self._segment_filters[track_id] = unwanted
            return unwanted(segment)

        return segment_filter

    def batch_keys(self, title: Title_T) -> KeyBatch:
        """The content keys the server CDM or the server vault holds for the tracks of ``title``, from one request.

        The server decides which CDM device to use and tells the client through server_cdm_type. A track the
        server refused goes to this machine's own device; a capped track this machine's device cannot license
        waits in ``deferred_refusals``, so dl reads the local vaults before ``license_track`` raises it, unless only the
        server licenses it and it has no DRM yet, so no KID for a local vault. A track the server lists as failed stops
        the title with its one line.
        """
        # track ids can repeat across titles, so a refusal for the last title must not carry over
        self.client_licensed.clear()
        self.deferred_refusals.clear()
        licensing = self.licensing
        if licensing is None or not licensing.reads_server_keys:
            return KeyBatch()

        keyed = title.tracks.videos + title.tracks.audio
        if not keyed:
            return KeyBatch()

        drm_type = self.server_cdm_type
        if licensing.vault_first:
            from unshackle.core.cdm.detect import cdm_system

            drm_type = cdm_system(self.local_cdm) or "widevine"
        self.log.debug(f"Requesting server CDM keys (server_cdm_type={drm_type})")

        capped: dict[str, Any] = {}
        failed: dict[str, str] = {}
        batch = KeyBatch()
        try:
            with console.status("Retrieving Remote License...", spinner="dots"):
                resp = cast(
                    LicenseReply,
                    self.session_call(
                        lambda sid: self.client.post(
                            LICENSE_ROUTE.format(session_id=sid),
                            LicenseRequest(
                                track_ids=[self.server_track_id(t.id) for t in keyed],
                                mode="server_cdm",
                                drm_type=drm_type,
                            ),
                        )
                    ),
                )
            capped = resp.get("capped_tracks") or {}
            failed = resp.get("failed_tracks") or {}
            batch = key_batch(resp, title.tracks, self.server_track_id, drm_type)
            for entry in batch.tracks.values():
                self.served_keys.update(entry.keys.items())
            self.server_cdm_type = resp.get("drm_type", drm_type)
            self.log.debug(
                f"Server responded with drm_type={self.server_cdm_type}, keys for {len(resp.get('keys', {}))} track(s)"
            )
            if key_count := sum(len(entry.keys) for entry in batch.tracks.values()):
                self.log.debug(f"Server CDM resolved {key_count} key(s) using {self.server_cdm_type.upper()}")
        except Exception as e:
            self.log.warning("Failed to resolve server CDM keys: %s", e)

        for track in title.tracks:
            server_id = self.server_track_id(track.id)
            if failure := failed.get(server_id):
                raise coded(click.ClickException(failure), APIErrorCode.DRM_ERROR)
            # a lent-device miss still gets the local vaults, which dl reads before asking the server again
            refusal = capped.get(server_id)
            if refusal is not None and refusal.get("reason") != "server_device":
                try:
                    self.license_locally(track, refusal)
                except click.ClickException as e:
                    if not licensing.keys_from_server or (refusal.get("drm_type") and not track.drm):
                        raise
                    self.deferred_refusals[str(track.id)] = e.message
                    self.log.debug(f"{e.message}; trying the local vaults first")
        return batch

    def license_locally(
        self, track: AnyTrack, refusal: dict[str, Any], drm: Any = None, kid: UUID | None = None, why: str = ""
    ) -> None:
        """Hand a track the server CDM refused to license live, or failed to license (``why``), to this machine's device.

        dl then licenses it through the challenge relay. An HLS track with no DRM yet passes, as its
        media playlist names the DRM and the downloader honours ``drm_preference``, unless the refusal names the DRM
        type of a DRM only the server licenses. On the server's device
        there is no such licence: the error names ``kid``, else each KID of ``drm`` with no content key.
        """
        from unshackle.core.cdm.detect import cdm_label, cdm_system, plugin_device

        if refusal.get("reason") == "server_device":
            vaults = (
                "none of your vaults, and this API key cannot read the server vault"
                if self.local_vaults_only
                else "no vault, neither the server's nor yours"
            )
            if kid and kid not in PLACEHOLDER_KIDS:
                kids = [kid.hex]
            else:
                drms: Iterable[Any] = [drm] if drm is not None else track.drm or []
                kids = sorted({k.hex for d in drms for k in real_kids(d) if k not in d.content_keys})
            article = "A" if len(kids) > 1 else "The"
            of_kid = f" of KID {', '.join(kids)}" if kids else ""
            raise coded(
                click.ClickException(
                    f"{article} content key{of_kid} for {track} is in {vaults}; "
                    "drop the service's server-identity option to license it locally"
                ),
                APIErrorCode.DRM_ERROR,
            )
        cap = refusal.get("max_height")
        why = why or (
            cap_note(cap)
            if cap
            else "The server vault holds no content key for this track"
            if self.licensing and self.licensing.vault_first
            else "The server CDM refused this track"
        )
        height = getattr(track, "height", None)
        custom = custom_drm(track)
        if served := refusal.get("drm_type") or (custom and custom.plugin.licensing == "service" and custom.label):
            raise coded(
                click.ClickException(f"{why}, and only the server licenses the {served} DRM of {track}"),
                APIErrorCode.DRM_ERROR,
            )
        if custom is not None:
            drm_class = custom.label
            if plugin_device(self.ctx.obj.cdm_for, custom.plugin_id) is None:
                raise coded(
                    click.ClickException(f"{why}, and {track} needs a {drm_class} device to license it"),
                    APIErrorCode.DRM_ERROR,
                )
        else:
            cdm = self.local_cdm
            if cdm is None:
                raise coded(
                    click.ClickException(f"{why}, and {track} needs a local CDM to license it"), APIErrorCode.DRM_ERROR
                )
            drm_class = cdm_label(cdm)
            systems = {d.__class__.__name__ for d in track.drm or ()}
            if systems and drm_class not in systems:
                other = "Widevine" if drm_class == "PlayReady" else "PlayReady"
                if not (
                    other in systems
                    and self.ctx.obj.cdm_for
                    and cdm_system(self.ctx.obj.cdm_for(other.lower(), height)) == other.lower()
                ):
                    label = f"the {height}p track" if height else str(track)
                    hint = f"; pass -q {height} to start the session on your device" if cap and height else ""
                    have = " and ".join(sorted(systems))
                    raise coded(
                        click.ClickException(
                            f"{why}, and {label} has only {have} DRM, which your local {drm_class} CDM cannot license{hint}"
                        ),
                        APIErrorCode.DRM_ERROR,
                    )
                drm_class = other
            track.drm_preference = drm_class.lower()
        self.client_licensed.add(str(track.id))
        from unshackle.core.api.progress import track_log_label

        self.log.info(f"{why}; licensing track {track_log_label(track)} with your own {drm_class} device")

    @property
    def key_arrival(self) -> KeyArrival:
        """``SERVER`` when the server CDM licenses this remote session, else ``CALLBACK``: the challenge relay."""
        return KeyArrival.SERVER if self.expected_server_cdm else KeyArrival.CALLBACK

    @property
    def key_source(self) -> RemoteService:
        """This remote session: the server CDM, the server vault or this machine's CDM give the keys."""
        return self

    def licenses_locally(self, track: AnyTrack) -> bool:
        """True when the server handed ``track`` to this machine's own CDM to license."""
        return str(track.id) in self.client_licensed

    def report_bad_key(self, kid: UUID, key: str) -> None:
        """Tell the server a vault key it served did not decrypt, so it flags its own row."""
        try:
            with quiet():
                self.session_call(
                    lambda sid: self.client.post(
                        BAD_KEY_ROUTE.format(session_id=sid), BadKeyReport(kid=kid.hex, key=key)
                    )
                )
        except (Exception, RemoteError) as e:
            self.log.debug(f"Could not report the bad content key to the server: {e}")

    def get_chapters(self, title: Title_T) -> Chapters:
        title_id = str(title.id)
        if title_id not in self._chapters_by_title:
            self.get_tracks(title)
        raw = self._chapters_by_title.get(title_id, [])
        with malformed_answer("chapters"):
            return build_chapters(raw)

    def get_widevine_license(
        self, *, challenge: bytes, title: Title_T, track: AnyTrack, pssh: PSSH | None = None
    ) -> bytes | str | None:
        return self.proxy_license(challenge, track, "widevine", pssh.dumps() if pssh else None)

    def get_playready_license(
        self, *, challenge: bytes, title: Title_T, track: AnyTrack, pssh_b64: str | None = None
    ) -> bytes | str | None:
        return self.proxy_license(challenge, track, "playready", pssh_b64)

    def fairplay_bridge(self) -> Callable[..., Any] | None:
        """The relay of the FairPlay bridge, when the tracks reply says the service on the server has the hook."""
        return self.relay_fairplay_bridge if self._fairplay_bridge else None

    def relay_fairplay_bridge(
        self,
        *,
        challenge: bytes,
        track: AnyTrack,
        drm_system: str,
        pssh: PSSH | None = None,
        pssh_b64: str | None = None,
    ) -> bytes | str | None:
        """Relay a bridged challenge with the PSSH of its header; the server sends it to the hook of its service."""
        return self.proxy_license(challenge, track, drm_system, pssh.dumps() if pssh else pssh_b64)

    def get_widevine_service_certificate(
        self,
        *,
        challenge: bytes,
        title: Title_T,
        track: AnyTrack,
    ) -> bytes | str | None:
        # a missing certificate is legal (services may not use one), so a failed fetch continues without one
        try:
            with quiet():
                resp = cast(
                    LicenseReply,
                    self.track_call(
                        lambda sid: self.client.post(
                            LICENSE_ROUTE.format(session_id=sid),
                            LicenseRequest(
                                track_id=self.server_track_id(track.id),
                                challenge=base64.b64encode(challenge).decode("ascii"),
                                drm_type="widevine",
                                is_certificate=True,
                            ),
                        )
                    ),
                )
            return base64.b64decode(certificate) if (certificate := resp.get("license")) else None
        except RemoteError as e:
            if e.session_broke:
                raise click.ClickException(e.message) from None
            self.log.debug(f"No service certificate from the server: {e.message}")
        except (TypeError, ValueError):
            self.log.debug("The server sent a service certificate that is not Base64")
        return None

    def license_track(self, track: AnyTrack, drm: Any, kid: UUID | None = None) -> HeldKeys | None:
        """The content keys the server CDM licenses for ``drm`` of ``track``, or None when the server hands it to this machine.

        The request sends the header of ``drm`` when it is of a system the server licenses, as a playlist can name a
        KID that ``track.drm`` does not hold; a plugin DRM request sends no header, as the server holds the DRM its
        service built. ``kid`` is the KID the server CDM must answer; a content key for it
        from a server vault stands in for the licence. A track with no header raises a DRM_ERROR ClickException;
        a failed request or an answer without the content key goes to :meth:`after_server_failure`.
        """
        if self.local_vaults_only:
            self.license_locally(track, {"reason": "server_device"}, drm, kid)
        if deferred := self.deferred_refusals.get(str(track.id)):
            raise click.ClickException(deferred)
        server_type = self.server_cdm_type
        if isinstance(drm, CustomDRM):
            request = LicenseRequest(drm_type=drm.plugin_id, mode="server_cdm")
        else:
            other_type = "playready" if server_type == "widevine" else "widevine"
            drm_type, pssh_b64 = server_type, track_pssh(track, server_type, drm)
            if not pssh_b64:
                drm_type, pssh_b64 = other_type, track_pssh(track, other_type, drm)
            if not pssh_b64:
                raise coded(
                    click.ClickException(f"Track {track.id} has no PSSH to send to the server CDM"),
                    APIErrorCode.DRM_ERROR,
                )
            request = LicenseRequest(drm_type=drm_type, mode="server_cdm", pssh=pssh_b64)
        if kid:
            request["kid"] = kid.hex
        licence = None
        try:
            with quiet():
                resp = self.track_call(
                    lambda sid: self.client.post(
                        LICENSE_ROUTE.format(session_id=sid),
                        LicenseRequest(**request, track_id=self.server_track_id(track.id)),
                        expect=(APIErrorCode.SERVER_CDM_CAPPED,),
                    )
                )
            if resp.get("error_code") != APIErrorCode.SERVER_CDM_CAPPED:
                if resp.get("drm_type") in SYSTEMS:
                    self.server_cdm_type = resp["drm_type"]
                licence = held_keys(resp.get("keys", {}), set(resp.get("vault_keys", [])))
                self.served_keys.update(licence.keys.items())
        except DownloadCancelled:
            raise
        except (Exception, RemoteError) as e:
            self.log.debug("Server CDM licence failed for track %s", track.id, exc_info=True)
            failure = (
                f"The server CDM licence for track {track.id} failed: {redact_secrets(str(e) or type(e).__name__)}"
            )
            self.after_server_failure(track, failure, drm, kid, isinstance(e, RemoteError) and e.session_broke)
            return None
        if licence is None:
            self.license_locally(track, resp.get("details") or {}, drm, kid)
            return None
        if not licence.keys or (kid and kid not in licence.keys):
            self.after_server_failure(track, f"The server sent no content key for track {track.id}", drm, kid)
            return None
        return licence

    def after_server_failure(
        self, track: AnyTrack, failure: str, drm: Any, kid: UUID | None, session_lost: bool = False
    ) -> None:
        """Hand ``track`` to this machine's device after a failed server licence, else raise ``failure`` as a DRM_ERROR.

        Only a device that the service's own ``cdm`` entry named takes the track, never the ``default`` entry's:
        that entry is the fallback the user configured for this service. A lost remote session also takes the
        challenge relay of that device, so it raises.
        """
        if session_lost or not getattr(self.ctx.obj, "cdm_entry", False):
            raise coded(click.ClickException(failure), APIErrorCode.DRM_ERROR)
        self.license_locally(track, {}, drm, kid, failure)

    def license_file(self, track: AnyTrack) -> str:
        """The content key the server licenses for the whole-file cipher of ``track``, or raise ClickException."""
        if self.local_vaults_only or not self.expected_server_cdm:
            raise coded(
                click.ClickException(f"Track {track.id} needs a server licence that this session does not allow"),
                APIErrorCode.DRM_ERROR,
            )
        try:
            with quiet():
                resp = self.track_call(
                    lambda sid: self.client.post(
                        LICENSE_ROUTE.format(session_id=sid),
                        LicenseRequest(
                            mode="server_cdm", drm_type="clearkeyctr", track_id=self.server_track_id(track.id)
                        ),
                    )
                )
        except RemoteError as e:
            raise coded(click.ClickException(e.message), APIErrorCode.DRM_ERROR) from None
        if not (key := (resp.get("file_keys") or {}).get(self.server_track_id(track.id))):
            raise coded(
                click.ClickException(f"The server sent no content key for track {track.id}"), APIErrorCode.DRM_ERROR
            )
        return str(key)

    def track_url(self, track: Track) -> str:
        """The URL that the server looks up for a track it sent with ``resolve_url``, or raise ClickException."""
        try:
            with quiet():
                resp = self.track_call(
                    lambda sid: self.client.post(
                        SEGMENTS_ROUTE.format(session_id=sid),
                        SegmentsRequest(track_ids=[self.server_track_id(track.id)]),
                    )
                )
        except RemoteError as e:
            raise click.ClickException(e.message) from None
        if not (url := ((resp.get("tracks") or {}).get(self.server_track_id(track.id)) or {}).get("url")):
            raise click.ClickException(f"The server sent no URL for track {track.id}")
        return str(url)

    def proxy_license(
        self, challenge: bytes | str, track: AnyTrack, drm_type: str, pssh_b64: str | None = None
    ) -> bytes:
        """Relay a licence challenge and the PSSH of its header, by default the track's first, to the server.

        The content keys that the service wrote in place of a licence go on the first DRM of ``drm_type`` of the track:
        the one ``Track.get_drm_for_cdm`` gives to the CDM. A failed relay raises ClickException, so dl's licence
        fallbacks see it.
        """
        if isinstance(challenge, str):
            challenge = challenge.encode("utf-8")

        pssh_b64 = pssh_b64 or track_pssh(track, drm_type)

        payload = LicenseRequest(challenge=base64.b64encode(challenge).decode("ascii"), drm_type=drm_type)
        if pssh_b64:
            payload["pssh"] = pssh_b64

        try:
            with quiet():
                resp = self.track_call(
                    lambda sid: self.client.post(
                        LICENSE_ROUTE.format(session_id=sid),
                        LicenseRequest(**payload, track_id=self.server_track_id(track.id)),
                    )
                )
        except RemoteError as e:
            raise click.ClickException(e.message) from None
        try:
            keys = relayed_keys(resp)
            licence = base64.b64decode(resp["license"])
            if keys:
                drm: Any = next(d for d in track.drm or () if d.__class__.__name__.lower() == drm_type)
                drm.content_keys.update(keys)
            return licence
        except (KeyError, TypeError, ValueError, StopIteration):
            raise coded(
                click.ClickException(f"The remote server sent no valid licence for track {track.id}"),
                APIErrorCode.DRM_ERROR,
            ) from None

    def close(self) -> None:
        """End the remote session for good. dl, the job worker and the relay pool all end it here."""
        self.lifetime.end()

    def save_session_cache(self, cache_data: dict[str, str]) -> None:
        """Save the cache files that the DELETE of the remote session returns."""
        self.save_returned_cache(cache_data, self.ctx.parent.params.get("profile") if self.ctx.parent else None)

    def save_returned_cache(self, cache_data: dict[str, str], profile: str | None = None) -> None:
        """Save cache files returned by the server to the local cache directory.

        The server returns updated cache files (e.g. refreshed tokens) on
        session close. Writing them locally means the next remote session
        can forward them back, skipping interactive auth. The same filter that
        :meth:`load_cache_files` applies drops a file that belongs to another
        credential or profile, so it cannot overwrite that profile's local file.
        The client also refuses a file that names a type other than a datetime.
        """
        if not cache_data:
            return

        from unshackle.core.api.compression import InflateLimitError, safe_inflate
        from unshackle.core.api.sanitize import (
            MAX_SESSION_CACHE_BYTES,
            MAX_SESSION_CACHE_KEYS,
            safe_cache_key,
            safe_cache_payload,
        )

        if len(cache_data) > MAX_SESSION_CACHE_KEYS:
            self.log.warning(f"Ignoring {len(cache_data)} cache files from server: more than {MAX_SESSION_CACHE_KEYS}")
            return

        cache_dir = config.directories.cache / self.service_tag
        cache_dir.mkdir(parents=True, exist_ok=True)
        relevant = cache_key_filter(self.service_tag, profile)

        saved = 0
        budget = MAX_SESSION_CACHE_BYTES
        for key, content in cache_data.items():
            safe_name = safe_cache_key(key)
            if not safe_name:
                self.log.warning(f"Rejecting unsafe cache filename from server: {key!r}")
                continue
            if not relevant(safe_name):
                self.log.debug(f"Ignoring cache file from the remote server for another profile: {safe_name}")
                continue
            try:
                decompressed = safe_inflate(base64.b64decode(content), budget)
                budget -= len(decompressed)
                if not safe_cache_payload(decompressed.decode("utf-8")):
                    self.log.warning(
                        f"Rejecting cache file '{safe_name}' from the server: it holds a type a peer may not send"
                    )
                    continue
                # Not with_suffix: that would turn the key "keys.v2" into "keys.json".
                target = cache_dir / f"{safe_name}.json"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(decompressed)
                saved += 1
            except InflateLimitError:
                self.log.warning(
                    f"Ignoring the rest of the cache files from server: more than {MAX_SESSION_CACHE_BYTES} bytes"
                )
                break
            except Exception as e:
                self.log.warning(f"Failed to save returned cache file '{safe_name}': {e}")

        self.log.info(f"Saved {saved} cache file(s) from server")

    def load_cache_files(self, profile: str | None = None) -> dict[str, str]:
        """Collect the cache files to forward, and withhold other profiles' files.

        The client cannot rely on the server to filter, so it sends only the files
        it can tie to the active credential or profile (:func:`cache_key_filter`),
        plus service-global state. At worst, a withheld file makes the server
        authenticate again.

        Each cache key is the file path relative to the service cache directory,
        with posix separators and no ``.json`` suffix, so it equals the ``Cacher``
        cache key the service reads it with (``session_web/<sha1>``). Each value is the file's text; a file that is
        not UTF-8, or holds a type the server refuses (:func:`safe_cache_payload`), stays back.
        """
        from unshackle.core.api.sanitize import (
            MAX_SESSION_CACHE_BYTES,
            MAX_SESSION_CACHE_KEYS,
            safe_cache_key,
            safe_cache_payload,
        )

        cache_dir = config.directories.cache / self.service_tag
        if not cache_dir.is_dir():
            return {}

        relevant = cache_key_filter(self.service_tag, profile)
        files: dict[str, str] = {}
        withheld: dict[str, str] = {}
        size = 0
        for f in sorted(cache_dir.rglob("*.json")):
            key = f.relative_to(cache_dir).as_posix()[: -len(".json")]
            if f.stem.startswith("titles_") or not safe_cache_key(key):
                continue
            if not relevant(key):
                withheld[key] = "other profile"
                continue
            content = f.read_bytes()
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                withheld[key] = "not UTF-8 text"
                continue
            if safe_cache_payload(text):
                files[key] = text
                size += len(content)
            else:
                withheld[key] = "refused by the server"
        if withheld:
            self.log.debug(f"Withheld {len(withheld)} cache file(s) from the remote server")
            log_event("remote_cache_withheld", service=self.service_tag, context={"files": withheld})
        if size > MAX_SESSION_CACHE_BYTES:
            self.log.warning(
                f"The {self.service_tag} cache has {size} bytes to send and a remote server takes "
                f"{MAX_SESSION_CACHE_BYTES}: remove old files from {cache_dir}"
            )
        if len(files) > MAX_SESSION_CACHE_KEYS:
            self.log.warning(
                f"The {self.service_tag} cache has {len(files)} files to send and a remote server takes "
                f"{MAX_SESSION_CACHE_KEYS}: remove old files from {cache_dir}"
            )
        return files


__all__ = ("RemoteClient", "RemoteService", "resolve_server")
