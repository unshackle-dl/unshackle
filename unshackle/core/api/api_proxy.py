"""The proxy of an API request, decided in one place from the caller's grant and the values the request sends."""

import logging
import re
import socket
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from unshackle.core.api.errors import APIError
from unshackle.core.api.sanitize import sanitize_log
from unshackle.core.proxies.controld import uri_resolver
from unshackle.core.proxies.resolve import REGION_QUERY, initialize_proxy_providers, is_loopback, resolve_proxy
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.services import Services
from unshackle.core.tunnel import is_ip_literal, is_public_ip, tunnel_proxy
from unshackle.core.utils.redact import redact_text

log = logging.getLogger("api")

PROXY_URI = re.compile(r"^(https?://|socks)")
MAX_PROXY_LENGTH = 2048
Resolver = Callable[[str], Iterable[str]]


def system_resolver(host: str) -> set[str]:
    """The addresses that the system resolver gives for ``host``; raises socket.gaierror when it gives none."""
    return {str(info[4][0]) for info in socket.getaddrinfo(host, None)}


@dataclass(frozen=True)
class ProxyGrant:
    """What the caller's API key may do with a proxy on one service.

    ``server_proxy`` spends the server's proxy providers, ``local_proxy`` allows a URI on the server's own network,
    and ``owner`` is the API key a tunnel must have.
    """

    server_proxy: bool = False
    local_proxy: bool = False
    owner: str | None = None

    def stamps(self) -> dict[str, bool]:
        """The job keys that carry the grant from admission to the worker, which a later config reload cannot widen."""
        return {"server_proxy": self.server_proxy, "local_proxy": self.local_proxy}


class ProxyDecision(NamedTuple):
    """The proxy URI a request runs with, or None, and the proxy providers its service gets."""

    proxy: str | None
    providers: list


def check_text(name: str, value: Any) -> None:
    """INVALID_INPUT when the parameter ``name`` has a value that is no text or is over the length limit."""
    if value is not None and not (isinstance(value, str) and len(value) <= MAX_PROXY_LENGTH):
        raise APIError(APIErrorCode.INVALID_INPUT, f"{name} must be a string of at most {MAX_PROXY_LENGTH} characters.")


def host_refusal(proxy: str, resolver: Resolver = system_resolver) -> str | None:
    """Why an http(s) or socks proxy URI may reach the server's own machine or network, or None when it cannot.

    The host must be a plain DNS name or an IP literal: an HTTP client that follows the WHATWG URL standard
    reads a backslash or a percent-escape in the authority differently from ``urlsplit``.
    """
    if not PROXY_URI.match(proxy):
        return None
    try:
        host = urlsplit(proxy).hostname or ""
    except ValueError:
        host = ""
    literal = is_ip_literal(host)
    if "\\" in proxy or not (literal or re.fullmatch(r"[a-z0-9._-]+", host)):
        return "Proxy URI has no plain host name or IP address"
    if literal or is_loopback(proxy):
        addresses: Iterable[str] = {host}
    else:
        try:
            addresses = set(resolver(host))
        except (socket.gaierror, UnicodeError):
            return f"Proxy host {sanitize_log(host)} does not resolve"
        # shortcut: the HTTP client resolves the name again when it connects, so a name whose answer changes after
        # this check still reaches a local address; pin the checked IP into http and socks URIs (an https proxy needs
        # its name for TLS) when a client that controls its own DNS is in scope.
    if not all(is_public_ip(address) for address in addresses):
        return f"Proxy host {sanitize_log(host)} is not a public address"
    return None


def decide(
    grant: ProxyGrant,
    service: str,
    proxy: Any = None,
    client_region: Any = None,
    no_proxy: bool = False,
    resolver: Resolver = system_resolver,
    server_account: Callable[[], bool] = lambda: False,
    start_forwarder: bool = True,
) -> ProxyDecision:
    """The proxy and the proxy providers for a request, or the APIError of the first refusal.

    ``server_account`` tells whether the service runs on a server account; it is asked only for a proxy URI.
    Without ``start_forwarder``, a ``controld://`` proxy is checked and kept as it is, for a worker to start.

    Without ``server_proxy`` the proxy-provider list stays empty, so the server refuses a country code, and a client
    in another region must send a full proxy URI or ``no_proxy``. The list reaches ``ContextData.proxy_providers``,
    so the same grant also governs the geofence auto-proxy in ``Service.__init__``. ``client_region`` is what the client
    reports: an identifier, not a security boundary. No region, or an unknown one on either side, never refuses.
    """
    check_text("proxy", proxy)
    check_text("client_region", client_region)
    resolved = proxy
    if proxy and (PROXY_URI.match(proxy) or proxy.startswith(("controld://", "tunnel:"))) and server_account():
        raise APIError(
            APIErrorCode.FORBIDDEN,
            "A server-account service takes a country code or no proxy, not a proxy URI",
            details={"service": service},
        )

    if proxy and not no_proxy and not grant.local_proxy:
        refusal = host_refusal(proxy, resolver)
        if refusal:
            raise APIError(APIErrorCode.INVALID_PROXY, refusal, details={"service": service})

    if proxy and proxy.startswith("tunnel:") and not no_proxy:
        resolved = tunnel_proxy(proxy.removeprefix("tunnel:"), grant.owner)
        if not resolved:
            raise APIError(
                APIErrorCode.INVALID_PROXY,
                "The tunnel for this proxy is not open. Run the command again.",
                details={"service": service},
            )

    providers: list = initialize_proxy_providers(quiet=True) if grant.server_proxy and not no_proxy else []

    if resolved and not no_proxy:
        is_controld = resolved.startswith("controld://")
        unstarted = is_controld and not start_forwarder
        try:
            if unstarted:
                uri_resolver(resolved)
            else:
                resolved = resolve_proxy(resolved, providers)
        except ValueError as e:
            if grant.server_proxy or is_controld:
                raise APIError(
                    APIErrorCode.INVALID_PROXY,
                    f"Proxy error: {redact_text(str(e))}",
                    details={"proxy": redact_text(proxy), "service": service},
                ) from e
            raise APIError(
                APIErrorCode.INVALID_PROXY,
                "This server does not resolve country codes into proxies, pass a full proxy URI",
                details={"service": service},
            ) from None
        if not unstarted and not PROXY_URI.match(resolved or ""):
            raise APIError(
                APIErrorCode.INVALID_PROXY,
                "Proxy URI has no http, https or socks scheme",
                details={"service": service},
            )

    if not resolved and not no_proxy and client_region and (providers or not grant.server_proxy):
        resolved = region_proxy(grant, service, client_region, providers)

    return ProxyDecision(resolved, providers)


def region_proxy(grant: ProxyGrant, service: str, client_region: str, providers: list) -> str | None:
    """The auto-proxy for a client in ``client_region`` that sends no proxy, after the geoblock and region checks."""
    try:
        from unshackle.core.utils.ip_info import get_ip_info

        server_ip_info = get_ip_info(None, cached=True)
        server_region = server_ip_info.get("country", "").lower() if server_ip_info else None
    except Exception as e:
        log.debug(f"Server region lookup failed: {e!r}")
        server_region = None

    geoblock: Any = ()
    with suppress(KeyError):  # a relayed tag need not be installed on this server
        geoblock = getattr(Services.load(service), "GEOBLOCK", ()) or ()
    if client_region.lower() in {x.lower() for x in geoblock}:
        raise APIError(
            APIErrorCode.GEOFENCE,
            f"Service is not available in your region ({client_region.upper()})",
            details={"service": service},
        )

    in_client_region = bool(server_region) and server_region == client_region.lower()
    if not grant.server_proxy:
        if server_region and not in_client_region:
            raise APIError(
                APIErrorCode.INVALID_PROXY,
                "This server is in a different region from yours, pass --proxy or --no-proxy",
                details={"service": service},
            )
    elif in_client_region:
        log.info(f"Server already in client region '{sanitize_log(client_region)}', no proxy needed")
    elif REGION_QUERY.fullmatch(client_region):
        try:
            proxy = resolve_proxy(client_region, providers)
            log.info(f"Using server proxy for client region '{sanitize_log(client_region)}'")
            return proxy
        except ValueError:
            log.debug(f"No server proxy available for client region '{sanitize_log(client_region)}'")
    return None


def admit(
    grant: ProxyGrant,
    service: str,
    params: dict[str, Any],
    resolver: Resolver = system_resolver,
    server_account: Callable[[], bool] = lambda: False,
) -> None:
    """Refuse the proxy values of a download job that ``grant`` does not allow.

    A tunnel belongs to one --remote client run, so a job refuses it. Without ``server_proxy`` the proxy and the
    download proxy get the checks of :func:`decide`; with it, dl resolves them when the job runs.
    """
    proxy, download = params.get("proxy"), params.get("proxy_download")
    check_text("proxy", proxy)
    check_text("proxy_download", download)
    if any((value or "").startswith("tunnel:") for value in (proxy, download)):
        raise APIError(
            APIErrorCode.INVALID_PROXY,
            "A download job cannot use a tunnel: proxy, because a tunnel belongs to one --remote client run.",
        )
    if grant.server_proxy:
        return
    no_proxy = params.get("no_proxy", False)
    decide(
        grant,
        service,
        proxy,
        params.get("client_region"),
        no_proxy,
        resolver,
        server_account,
        start_forwarder=False,
    )
    if download:
        decide(grant, service, download, None, no_proxy, resolver, server_account, start_forwarder=False)


def recheck(service: str, params: dict[str, Any], resolver: Resolver = system_resolver) -> None:
    """INVALID_PROXY when the proxy of a queued job now reaches the server's own network.

    DNS can change between admission and start, so a job runs the host check again when it starts, under the
    ``local_proxy`` stamp of its admission.
    """
    if params.get("no_proxy") or params.get("local_proxy"):
        return
    for key in ("proxy", "proxy_download"):
        value = params.get(key)
        if isinstance(value, str) and (refusal := host_refusal(value, resolver)):
            raise APIError(APIErrorCode.INVALID_PROXY, refusal, details={"service": service})


def job_providers(params: dict[str, Any]) -> list:
    """The proxy providers a job's dl gets: the server's list only under the ``server_proxy`` stamp."""
    return initialize_proxy_providers(quiet=True) if params.get("server_proxy") is True else []


def geofence_proxy(grant: ProxyGrant, data: dict[str, Any], info: dict) -> dict[str, Any]:
    """``{"proxy": region}`` for a geofenced remote service the request sends no proxy for; else {}.

    The relay's counterpart of a local service's geofence auto-proxy, under the same ``server_proxy`` grant. It checks
    ``proxy`` and ``client_region`` first, because the relay then keys its pool of remote sessions by both.
    """
    for key in ("proxy", "client_region"):
        check_text(key, data.get(key))
    if data.get("proxy") or data.get("no_proxy") or not grant.server_proxy:
        return {}
    blocked = {str(r).lower() for r in info.get("geoblock") or []}
    fence = [str(r).lower() for r in info.get("geofence") or [] if r and str(r).lower() not in blocked]
    return {"proxy": fence[0]} if fence else {}
