from __future__ import annotations

import logging
import sys
from functools import partial
from typing import Any

import click
from rich.padding import Padding
from rich.rule import Rule
from rich.tree import Tree

from unshackle.core import login, process_exit
from unshackle.core.cdm.choice import service_clients
from unshackle.core.config import config
from unshackle.core.console import console
from unshackle.core.constants import context_settings
from unshackle.core.launch import LaunchKeys, launch, load_service_config
from unshackle.core.proxies.proxy import Proxy
from unshackle.core.proxies.resolve import load_proxy_providers, require_alone_local_proxy, resolve_proxy_value
from unshackle.core.service import Service
from unshackle.core.services import Services
from unshackle.core.utils.click_types import ContextData
from unshackle.core.utils.collections import ci_get


@click.command(
    short_help="Search for titles from a Service.",
    cls=Services,
    context_settings=context_settings,
)
@click.option(
    "-p", "--profile", type=str, default=None, help="Profile to use for Credentials and Cookies (if available)."
)
@click.option(
    "--proxy",
    type=str,
    default=None,
    help="Proxy URI to use. If a 2-letter country is provided, it will try get a proxy from the config.",
)
@click.option(
    "--local-proxy",
    is_flag=True,
    default=False,
    help="With --remote, the server sends its service requests out through this machine's own connection (and any VPN on it), or through a --proxy dialled from this machine.",
)
@click.option("--no-proxy", is_flag=True, default=False, help="Force disable all proxy use.")
@click.option(
    "--remote/--local",
    default=False,
    is_eager=True,
    help="Search on a remote unshackle server instead of with local service code. --local overrides a remote: true config.",
)
@click.option(
    "--server",
    type=str,
    default=None,
    is_eager=True,
    help="Name of the remote server from remote_services config (if multiple configured).",
)
@click.pass_context
def search(
    ctx: click.Context,
    no_proxy: bool,
    profile: str | None = None,
    proxy: str | None = None,
    local_proxy: bool = False,
    remote: bool = False,
    server: str | None = None,
) -> None:
    ctx.with_resource(process_exit.unwinding())
    if not ctx.invoked_subcommand:
        raise ValueError("A subcommand to invoke was not specified, the main code cannot continue.")

    log = logging.getLogger("search")

    service = Services.get_tag(ctx.invoked_subcommand)
    profile = profile

    if profile:
        log.info(f"Using profile: '{profile}'")

    with console.status("Loading Service Config...", spinner="dots"):
        service_config = load_service_config(service, local=not remote)
    if not remote:
        log.info("Service Config loaded")

    if ctx.params.get("local_proxy"):
        require_alone_local_proxy(ctx)
        proxy, no_proxy = ctx.params.get("proxy"), bool(ctx.params.get("no_proxy"))

    proxy_providers: list[Proxy] = []
    keys: LaunchKeys = {}
    if no_proxy:
        ctx.params["proxy"] = None
    else:
        with console.status("Loading Proxy Providers...", spinner="dots"):
            proxy_providers = load_proxy_providers()

        keys["proxy_arg"] = proxy
        if proxy:
            try:
                resolved = resolve_proxy_value(
                    proxy,
                    proxy_providers,
                    status=partial(console.status, spinner="dots"),
                    proxy_map=None if remote else (ci_get(config.services, service) or {}).get("proxy_map"),
                )
            except ValueError as e:
                log.error(str(e))
                sys.exit(1)
            ctx.params["proxy"] = resolved.uri
            log.info(resolved.line)
            keys["proxy_query"] = resolved.query

    cdm_clients = service_clients(config.cdm, service, config.credentials)
    launch(
        ctx,
        keys,
        ContextData(
            config=service_config, cdm=None, proxy_providers=proxy_providers, profile=profile, cdm_clients=cdm_clients
        ),
    )


@search.result_callback()
def result(service: Service, profile: str | None = None, remote: bool = False, **_: Any) -> None:
    log = logging.getLogger("search")

    service_tag = service.__class__.__name__

    if not remote and not service.ANONYMOUS_SEARCH:
        with console.status("Authenticating with Service...", spinner="dots"):
            cookies = login.get_cookie_jar(service_tag, profile)
            credential = login.get_credentials(service_tag, profile)
            service.authenticate(cookies, credential)
            if cookies or credential:
                log.info("Authenticated with Service")

    search_results = Tree("Search Results", hide_root=True)
    with console.status("Searching...", spinner="dots"):
        for result in service.search():
            result_text = f"[bold text]{result.title}[/]"
            if result.url:
                result_text = f"[link={result.url}]{result_text}[/link]"
            if result.label:
                result_text += f"  [pink]{result.label}[/]"
            if result.description:
                result_text += f"\n[text2]{result.description}[/]"
            result_text += f"\n[bright_black]id: {result.id}[/]"
            search_results.add(result_text + "\n")

    cookie_file = None if remote or service.ANONYMOUS_SEARCH else login.get_cookie_path(service_tag, profile)
    if cookie_file:
        login.save_cookies(cookie_file, service.session.cookies)

    console.print(Padding(Rule(f"[rule.text]{len(search_results.children)} Search Results"), (1, 2)))

    if search_results.children:
        console.print(Padding(search_results, (0, 5)))
    else:
        console.print(Padding("[bold text]No matches[/]", (0, 5)))
