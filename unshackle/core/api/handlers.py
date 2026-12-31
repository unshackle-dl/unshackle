import asyncio
import base64
import functools
import hashlib
import hmac
import json
import logging
import re
import threading
import time
import uuid
import zlib
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from collections.abc import Set as AbstractSet
from contextlib import suppress
from dataclasses import dataclass, field, replace
from functools import partial
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple, Optional

import click
from aiohttp import web

from unshackle.core import login, plugins
from unshackle.core.api import api_proxy, licence_cap, server_keys
from unshackle.core.api.client_presence import ClientState
from unshackle.core.api.compression import InflateLimitError, safe_inflate
from unshackle.core.api.errors import RETRYABLE, APIError, categorize_exception, handle_api_exception, named_code
from unshackle.core.api.input_bridge import InputBridge, NoUserBridge
from unshackle.core.api.key_policy import KeyPolicy, api_keys, named_services
from unshackle.core.api.licence_cap import is_whole_number
from unshackle.core.api.progress import track_log_label
from unshackle.core.api.sanitize import (
    MAX_SESSION_CACHE_BYTES,
    MAX_SESSION_CACHE_KEYS,
    safe_cache_key,
    safe_cache_payload,
    sanitize_log,
)
from unshackle.core.api.session_channel import status_message
from unshackle.core.api.session_log import SessionLogBuffer, SessionLogMirror, capture_service_logs
from unshackle.core.api.session_store import (
    LOGIN_WAIT,
    PendingCreate,
    SessionEntry,
    SessionStore,
    holds,
    session_not_found,
)
from unshackle.core.binaries import binary_version
from unshackle.core.cacher import Cacher
from unshackle.core.cdm.choice import choose_cdm, drm_system, is_quality_key, reported_client, service_clients
from unshackle.core.cdm.detect import cdm_label, cdm_system, cdm_type_stub
from unshackle.core.cdm.http_cdm import HttpCdm
from unshackle.core.cdm.loader import default_device, device_files, device_system
from unshackle.core.config import config
from unshackle.core.dl_options import DEFAULT_DOWNLOAD_PARAMS
from unshackle.core.drm import custom_drm, plugin_licensed, real_kids, vaulted_drms
from unshackle.core.drm.discovery import ensure_track_drm
from unshackle.core.launch import LaunchKeys, served_context
from unshackle.core.manifests.snapshot import capture
from unshackle.core.proxies.controld import LocalProxy, pinning, unpin
from unshackle.core.remote_protocol import (
    DEVICE_FACT_TYPES,
    HEALTH_ROUTE,
    APIErrorCode,
    AuthStatus,
    BadKeyReport,
    ClientPlugin,
    LicenseReply,
    LicenseRequest,
    LicensingMode,
    Licensor,
    SegmentFilterReply,
    SegmentFilterRequest,
    SessionClosed,
    SessionCreate,
    SessionCreated,
    SessionInfo,
    TitlesReply,
    TrackKeys,
    TracksReply,
    TracksRequest,
    is_key_pair,
    is_preference,
)
from unshackle.core.run_plan import SESSION_DL_KEYS, PlanError, served_plan
from unshackle.core.services import Services
from unshackle.core.session import WreqSession
from unshackle.core.title_source import carried_keyformats
from unshackle.core.titles import Episode, Song
from unshackle.core.titles.title import WantedKeys
from unshackle.core.tracks import Tracks
from unshackle.core.tunnel import (
    HEARTBEAT,
    MAX_MESSAGE,
    MAX_TUNNELS,
    TUNNELS,
    Tunnel,
    tunnel_proxy,
)
from unshackle.core.utilities import declared_kwargs
from unshackle.core.utils.click_types import SEASON_RANGE, ContextData
from unshackle.core.utils.hdr10plus import probed_tracks
from unshackle.core.utils.redact import REDACTED, URL_USERINFO_RE, redact_all, redact_secrets, redact_text
from unshackle.core.utils.service_params import FLAT_DL_KEYS, cast_service_options, service_options
from unshackle.core.wire import (
    cookie_values,
    serialize_drm,
    serialize_music,
    serialize_title,
    serialize_track_data,
    serialize_tracks,
    serialize_tracks_reply,
    served_url,
)

log = logging.getLogger("api")


# Keys that are part of the API transport envelope, not service.cli options.
# Used by instantiate_service to avoid passing them as kwargs to a service.
LIST_HANDLER_TRANSPORT_KEYS = {
    "service",
    "title_id",
    "profile",
    "season",
    "episode",
    "part",
    "wanted",
    "proxy",
    "no_proxy",
    "query",
    "service_params",
    "cache",
    "cache_text",
    "dl_params",
}


def load_full_cdm(
    service: str,
    profile: str | None,
    cdm_type: str | None = None,
    app_config: Any = None,
    cdm_client: str | None = None,
) -> Any | None:
    """Load a real CDM object for the given service.

    Services often touch ``ctx.obj.cdm.security_level`` / ``.device_type`` / ``.system_id``
    inside ``__init__``, so the lightweight ``resolve_server_cdm`` stub is not enough
    for list_titles / list_tracks / search. :func:`choose_cdm` picks the device as for
    ``dl.get_cdm``. It falls back to the stub if the configuration has no device, or if loading fails.
    ``app_config`` is an API key's view from :meth:`KeyPolicy.cdm_config`, which applies the quality keys
    for the height of a remote session; None reads the server's own ``cdm``. A DRM plugin ``cdm_type`` whose
    system the config names no device of gets the plugin's default device. ``cdm_client`` is the service's ``cdm_client``.
    """
    from unshackle.core.cdm import load_cdm

    app_config = app_config or config
    if not isinstance(cdm_type, str):
        cdm_type = None
    cdm_name = choose_cdm(app_config.cdm, service, profile, cdm_type, client=cdm_client).name
    wanted = drm_system(cdm_type)
    found = device_system(cdm_name, app_config) if cdm_name else None
    if (not cdm_name or found not in (None, wanted)) and (default := default_device(wanted)):
        cdm_name, found = default, None

    if not cdm_name:
        return resolve_server_cdm(service, profile, cdm_type, app_config)

    if wanted and found not in (None, wanted):
        return cdm_type_stub(wanted)

    try:
        return load_cdm(cdm_name, service_name=service)
    except Exception as exc:  # noqa: BLE001 - fall back to stub on load failure
        log.warning(
            f"load_cdm({sanitize_log(cdm_name)!r}) failed for {sanitize_log(service)}: {exc}; using lightweight stub"
        )
        return resolve_server_cdm(service, profile, cdm_type, app_config)


def served_parent(
    obj: ContextData,
    data: dict[str, Any],
    keys: LaunchKeys,
    proxy: str | None,
    profile: str | None = None,
    flat: AbstractSet[str] = frozenset(),
    relay: tuple[str, str] | None = None,
) -> click.Context:
    """The parent context of a served service, with the dl options of :func:`served_plan` for the request ``data``.

    A dl option value that the plan refuses is a ``400 INVALID_PARAMETERS``.
    """
    try:
        plan = served_plan(data, proxy, profile, flat, relay)
    except PlanError as e:
        raise APIError(APIErrorCode.INVALID_PARAMETERS, e.message) from None
    return served_context(obj, plan, keys)


def cast_or_refuse(params: Iterable[click.Parameter], ctx: Any, options: dict[str, Any]) -> dict[str, Any]:
    """``cast_service_options``, with a refused value as ``400 INVALID_PARAMETERS``."""
    try:
        return cast_service_options(params, ctx, options)
    except click.BadParameter as e:
        name = e.param.name if e.param and e.param.name else "?"
        raise APIError(
            APIErrorCode.INVALID_PARAMETERS, f"Invalid service option '{sanitize_log(name)}': {sanitize_log(e.message)}"
        ) from e


def requested_service_options(
    data: dict[str, Any], cli_params: Sequence[click.Parameter], transport_keys: AbstractSet[str]
) -> tuple[dict[str, Any], list[str]]:
    """The ``service_options`` in ``data`` under their dest names, and the flat keys left as dl values.

    A ``service_params`` entry can use an option's flag spelling: ``zone`` for ``--zone`` with dest ``zone_code``.
    """
    names = {p.name for p in cli_params if p.name and p.name != "title"}
    nested = data.get("service_params")
    if isinstance(nested, dict):
        flagged = {o.lstrip("-/").replace("-", "_").lower(): p.name for p in cli_params for o in p.opts}
        renamed = {flagged.get(k, k): v for k, v in nested.items() if k not in names}
        data = {**data, "service_params": {**renamed, **nested}}
    ignored = (
        sorted(
            k
            for k in names & transport_keys & data.keys()
            if k not in FLAT_DL_KEYS - {"profile"} and data.get(k) is not None
        )
        if nested is None
        else []
    )
    return service_options(data, names, transport_keys), ignored


def warn_ignored(ignored: Iterable[str]) -> None:
    """Log each flat key that ``requested_service_options`` kept as a dl value."""
    for k in ignored:
        log.warning(f"Ignoring flat '{sanitize_log(k)}' as a service option, send it under 'service_params'")


def follow_served_client(service: Any) -> None:
    """Make the device of a served service follow the client kind that it reports, when its launch loaded a server device."""
    if follow := getattr(getattr(getattr(service, "ctx", None), "obj", None), "follow_client", None):
        follow(service)


def followed_tracks(service: Any, title: Any) -> Any:
    """The tracks of ``title``, after which the device follows the client kind that the service reports."""
    tracks = probed_tracks(service, title)
    follow_served_client(service)
    return tracks


def instantiate_service(
    parent_ctx: Any,
    service_module: Any,
    title: str,
    data: dict[str, Any] | None = None,
    transport_keys: AbstractSet[str] = frozenset(),
) -> Any:
    """Instantiate a service by invoking its click cli with the ``requested_service_options`` in ``data``.

    Click fills the option defaults, but ``ctx.invoke`` passes the given kwargs uncast, so each value
    goes through its option's type here: JSON or a remote client's str-typed stub can send "1" for an int.
    """
    cli_params = getattr(getattr(service_module, "cli", None), "params", []) or []
    options, ignored = requested_service_options(data or {}, cli_params, transport_keys)
    extras = cast_or_refuse(cli_params, parent_ctx, options)
    warn_ignored(ignored)
    return parent_ctx.invoke(service_module.cli, title=title, **extras)


def server_login_material(
    data: dict[str, Any], normalized_service: str, account: str | None, profile: str | None, client_only: bool = False
) -> tuple:
    """(cookies, credential) for a served service.

    A lent account takes the server's files for that account. Otherwise only what the client sent counts
    for a remote session (``client_only``) and on a ``--remote-only`` server; a full-mode list or search,
    which the operator's own UI drives, uses the server's own profiles.
    """
    from unshackle.core.api.stats import stats

    if account:
        return server_account_cookies(normalized_service, profile), login.get_credentials(normalized_service, profile)
    if not client_only and stats.mode != "remote_only":
        return login.get_cookie_jar(normalized_service, profile), login.get_credentials(normalized_service, profile)
    return load_client_cookies(data.get("cookies")), client_credential(data)


def client_credential(data: dict[str, Any]) -> Any:
    """The Credential a client sent as ``credentials``, or None when it sent no username."""
    from unshackle.core.credential import Credential

    cred_data = data.get("credentials")
    if not isinstance(cred_data, dict) or cred_data.get("username") is None:
        return None
    return Credential(
        username=cred_data["username"], password=cred_data.get("password") or "", extra=cred_data.get("extra")
    )


def api_key_namespace(request: web.Request | None) -> str:
    """Name of the caller's cache directories, derived from its API key so no caller can guess another's."""
    return key_namespace(caller_key(request))


@functools.lru_cache(maxsize=256)
def key_namespace(api_key: str) -> str:
    """The PBKDF2 behind :func:`api_key_namespace`, kept per key: 100k rounds cost about 20 ms a call."""
    import hashlib

    return hashlib.pbkdf2_hmac("sha256", api_key.encode(), b"unshackle-session-ns", 100_000).hex()[:12]


CLIENT_DIGESTS = ".client_digests"


def write_client_cache(cache_data: Any, cache_tag: str, text: bool = False) -> None:
    """Write a client-sent cache map (base64 zlib values, or text values with ``text``) into ``cache_tag``.

    A bad map raises INVALID_INPUT before any file is written; an unsafe key or payload is skipped. The digest of
    each written file lets :func:`collect_cache_files` return only the files the remote session changed.
    """
    field = "cache_text" if text else "cache"
    if not isinstance(cache_data, dict):
        raise APIError(APIErrorCode.INVALID_INPUT, f"{field} must be an object")
    if len(cache_data) > MAX_SESSION_CACHE_KEYS:
        raise APIError(APIErrorCode.INVALID_INPUT, f"{field} must hold at most {MAX_SESSION_CACHE_KEYS} entries")
    files: dict[str, str] = {}
    skipped: list[str] = []
    budget = MAX_SESSION_CACHE_BYTES
    for key, content in cache_data.items():
        safe_name = safe_cache_key(key)
        if not safe_name:
            skipped.append(f"unsafe key {key}")
            continue
        if not isinstance(content, str):
            raise APIError(APIErrorCode.INVALID_INPUT, f"{field} values must be strings")
        try:
            inflated = content.encode("utf-8") if text else safe_inflate(base64.b64decode(content), budget)
            if len(inflated) > budget:
                raise InflateLimitError("cache files exceed the budget")
            budget -= len(inflated)
            decompressed = inflated.decode("utf-8")
        except InflateLimitError:
            verb = "hold" if text else "inflate to"
            raise APIError(
                APIErrorCode.INVALID_INPUT, f"cache files {verb} more than {MAX_SESSION_CACHE_BYTES} bytes"
            ) from None
        except (ValueError, zlib.error):
            kind = "text" if text else "compressed text"
            raise APIError(APIErrorCode.INVALID_INPUT, f"cache value {sanitize_log(key)} is not {kind}") from None
        if not safe_cache_payload(decompressed):
            skipped.append(f"a type a peer may not send in {key}")
            continue
        files[safe_name] = decompressed
    cache_dir = config.directories.cache / cache_tag
    cache_dir.mkdir(parents=True, exist_ok=True)
    digests: dict[str, str] = {}
    for safe_name, decompressed in files.items():
        target = cache_dir / f"{safe_name}.json"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(decompressed, encoding="utf-8")
            digests[safe_name] = hashlib.sha256(target.read_bytes()).hexdigest()
        except OSError as e:
            skipped.append(str(e))
    if skipped:
        log.warning(
            f"Skipped {len(skipped)} of {len(cache_data)} session cache files: {sanitize_log('; '.join(skipped))}"
        )
    with suppress(OSError):
        (cache_dir / CLIENT_DIGESTS).write_text(json.dumps(digests), encoding="utf-8")


def client_cache(data: dict[str, Any]) -> tuple[Any, bool]:
    """The cache map a request carries and whether it is the plain text ``cache_text`` form."""
    if data.get("cache_text"):
        return data["cache_text"], True
    return data.get("cache"), False


def client_digests(cache_dir: Path) -> dict[str, str]:
    """The digests :func:`write_client_cache` recorded in ``cache_dir``, or none when the client sent no cache."""
    try:
        digests = json.loads((cache_dir / CLIENT_DIGESTS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return digests if isinstance(digests, dict) else {}


def collect_cache_files(cache_tag: str) -> dict[str, str]:
    """Read the cache directory ``cache_tag`` back as a ``cache`` map for the client.

    The map has the same form that :func:`write_client_cache` reads. It leaves out the
    ``titles_`` files, because they hold no login state, and each file still byte-equal to the one the
    client sent, because the client has that file already.
    """
    cache_data: dict[str, str] = {}
    cache_dir = config.directories.cache / cache_tag
    if cache_dir.is_dir():
        sent = client_digests(cache_dir)
        for f in sorted(cache_dir.rglob("*.json")):
            key = f.relative_to(cache_dir).as_posix()[: -len(".json")]
            if f.stem.startswith("titles_") or not safe_cache_key(key):
                continue
            try:
                content = f.read_bytes()
            except OSError:
                continue
            if sent.get(key) != hashlib.sha256(content).hexdigest():
                cache_data[key] = base64.b64encode(zlib.compress(content)).decode("ascii")
    return cache_data


class RequestCache:
    """The service cache of one list or search request on a ``--remote-only`` server.

    Such a server keeps nothing that a client sends, so the request runs on a cache directory
    of its own that the handler removes when the request ends, on success and on error. Before
    that, a client that logged in with its own cookies, credentials or cache gets the updated
    files back.
    """

    def __init__(self) -> None:
        self.tag: str | None = None
        self.client_auth = False

    def attach(
        self,
        service_instance: Any,
        data: dict[str, Any],
        normalized_service: str,
        request: web.Request | None,
        client_login: bool,
        policy: KeyPolicy,
    ) -> None:
        """Give the service a new cache directory, seeded from the client's ``cache``.

        A full-mode server keeps the operator's own cache, with the key's own identity cache when it has one.
        """
        import uuid

        from unshackle.core.api.stats import stats

        api_key = caller_key(request)
        if stats.mode != "remote_only":
            tag = service_instance.cache.service_tag
            service_instance.cache = keyed_cache(tag, service_instance, normalized_service, api_key, policy)
            return
        self.tag = f"_requests/{key_namespace(api_key)}/{uuid.uuid4()}/{normalized_service}"
        service_instance.cache = keyed_cache(
            self.tag, service_instance, normalized_service, api_key, policy, temporary=True
        )
        cache_data, text = client_cache(data)
        if cache_data:
            write_client_cache(cache_data, self.tag, text)
        self.client_auth = client_login or bool(cache_data)

    async def json_response(self, payload: dict[str, Any]) -> web.Response:
        """Answer with ``payload``, plus the updated ``cache`` for a client that logged in itself."""
        if self.tag and self.client_auth:
            cache_data = await asyncio.to_thread(collect_cache_files, self.tag)
            if cache_data:
                payload["cache"] = cache_data
        return web.json_response(payload)

    async def cleanup(self) -> None:
        await SessionStore.remove_cache_dirs([self.tag])


def remote_list(name: Any, lean: bool = False) -> list[dict]:
    """The services of a configured ``remote_services`` server; an APIError for an unknown or unreachable one.

    A server that rejects this server's API key is a 424 AUTH_FAILED, not a 401: the caller's own key is valid.
    """
    from unshackle.core.api.stats import stats
    from unshackle.core.remote_service import remote_service_list

    if stats.mode == "remote_only":
        raise APIError(APIErrorCode.INVALID_PARAMETERS, "A remote-only server does not relay to other servers")
    if not isinstance(name, str) or name not in (config.remote_services or {}):
        raise APIError(APIErrorCode.INVALID_PARAMETERS, f"Unknown remote server: {sanitize_log(str(name))}")
    try:
        services = remote_service_list(name, lean)
    except click.ClickException as e:
        raise APIError(getattr(e, "error_code", APIErrorCode.AUTH_FAILED), e.message, http_status=424) from None
    if services is None:
        raise APIError(APIErrorCode.SERVICE_UNAVAILABLE, f"Remote server '{name}' is unreachable")
    return services


def remote_server(data: dict[str, Any], request: web.Request | None = None) -> tuple[str, dict] | None:
    """The ``remote_services`` server and service a request names in ``remote``, as the CLI resolves it and the
    caller's key allows it; None for a local service. Blocks on the remote list."""
    from unshackle.core.remote_service import find_remote_service

    name = data.get("remote")
    if not name:
        return None
    service = data.get("service")
    info = find_remote_service(remote_list(name), str(service or ""))
    allowed = request_policy(request).services
    if info is None or (allowed is not None and info["tag"] not in allowed):
        raise APIError(
            APIErrorCode.INVALID_SERVICE,
            f"Remote server '{name}' does not offer {sanitize_log(str(service))}",
            details={"service": service, "remote": name},
        )
    return name, info


async def relay_target(
    data: dict[str, Any], request: web.Request | None = None
) -> tuple[str | None, dict | None, dict[str, Any]]:
    """``(server, info, data)`` for a request naming ``remote``, ``data`` carrying the resolved tag and any
    geofence proxy; ``(None, None, data)`` for a local one."""
    if not data.get("remote"):
        return None, None, data
    relay = await asyncio.to_thread(remote_server, data, request)
    if relay is None:
        return None, None, data
    server, info = relay
    fence = api_proxy.geofence_proxy(proxy_grant(request), data, info)
    return server, info, {**data, "service": info["tag"], **fence}


def relay_label(data: dict[str, Any]) -> str:
    """How the remote server's dashboard names this relay: the REST client's own ``client_name``, if it sent one."""
    name = data.get("client_name")
    return f"serve ({name[:64] if isinstance(name, str) and name.strip() else 'REST API'})"


def relay_error(exc: Any, service: str) -> APIError:
    """The APIError for a RemoteError: the remote server's own reason, not a bare exit."""
    return APIError(APIErrorCode.SERVICE_ERROR, exc.message, details={"service": service, "remote_code": exc.kind})


def relay_service(
    data: dict[str, Any], server: str, profile: str | None, title_id: str, request: web.Request | None = None
) -> Any:
    """A RemoteService for ``data["service"]`` on a ``remote_services`` server, with this server's login files."""
    from unshackle.core.remote_service import make_remote_service

    # the same server_proxy gate a local service gets: without it the providers stay empty
    proxy_param, providers = resolve_handler_proxy(data, data["service"], request)
    parent_ctx = served_parent(
        ContextData(config={}, cdm=None, proxy_providers=providers, profile=profile),
        data,
        {"client_argv": relay_label(data)},
        proxy_param,
        profile,
        relay=(server, data["service"]),
    )
    ctx = click.Context(click.Command(data["service"]), parent=parent_ctx, obj=parent_ctx.obj)
    # this process is long-lived and serves local services too, so the remote's overrides stay out of config
    return make_remote_service(ctx, server, data["service"], title_id, data, apply_overrides=False)


@dataclass
class RelayStop:
    """The stop of one app: whether it has started, and the threads that end its remote sessions."""

    started: bool = False
    ends: list[threading.Thread] = field(default_factory=list)

    def end(self, *services: Any) -> None:
        """Start the ends, each on a daemon thread, because the logins can fill the default executor."""
        for service in services:
            self.ends.append(threading.Thread(target=close_remote_services, args=([service],), daemon=True))
            self.ends[-1].start()


def refuse_stopped_relay(request: web.Request | None) -> None:
    """Raise SERVER_DRAINING for a remote login once the server of *request* stops."""
    if request is not None and request.app["relay_stop"].started:
        raise APIError(
            APIErrorCode.SERVER_DRAINING, "This server is stopping and opens no remote session", retryable=True
        )


def setup_remote_service(
    data: dict[str, Any], server: str, profile: str | None, title_id: str, request: web.Request | None = None
) -> Any:
    """Open and authenticate a remote session and fetch its titles; the caller must close it with close_remote_services."""
    from unshackle.core.remote_service import RemoteError

    refuse_stopped_relay(request)
    held: list[LocalProxy] = []
    try:
        with pinning(held):
            service_instance = relay_service(data, server, profile, title_id, request)
    except BaseException:
        unpin(held)
        raise
    service_instance.forwarders = held
    login = RemoteLogin(caller_key(request), server, data["service"], title_id, service_instance)
    service_instance._input_bridge = login.bridge
    _remote_logins[login.id] = login
    try:
        refuse_stopped_relay(request)
        service_instance.authenticate()
        login.done = True
        service_instance.get_titles()
    except BaseException as exc:
        cut = login.bridge.cut or service_instance.lifetime.ended
        close_remote_services([service_instance])
        if cut:
            refuse_stopped_relay(request)
        if isinstance(exc, RemoteError):
            raise relay_error(exc, data["service"]) from None
        raise
    finally:
        _remote_logins.pop(login.id, None)
        service_instance._input_bridge = NoUserBridge()  # nobody can answer a prompt once the login is gone
    return service_instance


@dataclass(eq=False)
class RemoteLogin:
    """A remote login a list call is waiting on, so a client can show its pair code or answer its prompt.

    Its bridge is the RemoteService's input bridge: an OTP the remote asks for waits there for the answer a
    client sends to ``POST /api/remote/logins/{id}/input``, as a download job's prompt waits for its own.
    """

    owner: str
    remote: str
    service: str
    title_id: str
    instance: Any
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    bridge: InputBridge = field(default_factory=InputBridge)
    done: bool = False


_remote_logins: dict[str, RemoteLogin] = {}


async def remote_logins_handler(request: web.Request) -> web.Response:
    """Answer the request for the caller's remote logins in progress, each with its prompt, notice and QR code."""
    owner, admin = caller_key(request), request_policy(request).admin
    logins = []
    for entry in list(_remote_logins.values()):
        if not (admin or entry.owner == owner):
            continue
        ask = entry.bridge.get_pending_ask()
        logins.append(
            {
                "id": entry.id,
                "remote": entry.remote,
                "service": entry.service,
                "title_id": entry.title_id,
                "prompt": ask.prompt if ask else None,
                "notice": entry.instance.auth_notice,
                "qr": ask.qr if ask else entry.instance.auth_qr,
            }
        )
    return web.json_response({"logins": logins})


async def remote_login_input_handler(login_id: str, data: dict[str, Any], request: web.Request) -> web.Response:
    """Answer the prompt (an OTP, a PIN) a remote login a list call waits on is asking."""
    login = _remote_logins.get(login_id)
    if login is None or not (request_policy(request).admin or login.owner == caller_key(request)):
        raise APIError(APIErrorCode.NOT_FOUND, "Remote login not found", details={"login_id": login_id})
    response = data.get("response")
    if response is None:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required field: response")
    if not login.bridge.submit_response(str(response)):
        raise APIError(APIErrorCode.CONFLICT, "This remote login is not asking anything")
    return web.json_response({"status": "accepted"})


REMOTE_SESSION_IDLE = 120.0


@dataclass
class RemoteLease:
    """One pooled remote session: a title's episodes all list through it instead of one login each.

    Only the event loop touches the pool, so it needs no thread lock; blocking work runs in threads.
    """

    key: tuple = field(repr=False)  # holds the caller's API key
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    service: Any = None
    error: Exception | None = None
    busy: int = 0
    used: float = 0.0
    dead: bool = False


_remote_pool: dict[tuple, RemoteLease] = {}
_remote_sweeper: Optional["asyncio.Task[None]"] = None


def remote_pool_key(
    data: dict[str, Any], server: str, info: dict, profile: str | None, title_id: str, request: web.Request | None
) -> tuple:
    """What opens a remote session for one API key; requests that differ only in episode selection share one.

    The dl selection is part of it, because the relay sends it on to the remote session create.
    """
    from unshackle.core.remote_service import remote_service_params

    options = json.dumps(
        [remote_service_params(info, data), data.get("dl_params"), *(data.get(k) for k in SESSION_DL_KEYS)],
        sort_keys=True,
        default=str,
    )
    return (
        caller_key(request),
        server,
        data["service"],
        title_id,
        profile,
        data.get("proxy"),
        data.get("client_region"),
        bool(data.get("no_proxy")),
        options,
    )


def close_remote_services(services: list[Any]) -> None:
    for service in services:
        unpin(getattr(service, "forwarders", []))
        with suppress(Exception, SystemExit):
            service.close()


async def sweep_remote_pool() -> None:
    """Close pooled remote sessions idle for REMOTE_SESSION_IDLE; their keepalive would hold them open forever."""
    while True:
        await asyncio.sleep(REMOTE_SESSION_IDLE / 4)
        now = time.monotonic()
        idle = [lease for lease in _remote_pool.values() if not lease.busy and now - lease.used > REMOTE_SESSION_IDLE]
        for lease in idle:
            del _remote_pool[lease.key]
        if idle:
            await asyncio.to_thread(close_remote_services, [lease.service for lease in idle if lease.service])
        if not _remote_pool:
            return


def reset_remote_pool() -> None:
    """Drop the cached remote lists and every pooled session, for a config reload that may change a server.

    Runs on the event loop, so the closes, each a blocking DELETE, go to a thread.
    """
    from unshackle.core.remote_service import reset_remote_lists

    reset_remote_lists()
    leases = list(_remote_pool.values())
    _remote_pool.clear()
    for lease in leases:
        lease.dead = True
    idle = [lease.service for lease in leases if lease.service is not None and not lease.busy]
    if idle:
        threading.Thread(target=close_remote_services, args=(idle,), name="remote-pool-reset", daemon=True).start()


async def end_remote_pool(app: web.Application, last: bool = False) -> None:
    """Start the end of each remote login and of each idle pooled remote session, at server shutdown.

    A login that is done belongs to a request in flight, which finishes unless this is the ``last`` call, or unless
    :func:`end_reopening` finds it.
    """
    stop: RelayStop = app["relay_stop"]
    stop.started = True
    logins = list(_remote_logins.values())
    for entry in logins:
        entry.bridge.cancel()
    idle = [lease for lease in _remote_pool.values() if not lease.busy]
    for lease in idle:
        del _remote_pool[lease.key]
    stop.end(*(entry.instance for entry in logins if last or not entry.done), *(lease.service for lease in idle))
    if not last:
        asyncio.get_running_loop().call_later(LOGIN_WAIT, end_reopening, stop)


def end_reopening(stop: RelayStop) -> None:
    """End each remote session that a request in flight opens again: its upstream server can be gone for a long time.

    It repeats every LOGIN_WAIT seconds until the loop stops, for a remote session lost later in the stop.
    """
    services = [entry.instance for entry in list(_remote_logins.values())]
    services += [lease.service for lease in _remote_pool.values() if lease.service]
    stop.end(*(s for s in services if s.lifetime.reopen_lock.locked() and not s.lifetime.ended))
    asyncio.get_running_loop().call_later(LOGIN_WAIT, end_reopening, stop)


async def close_remote_pool(app: web.Application) -> None:
    """End what the last requests returned to the pool, and wait LOGIN_WAIT seconds at most for every end.

    The exit hook of each remote session waits for an end that still runs.
    """
    await end_remote_pool(app, last=True)
    deadline = time.monotonic() + LOGIN_WAIT
    while any(end.is_alive() for end in app["relay_stop"].ends) and time.monotonic() < deadline:
        await asyncio.sleep(0.01)


async def lease_remote_service(
    data: dict[str, Any],
    server: str,
    info: dict,
    profile: str | None,
    title_id: str,
    request: web.Request | None = None,
    fresh_titles: bool = False,
) -> RemoteLease:
    """A pooled lease on an authenticated RemoteService with its titles fetched; return it with release_remote_service.

    ``fresh_titles`` drops the title list a reused session cached, so a relist sees a newly released episode.
    """
    global _remote_sweeper
    if _remote_sweeper is None or _remote_sweeper.done():
        _remote_sweeper = asyncio.get_running_loop().create_task(sweep_remote_pool())
    key = remote_pool_key(data, server, info, profile, title_id, request)
    lease = _remote_pool.setdefault(key, RemoteLease(key))
    lease.busy += 1
    try:
        # concurrent first requests for a title wait here, on the loop, for one login instead of each opening one
        async with lease.lock:
            if lease.error is not None:
                raise lease.error
            if lease.service is None:
                lease.service = await asyncio.to_thread(setup_remote_service, data, server, profile, title_id, request)
            elif fresh_titles:
                lease.service._titles = None
    except BaseException as exc:
        if isinstance(exc, Exception):
            lease.error = exc
        lease.busy -= 1
        if _remote_pool.get(key) is lease:
            del _remote_pool[key]
        raise
    return lease


async def release_remote_service(lease: RemoteLease) -> None:
    """Return a lease. A broken session left the pool already and closes when its last holder returns it."""
    lease.busy -= 1
    lease.used = time.monotonic()
    if lease.dead and _remote_pool.get(lease.key) is lease:
        del _remote_pool[lease.key]
    if lease.dead and not lease.busy and lease.service is not None:
        await asyncio.to_thread(close_remote_services, [lease.service])


async def remote_call(lease: RemoteLease, method: Callable[..., Any], *args: Any) -> Any:
    """Run a blocking RemoteService call in a thread, answering a RemoteError with the remote's reason."""
    from unshackle.core.remote_service import RemoteError

    try:
        return await asyncio.to_thread(method, *args)
    except RemoteError as exc:
        # one episode the remote cannot list must not cost the whole title its session
        lease.dead = lease.dead or exc.session_broke
        raise relay_error(exc, lease.service.service_tag) from None


async def leased_titles(
    data: dict[str, Any],
    server: str,
    info: dict,
    profile: str | None,
    title_id: str,
    request: web.Request | None,
    fresh_titles: bool,
) -> tuple[RemoteLease, Any]:
    """Lease a remote session and get its titles, once more on a new session when the pooled one broke.

    The caller releases the returned lease; on an error this releases it itself.
    """
    for attempt in (1, 2):
        lease = await lease_remote_service(data, server, info, profile, title_id, request, fresh_titles)
        try:
            return lease, await remote_call(lease, lease.service.get_titles)
        except BaseException:
            await release_remote_service(lease)
            if attempt == 2 or not lease.dead:
                raise
    raise AssertionError("unreachable")


def remote_services_info(name: str, allowed: list[str] | None) -> list[dict[str, Any]]:
    """The services of one ``remote_services`` server, each marked with that server's name in ``remote``."""
    return [{**svc, "remote": name} for svc in remote_list(name) if allowed is None or svc.get("tag") in allowed]


def remote_search(data: dict[str, Any], server: str, query: str, request: web.Request | None = None) -> dict[str, Any]:
    """Run a search on a ``remote_services`` server, sending this server's login files as ``search --remote`` does."""
    from unshackle.core.remote_service import RemoteError

    service_instance = relay_service(data, server, client_profile(data), query, request)
    try:
        results = [result.to_dict() for result in service_instance.search()]
    except RemoteError as exc:
        raise relay_error(exc, data["service"]) from None
    finally:
        service_instance.session.close()
        service_instance.client.session.close()
    return {"results": results, "count": len(results)}


LIST: Final = "list"
LIST_TITLES: Final = "list-titles"
SEARCH: Final = "search"


@dataclass(frozen=True)
class SessionLaunch:
    """What a remote session chose before its service is built: the session purpose of :func:`launch_served`."""

    proxy: tuple[str | None, list]
    policy: KeyPolicy
    server_account: bool
    licensing: LicensingMode
    input_bridge: InputBridge
    cache_dir: str
    client_plugins: dict[str, ClientPlugin] | None = None
    cdm_clients: tuple[str, ...] | None = None


class Launched(NamedTuple):
    """A served service, the login material it authenticates with, and the licensing of a remote session after the build."""

    service: Any
    cookies: Any
    credential: Any
    licensing: LicensingMode | None = None


def launch_served(
    purpose: Literal["list", "list-titles", "search"] | SessionLaunch,
    data: dict[str, Any],
    service: str,
    title: str,
    profile: str | None,
    request: web.Request | None = None,
    request_cache: RequestCache | None = None,
) -> Launched:
    """Build the service that ``data`` asks for, for a list, a search or a remote session.

    The purpose picks the CDM rule, the login material, the cache and the transport keys. A list or search
    service comes back authenticated, unless its ``ANONYMOUS_SEARCH`` or ``ANONYMOUS_LIST_TITLES`` flag skips
    the login; a remote session authenticates later, when the client can answer its prompts.
    """
    session = purpose if isinstance(purpose, SessionLaunch) else None
    api_key = caller_key(request)
    policy = session.policy if session else request_policy(request)
    server_config = service_config = policy.service_yaml(service)
    if session:
        server_config = service_config = merge_preferences(server_config, data.get("service_config"))
    proxy_param, proxy_providers = session.proxy if session else resolve_handler_proxy(data, service, request)

    if session:
        account = (profile or "default") if session.server_account else None
    else:
        account = resolve_server_account(policy, service, data.get("client_region"))
        if account:
            profile = None if account == "default" else account

    service_module = Services.load(service)
    key_config = policy.cdm_config()
    licensing = session.licensing if session else None
    client_identity = False
    cdm: Any
    follow_client = None
    if session and session.licensing.client_device:
        client_config = getattr(service_module, "CLIENT_CONFIG", ())
        if client_config:
            service_config, client_identity = client_config_overlay(
                server_config, client_config, data.get("service_config")
            )

        def lend_server_device() -> Any:
            """The server's device, with the server's own config and the client's preferences back in ``self.config``."""
            if service_config is not server_config:
                service_config.clear()
                service_config.update(server_config)
            return load_full_cdm(service, profile, None, key_config)

        cdm = client_device_cdm(data, session.input_bridge, lend_server_device)
    else:
        if session is None:
            follows_client = not server_device_requested(service_module, data)
        elif session.licensing.server_cdm:
            follows_client = choose_cdm(key_config.cdm, service).both and not server_device_requested(
                service_module, data
            )
        else:
            follows_client = True
        dl_params = data.get("dl_params")
        requested = plugins.flagged(dl_params.get("plugin_drm")) if isinstance(dl_params, dict) else None
        plugin_id = requested.id if requested else getattr(service_module, "SOLE_DRM", None)
        if plugin_id:
            cdm = load_full_cdm(service, profile, plugin_id, key_config) if plugins.get(plugin_id) else None
        else:
            cdm_type = data.get("cdm_type") if follows_client else None
            cdm = load_full_cdm(service, profile, cdm_type, key_config)
            if drm_system(cdm_type) in (None, "widevine", "playready"):
                followed_name = choose_cdm(key_config.cdm, service, profile, cdm_type).name

                def follow_client(served: Any) -> None:
                    """Load the server's device for the client kind ``served`` reports, when it names another device."""
                    nonlocal followed_name
                    kind = reported_client(served)
                    name = choose_cdm(key_config.cdm, service, profile, cdm_type, client=kind).name
                    if name == followed_name:
                        return
                    parent_ctx.obj.cdm = load_full_cdm(service, profile, cdm_type, key_config, cdm_client=kind)
                    followed_name = name
                    log.info(f"Loaded {cdm_label(parent_ctx.obj.cdm)} CDM {name} for {service} client {kind}")

    server_licenses = session.licensing.server_cdm if session else policy.allows("server_cdm", service)
    service_instance: Any = None

    def server_cdm_for(system: str, quality: int | None = None) -> Any:
        """The server's device of ``system``, for a service that licenses with it itself, as a plugin DRM does.

        When the device of the session's height is of another system, the whole entry gives it, as in ``dl.cdm_for``.
        It reads the service's ``cdm_client`` at call time.
        """
        view = key_config
        cdm_client = reported_client(service_instance)
        name = choose_cdm(view.cdm, service, profile, system, client=cdm_client).name
        if not name or device_system(name, view) not in (None, drm_system(system)):
            view = replace(policy, quality=None).cdm_config()
        return load_full_cdm(service, profile, system, view, cdm_client=cdm_client)

    listed_plugins = (session.client_plugins if session else None) or {}
    own_kinds = session.cdm_clients if session and session.licensing.client_device else None

    def client_cdm_for(system: str, quality: int | None = None) -> Any:
        """A stand-in of the client's device of the plugin ``system``, with the device facts the client sent.

        A built-in system gets the session's device when it is of that system, as ``ctx.obj.cdm`` holds it.
        """
        if not plugins.get(system):
            return cdm if cdm_system(cdm) == system else None
        device = listed_plugins.get(system, {}).get("device")
        return None if device is None else cdm_type_stub(system, facts=device)

    anonymous = (purpose == SEARCH and getattr(service_module, "ANONYMOUS_SEARCH", False)) or (
        purpose == LIST_TITLES and getattr(service_module, "ANONYMOUS_LIST_TITLES", False)
    )
    cookies, credential = (
        (None, None) if anonymous else server_login_material(data, service, account, profile, session is not None)
    )

    keys: LaunchKeys = {"cookies_supplied": cookies is not None}
    if session:
        # A service with CLIENT_CONFIG reads client_device and client_identity: with client_identity it uses
        # only what the client sent, and without it the server's identity, whose keys then come only from a vault.
        keys["client_device"] = session.licensing.client_device
        keys["client_identity"] = client_identity
    parent_ctx = served_parent(
        ContextData(
            config=service_config,
            cdm=cdm,
            proxy_providers=proxy_providers,
            profile=profile,
            cdm_for=server_cdm_for if server_licenses else client_cdm_for if session else None,
            cdm_clients=service_clients(key_config.cdm, service, config.credentials)
            if own_kinds is None
            else own_kinds,
            follow_client=follow_client,
        ),
        data,
        keys,
        proxy_param,
        # Services key their token caches on this. A list or search leaves it out: it shares the server's
        # cache, where a session runs on a cache directory of its own.
        profile if session else None,
        SESSION_TRANSPORT_KEYS if session else frozenset(),
    )

    if purpose == SEARCH:
        try:
            service_instance = instantiate_service(parent_ctx, service_module, title)
        except (ConnectionError, click.ClickException) as exc:
            raise categorize_exception(exc, {"service": service}) from exc
        except Exception as exc:
            raise APIError(
                APIErrorCode.SERVICE_ERROR, f"Failed to initialize service: {exc}", details={"service": service}
            ) from exc
    else:
        transport_keys = SESSION_TRANSPORT_KEYS if session else LIST_HANDLER_TRANSPORT_KEYS
        service_instance = instantiate_service(parent_ctx, service_module, title, data, transport_keys)
    follow_served_client(service_instance)

    if session:
        # the service asked for the server's device in __init__, so the session never licenses live
        stand_in = getattr(getattr(getattr(service_instance, "ctx", None), "obj", None), "cdm", None)
        if getattr(stand_in, "lent", False) is True:
            licensing = session.licensing.lent()

    if account:
        account_tag = f"_accounts/{service}/{account}"
        service_instance.cache = keyed_cache(account_tag, service_instance, service, api_key, policy)
    elif session and licensing:
        service_instance.cache = keyed_cache(
            session.cache_dir,
            service_instance,
            service,
            api_key,
            policy,
            temporary=True,
            client_identity=licensing.client_identity,
        )
    elif request_cache is not None:
        client_login = cookies is not None or credential is not None
        request_cache.attach(service_instance, data, service, request, client_login, policy)

    service_instance._input_bridge = session.input_bridge if session else NoUserBridge()
    if not session and not anonymous:
        service_instance.authenticate(cookies, credential)
        follow_served_client(service_instance)
    return Launched(service_instance, cookies, credential, licensing)


def run_service_search(
    data: dict[str, Any],
    normalized_service: str,
    query: str,
    request: web.Request | None = None,
    request_cache: RequestCache | None = None,
) -> list[dict[str, Any]]:
    """Launch the service for a search and run it, in one worker thread, so the event loop stays free.

    The server account check and its cache directory apply to an ``ANONYMOUS_SEARCH`` service too.
    """
    service_instance = launch_served(
        SEARCH, data, normalized_service, query, client_profile(data), request, request_cache
    ).service
    results: list[dict[str, Any]] = []
    try:
        for result in service_instance.search():
            results.append(result.to_dict())
    except NotImplementedError:
        raise APIError(
            APIErrorCode.SERVICE_ERROR,
            f"Search is not supported by {normalized_service}",
            details={"service": normalized_service},
        ) from None
    return results


def request_policy(request: web.Request | None) -> KeyPolicy:
    """The calling API key's policy; a call with no request gets the policy of a key with no entry."""
    return KeyPolicy.of(request_secret_key(request) if request else None)


def require_admin(request: web.Request | None) -> None:
    """FORBIDDEN unless the calling key is the admin secret or has ``admin: true`` in ``serve.users``."""
    if request_policy(request).admin:
        return
    raise APIError(APIErrorCode.FORBIDDEN, "This API key may not run server maintenance.")


def keyed_cache(
    tag: str,
    service_instance: Any,
    service: str,
    api_key: str,
    policy: KeyPolicy,
    temporary: bool = False,
    client_identity: bool = False,
) -> Cacher:
    """A cache on ``tag`` with the service's ``IDENTITY_CACHE`` keys in the API key's own directory.

    Those cache keys move there when the API key has its own identity for the service, or when ``tag`` goes when the
    request ends (``temporary``) and the identity is not the client's own (``client_identity``), so no client
    receives an identity the server built and no other API key shares it.
    """
    prefixes = tuple(getattr(service_instance, "IDENTITY_CACHE", ()))
    owns = policy.owns_identity(service)
    if owns and not prefixes:
        warn_no_identity_cache(service)
    if prefixes and (owns or (temporary and not client_identity)):
        return Cacher(tag, route=(prefixes, f"_identity/{key_namespace(api_key)}/{service}"))
    return Cacher(tag)


@functools.cache
def warn_no_identity_cache(service: str) -> None:
    """Warn once per service that an API key's own config runs on a service that marks no identity cache keys."""
    log.warning(f"{service}: an API key sets its own config, but the service lists no IDENTITY_CACHE")


def drop_identity_cache(api_keys: Iterable[str]) -> None:
    """Delete the identity cache directories of API keys the server no longer has."""
    from unshackle.core.api.session_store import SessionStore

    if (config.directories.cache / "_identity").is_dir():
        for api_key in api_keys:
            SessionStore.cleanup_cache_dir(f"_identity/{key_namespace(api_key)}")


def server_device_requested(service_module: Any, data: dict[str, Any]) -> bool:
    """True when the request sets one of the service's ``SERVER_DEVICE_OPTIONS``, cast as the service's own options cast it."""
    options = service_options(data, getattr(service_module, "SERVER_DEVICE_OPTIONS", ()))
    params = getattr(getattr(service_module, "cli", None), "params", ())
    try:
        return any(cast_service_options(params, None, options).values())
    except click.BadParameter:
        return False


def choose_session_cdm(policy: KeyPolicy, service: str, data: dict[str, Any]) -> tuple[bool, int | None]:
    """``(server_cdm, max_height)`` for a new remote session.

    The service picks its manifest from the CDM it sees, so it decides once, before any tracks.
    A client that sends ``server_cdm: false`` with a device licenses with that device, unless it also set
    one of the service's ``SERVER_DEVICE_OPTIONS``.
    When ``-q`` asks for more than the cap, the client's own device licenses, and a client with no device gets a refusal.
    A ``server_cdm_drm`` entry for the service gives the remote session to the client's device, under the API key's cap.
    """
    if not policy.allows("server_cdm", service):
        return False, None
    if policy.served_keyformats(service) is not None:
        return False, policy.max_height(service)
    if data.get("server_cdm") is False and data.get("cdm_type"):
        if not server_device_requested(Services.load(service), data):
            return False, None
    cap = policy.max_height(service)
    return licence_cap.session_fits(cap, service, data.get("quality"), bool(data.get("cdm_type"))), cap


def session_licensing(policy: KeyPolicy, service: str, data: dict[str, Any]) -> LicensingMode:
    """The licensing mode of a new remote session, before the service is built."""
    use_server_cdm, max_height = choose_session_cdm(policy, service, data)
    if use_server_cdm:
        return LicensingMode(Licensor.SERVER_CDM, max_height)
    if data.get("cdm_type"):
        served = policy.served_keyformats(service) or frozenset()
        if served:
            served &= carried_keyformats(Services.load(service))
        return LicensingMode(Licensor.CLIENT_DEVICE, max_height, policy.allows("server_vault", service), served)
    return LicensingMode(Licensor.NO_DEVICE, max_height)


_account_counters: dict[str, int] = {}


def validate_server_accounts() -> dict[str, Any]:
    """Check ``serve.server_accounts`` at startup; raise ValueError on a bad shape or unknown profile."""
    accounts = config.serve.get("server_accounts") or {}
    if not isinstance(accounts, dict):
        raise ValueError("serve.server_accounts must be a mapping of service tag to accounts")
    for tag, spec in accounts.items():
        if spec is True:
            continue
        if not isinstance(spec, dict) or not spec:
            raise ValueError(f"serve.server_accounts.{tag}: expected true or a mapping of profile to regions")
        creds = config.credentials.get(Services.get_tag(str(tag)))
        for profile, regions in spec.items():
            members = [regions] if isinstance(regions, str) else regions if isinstance(regions, list) else []
            if not members or not all(
                isinstance(m, str) and (m.lower() == "global" or re.fullmatch(r"[A-Za-z]{2}", m)) for m in members
            ):
                raise ValueError(
                    f"serve.server_accounts.{tag}.{profile}: expected a two-letter country code, a list of them, "
                    "or global (quote codes like 'no')"
                )
            cookie_file = config.directories.cookies / Services.get_tag(str(tag)) / f"{profile}.txt"
            if not (isinstance(creds, dict) and profile in creds) and not cookie_file.exists():
                raise ValueError(
                    f"serve.server_accounts.{tag}.{profile}: no such profile under credentials.{tag} "
                    f"and no cookie file at {cookie_file}"
                )
    return accounts


def server_account_spec(service: str) -> Any:
    """The ``serve.server_accounts`` entry for ``service`` (``True`` or a profile->regions map), else None."""
    accounts = config.serve.get("server_accounts") or {}
    tag = Services.get_tag(service).upper()
    spec = next((v for k, v in accounts.items() if Services.get_tag(str(k)).upper() == tag), None)
    return spec if spec is True or (isinstance(spec, dict) and spec) else None


def _regions(value: Any) -> set[str]:
    values = [value] if isinstance(value, str) else list(value) if isinstance(value, (list, tuple)) else []
    return {str(v).lower() for v in values}


def server_account_cookies(service: str, profile: str | None) -> Any:
    """Cookies for a server account: the profile's own file only, so a bare ``cookies/{service}.txt`` cannot shadow it."""
    if profile is None:
        return login.get_cookie_jar(service, None)
    path = config.directories.cookies / service / f"{profile}.txt"
    return login.load_cookie_file(path) if path.exists() else None


def load_client_cookies(cookie_text: Any) -> CookieJar | None:
    """Read the cookie jar a client sent with its request, or None when it sent none.

    The client sends a Netscape cookie file compressed and base64 encoded. It is parsed
    the way local ``dl`` parses a cookie file, so a file that works locally also works
    over ``--remote``.
    """
    if not cookie_text or not isinstance(cookie_text, str):
        return None

    try:
        cookie_str = safe_inflate(base64.b64decode(cookie_text)).decode("utf-8-sig")
        return login.parse_cookie_text(cookie_str, "client cookies")
    except (ValueError, zlib.error, OSError) as e:
        raise APIError(APIErrorCode.INVALID_INPUT, f"cookies is not a compressed Netscape cookie file: {e}") from e


def server_account_regions(service: str) -> dict[str, Any] | None:
    """What ``GET /api/services`` advertises: the union of regions the server's accounts cover."""
    spec = server_account_spec(service)
    if not spec:
        return None
    if spec is True:
        return {"regions": [], "global": True}
    union: set[str] = set()
    for value in spec.values():
        union |= _regions(value)
    return {"regions": sorted(union - {"global"}), "global": "global" in union}


def server_region() -> str | None:
    """The server's own country code, from the cached IP lookup; None when unknown."""
    try:
        from unshackle.core.utils.ip_info import get_ip_info

        info = get_ip_info(None, cached=True)
        return (info.get("country") or "").lower() or None if info else None
    except Exception:
        return None


def server_account_pool(service: str, region: str | None) -> list[str | None] | None:
    """Profiles of the server's own accounts usable in ``region``; None when the service is client-managed."""
    spec = server_account_spec(service)
    if not spec:
        return None
    creds = config.credentials.get(service)
    if spec is True:
        return sorted(creds) if isinstance(creds, dict) else [None]
    region = (region or "").lower()
    return sorted(p for p, v in spec.items() if {"global", region} & _regions(v))


def next_server_profile(service: str, region: str | None) -> str | None:
    """Round-robin the next server account profile for ``region``."""
    pool = server_account_pool(service, region) or []
    if not pool:
        covered = server_account_regions(service) or {}
        regions = ", ".join(covered.get("regions") or []) or "none"
        raise APIError(
            APIErrorCode.INVALID_INPUT,
            f"No server account for {service} in region '{region or 'unknown'}', accounts cover: {regions}",
            details={"service": service, "region": region, "regions": covered.get("regions") or []},
        )
    key = f"{service}:{','.join(p or '' for p in pool)}"
    n = _account_counters.get(key, 0)
    _account_counters[key] = n + 1
    return pool[n % len(pool)]


def resolve_server_account(policy: KeyPolicy, service: str, region: Any) -> str | None:
    """Profile of the server account a search or list call runs on; None when the service is client-managed.

    Raises FORBIDDEN for an API key without the ``server_accounts`` opt-in.
    """
    if server_account_spec(service) is None:
        return None
    if not policy.allows("server_accounts", service):
        raise APIError(
            APIErrorCode.FORBIDDEN,
            f"Your API key may not use the server's accounts for {service}.",
            details={"service": service},
        )
    return next_server_profile(service, region if isinstance(region, str) else None) or "default"


def server_account_for(policy: KeyPolicy, service: str) -> bool:
    """True when this API key's remote session for ``service`` should run on a server account."""
    return server_account_spec(service) is not None and policy.allows("server_accounts", service)


JOB_EVENTS_ROUTE = "/api/download/jobs/{job_id}/events"
DASHBOARD_PREFIX = "/api/dashboard/"
DASHBOARD_EVENTS_ROUTE = DASHBOARD_PREFIX + "events"
SSE_QUERY_KEY_ROUTES = {JOB_EVENTS_ROUTE, DASHBOARD_EVENTS_ROUTE}

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, X-Secret-Key, Authorization",
    "Access-Control-Max-Age": "3600",
    "Access-Control-Expose-Headers": "Retry-After, X-RateLimit-Limit, X-RateLimit-Remaining, X-RateLimit-Reset",
}


def request_secret_key(request: web.Request) -> str | None:
    """The caller's API key: the X-Secret-Key header, or on SSE routes the secret_key query param.

    aiohttp decodes header bytes that are not UTF-8 to lone surrogates. They become U+FFFD, so that the API key encodes.
    """
    key = request.headers.get("X-Secret-Key")
    if not key:
        resource = request.match_info.route.resource
        if resource is not None and resource.canonical in SSE_QUERY_KEY_ROUTES:
            key = request.query.get("secret_key")
    return key.encode(errors="surrogatepass").decode(errors="replace") if key else key


def key_matches(provided: str, expected: str) -> bool:
    """Constant-time compare of two API keys; compare_digest refuses a str that is not ASCII, so it gets the bytes."""
    return hmac.compare_digest(provided.encode(), expected.encode())


def dashboard_key(serve: dict | None = None) -> str | None:
    """The developer dashboard key from serve.dashboard.key (of *serve*, else the live config), or None when off."""
    dashboard = ((config.serve if serve is None else serve) or {}).get("dashboard")
    key = dashboard.get("key") if isinstance(dashboard, dict) else None
    return str(key) if key else None


@web.middleware
async def dashboard_authentication(request: web.Request, handler: Any) -> web.StreamResponse:
    """Gate /api/dashboard/ behind serve.dashboard.key only; user and tier keys never pass, and with no dashboard key set it answers 404.

    This middleware runs before the user-key middleware, so it answers the dashboard routes
    first and no other route ever accepts the dashboard key.
    """
    if not request.path.startswith(DASHBOARD_PREFIX):
        return await handler(request)
    expected = dashboard_key()
    if not expected:
        raise web.HTTPNotFound()
    provided = request_secret_key(request)
    if not provided or not key_matches(provided, expected):
        return web.json_response({"status": 401, "message": "Dashboard key is invalid."}, status=401)
    return await handler(request)


def rate_limit_response(secret_key: str) -> web.Response | None:
    """A 429 when *secret_key* is over its hourly limit, else None after counting the request.

    Call only once the API key is known to be valid, so an invalid API key cannot burn someone else's
    window. Both auth middlewares go through here: the limit has to hold in every server mode.
    """
    from unshackle.core.api.stats import stats

    retry_after = stats.check_rate_limit(secret_key)
    if retry_after is None:
        return None
    return web.json_response(
        {"status": 429, "message": "Rate limit exceeded."},
        status=429,
        headers={"Retry-After": str(retry_after), **stats.rate_limit_headers(secret_key)},
    )


def add_rate_limit_headers(response: web.StreamResponse, secret_key: str) -> web.StreamResponse:
    """Put *secret_key*'s rate-limit headers on *response*; a streamed response has sent its headers already."""
    from unshackle.core.api.stats import stats

    if not response.prepared:
        response.headers.update(stats.rate_limit_headers(secret_key))
    return response


@web.middleware
async def api_key_authentication(request: web.Request, handler: Any) -> web.StreamResponse:
    """Gate every non-dashboard route behind an API key in ``app["config"]["users"]``, then rate limit it.

    Runs after :func:`dashboard_authentication`, which has already answered the dashboard
    routes, so the dashboard key never reaches the limiter. Health is never limited: a client
    polls it while it waits for a restarted server.
    """
    if request.path.startswith(DASHBOARD_PREFIX):
        return await handler(request)
    secret_key = request_secret_key(request)
    if not secret_key:
        return web.json_response({"status": 401, "message": "Secret Key is Empty."}, status=401)
    # Constant-time compare against every configured key so a valid key can't be
    # recovered byte-by-byte from response timing.
    if not any(key_matches(secret_key, k) for k in request.app["config"]["users"]):
        return web.json_response({"status": 401, "message": "Secret Key is Invalid."}, status=401)
    if request.path == HEALTH_ROUTE:
        return await handler(request)
    return rate_limit_response(secret_key) or add_rate_limit_headers(await handler(request), secret_key)


def caller_key(request: web.Request | None = None) -> str:
    """The authenticating API key for a request, or 'anonymous' when unauthenticated."""
    if not request:
        return "anonymous"
    return request_secret_key(request) or "anonymous"


def owns_job(job: Any, request: web.Request | None = None) -> bool:
    """Whether the calling API key owns this job.

    Jobs created without an owner (no-key mode / legacy) stay shared. Otherwise, only the
    API key that created the job can see it (constant-time compare).
    """
    owner = getattr(job, "owner_key", None)
    if owner is None:
        return True
    return key_matches(owner, caller_key(request))


def validate_service(service_tag: str, request: web.Request | None = None) -> str | None:
    """Validate and normalise the service tag, and examine the allowlist."""
    if not isinstance(service_tag, str):
        return None
    try:
        normalized = Services.get_tag(service_tag)
        service_path = Services.get_path(normalized)
        if not service_path.exists():
            return None
        allowed = request_policy(request).services
        if allowed is not None and normalized not in allowed:
            return None
        return normalized
    except KeyError:
        return None


PROFILE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def client_profile(data: dict[str, Any]) -> str | None:
    """The request's ``profile``, or an INVALID_INPUT error when it could name a path."""
    profile = data.get("profile")
    if profile is None or profile == "":
        return None
    if not isinstance(profile, str) or not PROFILE_RE.fullmatch(profile) or profile in (".", ".."):
        raise APIError(APIErrorCode.INVALID_INPUT, "profile must be a plain name: letters, digits, '_', '-' or '.'.")
    return profile


def require_fields(data: dict[str, Any], *names: str) -> None:
    """Raise INVALID_INPUT for the first missing/falsy required field."""
    for name in names:
        if not data.get(name):
            raise APIError(
                APIErrorCode.INVALID_INPUT,
                f"Missing required parameter: {name}",
                details={"missing_parameter": name},
            )


def part_key_suffix(part: int | None) -> str:
    """`.2` selection-syntax suffix for a part-ful episode, empty otherwise."""
    return f".{part}" if part is not None else ""


def listed_titles(titles: Any) -> list[Any]:
    """The result of a service's get_titles() as a list."""
    if titles is None:
        raise APIError(APIErrorCode.SERVICE_ERROR, "The service returned no titles.")
    return list(titles) if hasattr(titles, "__iter__") and not isinstance(titles, str) else [titles]


async def search_handler(data: dict[str, Any], request: web.Request | None = None) -> web.Response:
    """Answer the request to find titles."""
    service_tag = data.get("service")
    query = data.get("query")

    if not service_tag:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required 'service' field")
    if not query:
        raise APIError(APIErrorCode.INVALID_PARAMETERS, "Missing required 'query' field")

    remote = await asyncio.to_thread(remote_server, data, request) if data.get("remote") else None
    if remote:
        data = {**data, "service": remote[1]["tag"]}
        return web.json_response(await asyncio.to_thread(remote_search, data, remote[0], query, request))

    # get_tag echoes an unknown tag back, so it can never be falsy; validate_service
    # is the check that actually resolves the service directory and the allowlist.
    normalized_service = validate_service(service_tag, request)
    if not normalized_service:
        raise APIError(
            APIErrorCode.INVALID_SERVICE,
            f"Service '{service_tag}' not found",
            details={"service": service_tag},
        )

    request_cache = RequestCache()
    try:
        results = await asyncio.to_thread(run_service_search, data, normalized_service, query, request, request_cache)
        return await request_cache.json_response({"results": results, "count": len(results)})
    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error searching")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e, context={"operation": "search", "service": normalized_service}, debug_mode=debug_mode
        )
    finally:
        await request_cache.cleanup()


async def list_titles_handler(data: dict[str, Any], request: web.Request | None = None) -> web.Response:
    """Answer the list-titles request."""
    require_fields(data, "service", "title_id")
    service_tag = data["service"]
    title_id = data["title_id"]
    profile = client_profile(data)

    server, info, data = await relay_target(data, request)
    normalized_service = info["tag"] if info else validate_service(service_tag, request)
    if not normalized_service:
        raise APIError(
            APIErrorCode.INVALID_SERVICE,
            f"Invalid or unavailable service: {service_tag}",
            details={"service": service_tag},
        )

    request_cache = RequestCache()
    lease = None
    try:
        if server and info:
            lease, titles = await leased_titles(data, server, info, profile, title_id, request, True)
            service_instance = lease.service
        else:
            launched = await asyncio.to_thread(
                launch_served, LIST_TITLES, data, normalized_service, title_id, profile, request, request_cache
            )
            service_instance = launched.service
            titles = await asyncio.to_thread(service_instance.get_titles)

        title_list = [serialize_title(t, service_instance) for t in listed_titles(titles)]

        return await request_cache.json_response({"titles": title_list})

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error listing titles")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "list_titles", "service": normalized_service, "title_id": title_id},
            debug_mode=debug_mode,
        )
    finally:
        if lease is not None:
            await release_remote_service(lease)
        await request_cache.cleanup()


async def list_tracks_handler(data: dict[str, Any], request: web.Request | None = None) -> web.Response:
    """Answer the list-tracks request."""
    require_fields(data, "service", "title_id")
    service_tag = data["service"]
    title_id = data["title_id"]
    profile = client_profile(data)

    server, info, data = await relay_target(data, request)
    normalized_service = info["tag"] if info else validate_service(service_tag, request)
    if not normalized_service:
        raise APIError(
            APIErrorCode.INVALID_SERVICE,
            f"Invalid or unavailable service: {service_tag}",
            details={"service": service_tag},
        )

    request_cache = RequestCache()
    lease = None
    try:
        if server and info:
            lease, titles = await leased_titles(data, server, info, profile, title_id, request, False)
            service_instance = lease.service
            call: Callable[..., Any] = partial(remote_call, lease)
        else:
            launched = await asyncio.to_thread(
                launch_served, LIST, data, normalized_service, title_id, profile, request, request_cache
            )
            service_instance = launched.service
            call = asyncio.to_thread
            titles = await call(service_instance.get_titles)

        wanted_param = data.get("wanted")
        season = data.get("season")
        episode = data.get("episode")
        part = data.get("part")

        if hasattr(titles, "__iter__") and not isinstance(titles, str):
            titles_list = list(titles)

            wanted = None
            if wanted_param:
                try:
                    wanted = SEASON_RANGE.convert(wanted_param)
                except click.BadParameter as e:
                    raise APIError(
                        APIErrorCode.INVALID_PARAMETERS,
                        f"Invalid wanted parameter: {e.message}",
                        details={"wanted": wanted_param, "service": normalized_service},
                    ) from e
            elif season is not None and episode is not None:
                if not (str(season).isdigit() and str(episode).isdigit()):
                    raise APIError(
                        APIErrorCode.INVALID_PARAMETERS,
                        f"Invalid season or episode: {sanitize_log(str(season))}x{sanitize_log(str(episode))}",
                        details={"service": normalized_service},
                    )
                wanted = [f"{season}x{episode}{part_key_suffix(part)}"]

            if wanted:
                # Filter titles based on wanted episodes, similar to how dl.py does it
                wanted_keys = WantedKeys(wanted)
                log.debug(f"Filtering {len(titles_list)} titles with {len(wanted)} wanted episodes")
                matching_titles = [
                    title
                    for title in titles_list
                    if not isinstance(title, (Episode, Song)) or title.matches_wanted(wanted_keys)
                ]
                log.debug(f"Found {len(matching_titles)} matching titles")

                if not matching_titles:
                    raise APIError(
                        APIErrorCode.NO_CONTENT,
                        "No titles found matching wanted criteria",
                        details={
                            "service": normalized_service,
                            "title_id": title_id,
                            "wanted": wanted_param or wanted[0],
                        },
                    )

                # If multiple episodes match, return tracks for all episodes
                if len(matching_titles) > 1 and all(isinstance(t, Episode) for t in matching_titles):
                    episodes_data = []
                    failed_episodes = []

                    # Sort matching titles by season and episode number for consistent ordering
                    sorted_titles = sorted(matching_titles, key=lambda t: (t.season, t.number, t.part or 0))

                    for title in sorted_titles:
                        try:
                            tracks = await call(followed_tracks, service_instance, title)
                            episodes_data.append(
                                {"title": serialize_title(title, service_instance), **serialize_tracks(tracks, title)}
                            )
                            log.debug(f"Successfully got tracks for {title.season}x{title.number}")
                        except SystemExit:
                            # Service calls sys.exit() for unavailable episodes - catch and skip
                            failed_episodes.append(f"S{title.season}E{title.number:02d}{part_key_suffix(title.part)}")
                            log.debug(f"Episode {title.season}x{title.number} not available, skipping")
                            continue
                        except Exception as e:
                            failed_episodes.append(f"S{title.season}E{title.number:02d}{part_key_suffix(title.part)}")
                            log.debug(f"Error getting tracks for {title.season}x{title.number}: {sanitize_log(e)}")
                            continue

                    if episodes_data:
                        response: dict[str, Any] = {"episodes": episodes_data}
                        if failed_episodes:
                            response["unavailable_episodes"] = failed_episodes
                        return await request_cache.json_response(response)
                    else:
                        raise APIError(
                            APIErrorCode.NO_CONTENT,
                            f"No available episodes found. Unavailable: {', '.join(failed_episodes)}",
                            details={
                                "service": normalized_service,
                                "title_id": title_id,
                                "unavailable_episodes": failed_episodes,
                            },
                        )
                else:
                    first_title = matching_titles[0]
            else:
                first_title = titles_list[0]
        else:
            first_title = titles

        tracks = await call(probed_tracks, service_instance, first_title)
        response = {"title": serialize_title(first_title, service_instance), **serialize_tracks(tracks, first_title)}

        return await request_cache.json_response(response)

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error listing tracks")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "list_tracks", "service": normalized_service, "title_id": title_id},
            debug_mode=debug_mode,
        )
    finally:
        if lease is not None:
            await release_remote_service(lease)
        await request_cache.cleanup()


def wanted_refusal(wanted: Any) -> str | None:
    """Why dl could not parse ``wanted``, or None when it can."""
    try:
        SEASON_RANGE.convert(wanted or [])
    except click.BadParameter as e:
        return f"Invalid wanted parameter: {e.message}"
    return None


async def enqueue_job(body: dict[str, Any], request: web.Request | None) -> web.Response:
    """Admit the job that the request ``body`` asks for, queue it and answer 202."""
    from unshackle.core.api.download_manager import get_download_manager
    from unshackle.core.api.job_admission import admit_job

    spec = await admit_job(body, request)
    manager = get_download_manager()
    await manager.start_workers()
    job = manager.create_job(spec.service, spec.title_id, owner_key=caller_key(request), **spec.params)
    return web.json_response(
        {"job_id": job.job_id, "status": job.status.value, "created_time": job.created_time.isoformat()}, status=202
    )


async def download_handler(data: dict[str, Any], request: web.Request | None = None) -> web.Response:
    """Answer the download request: admit the job and add it to the queue."""
    try:
        return await enqueue_job(data, request)
    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error creating download job")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={
                "operation": "create_download_job",
                "service": data.get("service"),
                "title_id": data.get("title_id"),
            },
            debug_mode=debug_mode,
        )


async def list_download_jobs_handler(data: dict[str, Any], request: web.Request | None = None) -> web.Response:
    """Answer the request to show download jobs, with optional filtering and sorting."""
    from unshackle.core.api.download_manager import get_download_manager

    try:
        manager = get_download_manager()
        jobs = [job for job in manager.list_jobs() if owns_job(job, request)]

        status_filter = data.get("status")
        if status_filter:
            jobs = [job for job in jobs if job.status.value == status_filter]

        service_filter = data.get("service")
        if service_filter:
            jobs = [job for job in jobs if job.service == service_filter]

        sort_by = data.get("sort_by", "created_time")
        sort_order = data.get("sort_order", "desc")

        valid_sort_fields = ["created_time", "started_time", "completed_time", "progress", "status", "service"]
        if sort_by not in valid_sort_fields:
            raise APIError(
                APIErrorCode.INVALID_PARAMETERS,
                f"Invalid sort_by: {sort_by}. Must be one of: {', '.join(valid_sort_fields)}",
                details={"sort_by": sort_by, "valid_values": valid_sort_fields},
            )

        if sort_order not in ["asc", "desc"]:
            raise APIError(
                APIErrorCode.INVALID_PARAMETERS,
                "Invalid sort_order: must be 'asc' or 'desc'",
                details={"sort_order": sort_order, "valid_values": ["asc", "desc"]},
            )

        reverse = sort_order == "desc"

        def get_sort_key(job: Any) -> Any:
            """Get the value to sort on, and give a None value a default."""
            value = job.status.value if sort_by == "status" else getattr(job, sort_by, None)
            if value is None:
                if sort_by in ["created_time", "started_time", "completed_time"]:
                    from datetime import datetime

                    return datetime.min if not reverse else datetime.max
                elif sort_by == "progress":
                    return 0
                elif sort_by in ["status", "service"]:
                    return ""
            return value

        jobs = sorted(jobs, key=get_sort_key, reverse=reverse)

        include_full = str(data.get("full") or "").lower() == "true"
        job_list = [client_job_view(job.to_dict(include_full_details=include_full), request) for job in jobs]

        return web.json_response({"jobs": job_list})

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error listing download jobs")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "list_download_jobs"},
            debug_mode=debug_mode,
        )


def client_job_view(job: dict[str, Any], request: web.Request | None) -> dict[str, Any]:
    """Drop a job's traceback and stderr for API clients unless the server runs with ``--debug-api``.

    Redaction masks only the job's own secrets, so these fields can still carry server-side values.
    """
    if request is not None and request.app.get("debug_api", False):
        return job
    return {k: v for k, v in job.items() if k not in ("error_traceback", "worker_stderr")}


async def get_download_job_handler(job_id: str, request: web.Request | None = None) -> web.Response:
    """Answer the request for one specific download job."""
    from unshackle.core.api.download_manager import get_download_manager

    try:
        manager = get_download_manager()
        job = manager.get_job(job_id)

        if not job or not owns_job(job, request):
            raise APIError(
                APIErrorCode.JOB_NOT_FOUND,
                "Job not found",
                details={"job_id": job_id},
            )

        return web.json_response(client_job_view(job.to_dict(include_full_details=True), request))

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception(f"Error getting download job {sanitize_log(job_id)}")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "get_download_job", "job_id": job_id},
            debug_mode=debug_mode,
        )


async def download_job_events_handler(job_id: str, request: web.Request) -> web.StreamResponse:
    """Stream a download job's progress to the caller as Server-Sent Events."""
    import json

    from unshackle.core.api.download_manager import TERMINAL_STATUSES, get_download_manager

    manager = get_download_manager()
    job = manager.get_job(job_id)

    if not job or not owns_job(job, request):
        raise APIError(
            APIErrorCode.JOB_NOT_FOUND,
            "Job not found",
            details={"job_id": job_id},
        )

    response = web.StreamResponse(
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache, no-transform",
            # Stops nginx from buffering the stream.
            "X-Accel-Buffering": "no",
            **CORS_HEADERS,
        }
    )
    await response.prepare(request)

    async def send(event: str, data: dict[str, Any]) -> None:
        payload = json.dumps(client_job_view(data, request), separators=(",", ":"), default=str)
        await response.write(f"event: {event}\ndata: {payload}\n\n".encode())

    queue: asyncio.Queue | None = None
    get_task: asyncio.Task | None = None
    try:
        await send("snapshot", job.to_dict(include_full_details=True))

        if job.status not in TERMINAL_STATUSES:
            queue = manager.subscribe(job_id)
        if queue is None or job.status in TERMINAL_STATUSES:
            await send(job.status.value, job.to_dict(include_full_details=True))
            return response

        while True:
            if get_task is None:
                get_task = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait({get_task}, timeout=15)
            if not done:
                await response.write(b": keep-alive\n\n")
                continue
            item = get_task.result()
            get_task = None
            if item is None:
                break
            await send(item["event"], item["data"])
    except (ConnectionResetError, asyncio.CancelledError):
        log.debug(f"SSE client disconnected from job {sanitize_log(job_id)}")
    finally:
        if get_task is not None:
            get_task.cancel()
        if queue is not None:
            manager.unsubscribe(job_id, queue)

    return response


def configured_service_tags() -> list[str]:
    """The installed services this server names in its config, for the dashboard.

    The global ``serve.services`` list, else the union of every ``serve.users`` key's ``services``, else every
    installed service. An API key with no ``services`` list does not widen the union, and a malformed entry is skipped.
    """
    tags = Services.get_tags()
    allowed = named_services()
    if not allowed:
        return tags
    named = set(allowed)
    return [tag for tag in tags if tag in named]


def dashboard_status() -> dict[str, Any]:
    """Server-wide stats for the developer dashboard."""
    from unshackle.core.api.download_manager import get_download_manager
    from unshackle.core.api.session_store import get_session_store
    from unshackle.core.api.stats import stats

    store = get_session_store()
    jobs = Counter(job.status.value for job in get_download_manager().list_jobs())
    return {
        **stats.to_dict(),
        "services": len(configured_service_tags()),
        "sessions": store.session_count,
        "max_sessions": store.max_sessions,
        "session_ttl": store.ttl,
        "jobs": dict(jobs),
        "draining": store.draining,
    }


async def dashboard_status_handler(request: web.Request) -> web.Response:
    """Answer the request for the dashboard's server-wide stats."""
    return web.json_response(dashboard_status())


async def dashboard_drain_start_handler(request: web.Request) -> web.Response:
    """Start a drain before a restart; answer with the status body."""
    from unshackle.core.api.session_store import get_session_store

    get_session_store().start_drain()
    return await dashboard_status_handler(request)


async def dashboard_drain_stop_handler(request: web.Request) -> web.Response:
    """Cancel the drain; answer with the status body."""
    from unshackle.core.api.session_store import get_session_store

    get_session_store().stop_drain()
    return await dashboard_status_handler(request)


async def dashboard_sessions_handler(request: web.Request) -> web.Response:
    """Every live remote session, not owner-scoped."""
    from unshackle.core.api.session_store import get_session_store

    return web.json_response([entry.summary() for entry in get_session_store().list()])


async def dashboard_jobs_handler(request: web.Request) -> web.Response:
    """Every download job, not owner-scoped."""
    from unshackle.core.api.download_manager import get_download_manager

    return web.json_response([job.to_dict(include_full_details=True) for job in get_download_manager().list_jobs()])


def _poll_cursor(before: int, items: list[dict[str, Any]]) -> int:
    """Cursor for the next poll, from the buffer's seq read *before* its ``since()`` call.

    This poll or the next one returns a record added between the two reads; no poll skips it.
    """
    return max(before, items[-1]["seq"]) if items else before


def _since(request: web.Request) -> int:
    """The ``since`` cursor of a poll; 0 (everything) when it is missing or not a number."""
    try:
        return int(request.query.get("since", 0))
    except ValueError:
        return 0


async def dashboard_logs_handler(request: web.Request) -> web.Response:
    """Recent log records; `since` (seq) and `level` filter the ring buffer."""
    from unshackle.core.api.stats import ring

    since = _since(request)
    before = ring.seq
    records = ring.since(since, request.query.get("level"), request.query.get("logger"))
    return web.json_response({"seq": _poll_cursor(before, records), "records": records})


async def dashboard_cdm_logs_handler(request: web.Request) -> web.Response:
    """CDM calls after `since` (seq), plus a snapshot of the open sessions of each live Cdm."""
    from unshackle.core.api.stats import cdm_calls, cdm_sessions

    since = _since(request)
    before = cdm_calls.seq
    records = cdm_calls.since(since)
    return web.json_response(
        {"seq": _poll_cursor(before, records), "records": records, "sessions": cdm_sessions(request.app)}
    )


async def dashboard_session_logs_handler(request: web.Request) -> web.Response:
    """One remote session's mirrored service log, for an operator watching a failing auth.

    Reads through ``peek``: a dashboard poll must not refresh the session's idle timer, and
    ``SessionLogBuffer.since`` is a cursor read, so this never takes records from the client's
    remote session channel.
    """
    from unshackle.core.api.session_store import get_session_store

    session_id = request.match_info["session_id"]
    session = get_session_store().peek(session_id)
    if session is None:
        raise APIError(APIErrorCode.SESSION_NOT_FOUND, f"Remote session not found: {session_id}")
    since = _since(request)
    buffer = session.log_buffer
    before = buffer.last_seq if buffer else 0
    records = buffer.since(since) if buffer else []
    return web.json_response({"session_id": session_id, "records": records, "last_seq": _poll_cursor(before, records)})


async def dashboard_keys_handler(request: web.Request) -> web.Response:
    """Every configured API key: which key it is, what it may do, and what it has done.

    Every API key that ``configured_key`` counts gets a row here, so each ``requests_by_key``
    bucket except ``anonymous`` has a row to attribute it to. Without the dashboard key's own
    row, a dashboard would render its own polling as traffic from an unknown caller.
    """
    from unshackle.core.api.stats import key_id, mask_key, stats

    api_secret = str(config.serve.get("api_secret") or "")
    dashboard = dashboard_key() or ""

    def row(secret_key: str, role: str) -> dict[str, Any]:
        entry = stats.keys.get(key_id(secret_key))
        policy = KeyPolicy.of(secret_key)
        api_access = role != "dashboard" or policy.configured
        return {
            "id": key_id(secret_key),
            "role": role,
            "label": mask_key(secret_key),
            "services": policy.services if api_access else [],
            "server_cdm": policy.grant("server_cdm") if api_access else False,
            "server_cdm_max_height": policy.max_height_setting if api_access else None,
            "server_accounts": policy.grant("server_accounts") if api_access else False,
            "server_proxy": policy.grant("server_proxy") if api_access else False,
            "tier": policy.tier,
            "rate_limit": policy.rate_limit,
            "window_used": entry.window_used if entry else 0,
            "requests": entry.requests if entry else 0,
            "rejected": entry.rejected if entry else 0,
            "bytes_out": entry.bytes_out if entry else 0,
            "last_seen": entry.last_seen if entry else None,
        }

    def role_of(secret_key: str) -> str:
        """Which key this is. Identity, not capability: the grant fields carry that."""
        if dashboard and secret_key == dashboard:
            return "dashboard"
        return "admin" if secret_key == api_secret else "user"

    keys = api_keys()
    for extra in (api_secret, dashboard):
        if extra and extra not in keys:
            keys.append(extra)
    return web.json_response([row(k, role_of(k)) for k in keys])


async def dashboard_services_handler(request: web.Request) -> web.Response:
    """Every service configured on this server, or every installed one with ``?all=1``, and its load state."""
    from unshackle.core import services as services_module
    from unshackle.core.api.download_manager import TERMINAL_STATUSES, get_download_manager
    from unshackle.core.api.routes import SERVICE_DEFAULTS, service_catalogue  # lazy: routes imports this module
    from unshackle.core.api.session_store import get_session_store
    from unshackle.core.service_repo import head

    sessions = Counter(entry.service_tag for entry in get_session_store().list())
    jobs = Counter(job.service for job in get_download_manager().list_jobs() if job.status not in TERMINAL_STATUSES)
    errors = {err.split(":", 1)[0]: err for err in services_module.LOAD_ERRORS if ":" in err}
    staged_commits: dict[Any, str | None] = {}

    tags = Services.get_tags() if request.query.get("all") == "1" else configured_service_tags()
    catalogue = await asyncio.to_thread(service_catalogue, [tag for tag in tags if tag in services_module.MODULES])
    rows = []
    for tag in tags:
        error = errors.get(tag)
        staged = tag in services_module.PENDING
        row: dict[str, Any] = {
            **catalogue.get(tag, SERVICE_DEFAULTS),
            "tag": tag,
            "state": "failed" if error else "staged" if staged else "loaded",
            "error": error,
            "commit": services_module.LOADED_COMMITS.get(tag),
            "staged_commit": None,
            "staged_since": services_module.PENDING_SINCE.get(tag),
            "sessions": sessions.get(tag, 0),
            "jobs": jobs.get(tag, 0),
        }
        if staged:
            # Only staged tags need a git call; the working tree already holds the new commit.
            source = services_module.service_source_dir(tag)
            if source is not None and source not in staged_commits:
                staged_commits[source] = head(source) if (source / ".git").exists() else None
            row["staged_commit"] = staged_commits.get(source)
        if (accounts := server_account_regions(tag)) is not None:
            row["server_accounts"] = accounts
        rows.append(row)
    return web.json_response(rows)


HEALTH_CACHE_TTL = 30.0
HEALTH_PROBE_KID = "00000000000000000000000000000000"
HEALTH_DETAIL_MAX = 256
HEALTH_PROBE_TIMEOUT = 15.0
HEALTH_SECRET_MIN = 4
SECRET_KEYS = ("password", "passwd", "pwd", "token", "api_key", "apikey", "secret", "auth", "ssl_key_password")
_health_cache: dict[str, Any] = {}
_health_lock: asyncio.Lock | None = None


async def dashboard_health_handler(request: web.Request) -> web.Response:
    """Preflight: can this instance finish a download?

    A panel, not a liveness probe - the result is cached for 30 s and every probe is shallow,
    so reading it never costs the operator a proxy session or a licence.
    """
    global _health_lock
    if _health_lock is None:
        _health_lock = asyncio.Lock()
    async with _health_lock:
        now = time.time()
        cached = _health_cache.get("payload")
        if cached and now - _health_cache.get("at", 0.0) < HEALTH_CACHE_TTL:
            return web.json_response(cached)

        checks: list[dict[str, Any]] = []
        try:
            await asyncio.wait_for(asyncio.to_thread(run_health_checks, checks), HEALTH_PROBE_TIMEOUT)
        except TimeoutError:
            checks = list(checks)
            checks.append(
                {
                    "id": "probe",
                    "label": "health probe",
                    "status": "fail",
                    "detail": f"timed out after {HEALTH_PROBE_TIMEOUT:.0f}s with {len(checks)} checks done",
                    "ms": round(HEALTH_PROBE_TIMEOUT * 1000, 1),
                }
            )
        statuses = {c["status"] for c in checks}
        payload = {
            "generated_at": now,
            "status": "failing" if "fail" in statuses else "degraded" if "warn" in statuses else "ok",
            "checks": checks,
        }
        _health_cache.update(at=now, payload=payload)
        return web.json_response(payload)


def config_secrets(section: Any, nested: bool = False) -> list[str]:
    """Values in a vault or proxy config that must never reach a health detail.

    Name-based at the top level, and every scalar below it: a nested mapping is driver
    arguments unshackle cannot name in advance (an API vault's ``headers``, a MySQL vault's
    ``ssl``, a proxy provider's own block), so it over-collects there on purpose. Short values
    are skipped, because masking them would garble the detail without hiding anything.
    """
    if isinstance(section, dict):
        items: Iterable[tuple[Any, Any]] = section.items()
    elif isinstance(section, (list, tuple)):
        items = [(None, value) for value in section]
    else:
        return [str(section)] if nested and section is not None else []

    found: list[str] = []
    for key, value in items:
        if isinstance(value, (dict, list, tuple)):
            found += config_secrets(value, nested=True)
        elif value is not None and (nested or (isinstance(key, str) and key.lower() in SECRET_KEYS)):
            found.append(str(value))
    return [secret for secret in found if len(secret) >= HEALTH_SECRET_MIN]


def health_check(check_id: str, label: str, probe: Any, secrets: Iterable[str] = ()) -> dict[str, Any]:
    """Time one health probe and turn any exception into a failed check.

    *secrets* are masked out of the detail: a driver's error string can echo the DSN or URL
    it was given. The detail is then capped, because redaction only hides what it recognises
    and a driver can raise with a whole response body inside it. Cap after masking, never
    before: a cut through a secret would leave the tail of it unreplaced.
    """
    started = time.perf_counter()
    try:
        status, detail = probe()
    except Exception as e:
        status, detail = "fail", f"{type(e).__name__}: {e}"
    masked = redact_text(detail, secrets) or ""
    if len(masked) > HEALTH_DETAIL_MAX:
        masked = masked[:HEALTH_DETAIL_MAX] + "…"
    return {
        "id": check_id,
        "label": label,
        "status": status,
        "detail": masked,
        "ms": round((time.perf_counter() - started) * 1000, 1),
    }


def run_health_checks(checks: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Probe binaries, CDM devices, plugins, key vaults and proxy providers. Blocking; run in a thread.

    Appends to *checks* as each probe finishes rather than returning only at the end, so a
    caller that gives up on the deadline still has the results that did complete.
    """
    from unshackle.commands.env import get_dependencies
    from unshackle.core.proxies.resolve import initialize_proxy_providers

    if checks is None:
        checks = []

    for dep in (d for d in get_dependencies() if d["cat"] != "Player"):
        binary = dep["binary"]

        def probe(binary: Any = binary, dep: Any = dep) -> tuple[str, str]:
            if not binary:
                return ("fail" if dep["required"] else "warn", "not found on PATH")
            version = binary_version(binary) or "unknown version"
            return "ok", f"{version} · {binary}"

        checks.append(health_check(dep["name"].lower(), dep["name"], probe))

    def cdm_probe() -> tuple[str, str]:
        found = device_files(config)
        widevine, playready = len(found.pop("widevine")), len(found.pop("playready"))
        others = sum(map(len, found.values()))
        if not widevine and not playready and not others:
            return ("fail" if config.cdm else "warn", "no .wvd, .prd or plugin device files found")
        detail = f"{widevine} Widevine, {playready} PlayReady" + (f", {others} plugin" if others else "")
        return "ok" if widevine or playready else "warn", detail

    checks.append(health_check("cdm", "CDM devices", cdm_probe))

    for plugin_id, plugin in plugins.registry().items():
        version = str(getattr(plugin, "version", "") or "loaded")
        if flag := getattr(plugin, "dl_flag", None):
            version += f", dl --{flag}"
        checks.append(health_check(f"plugin:{plugin_id}", f"plugin {plugin_id}", lambda v=version: ("ok", v)))
    for name, reason in plugins.failures().items():
        checks.append(health_check(f"plugin_failure:{name}", f"plugin {name}", lambda r=reason: ("warn", r)))

    probe_service = next(iter(Services.get_tags()), "health")
    for vault_config in config.key_vaults or []:
        name = vault_config.get("name") or vault_config.get("type", "vault")

        def vault_probe(vault_config: Any = vault_config) -> tuple[str, str]:
            from unshackle.core.vaults import load_config_vaults

            vaults, failed = load_config_vaults(probe_service, [vault_config])
            if failed:
                raise next(iter(failed.values()))
            return "ok", vaults.probe(HEALTH_PROBE_KID)

        checks.append(health_check(f"vault:{name}", f"vault {name}", vault_probe, config_secrets(vault_config)))

    def bad_keys_probe() -> tuple[str, str]:
        from unshackle.core.vaults import flag_stores

        if not config.key_vaults:
            return "ok", "no vaults configured"
        local = flag_stores(config.key_vaults)
        if local:
            return "ok", f"flags stored in {', '.join(local)}"
        return "warn", "no SQLite vault, so a content key a client proves wrong cannot be flagged"

    checks.append(health_check("bad_keys", "bad content key flags", bad_keys_probe))

    def proxy_probe() -> tuple[str, str]:
        """Render each proxy provider, because the render fetches its catalogue from the provider."""
        providers = initialize_proxy_providers(raise_errors=True, quiet=True)
        if not providers:
            return "ok", "none configured"
        return "ok", ", ".join(f"{type(p).__name__} ({p!r})" for p in providers)

    if config.proxy_providers:
        checks.append(health_check("proxies", "proxy providers", proxy_probe, config_secrets(config.proxy_providers)))

    return checks


async def dashboard_events_handler(request: web.Request) -> web.StreamResponse:
    """Server-wide SSE event stream: `log`, `session` and `job` events, plus `stats` every 5 s (also the keep-alive).

    Every frame carries `id: <seq>`; a reconnecting EventSource sends Last-Event-ID, and the
    server replays the missed events from the bus history, which keeps only the newest `progress`
    event of each job. With `?since=<seq>` the same missed events come back as one JSON burst
    instead of an event stream, for clients that poll.
    """
    from unshackle.core.api.events import bus

    if "since" in request.query:
        try:
            since = int(request.query["since"])
        except ValueError:
            since = 0
        status = dashboard_status()
        before = bus.seq
        events = bus.since(since)
        return web.json_response({"seq": _poll_cursor(before, events), "stats": status, "events": events})

    response = web.StreamResponse(
        headers={
            "Content-Type": "text/event-stream",
            # no-transform stops a CDN from compressing or buffering the event stream.
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            **CORS_HEADERS,
        }
    )
    await response.prepare(request)

    async def send(event: str, data: dict[str, Any], event_id: int | None = None) -> None:
        payload = json.dumps(data, separators=(",", ":"), default=str)
        head = f"id: {event_id}\n" if event_id is not None else ""
        await response.write(f"{head}event: {event}\ndata: {payload}\n\n".encode())

    async def send_stats() -> None:
        await send("stats", dashboard_status())

    opened_with = dashboard_key()
    queue = bus.subscribe()
    get_task: asyncio.Task | None = None
    loop = asyncio.get_running_loop()
    try:
        await send_stats()
        next_stats = loop.time() + 5
        try:
            last_id = int(request.headers.get("Last-Event-ID", 0))
        except ValueError:
            last_id = 0
        for item in bus.since(last_id) if last_id else []:
            await send(item["event"], item["data"], item["seq"])
        while True:
            if get_task is None:
                get_task = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait({get_task}, timeout=max(0.0, next_stats - loop.time()))
            if dashboard_key() != opened_with:
                break
            if not done:
                await send_stats()
                next_stats = loop.time() + 5
                continue
            item = get_task.result()
            get_task = None
            if item is None:
                break
            await send(item["event"], item["data"], item["seq"])
    except (ConnectionResetError, asyncio.CancelledError):
        log.debug("SSE dashboard client disconnected")
    finally:
        if get_task is not None:
            get_task.cancel()
        bus.unsubscribe(queue)

    return response


async def cancel_download_job_handler(job_id: str, request: web.Request | None = None) -> web.Response:
    """Answer the cancel/remove download job request."""
    from unshackle.core.api.download_manager import TERMINAL_STATUSES, get_download_manager

    try:
        manager = get_download_manager()

        job = manager.get_job(job_id)
        if not job or not owns_job(job, request):
            raise APIError(
                APIErrorCode.JOB_NOT_FOUND,
                "Job not found",
                details={"job_id": job_id},
            )

        # Terminal jobs can't be cancelled; DELETE removes them from the manager instead.
        if job.status in TERMINAL_STATUSES:
            manager.remove_job(job_id)
            return web.Response(status=204)

        success = manager.cancel_job(job_id)

        if success:
            return web.json_response({"status": "success", "message": "Job cancelled"})
        else:
            raise APIError(
                APIErrorCode.INVALID_PARAMETERS,
                "Job cannot be cancelled (already completed or failed)",
                details={"job_id": job_id},
            )

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception(f"Error cancelling download job {sanitize_log(job_id)}")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "cancel_download_job", "job_id": job_id},
            debug_mode=debug_mode,
        )


async def clear_finished_download_jobs_handler(request: web.Request | None = None) -> web.Response:
    """Answer the clear finished download jobs request."""
    from unshackle.core.api.download_manager import get_download_manager

    try:
        manager = get_download_manager()
        removed = manager.clear_finished_jobs(owner_key=caller_key(request))
        return web.json_response({"removed": removed})

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error clearing finished download jobs")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "clear_finished_download_jobs"},
            debug_mode=debug_mode,
        )


async def retry_download_job_handler(job_id: str, request: web.Request | None = None) -> web.Response:
    """Answer the retry download job request: enqueue a new job with the original's parameters."""
    from unshackle.core.api.download_manager import TERMINAL_STATUSES, get_download_manager
    from unshackle.core.api.job_admission import resubmission

    try:
        manager = get_download_manager()

        job = manager.get_job(job_id)
        if not job or not owns_job(job, request):
            raise APIError(
                APIErrorCode.JOB_NOT_FOUND,
                "Job not found",
                details={"job_id": job_id},
            )

        if job.status not in TERMINAL_STATUSES:
            raise APIError(
                APIErrorCode.CONFLICT,
                "Only completed, failed, or cancelled jobs can be retried",
                details={"job_id": job_id, "status": job.status.value},
            )

        return await enqueue_job(resubmission(job.service, job.title_id, job.parameters), request)

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception(f"Error retrying download job {sanitize_log(job_id)}")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "retry_download_job", "job_id": job_id},
            debug_mode=debug_mode,
        )


async def prioritize_download_job_handler(job_id: str, request: web.Request | None = None) -> web.Response:
    """Answer the prioritise download job request: move a queued job to the front of the queue."""
    from unshackle.core.api.download_manager import JobStatus, get_download_manager

    try:
        manager = get_download_manager()

        job = manager.get_job(job_id)
        if not job or not owns_job(job, request):
            raise APIError(
                APIErrorCode.JOB_NOT_FOUND,
                "Job not found",
                details={"job_id": job_id},
            )

        if job.status != JobStatus.QUEUED:
            raise APIError(
                APIErrorCode.CONFLICT,
                "Only queued jobs can be prioritized",
                details={"job_id": job_id, "status": job.status.value},
            )

        manager.prioritize_job(job_id)

        return web.json_response({"job_id": job_id, "position": "front"})

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception(f"Error prioritizing download job {sanitize_log(job_id)}")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "prioritize_download_job", "job_id": job_id},
            debug_mode=debug_mode,
        )


async def download_job_input_handler(
    data: dict[str, Any], job_id: str, request: web.Request | None = None
) -> web.Response:
    """Answer the prompt a running job waits on (its ``input_prompt``), to unblock the service."""
    from unshackle.core.api.download_manager import get_download_manager

    manager = get_download_manager()
    job = manager.get_job(job_id)
    if not job or not owns_job(job, request):
        raise APIError(APIErrorCode.JOB_NOT_FOUND, "Job not found", details={"job_id": job_id})

    response_text = data.get("response")
    if response_text is None:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required field: response")

    if not manager.submit_input(job, str(response_text)):
        raise APIError(APIErrorCode.CONFLICT, "No prompt pending for this job", details={"job_id": job_id})
    return web.json_response({"status": "accepted"})


CONFIG_SECRET_KEY_RE = re.compile(
    r"secret|passw|pwd|token|api[_-]?key|credential|auth|cookie|bearer|private", re.IGNORECASE
)


def redact_config(value: Any) -> Any:
    """Recursively mask secret-looking config keys and URL userinfo. Stringify paths."""
    if isinstance(value, dict):
        return {
            str(k): (REDACTED if v and CONFIG_SECRET_KEY_RE.search(str(k)) else redact_config(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_config(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, str) and "@" in value:
        return URL_USERINFO_RE.sub(f"{REDACTED}@", value)
    return value


async def profiles_handler(request: web.Request | None = None) -> web.Response:
    """Answer the request for the credential profiles."""
    try:
        allowed = request_policy(request).services
        profiles: dict[str, list[str]] = {}
        for service, creds in (config.credentials or {}).items():
            # a plain (non-dict) credential is unnamed; that service is omitted entirely
            if not isinstance(creds, dict):
                continue
            # get_tag returns its input unchanged when no service matches; str() covers non-str YAML keys
            tag = Services.get_tag(str(service))
            if allowed is not None and tag not in allowed:
                continue
            profiles[tag] = sorted(str(name) for name in creds)
        return web.json_response({"profiles": profiles})

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error listing profiles")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(e, context={"operation": "profiles"}, debug_mode=debug_mode)


async def server_config_handler(request: web.Request | None = None) -> web.Response:
    """Answer the read-only effective server config request (secrets redacted)."""
    from unshackle.core.api.download_manager import get_download_manager

    try:
        manager = get_download_manager()
        serve_cfg = config.serve or {}
        policy = request_policy(request)
        allowed = policy.services
        service_tags = Services.get_tags()
        if allowed is not None:
            service_tags = [t for t in service_tags if t in allowed]

        payload = {
            "dl": redact_config(config.dl),
            "serve": {
                "max_concurrent_downloads": manager.max_concurrent_downloads,
                "job_retention_hours": manager.job_retention_hours,
                "history_limit": int(serve_cfg.get("history_limit", 100)),
                "services": serve_cfg.get("services") or None,
                "remote_only": bool(serve_cfg.get("remote_only", False)),
                "cdm_overrides": redact_config(serve_cfg.get("cdm_overrides")),
                "allow_job_credentials": bool(serve_cfg.get("allow_job_credentials", False)),
                "server_accounts": {
                    tag: server_account_regions(tag)
                    for tag in (serve_cfg.get("server_accounts") or {})
                    if policy.allows("server_accounts", tag)
                }
                or None,
            },
            "services": service_tags,
            # names only: url and api_key stay on the server
            "remote_services": list(config.remote_services or {}),
        }
        # Server-local absolute paths are useless to a remote client and name the host layout.
        if policy.admin:
            payload["directories"] = {
                "downloads": str(config.directories.downloads),
                "temp": str(config.directories.temp),
                "cache": str(config.directories.cache),
            }
        return web.json_response({"config": payload})

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error building server config")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(e, context={"operation": "server_config"}, debug_mode=debug_mode)


async def download_history_handler(data: dict[str, Any], request: web.Request | None = None) -> web.Response:
    """Answer the persisted download history request."""
    from unshackle.core.api.download_manager import owner_id, read_job_history

    try:
        limit = 100
        limit_raw = data.get("limit")
        if limit_raw is not None:
            try:
                limit = int(limit_raw)
            except (TypeError, ValueError):
                raise APIError(
                    APIErrorCode.INVALID_PARAMETERS, "limit must be an integer", details={"limit": limit_raw}
                ) from None
            if limit < 1:
                raise APIError(APIErrorCode.INVALID_PARAMETERS, "limit must be >= 1", details={"limit": limit_raw})

        allowed = request_policy(request).services
        if allowed is None:
            history = await asyncio.to_thread(
                read_job_history, limit=limit, service=data.get("service"), owner=owner_id(caller_key(request))
            )
        else:
            # Read unbounded, drop entries outside the caller's allowlist, then apply limit.
            allowed_upper = {a.upper() for a in allowed}
            entries = await asyncio.to_thread(
                read_job_history, limit=0, service=data.get("service"), owner=owner_id(caller_key(request))
            )
            history = [e for e in entries if str(e.get("service") or "").upper() in allowed_upper][:limit]
        return web.json_response({"history": history, "count": len(history)})

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error reading download history")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(e, context={"operation": "download_history"}, debug_mode=debug_mode)


async def delete_history_handler(job_id: str, request: web.Request | None = None) -> web.Response:
    """Delete one persisted history entry by job_id."""
    from unshackle.core.api.download_manager import delete_job_history, owner_id

    try:
        allowed = request_policy(request).services
        allowed_upper = {a.upper() for a in allowed} if allowed is not None else None
        if not delete_job_history(job_id, allowed=allowed_upper, owner=owner_id(caller_key(request))):
            raise APIError(APIErrorCode.NOT_FOUND, "History entry not found", details={"job_id": job_id})
        return web.Response(status=204)

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error deleting download history")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(e, context={"operation": "delete_history"}, debug_mode=debug_mode)


def require_no_active_downloads(operation: str) -> None:
    """Raise 409 CONFLICT if any job is currently downloading."""
    from unshackle.core.api.download_manager import JobStatus, get_download_manager

    active = [j.job_id for j in get_download_manager().list_jobs() if j.status == JobStatus.DOWNLOADING]
    if active:
        raise APIError(
            APIErrorCode.CONFLICT,
            f"Cannot {operation} while downloads are active",
            details={"active_jobs": active},
        )


async def clear_cache_handler(request: web.Request | None = None) -> web.Response:
    """Answer the clear cache directory request."""
    from unshackle.commands.env import clear_directory

    require_admin(request)
    try:
        require_no_active_downloads("clear cache")
        _, freed_bytes = await asyncio.to_thread(clear_directory, config.directories.cache)
        return web.json_response({"cleared": True, "freed_bytes": freed_bytes})

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error clearing cache")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(e, context={"operation": "clear_cache"}, debug_mode=debug_mode)


async def clear_temp_handler(request: web.Request | None = None) -> web.Response:
    """Answer the clear temp directory request."""
    from unshackle.commands.env import clear_directory

    require_admin(request)
    try:
        require_no_active_downloads("clear temp")
        _, freed_bytes = await asyncio.to_thread(clear_directory, config.directories.temp)
        return web.json_response({"cleared": True, "freed_bytes": freed_bytes})

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error clearing temp")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(e, context={"operation": "clear_temp"}, debug_mode=debug_mode)


async def refresh_services_handler(request: web.Request | None = None) -> web.Response:
    """Refresh the service repos configured in directories.services and reload the changed services."""
    from unshackle.core.api.download_manager import busy_services
    from unshackle.core.api.events import publish_refresh_events
    from unshackle.core.services import refresh_and_reload

    require_admin(request)
    try:
        repos = await asyncio.to_thread(refresh_and_reload, busy_services())
        publish_refresh_events(repos)
        return web.json_response({"refreshed": all(r["updated"] for r in repos), "repos": repos})

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error refreshing service repos")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(e, context={"operation": "refresh_services"}, debug_mode=debug_mode)


async def env_check_handler(request: web.Request | None = None) -> web.Response:
    """Answer the environment dependency check request."""
    from unshackle.commands.env import get_dependencies

    def run_checks() -> list[dict[str, Any]]:
        checks = []
        for dep in get_dependencies():
            binary = dep["binary"]
            checks.append(
                {
                    "name": dep["name"],
                    "installed": binary is not None,
                    "version": binary_version(binary),
                    "required": dep["required"],
                }
            )
        return checks

    try:
        checks = await asyncio.to_thread(run_checks)
        return web.json_response({"checks": checks})

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error running env check")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(e, context={"operation": "env_check"}, debug_mode=debug_mode)


# "client" stays out: a flat "client" value with no service_params is a service option.
DL_TRANSPORT_KEYS = FLAT_DL_KEYS | DEFAULT_DOWNLOAD_PARAMS.keys()
SESSION_TRANSPORT_KEYS = (SessionCreate.__required_keys__ | SessionCreate.__optional_keys__) - {"client"}


# A client's service config carries a device identity (an ESN, a few keys), never a bulk payload.
MAX_CLIENT_CONFIG_BYTES = 16384


def supplied_config(supplied: Any) -> dict[str, Any]:
    """The ``service_config`` a remote client sent, refused unless it is an object under the size cap."""
    if supplied is None:
        return {}
    if not isinstance(supplied, dict) or len(json.dumps(supplied, default=str)) > MAX_CLIENT_CONFIG_BYTES:
        raise APIError(
            APIErrorCode.INVALID_INPUT, f"service_config must be an object under {MAX_CLIENT_CONFIG_BYTES} bytes"
        )
    return supplied


def merge_preferences(service_config: dict[str, Any], supplied: Any) -> dict[str, Any]:
    """The service config with the client's ``preferences`` merged key by key over the server's, in every remote session."""
    preferences = supplied_config(supplied).get("preferences")
    if preferences is None:
        return service_config
    if not isinstance(preferences, dict) or not all(map(is_preference, preferences.values())):
        raise APIError(
            APIErrorCode.INVALID_INPUT, "service_config.preferences must be an object of strings, numbers or booleans"
        )
    own = service_config.get("preferences")
    return {**service_config, "preferences": {**(own if isinstance(own, dict) else {}), **preferences}}


def client_config_overlay(
    service_config: dict[str, Any], allowed: Iterable[str], supplied: Any
) -> tuple[dict[str, Any], bool]:
    """The service config for a remote session that the client's own device licenses, and whether the client sent an identity.

    Only the ``allowed`` keys come from the client, and a mapping merges its entries over the server's.
    When the client sends any scalar value (an identity such as an ESN), the server's scalar values for
    the allowed keys are dropped, so the two identities never mix. With none, the server's stay.
    """
    allowed = set(allowed) - {"preferences"}
    supplied = supplied_config(supplied)

    def scalar(value: Any) -> bool:
        return isinstance(value, str) or is_whole_number(value)

    for key, value in supplied.items():
        if key in allowed and not scalar(value) and not (isinstance(value, dict) and all(map(scalar, value.values()))):
            raise APIError(
                APIErrorCode.INVALID_INPUT,
                f"service_config.{key} must be a string, a whole number, or an object of them",
            )
    identity = any(key in allowed and scalar(value) for key, value in supplied.items())
    merged = {k: v for k, v in service_config.items() if not identity or k not in allowed or isinstance(v, dict)}
    if ignored := ", ".join(key for key in supplied if key not in allowed and key != "preferences"):
        log.warning(f"Ignoring service_config.{sanitize_log(ignored)}: the service does not take it from a client")
    for key, value in supplied.items():
        if key not in allowed:
            continue
        if isinstance(value, dict):
            existing = merged.get(key)
            base = existing if isinstance(existing, dict) else {}
            # JSON makes every client key a string, so a server key it spells the same way gives way
            merged[key] = {**{k: v for k, v in base.items() if str(k) not in value}, **value}
        else:
            merged[key] = value
    return merged, identity


MAX_CLIENT_PLUGINS_BYTES = 16384
MAX_CLIENT_KINDS = 32


def client_plugins(listed: Any) -> dict[str, ClientPlugin] | None:
    """The DRM plugins that a remote client listed when it created the remote session; None for a client too old to list them."""
    if listed is None:
        return None

    def well_formed(entry: Any) -> bool:
        device = entry.get("device", {}) if isinstance(entry, dict) else None
        return (
            isinstance(device, dict)
            and isinstance(entry.get("version", ""), str)
            and all(isinstance(value, DEVICE_FACT_TYPES) for value in device.values())
        )

    if not (
        isinstance(listed, dict)
        and all(map(well_formed, listed.values()))
        and len(json.dumps(listed)) <= MAX_CLIENT_PLUGINS_BYTES
    ):
        raise APIError(
            APIErrorCode.INVALID_INPUT,
            f"plugins must be an object of plugin versions and device facts under {MAX_CLIENT_PLUGINS_BYTES} bytes",
        )
    return listed


def client_kinds(listed: Any) -> tuple[str, ...] | None:
    """The client kinds of its own ``cdm`` entry that a remote client sent when it created the remote session; None for none."""
    if listed is None:
        return None
    if not (
        isinstance(listed, list)
        and len(listed) <= MAX_CLIENT_KINDS
        and all(isinstance(kind, str) and 0 < len(kind) <= 64 for kind in listed)
    ):
        raise APIError(
            APIErrorCode.INVALID_INPUT, f"cdm_clients must be a list of at most {MAX_CLIENT_KINDS} client kinds"
        )
    return tuple(kind for kind in map(str.lower, listed) if kind != "default" and not is_quality_key(kind))


def refuse_missing_plugins(session: Any, tracks: Tracks) -> None:
    """Refuse a title with a plugin DRM track that the remote client cannot decrypt, before its track list goes out.

    A DRM that the service licenses crosses as a keys-only DRM, which needs no plugin.
    """
    listed = session.client_plugins
    needed = {drm.plugin_id for t in [*tracks.videos, *tracks.audio] if (drm := custom_drm(t)) and not drm.served_only}
    if missing := sorted(needed - set(listed or ())):
        why = "and your unshackle sends no plugin list" if listed is None else "which your unshackle did not load"
        raise APIError(APIErrorCode.DRM_ERROR, f"This title needs the DRM plugin {missing[0]!r}, {why}")


def client_device_cdm(
    data: dict[str, Any], input_bridge: InputBridge | None, server_device: Callable[[], Any] | None = None
) -> Any:
    """The service's view of the client's device: a relaying stand-in when the client can answer CDM calls."""
    from unshackle.core.cdm.client_relay import ClientDeviceCdm

    level = data.get("cdm_security_level")
    level = level if is_whole_number(level) else None
    if input_bridge is None or plugins.get(data.get("cdm_type")):
        return cdm_type_stub(str(data.get("cdm_type")), level)

    from pywidevine import DeviceTypes

    system_id = data.get("cdm_system_id")
    device_type = data.get("cdm_device_type")
    if device_type is not None and device_type not in DeviceTypes.__members__:
        raise APIError(
            APIErrorCode.INVALID_INPUT, f"cdm_device_type must be one of {', '.join(DeviceTypes.__members__)}"
        )
    return ClientDeviceCdm(
        input_bridge,
        server_device=server_device,
        is_playready=data.get("cdm_type") == "playready",
        security_level=level,
        system_id=system_id if is_whole_number(system_id) else None,
        device_type=DeviceTypes[device_type] if device_type else None,
    )


CLIENT_OUTDATED_MESSAGE = "This client is older than the server accepts: update unshackle to the latest dev build"


def new_session_id(data: dict[str, Any]) -> str:
    """The id of the remote session to make, which its client names as a canonical UUID version 4.

    A client that sends no id, or the ``cdm_relay`` flag of the polling flow, is older than the server accepts.
    """
    if "session_id" not in data or "cdm_relay" in data:
        raise APIError(APIErrorCode.CLIENT_OUTDATED, CLIENT_OUTDATED_MESSAGE)
    named = data["session_id"]
    with suppress(ValueError):
        if isinstance(named, str) and str(uuid.UUID(named, version=4)) == named:
            return named
    raise APIError(APIErrorCode.INVALID_INPUT, "session_id must be the canonical text of a version 4 UUID")


async def session_create_handler(data: dict[str, Any], request: web.Request | None = None) -> web.Response:
    """Answer the remote session creation: authenticate + get titles + get tracks + get chapters.

    This is the main entry point for remote-dl clients. It creates a persistent
    remote session on the server with the authenticated service instance, fetches all
    titles and tracks, and returns everything the client needs for track selection.
    """
    from unshackle.core.api.session_store import get_session_store, refuse_while_draining

    refuse_while_draining()
    session_id = new_session_id(data)
    service_tag = data.get("service")
    title_id = data.get("title_id")
    profile = client_profile(data)

    if not service_tag:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: service")
    if not title_id:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: title_id")

    normalized_service = validate_service(service_tag, request)
    if not normalized_service:
        raise APIError(
            APIErrorCode.INVALID_SERVICE,
            f"Invalid or unavailable service: {service_tag}",
            details={"service": service_tag},
        )

    try:
        pending = PendingCreate(session_id, normalized_service, *session_holder(request))
        async with get_session_store().creating(pending):
            pinned: list[LocalProxy] = []
            try:
                return await create_session(data, request, title_id, profile, pending, pinned)
            finally:
                unpin(pinned)
    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error creating session")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "session_create", "service": service_tag, "title_id": title_id},
            debug_mode=debug_mode,
        )


def client_report(client: Any, client_id: str | None) -> dict[str, Any]:
    """The client blob of a remote session for the dashboard: capped at 4096 bytes, with the server's member id.

    Every dashboard viewer sees it, so an arbitrary client cannot push more, and only the server names the member.
    """
    report = dict(client) if isinstance(client, dict) and len(json.dumps(client, default=str)) <= 4096 else {}
    report.pop("discord_id", None)
    return report | ({"discord_id": client_id} if client_id else {})


async def create_session(
    data: dict[str, Any],
    request: web.Request | None,
    title_id: str,
    profile: str | None,
    pending: PendingCreate,
    pinned: list[LocalProxy],
) -> web.Response:
    """Build the service of a remote session, store the session and start its login, unless its client ends it first.

    The cache directory has a name of its own, as the create that replaces this one has the same session id.
    Each Control D forwarder that the build hands out goes into `pinned` and then to the session, which keeps it.
    """
    from unshackle.core.api.session_store import get_session_store

    def decide_proxy() -> api_proxy.ProxyDecision:
        with pinning(pinned):
            return resolve_handler_proxy(data, normalized_service, request)

    normalized_service = pending.service_tag
    proxy_param, proxy_providers = await asyncio.to_thread(decide_proxy)

    policy = replace(request_policy(request), quality=licence_cap.requested_height(data.get("quality")))
    session_id = pending.session_id
    session_cache_dir = f"_sessions/{api_key_namespace(request)}/{uuid.uuid4()}/{normalized_service}"

    server_account = server_account_for(policy, normalized_service)
    session_cache_tag = None if server_account else session_cache_dir
    if server_account:
        region = data.get("proxy_region") or data.get("client_region")
        if region is not None and not (isinstance(region, str) and re.fullmatch(r"[A-Za-z]{2}", region)):
            raise APIError(APIErrorCode.INVALID_INPUT, "proxy_region must be a two-letter country code.")
        if region is None and data.get("no_proxy"):
            region = await asyncio.to_thread(server_region)
        profile = next_server_profile(normalized_service, region)
        log.info(f"Using server account '{sanitize_log(profile or 'default')}' for {normalized_service}")

    licensing = session_licensing(policy, normalized_service, data)
    listed_plugins = client_plugins(data.get("plugins"))
    listed_kinds = client_kinds(data.get("cdm_clients"))
    bridge = InputBridge()
    log_buffer = None if server_account else SessionLogBuffer()
    service_class_name = getattr(Services.load(normalized_service), "__name__", normalized_service)

    purpose = SessionLaunch(
        (proxy_param, proxy_providers),
        policy,
        server_account,
        licensing,
        bridge,
        session_cache_dir,
        listed_plugins,
        listed_kinds,
    )

    def build_service() -> Launched:
        with capture_service_logs(service_class_name, log_buffer), pinning(pinned):
            return launch_served(purpose, data, normalized_service, title_id, profile, request)

    cache_data, as_text = client_cache(data)
    store = get_session_store()
    try:
        pending.require_live()
        service_instance, cookies, credential, launched_licensing = await asyncio.to_thread(build_service)
        licensing = launched_licensing or licensing
        if log_buffer:
            service_instance.log = SessionLogMirror(service_instance.log, log_buffer)
        if cache_data and session_cache_tag:
            await asyncio.to_thread(write_client_cache, cache_data, session_cache_tag, as_text)
        session = await store.create(
            normalized_service,
            service_instance,
            owner_key=pending.owner_key,
            creator_ip=pending.creator_ip,
            client_id=pending.client_id,
            server_account=(profile or "default") if server_account else None,
            cache_tag=session_cache_tag,
            policy=policy,
            licensing=licensing,
            client_auth=not server_account
            and (cookies is not None or credential is not None or bool(cache_data and session_cache_tag)),
            client=client_report(data.get("client"), pending.client_id),
            input_bridge=bridge,
            log_buffer=log_buffer,
            pending=pending,
            client_plugins=listed_plugins,
            forwarders=pinned,
        )
        if store.peek(session_id) is not session:
            pending.refuse()
    except BaseException:
        entry = store.peek(session_id)
        if entry is None or entry.cache_tag != session_cache_tag:
            await SessionStore.remove_cache_dirs([session_cache_tag])
        raise

    async def run_auth() -> None:
        try:
            await asyncio.to_thread(service_instance.authenticate, cookies, credential)
            await asyncio.to_thread(follow_served_client, service_instance)
            if not server_account:
                session.client_auth = True
            bridge.login_status = AuthStatus.AUTHENTICATED
        except (Exception, SystemExit) as e:
            log.exception("Auth failed for session %s", session_id)
            session.auth_error = redact_secrets(str(e))
            bridge.login_status = AuthStatus.FAILED
        finally:
            session.channel.send(status_message(session))
            if store.peek(session_id) is not session:
                SessionStore.cleanup_cache_dir(session_cache_tag)

    store.track_login(asyncio.create_task(run_auth()))

    return web.json_response(
        SessionCreated(
            session_id=session.session_id,
            service=normalized_service,
            status=AuthStatus.AUTHENTICATING,
            server_account=server_account,
            **licensing.created_fields(),
        )
    )


async def session_titles_handler(session_id: str, request: web.Request | None = None) -> web.Response:
    """Get titles for the authenticated remote session.

    Called after `session/create`. This is separate from auth so that
    interactive auth flows (OTP, captcha) can complete before the server
    fetches titles.
    """
    session = await get_validated_session(session_id, request)
    require_authenticated(session)

    try:
        service_instance = session.service_instance
        async with session.work():
            try:
                titles = await asyncio.to_thread(service_instance.get_titles)
            finally:
                session.touch()
        session.titles = titles

        titles_list = listed_titles(titles)

        serialized_titles = []
        for t in titles_list:
            tid = str(t.id) if hasattr(t, "id") else str(id(t))
            session.title_map[tid] = t
            serialized_titles.append(serialize_title(t, service_instance))
        SessionStore.publish_update(session)

        reply = TitlesReply(session_id=session_id, titles=serialized_titles)
        if collection := serialize_music(titles):
            reply["collection"] = collection
        return web.json_response(reply)

    except (Exception, SystemExit) as e:
        log.exception("Error getting titles")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "session_titles", "session_id": session_id},
            debug_mode=debug_mode,
        )


def client_session_auth(session: Any) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """The service session headers and cookies (name, value, domain, path, secure) a remote client may receive.

    A client whose own login succeeded gets them back. For a server account the cookie jar
    stays on the server and the server drops the auth-bearing headers, so the client cannot
    reuse a login the server paid for. A remote session on the server's lent device keeps its cookies (the client's account)
    but drops those headers too.
    """
    svc_session = session.service_instance.session
    headers = dict(svc_session.headers) if hasattr(svc_session, "headers") and svc_session.headers else {}
    cookies: list[dict[str, Any]] = []
    jar = svc_session.scoped_cookies() if isinstance(svc_session, WreqSession) else getattr(svc_session, "cookies", [])
    for cookie in jar:
        if hasattr(cookie, "name") and hasattr(cookie, "value"):
            cookies.append(
                {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": getattr(cookie, "domain", None) or "",
                    "path": getattr(cookie, "path", None) or "/",
                    "secure": bool(getattr(cookie, "secure", False)),
                }
            )
    if not client_owns_login(session):
        headers = {k: v for k, v in headers.items() if not CONFIG_SECRET_KEY_RE.search(str(k))}
    if not session.client_auth:
        cookies = []
    return headers, cookies


def session_policy(session: Any, request: web.Request | None) -> KeyPolicy:
    """The API key policy a remote session was created with, so a reload cannot change it for that session.

    An API key with no ``cdm`` entry of its own for the service still follows the server's ``cdm`` after a reload,
    at the height pinned in it.
    """
    pinned = getattr(session, "policy", None)
    return pinned if isinstance(pinned, KeyPolicy) else request_policy(request)


def client_owns_login(session: SessionEntry) -> bool:
    """Whether the login state of ``session`` is the client's to take back.

    A remote session on the server's lent device logs in with the server's device identity, so its tokens stay there.
    """
    return bool(session.client_auth) and not session.licensing.server_device


def scrub_secret_keys(value: Any) -> Any:
    """``value`` without any dict entry, at any depth, whose key looks like a secret."""
    if isinstance(value, dict):
        return {k: scrub_secret_keys(v) for k, v in value.items() if not CONFIG_SECRET_KEY_RE.search(str(k))}
    if isinstance(value, list):
        return [scrub_secret_keys(v) for v in value]
    return value


def scrub_track_data(data: dict[str, Any] | None, session: Any) -> dict[str, Any] | None:
    """Drop secret-looking keys, at any depth, from a serialised ``track.data`` when the login is the server's.

    A service can stash a token in ``track.data`` for its license call; under the same rule as
    :func:`client_session_auth` that token never reaches a client that did not log in itself.
    """
    if not data or client_owns_login(session):
        return data
    return scrub_secret_keys(data) or None


async def session_tracks_handler(
    data: TracksRequest, session_id: str, request: web.Request | None = None
) -> web.Response:
    """Get tracks and chapters for a specific title in the remote session.

    Called per-title by the client after `session/create` returns titles.
    This keeps auth separate from track fetching, allowing interactive
    auth flows (OTP, captcha) before the client requests any tracks.
    """
    session = await get_validated_session(session_id, request)
    require_authenticated(session)

    title_id = data.get("title_id")
    if not title_id:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: title_id")

    title = session.title_map.get(str(title_id))
    if not title:
        raise APIError(
            APIErrorCode.INVALID_INPUT,
            f"Title not found in session: {title_id}",
            details={"available_titles": list(session.title_map.keys())},
        )

    session.current_title_id = str(title_id)
    SessionStore.publish_update(session)

    try:
        service_instance = session.service_instance
        async with session.work():
            try:
                tracks = await asyncio.to_thread(followed_tracks, service_instance, title)
            finally:
                session.touch()

            refuse_missing_plugins(session, tracks)
            session.add_tracks(str(title_id), tracks)
            SessionStore.publish_update(session)

            try:
                chapters = await asyncio.to_thread(service_instance.get_chapters, title)
                session.chapters_by_title[str(title_id)] = chapters if chapters else []
            except (Exception, SystemExit) as e:
                log.debug("get_chapters failed for title %s: %s", title_id, sanitize_log(e))
                session.chapters_by_title[str(title_id)] = []

            snapshot = await asyncio.to_thread(capture, tracks, config.serve.get("compression_level", 1))

            session_headers, session_cookies = client_session_auth(session)

            policy = session_policy(session, request)
            kind = reported_client(service_instance)
            candidates = await asyncio.to_thread(
                server_keys.server_drm_candidates,
                session.service_tag,
                policy,
                "",
                [*tracks.videos, *tracks.audio],
                server_keys.loaded_cdm_system(session),
                kind,
            )
            server_cdm_type = candidates[0] if candidates else "playready"

            session_fields = TracksReply(
                session_headers=session_headers,
                session_cookies=cookie_values(session_cookies),
                session_cookie_jar=session_cookies,
                server_cdm_type=server_cdm_type,
                fairplay_bridge=service_instance.fairplay_bridge() is not None,
                carried_keyformats=sorted(carried_keyformats(service_instance)) if session.licensing.server_cdm else [],
                license_first=service_instance.LICENSE_FIRST,
            )
            if kind:
                session_fields["cdm_client"] = kind

            reply = await asyncio.to_thread(
                serialize_tracks_reply,
                title,
                tracks,
                session.chapters_by_title.get(str(title_id), []),
                service_instance,
                lambda data: scrub_track_data(data, session),
            )
        return web.json_response({**reply, **snapshot, **session_fields})

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception(f"Error getting tracks for title {sanitize_log(title_id)}")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "session_tracks", "session_id": session_id, "title_id": title_id},
            debug_mode=debug_mode,
        )


async def session_segments_handler(
    data: dict[str, Any], session_id: str, request: web.Request | None = None
) -> web.Response:
    """Get segment URLs for selected tracks.

    The client calls this after selecting which tracks to download.
    Returns segment URLs, init data, DRM info, and any headers/cookies
    needed for CDN download. The headers and cookies are read after the URL lookups, which can set them.
    """
    session = await get_validated_session(session_id, request)
    require_authenticated(session)

    track_ids = data.get("track_ids", [])
    if not track_ids:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: track_ids")
    if not isinstance(track_ids, list) or not all(isinstance(t, str) for t in track_ids):
        raise APIError(APIErrorCode.INVALID_INPUT, "track_ids must be an array of strings")

    try:
        result: dict[str, Any] = {}
        tracks = {}
        for track_id in track_ids:
            track = session.tracks.get(track_id)
            if not track:
                raise APIError(
                    APIErrorCode.TRACK_NOT_FOUND,
                    f"Track not found in session: {track_id}",
                    details={"track_id": track_id, "session_id": session_id},
                )
            tracks[track_id] = track

        async with session.work():
            urls = await asyncio.to_thread(lambda: {track_id: served_url(t) for track_id, t in tracks.items()})
            headers, cookies = client_session_auth(session)
            drms = {track_id: serialize_drm(getattr(t, "drm", None)) for track_id, t in tracks.items()}

        for track_id, track in tracks.items():
            descriptor_name = track.descriptor.name if hasattr(track.descriptor, "name") else str(track.descriptor)

            track_info: dict[str, Any] = {
                "descriptor": descriptor_name,
                "url": urls[track_id],
                "drm": drms[track_id],
                "headers": headers,
                "cookies": cookie_values(cookies),
                "cookie_jar": cookies,
            }

            track_info["data"] = scrub_track_data(serialize_track_data(track), session) or {}

            result[track_id] = track_info

        return web.json_response({"tracks": result})

    except APIError:
        raise
    except (Exception, SystemExit) as e:
        log.exception("Error resolving segments")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={"operation": "session_segments", "session_id": session_id},
            debug_mode=debug_mode,
        )


def resolve_server_cdm(service: str, profile: str | None, cdm_type: str | None, app_config: Any = None) -> Any | None:
    """Get the CDM for the server context.

    Checks the server's own CDM config (``config.cdm[service]``) to
    determine the CDM type without loading the full CDM object. This
    makes sure that when you use ``server_cdm: true``, the server's CDM
    determines device selection (e.g. PlayReady vs Widevine). An entry with
    ``widevine`` and ``playready`` gives the DRM system that it lists first.

    Falls back to a lightweight stub from *cdm_type* only if the configuration
    has no server CDM for the service.
    """
    app_config = app_config or config
    cdm_name = choose_cdm(app_config.cdm, service, view="stub").name
    if cdm_name:
        detected_type = device_system(cdm_name, app_config)
        if detected_type:
            return cdm_type_stub(detected_type)

    if cdm_type:
        return cdm_type_stub(cdm_type)
    return None


def require_authenticated(session: SessionEntry) -> None:
    """Raise if the remote session has not finished authenticating."""
    status = session.auth_status
    if status == AuthStatus.FAILED:
        raise APIError(
            APIErrorCode.AUTH_FAILED,
            f"Authentication failed: {session.auth_error or 'unknown error'}",
        )
    if status == AuthStatus.AUTHENTICATING:
        raise APIError(
            APIErrorCode.INVALID_INPUT,
            f"Session authentication not complete (status: {status.value})",
            details={"auth_status": status.value},
        )


async def get_validated_session(session_id: str, request: web.Request | None, needs_channel: bool = True) -> Any:
    """Fetch a remote session and make sure that the caller owns it.

    Ownership is bound to the authenticating X-Secret-Key rather than the source IP:
    behind a reverse proxy every caller shares the proxy's address, so the IP check
    (kept as defence in depth) cannot distinguish users on its own. On a shared API key the member that
    ``X-Client-Id`` names owns it too. With ``needs_channel``, the handler
    refuses a remote session whose client never attached the remote session channel.
    """
    from unshackle.core.api.session_store import get_session_store

    store = get_session_store()
    session = await store.get(session_id)
    if not session:
        raise session_not_found(session_id)
    if request is not None and not holds(session, *session_holder(request)):
        raise APIError(APIErrorCode.FORBIDDEN, "Session access denied")
    if needs_channel and session.presence.state is ClientState.AWAITED:
        raise APIError(APIErrorCode.CLIENT_OUTDATED, CLIENT_OUTDATED_MESSAGE)
    session.presence.seen()
    return session


def proxy_grant(request: web.Request | None = None) -> api_proxy.ProxyGrant:
    """The proxy grant of the caller's API key."""
    policy = request_policy(request)
    return api_proxy.ProxyGrant(
        server_proxy=policy.allows("server_proxy"),
        local_proxy=policy.local_proxy,
        owner=request_secret_key(request) if request else None,
    )


def resolve_handler_proxy(
    data: dict[str, Any], normalized_service: str, request: web.Request | None = None
) -> api_proxy.ProxyDecision:
    """The proxy and the proxy providers for an API request, from :func:`api_proxy.decide`."""
    return api_proxy.decide(
        proxy_grant(request),
        normalized_service,
        data.get("proxy"),
        data.get("client_region"),
        data.get("no_proxy", False),
        server_account=lambda: server_account_for(request_policy(request), normalized_service),
    )


def handle_proxy_license(
    service: Any,
    title: Any,
    track: Any,
    challenge_b64: str | None,
    drm_type: str,
    certificate: bool = False,
    pssh_b64: str | None = None,
) -> web.Response:
    """Forward a client CDM challenge to the service license endpoint, or to its certificate hook with ``certificate``.

    ``pssh_b64`` is the PSSH of the header the challenge is for. It goes to the service as on the local path:
    ``pssh`` (a Widevine PSSH) or ``pssh_b64`` (PlayReady), and ``call_licence`` drops it for a service that refuses it.
    The reply also has the content keys that the licence callback wrote on the DRM of the track, and no other key.
    """
    import base64

    if not challenge_b64:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: challenge")
    try:
        challenge_bytes = base64.b64decode(challenge_b64)
    except (TypeError, ValueError):
        raise APIError(APIErrorCode.INVALID_INPUT, "challenge is not base64") from None

    if drm_type not in ("widevine", "playready"):
        raise APIError(
            APIErrorCode.INVALID_PARAMETERS,
            f"Unsupported DRM type: {drm_type}",
            details={"drm_type": drm_type, "supported": ["widevine", "playready"]},
        )

    injected: dict[str, str] = {}
    # A service raises when the upstream licence server rejects the challenge.
    # Surface it as a structured licence error, not an uncaught 500.
    try:
        if certificate:
            license_blob = service.get_widevine_service_certificate(
                **declared_kwargs(
                    service.get_widevine_service_certificate,
                    {"challenge": challenge_bytes, "title": title, "track": track},
                )
            )
        else:
            challenge: bytes | str
            relayed: dict[str, Any]
            if drm_type == "widevine":
                from pywidevine import PSSH

                challenge = challenge_bytes
                relayed = {"pssh": PSSH(pssh_b64)} if pssh_b64 else {}
            else:
                challenge = challenge_bytes.decode("utf-8", errors="replace")
                relayed = {"pssh_b64": pssh_b64} if pssh_b64 else {}
            license_blob = server_keys.header_licence(
                service, drm_type, challenge=challenge, title=title, track=track, injected=injected, **relayed
            )
    except APIError:
        raise
    except (Exception, SystemExit) as exc:
        log.exception(f"{sanitize_log(drm_type)} licence request failed for the proxied challenge")
        code = named_code(exc, APIErrorCode.SERVICE_ERROR)
        raise APIError(code, f"Licence request failed: {exc}", retryable=code in RETRYABLE) from None

    keys = {kid: key for kid, key in injected.items() if is_key_pair(kid, key)}
    reply = LicenseReply(license="" if keys else None)
    if keys:
        reply["keys"] = keys
    try:
        if isinstance(license_blob, str):
            # a Widevine service may answer in Base64 text, and the client hands its CDM the raw bytes
            license_blob = base64.b64decode(license_blob) if drm_type == "widevine" else license_blob.encode("utf-8")
        if license_blob is not None:
            reply["license"] = base64.b64encode(license_blob).decode("ascii")
    except (TypeError, ValueError):
        if not keys:
            raise
    return web.json_response(reply)


async def session_segment_filter_handler(
    data: SegmentFilterRequest, session_id: str, request: web.Request | None = None
) -> web.Response:
    """Run the service's HLS ``OnSegmentFilter`` for one track and return the unwanted segment URIs.

    The client fetches the same media playlist again. Only the URIs leave the server; the
    filter and the data it reads stay on it.
    """
    session = await get_validated_session(session_id, request)
    require_authenticated(session)

    track_id = data.get("track_id")
    if not track_id:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: track_id")

    track = session.tracks.get(track_id)
    if not track:
        raise APIError(
            APIErrorCode.TRACK_NOT_FOUND,
            f"Track not found in session: {track_id}",
            details={"track_id": track_id, "session_id": session_id},
        )

    segment_filter = getattr(track, "OnSegmentFilter", None)
    if not callable(segment_filter) or not getattr(track, "url", None):
        return web.json_response(SegmentFilterReply(unwanted=None))

    def unwanted_segments() -> list[str]:
        import m3u8

        playlist = m3u8.loads(track.playlist_text(session.service_instance.session), uri=str(track.url))
        return [segment.absolute_uri for segment in playlist.segments if segment_filter(segment)]

    async with session.work():
        try:
            unwanted = await asyncio.to_thread(unwanted_segments)
        except (Exception, SystemExit):
            # `from None`: a debug-mode traceback would otherwise carry the service's exception chain
            log.exception(f"Error running the segment filter for track {sanitize_log(str(track_id))}")
            raise APIError(APIErrorCode.SERVICE_ERROR, "Could not run the segment filter for this track") from None

    return web.json_response(SegmentFilterReply(unwanted=unwanted))


async def session_license_handler(
    data: LicenseRequest, session_id: str, request: web.Request | None = None
) -> web.Response:
    """Do the DRM licensing in proxy or server_cdm mode.

    Proxy mode (default): forwards client CDM challenge to the service's
    license endpoint, returns raw license bytes for client-side parsing.

    Server-CDM mode (mode="server_cdm"): server uses its own CDM to make
    the challenge, get the license, and extract `KID:KEY` pairs. Supports
    batch (track_ids list) and single-track requests.
    """

    session = await get_validated_session(session_id, request)
    require_authenticated(session)

    async with session.work():
        return await asyncio.to_thread(license_response, data, session, session_id, request)


def license_response(data: LicenseRequest, session: Any, session_id: str, request: web.Request | None) -> web.Response:
    """The licence response for :func:`session_license_handler`, made on a worker thread."""
    track_id = data.get("track_id")
    track_ids = data.get("track_ids")
    challenge_b64 = data.get("challenge")
    drm_type = data.get("drm_type", "widevine")
    mode = data.get("mode", "proxy")

    licensing = session.licensing
    vault_only = licensing.vault_only
    if mode == "server_cdm" and not (
        licensing.server_vault if vault_only else request_policy(request).allows("server_cdm", session.service_tag)
    ):
        raise APIError(
            APIErrorCode.FORBIDDEN,
            "Server CDM licensing is not enabled for this API key on this service",
        )

    if mode == "server_cdm" and track_ids:
        batch = server_keys.resolve_batch(session, track_ids, drm_type, session_policy(session, request))
        response = LicenseReply(keys=batch.keys)
        if batch.clear_tracks:
            response["clear_tracks"] = batch.clear_tracks
        if batch.file_keys:
            response["file_keys"] = batch.file_keys
        if batch.vault_keys:
            response["vault_keys"] = batch.vault_keys
        if batch.drm_type:
            response["drm_type"] = batch.drm_type
        if batch.drm_types:
            response["drm_types"] = batch.drm_types
        if batch.capped_tracks:
            response["capped_tracks"] = batch.capped_tracks
        if batch.bridge_kids:
            response["bridge_kids"] = batch.bridge_kids
        if batch.failed_tracks:
            response["failed_tracks"] = batch.failed_tracks
        if batch.key_ivs:
            response["key_ivs"] = batch.key_ivs
        return web.json_response(response)

    if not track_id:
        raise APIError(APIErrorCode.INVALID_INPUT, "Missing required parameter: track_id")

    track = session.tracks.get(track_id)
    if not track:
        raise APIError(
            APIErrorCode.TRACK_NOT_FOUND,
            f"Track not found in session: {track_id}",
            details={"track_id": track_id, "session_id": session_id},
        )

    try:
        title = server_keys.find_title_for_track(track_id, session)
        service = session.service_instance

        pssh_b64 = data.get("pssh")
        if pssh_b64 or mode == "server_cdm":
            try:
                ensure_track_drm(
                    track,
                    getattr(service, "session", None),
                    bridge=service.fairplay_bridge() is not None,
                    claims=carried_keyformats(service),
                )
            except click.ClickException as e:
                raise APIError(APIErrorCode.DRM_ERROR, e.message) from None

        custom = custom_drm(track)
        cipher = server_keys.file_cipher(track)
        if cipher is not None and (mode == "server_cdm" or cipher.key is not None):
            try:
                key = server_keys.file_key(session, track, title)
            except APIError:
                raise
            except Exception as e:
                code = named_code(e, APIErrorCode.SERVICE_ERROR)
                message = redact_all(str(e)) or "Could not license the track"
                raise APIError(code, message, retryable=code in RETRYABLE) from None
            return web.json_response(LicenseReply(file_keys={track_id: str(key)}))

        if plugin_licensed(custom) and mode == "server_cdm":
            plugin_sources: dict[str, str] = {}
            keys = server_keys.plugin_keys(session, track, plugin_sources, title=title)
            return web.json_response(LicenseReply(keys=keys, vault_keys=list(plugin_sources), drm_type=custom.label))

        if mode == "server_cdm":
            # The server's config.cdm mapping decides the DRM system, as in the batch path.
            # The client only knows its own local device, which the server never uses here.
            policy = session_policy(session, request)
            candidates = server_keys.licence_candidates(session, policy, drm_type, track)
            asked_kid = server_keys.client_track_kid(data.get("kid"), track)
            asked = {asked_kid} if asked_kid else set()
            if pssh_b64 and not asked:
                with suppress(Exception):
                    asked = server_keys.pssh_kids(pssh_b64, drm_type)
            picked = server_keys.pick_server_pssh(track, candidates, asked)
            if not picked:
                raise APIError(
                    APIErrorCode.INVALID_INPUT,
                    f"No PSSH on track {track_log_label(track)} for {', '.join(candidates) or 'any CDM'}",
                )
            server_drm_type, server_pssh = picked
            if pssh_b64 and server_drm_type != drm_type:
                log.info(
                    f"Client asked for {sanitize_log(drm_type)} on track {track_log_label(track)}, "
                    f"licensing with the server's {server_drm_type} CDM"
                )
                pssh_b64 = None
            if pssh_b64:
                server_keys.require_track_pssh(track, pssh_b64, drm_type)
                if drm_type == "playready":
                    track.pr_pssh = pssh_b64
            key_sources: dict[str, str] = {}
            keys = server_keys.handle_single_server_cdm(
                service,
                title,
                track,
                pssh_b64 or server_pssh,
                server_drm_type,
                policy,
                key_sources,
                server_keys.live_licence_refusal(session, track),
                vault_only=vault_only,
                track_kid=asked_kid,
            )
            log.info(f"Server CDM resolved {len(keys)} key(s) for track {track_log_label(track)}")
            server_keys.note_served_keys(session, keys, key_sources)
            return web.json_response(LicenseReply(keys=keys, vault_keys=list(key_sources), drm_type=server_drm_type))

        if pssh_b64 and not track.drm and service.fairplay_bridge():
            raise APIError(
                APIErrorCode.DRM_ERROR,
                f"The server read no key ID of track {track_log_label(track)} for the FairPlay bridge",
            )
        if pssh_b64:
            try:
                server_keys.require_track_pssh(track, pssh_b64, drm_type)
                if drm_type == "playready":
                    track.pr_pssh = pssh_b64
            except APIError as e:
                log.debug(f"Relaying track {track_log_label(track)} without the client PSSH: {e.message}")
                pssh_b64 = None

        certificate = drm_type == "widevine" and data.get("is_certificate") is True
        certificate_request = certificate and challenge_b64 == base64.b64encode(
            HttpCdm.service_certificate_challenge
        ).decode("ascii")
        if licensing.server_device and not certificate_request:
            denied = server_keys.live_licence_refusal(session, track)
            if denied:
                raise denied
        return handle_proxy_license(
            service, title, track, challenge_b64, drm_type, certificate=certificate, pssh_b64=pssh_b64
        )

    except APIError:
        raise
    except SystemExit:
        raise APIError(APIErrorCode.SERVICE_ERROR, "Service exited during license request") from None
    except Exception as e:
        log.exception(f"Error proxying license for track {sanitize_log(track_id)}")
        debug_mode = request.app.get("debug_api", False) if request else False
        return handle_api_exception(
            e,
            context={
                "operation": "session_license",
                "session_id": session_id,
                "track_id": track_id,
                "drm_type": drm_type,
            },
            debug_mode=debug_mode,
        )


async def session_bad_key_handler(
    data: BadKeyReport, session_id: str, request: web.Request | None = None
) -> web.Response:
    """Flag a server-vault content key the client proved wrong, so the next licence reaches the CDM.

    The server never sees a segment, so the client is the only side that can test a content key.
    Only a pair this remote session served can be flagged, which keeps a client from
    poisoning the bad-key table for content keys it never received. A pair the CDM licensed is
    not flagged, because the CDM is the authority.
    """
    from uuid import UUID

    session = await get_validated_session(session_id, request)
    require_authenticated(session)

    kid = str(data.get("kid") or "").replace("-", "").lower()
    key = str(data.get("key") or "").lower()
    served_key, source = session.served_keys.get(kid, ("", ""))
    if not key or served_key.lower() != key:
        log.warning(
            f"Session {sanitize_log(session_id[:12])} reported a bad content key it was never served: "
            f"{sanitize_log(kid[:32])}"
        )
        raise APIError(APIErrorCode.INVALID_INPUT, "This session was not served that KID:KEY pair")
    if source == "cdm":
        log.warning(f"Session {sanitize_log(session_id[:12])} reported a CDM key as bad, not flagged: {kid}")
        return web.json_response({"flagged": False})

    service_name = session.service_instance.__class__.__name__
    vaults = server_keys.load_server_vaults(service_name)

    await asyncio.to_thread(vaults.flag_served, UUID(hex=kid), served_key, source)
    session.served_keys.pop(kid, None)
    server_keys.CACHED_PAIRS.discard((service_name, kid, served_key))
    log.warning(
        f"Client proved {kid}:{served_key} from vault {sanitize_log(source)} wrong, flagged in the server vaults"
    )
    return web.json_response({"flagged": True})


async def session_keys_handler(data: TrackKeys, session_id: str, request: web.Request | None = None) -> web.Response:
    """Store the content keys a client proved on a track of this remote session in the server vaults.

    The server takes a KID only when a track of the remote session names it and no local server vault holds a
    content key for it, and never a pair flagged bad or one it served, so a client can add a missing content key but
    never replace or unflag one. It answers once the local vaults hold the pairs and pushes them to the other vaults
    after, so the client never waits on a remote vault. The reply is always empty, so the client learns nothing.
    """
    session = await get_validated_session(session_id, request)
    require_authenticated(session)

    track_id, posted = data.get("track_id"), data.get("keys")
    pairs = {
        kid: key.lower()
        for raw, key in (posted.items() if isinstance(posted, dict) else ())
        if is_key_pair(kid := str(raw).replace("-", "").lower(), key)
    }
    if not pairs:
        return web.json_response({})
    service = session.service_instance

    def named_kids() -> set[str]:
        track = session.tracks.get(track_id) if isinstance(track_id, str) else None
        if track is not None:
            ensure_track_drm(
                track,
                getattr(service, "session", None),
                bridge=service.fairplay_bridge() is not None,
                claims=carried_keyformats(service),
            )
        return {kid.hex for t in list(session.tracks.values()) for drm in vaulted_drms(t) for kid in real_kids(drm)}

    def store(named: set[str]) -> tuple[Any, dict[Any, str]]:
        vaults = server_keys.load_server_vaults(service.__class__.__name__)
        new: dict[Any, str] = {}
        for kid_hex, key in pairs.items():
            if kid_hex not in named or session.served_keys.get(kid_hex, ("",))[0].lower() == key:
                continue
            kid = uuid.UUID(hex=kid_hex)
            if not vaults.is_flagged(kid, key) and not vaults.holds(kid):
                new[kid] = key
        if new and vaults.add_keys(new, local=True):
            log.info(
                f"Session {sanitize_log(session_id[:12])} sent {len(new)} client content key(s) to the server vaults"
            )
        return vaults, new

    try:
        async with session.work():
            named = await asyncio.to_thread(named_kids)
        vaults, new = await asyncio.to_thread(store, named)
        if new:
            asyncio.get_running_loop().run_in_executor(None, partial(vaults.add_keys, new, local=False))
    except (Exception, SystemExit) as e:
        log.debug(f"Session {sanitize_log(session_id[:12])} content keys not stored: {e!r}")
    return web.json_response({})


async def session_info_handler(session_id: str, request: web.Request | None = None) -> web.Response:
    """Make sure that the remote session is valid, and get the remote session info."""
    session = await get_validated_session(session_id, request, needs_channel=False)
    return web.json_response(
        SessionInfo(
            session_id=session.session_id,
            service=session.service_tag,
            valid=True,
            track_count=len(session.tracks),
            title_count=len(session.title_map),
        )
    )


async def session_delete_handler(session_id: str, request: web.Request | None = None) -> web.Response:
    """Delete a remote session, return updated cache files, and clean up server-side data.

    A create that the same API key still has in progress under the id ends with no remote session and no cache to return.
    """
    from unshackle.core.api.session_store import get_session_store

    store = get_session_store()
    ended = store.end_pending(session_id, *session_holder(request))
    if ended and store.peek(session_id) is None:
        return web.json_response(SessionClosed(status="ok"))
    session = await get_validated_session(session_id, request, needs_channel=False)

    session.end()
    cache_tag = session.cache_tag
    cache_data = (
        await asyncio.to_thread(collect_cache_files, cache_tag) if cache_tag and client_owns_login(session) else {}
    )

    await store.delete(session_id)

    response = SessionClosed(status="ok")
    if cache_data:
        response["cache"] = cache_data
    return web.json_response(response)


async def session_channel_handler(session_id: str, request: web.Request) -> web.StreamResponse:
    """Attach the caller's session channel, which carries the messages the server starts for the remote session."""
    from unshackle.core.api.session_store import get_session_store

    session = await get_validated_session(session_id, request, needs_channel=False)
    ws = web.WebSocketResponse(heartbeat=HEARTBEAT)
    await ws.prepare(request)  # a request that is not a WebSocket upgrade fails here
    await session.channel.serve(ws, session, _since(request), get_session_store().draining)
    return ws


def session_holder(request: web.Request | None) -> tuple[str, str | None, str | None]:
    """Who asks for a remote session, as ``holds`` compares it: the API key, the address and the shared-key member."""
    return caller_key(request), request.remote if request else None, shared_key_client(request)


def shared_key_client(request: web.Request | None) -> str | None:
    """The person behind a ``shared: true`` API key, from the ``X-Client-Id`` its gateway sets; None for other keys.

    Only a shared key reads the header, so a client that talks to the server directly cannot use it to pass a limit.
    A shared key with no header gives "", which no member's remote session accepts.
    """
    if request is None or not request_policy(request).shared:
        return None
    return request.headers.get("X-Client-Id", "")[:64]


async def tunnel_handler(request: web.Request) -> web.StreamResponse:
    """Open a ``--local-proxy`` tunnel, or reattach to the caller's tunnel named by ``?id=``."""
    owner = request_secret_key(request)
    client = shared_key_client(request)
    tunnel_id = request.query.get("id")
    tunnel = TUNNELS.get(tunnel_id) if tunnel_id else None
    if tunnel_id and (not tunnel or tunnel.owner != owner or tunnel.client != client):
        raise APIError(APIErrorCode.NOT_FOUND, "No open tunnel has this id.")
    if not tunnel and sum(t.owner == owner and t.client == client for t in TUNNELS.values()) >= MAX_TUNNELS:
        raise APIError(APIErrorCode.RATE_LIMITED, f"An API key can have {MAX_TUNNELS} tunnels open at once.")
    ws = web.WebSocketResponse(heartbeat=HEARTBEAT, max_msg_size=MAX_MESSAGE)
    await ws.prepare(request)  # a request that is not a WebSocket upgrade fails here, before a tunnel exists
    if not tunnel:
        tunnel = Tunnel(owner, client)
        await tunnel.start()
    await tunnel.serve(ws)
    return ws


async def tunnel_check_handler(request: web.Request) -> web.Response:
    """Look up the exit IP through the caller's tunnel ``?id=``, so the client can confirm the route before a real run."""
    import requests

    from unshackle.core.utils.ip_info import verify_proxy_exit

    proxy = tunnel_proxy(request.query.get("id", ""), request_secret_key(request))
    if not proxy:
        raise APIError(APIErrorCode.NOT_FOUND, "No open tunnel has this id.")
    with requests.Session() as session:
        session.proxies = {"all": proxy}
        session.trust_env = False
        started = time.perf_counter()
        try:
            info = await asyncio.to_thread(verify_proxy_exit, session)
        except ConnectionError as e:
            raise APIError(APIErrorCode.INVALID_PROXY, str(e), http_status=424) from e
    if not info:
        raise APIError(
            APIErrorCode.INVALID_PROXY,
            "The server could not look up an IP address through the tunnel.",
            http_status=424,
        )
    ms = round((time.perf_counter() - started) * 1000)
    return web.json_response({"ip": info.get("ip"), "country": info.get("country"), "ms": ms})
