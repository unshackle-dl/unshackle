"""Shared proxy provider loading, lookup and resolution for dl, search, the REST API and the remote client."""

from __future__ import annotations

import ipaddress
import json
import logging
import re
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import click
import requests
from click.core import ParameterSource

from unshackle.core.proxies.proxy import Proxy
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.utils.collections import ci_get
from unshackle.core.utils.redact import mask_proxy

log = logging.getLogger("proxies")

REGION = r"[a-z]{2,4}(?:_[a-z0-9]{2,4})?(?:-[a-z0-9]+|:[a-z][a-z0-9]*)*\d*(?:@-?[a-z0-9][a-z0-9._-]*)?"
REGION_QUERY = re.compile(rf"(?:[a-z]+:)?{REGION}", re.IGNORECASE)


class Unavailable(Proxy):
    """Stands in for a proxy provider that failed to load: a bare query skips it, a query that names it fails."""

    def __init__(self, name: str, error: Exception) -> None:
        self.name = name
        # The message only: the exception's traceback would keep the failed build's frames alive.
        self.error = str(error)

    def __repr__(self) -> str:
        return f"failed to load ({self.error})"

    def get_proxy(self, query: str) -> str | None:
        return None


def find_provider(proxy_providers: list[Any], name: str, hint: str = "") -> Any:
    """
    Find a proxy provider by its class name, case-insensitive.

    Raises ValueError when no proxy provider has that name, or when it failed to load.
    *hint* follows the message when no proxy provider has that name.
    """
    for provider in proxy_providers:
        if isinstance(provider, Unavailable):
            if provider.name.lower() == name.lower():
                raise coded(
                    ValueError(f"The proxy provider {provider.name} could not load: {provider.error}"),
                    APIErrorCode.INVALID_PROXY,
                )
        elif provider.__class__.__name__.lower() == name.lower():
            return provider
    available = [x.__class__.__name__ for x in proxy_providers if not isinstance(x, Unavailable)]
    message = f"The proxy provider '{name}' was not found. Available: {available}"
    raise coded(ValueError(f"{message}. {hint}" if hint else message), APIErrorCode.INVALID_PROXY)


def load_proxy_providers(exclude: tuple[str, ...] = (), raise_errors: bool = False, quiet: bool = False) -> list[Any]:
    """
    Build the proxy providers set in config: Basic first, then config key order, Control D last.

    Each proxy provider loads on its own. One that fails is logged and kept as Unavailable, so a bare
    query skips it and a query that names it reports why. *raise_errors* raises the failure instead.
    The first query fetches a catalogue, not this function.
    *exclude* holds lowercase class names to leave out.
    """
    from unshackle.core import binaries
    from unshackle.core.config import config
    from unshackle.core.proxies import (
        Basic,
        ControlD,
        ExpressVPN,
        Gluetun,
        Hola,
        NordVPN,
        ProtonVPN,
        SurfsharkVPN,
        WindscribeVPN,
    )

    settings = config.proxy_providers
    rank = {key: i for i, key in enumerate(settings)}
    classes = [
        Basic,
        *sorted(
            (ExpressVPN, NordVPN, ProtonVPN, SurfsharkVPN, WindscribeVPN, Gluetun, Hola),
            key=lambda c: rank.get(c.__name__.lower(), len(rank)),
        ),
        ControlD,
    ]

    def build(cls: type) -> Any:
        key = cls.__name__.lower()
        if cls is Hola:
            return Hola() if binaries.HolaProxy else None
        if cls is ExpressVPN or cls is ProtonVPN:
            # These also load with no config when their default cookie file exists.
            provider = cls(**(settings.get(key) or {}))
            cookie = provider.cache_path if cls is ExpressVPN else provider.cookie_path
            return provider if settings.get(key) or cookie.is_file() else None
        return cls(**settings[key]) if settings.get(key) else None

    proxy_providers: list = []
    for cls in classes:
        name = cls.__name__
        if name.lower() in exclude:
            continue
        try:
            provider = build(cls)
            if provider is None:
                continue
        except Exception as e:
            if raise_errors:
                raise
            log.warning(f"The {name} proxy provider could not load, so a bare --proxy query skips it: {e}")
            provider = Unavailable(name, e)
        proxy_providers.append(provider)

    loaded = [type(p).__name__ for p in proxy_providers if not isinstance(p, Unavailable)]
    if loaded and not quiet:
        log.info(f"Loaded proxy providers: {', '.join(loaded)}")
    return proxy_providers


def initialize_proxy_providers(raise_errors: bool = False, quiet: bool = False) -> list[Any]:
    """
    Load the proxy providers for the REST API and the remote service client.

    Gluetun is not offered on this path, because it starts a local Docker container. *quiet* drops the
    summary line.
    """
    proxy_providers = load_proxy_providers(("gluetun",), raise_errors, quiet)
    if not quiet and not proxy_providers:
        log.warning("No proxy providers were loaded")
    return proxy_providers


CITY_HINT = "A city query needs a proxy provider prefix, for example nordvpn:us:seattle."


def split_proxy_query(proxy: str, proxy_providers: list[Any]) -> tuple[str | None, str]:
    """
    Split a proxy value into the proxy provider that its prefix names and the query for it.

    A URI, a bare query and a ``host:port`` name no proxy provider. Raises ValueError when the prefix
    is not a loaded proxy provider, so a city query without a proxy provider prefix fails here.
    """
    if re.match(r"^[a-z][a-z0-9+.-]*://", proxy, re.IGNORECASE) or not re.match(r"^[a-z]+:.+$", proxy, re.IGNORECASE):
        return None, proxy
    name, query = proxy.split(":", maxsplit=1)
    if query.isdigit():
        return None, proxy
    find_provider(proxy_providers, name, hint=CITY_HINT)
    return name, query


def pick_proxy(proxy_providers: list[Any], query: str, provider_name: str | None = None) -> tuple[Any, str]:
    """
    Get a proxy provider and its proxy URI: from the named one, or else from the first one that answers.

    A named proxy provider's error goes to the caller as a ValueError. In a bare query, a proxy provider that fails is
    logged and skipped, so a later one can still answer. Raises ValueError when no proxy provider answers.
    """
    if provider_name:
        provider = find_provider(proxy_providers, provider_name)
        try:
            uri = provider.get_proxy(query)
        except Exception as e:
            if isinstance(e, ValueError) and not isinstance(e, (json.JSONDecodeError, requests.RequestException)):
                raise
            raise coded(
                ValueError(f"The proxy provider {provider_name} failed for {query}: {e}"), APIErrorCode.INVALID_PROXY
            ) from e
        if not uri:
            raise coded(
                ValueError(f"The proxy provider {provider_name} had no proxy for {query}"), APIErrorCode.INVALID_PROXY
            )
        return provider, uri
    errors = []
    for provider in proxy_providers:
        name = provider.__class__.__name__
        try:
            uri = provider.get_proxy(query)
        except Exception as e:
            log.warning(f"The {name} proxy provider failed for {query}, so the next one is tried: {e}")
            errors.append(f"{name}: {e}")
            continue
        if uri:
            return provider, uri
    detail = f" ({'; '.join(errors)})" if errors else ""
    raise coded(ValueError(f"No proxy provider had a proxy for {query}{detail}"), APIErrorCode.INVALID_PROXY)


def describe_proxy(provider: Any, uri: str, query: str, allow_debug: bool = True) -> str:
    """
    Get the log line that names the proxy provider that answered, with the proxy credentials masked.

    Set *allow_debug* to False where the line can reach more than the operator's own terminal.
    """
    from unshackle.core.proxies.basic import Basic

    name = provider.__class__.__name__
    if hasattr(provider, "get_connection_info"):
        info = provider.get_connection_info(query)
        if info and info.get("public_ip"):
            location = ", ".join(x for x in (info.get("city"), info.get("country")) if x)
            return f"VPN Connected: {info['public_ip']} ({location})"
    elif hasattr(provider, "last_connection_display"):
        display = provider.last_connection_display()
        if display:
            return f"Using {name} Proxy {display}"
    return f"Using {name} Proxy: {mask_proxy(uri, isinstance(provider, Basic), allow_debug)}"


def require_alone_local_proxy(ctx: click.Context) -> None:
    """Check ``--local-proxy``: it needs a remote run, and takes no proxy option but a typed ``--proxy``.

    A typed ``--proxy`` becomes the tunnel's exit on this machine. A proxy option that comes from the ``dl``
    config defaults, not the command line, is cleared instead. So is a ``local_proxy`` from the config on a run
    that is not remote, such as an import.
    """
    from_config = (ParameterSource.DEFAULT, ParameterSource.DEFAULT_MAP)
    if not ctx.params.get("remote"):
        if ctx.get_parameter_source("local_proxy") in from_config:
            ctx.params["local_proxy"] = False
            return
        raise click.UsageError(
            "--local-proxy needs --remote: it sends a remote server's requests through this machine."
        )
    given = []
    for key in ("proxy", "no_proxy", "proxy_download", "no_proxy_download"):
        if not ctx.params.get(key):
            continue
        if ctx.get_parameter_source(key) in from_config:
            ctx.params[key] = False if key.startswith("no_") else None
        elif key != "proxy":
            given.append("--" + key.replace("_", "-"))
    if given:
        raise click.UsageError(f"--local-proxy does not work with {', '.join(given)}.")


def describe_explicit_proxy(uri: str) -> str:
    """The log line for a proxy URI typed in full: a proxy on this machine shows only as its port."""
    if is_loopback(uri):
        try:
            port = urlparse(uri if "//" in uri else f"//{uri}").port
        except ValueError:
            port = None
        return f"Using a local proxy on port {port}" if port else "Using a local proxy"
    return f"Using explicit Proxy: {mask_proxy(uri)}"


@dataclass(frozen=True)
class ResolvedProxy:
    """A ``--proxy`` value resolved to a proxy URI.

    *query* is the lowercase region query, or None for a proxy URI, a ``host:port`` value or a Control D resolver.
    """

    uri: str
    query: str | None
    line: str


def resolve_proxy_value(
    value: str,
    proxy_providers: list[Any],
    allow_debug: bool = True,
    status: Callable[[str], AbstractContextManager[Any]] | None = None,
    proxy_map: dict[str, str] | None = None,
) -> ResolvedProxy:
    """Resolve a ``--proxy`` value: a Control D resolver, a region query for a proxy provider, or a proxy URI.

    *proxy_map* is a service's ``proxy_map``: it swaps a region query, keyed ``provider:query`` else ``query``,
    for the query to ask instead, in any case. When no proxy provider answers the swapped query, it asks the original query.
    *status* wraps the proxy provider lookup, for a console spinner. Raises a coded ValueError.
    """
    if value.startswith("controld://"):
        from unshackle.core.proxies.controld import local_proxy

        uri = local_proxy(value)
        return ResolvedProxy(uri, None, describe_explicit_proxy(uri))
    provider_name, query = split_proxy_query(value, proxy_providers)
    if not REGION_QUERY.fullmatch(query):
        return ResolvedProxy(value, None, describe_explicit_proxy(value))
    query = query.lower()
    key = f"{provider_name}:{query}" if provider_name else query
    mapped = ci_get(proxy_map or {}, key)
    if mapped:
        log.info(f"Found service-specific proxy mapping: {key} -> {mask_proxy(mapped, allow_debug=False)}")
    asked = mapped or query
    message = (
        f"Connecting to VPN ({asked})..."
        if (provider_name or "").lower() == "gluetun"
        else f"Getting a Proxy to {asked}..."
    )
    with status(message) if status else nullcontext():
        try:
            provider, uri = pick_proxy(proxy_providers, asked, provider_name)
        except ValueError as e:
            if not mapped:
                raise
            log.warning(
                f"The mapped proxy query {mask_proxy(mapped, allow_debug=False)} failed, so {query} is used: {e}"
            )
            asked = query
            provider, uri = pick_proxy(proxy_providers, asked, provider_name)
        line = describe_proxy(provider, uri, asked, allow_debug)
    return ResolvedProxy(uri, query, line)


def resolve_proxy(proxy: str | None, proxy_providers: list[Any]) -> str | None:
    """Get the proxy URI for a ``--proxy`` value, and log the proxy provider that answered a region query."""
    if not proxy:
        return None
    resolved = resolve_proxy_value(proxy, proxy_providers, allow_debug=False)
    if resolved.query:
        log.info(resolved.line)
    return resolved.uri


def is_loopback(uri: str) -> bool:
    """Whether a proxy or server URI points at this machine."""
    parsed = urlparse(uri if "//" in uri else f"//{uri}")
    host = parsed.hostname or ""
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
