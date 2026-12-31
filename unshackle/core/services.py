from __future__ import annotations

import inspect
import logging
import os
import platform
import re
import sys
import threading
import time
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
from typing import Any, cast

import click
from click.core import ParameterSource
from rich.text import Text

from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.constants import DEFAULT_SAMPLE, HELP_OPTIONS
from unshackle.core.service import Service
from unshackle.core.service_repo import DirtyServiceRepo, head, is_repo_spec, refresh_repo, resolve_service_repo
from unshackle.core.utilities import import_module_by_path
from unshackle.core.utils.collections import ci_get
from unshackle.core.utils.redact import redact_path

log = logging.getLogger("services")

DIRTY_REPOS: list[str] = []
SHADOWED: list[str] = []
SLOW_CHECK_SECONDS = 0.0001


def service_paths(service_dir: Path) -> list[Path]:
    """Every ``TAG/__init__.py`` in a directory, in directory order; none when the directory cannot be read.

    Checks that take ``SLOW_CHECK_SECONDS`` each, after a small allowance, continue on threads: on a network or
    WSL mount each one is a round trip, while on a local disk a pool costs more than the checks.
    """
    try:
        paths = [os.path.join(service_dir, name, "__init__.py") for name in os.listdir(service_dir)]
    except OSError:
        return []
    found: list[bool] = []
    start = time.perf_counter()
    while len(found) < len(paths) and time.perf_counter() - start < (len(found) + 20) * SLOW_CHECK_SECONDS:
        found.append(os.path.lexists(paths[len(found)]))
    with ThreadPoolExecutor(8) as pool:
        found.extend(pool.map(os.path.lexists, paths[len(found) :]))
    return [Path(path) for path, exists in zip(paths, found, strict=True) if exists]


def discover_services() -> tuple[list[Path], list[str]]:
    """Resolve the configured service dirs and find every ``TAG/__init__.py``.

    Priority IS list order: the first source to define a tag is the source, and discovery
    shadows a later source (local or repo) with the same tag. List local last to make it a
    fallback.
    Returns the sorted service paths and the human-readable shadow lines.
    """
    raw = config.directories.services
    if not isinstance(raw, list):
        raw = [raw]
    service_dirs: list[Path] = []
    for entry in raw:
        if isinstance(entry, str) and is_repo_spec(entry):
            try:
                resolved = resolve_service_repo(entry, force=config.services_repo_force)
            except DirtyServiceRepo as e:
                # local edits in the clone - record it and let check_load_errors() exit cleanly
                if (dirty := redact_path(str(e.path))) not in DIRTY_REPOS:
                    DIRTY_REPOS.append(dirty)
                resolved = None
            if resolved:
                service_dirs.append(resolved)
        else:
            service_dirs.append(Path(entry))

    seen: dict[str, Path] = {}
    shadowed: list[str] = []
    for service_dir in service_dirs:
        for path in service_paths(service_dir):
            tag = path.parent.stem
            if tag in seen:
                shadowed.append(
                    f"{tag}: using {redact_path(str(seen[tag]))}, ignoring duplicate {redact_path(str(path))}"
                )
            else:
                seen[tag] = path
    return sorted(seen.values(), key=lambda x: x.parent.stem), shadowed


SERVICES, SHADOWED = discover_services()


def compiled_import_hint(missing: str, path: Path) -> str:
    """Say why a compiled service submodule did not import.

    Python loads a compiled service only from a file named for the exact interpreter
    and platform that runs it, so name the build the service does not ship.
    """
    stem = missing.rsplit(".", 1)[-1]
    present = [f.name for f in path.parent.glob(f"{stem}.*") if f.suffix in (".so", ".pyd")]
    if not present or any(f"{stem}{suffix}" in present for suffix in EXTENSION_SUFFIXES):
        return ""
    return (
        f" - this service ships no build for Python {platform.python_version()}"
        f" on {platform.system()}, which needs {stem}{EXTENSION_SUFFIXES[0]}"
    )


def load_service(path: Path) -> type[Service]:
    """Load one Service module, returning its tag-named class.

    Raises a concise, single-line error naming the Service and the real cause so
    a broken Service never surfaces as a raw traceback pointing at the loader.
    """
    tag = path.parent.stem
    try:
        module = import_module_by_path(path)
    except (Exception, SystemExit) as e:
        hint = compiled_import_hint(e.name, path) if isinstance(e, ModuleNotFoundError) and e.name else ""
        raise RuntimeError(f"{tag}: failed to import - {type(e).__name__}: {e}{hint} ({path.name})") from e
    try:
        return getattr(module, tag)
    except AttributeError as e:
        raise RuntimeError(
            f"{tag}: no class named '{tag}' found in {path.name} - the class name must match the directory name"
        ) from e


def register_service_binaries(modules: dict[str, type[Service]]) -> None:
    """Register custom binary dependencies declared by services via get_binaries()."""

    for tag, service_cls in modules.items():
        get_binaries_fn = getattr(service_cls, "get_binaries", None)
        if callable(get_binaries_fn):
            try:
                for dep in get_binaries_fn():
                    name = dep.get("name")
                    if not name:
                        continue
                    candidates = dep.get("candidates") or (name.lower(),)
                    desc = dep.get("desc", f"{tag} dependency")
                    binaries.register(name, *candidates, desc=desc)
            except Exception as e:
                log.warning(f"Failed to register custom binaries for service {tag}: {e}")


MODULES: dict[str, type[Service]] = {}
LOAD_ERRORS: list[str] = []
ALIASES: dict[str, tuple[str, ...]] = {}

PENDING: set[str] = set()
PENDING_SINCE: dict[str, float] = {}
LOADED_COMMITS: dict[str, str] = {}
RELOAD_LOCK = threading.RLock()


def ensure_loaded(tag: str) -> type[Service] | None:
    """Import one discovered service on first use; None when the tag is unknown or its import failed.

    Startup imports no service: a command that runs one service pays only for that one.
    A failed import is kept in ``LOAD_ERRORS`` and is not tried again until a reload.
    """
    service = MODULES.get(tag)
    if service is not None or tag in failed_tags(LOAD_ERRORS):
        return service
    with RELOAD_LOCK:
        if tag in MODULES or tag in failed_tags(LOAD_ERRORS):
            return MODULES.get(tag)
        path = next((path for path in SERVICES if path.parent.stem == tag), None)
        if path is None:
            return None
        try:
            service = load_service(path)
        except Exception as e:
            LOAD_ERRORS.append(str(e))
            return None
        MODULES[tag] = service
        ALIASES[tag] = getattr(service, "ALIASES", ())
        register_service_binaries({tag: service})
        return service


def load_all() -> None:
    """Import every discovered service, for the callers that need all of them (help, serve, env)."""
    for tag in Services.get_tags():
        ensure_loaded(tag)


def record_loaded_commits(tags: Iterable[str] | None = None) -> None:
    """Stamp the repo HEAD each tag was imported from, so a staged update is visibly different.

    ``refresh_and_reload`` pulls before it defers a reload, so the working tree already holds
    the new commit while the import is still the old one; without this the two are the same
    hash and the staged state cannot be told apart.
    """
    wanted = set(tags) if tags is not None else None
    by_dir: dict[Path, str | None] = {}
    for path in SERVICES:
        tag = path.parent.stem
        if wanted is not None and tag not in wanted:
            continue
        source = path.parent.parent
        if source not in by_dir:
            by_dir[source] = head(source) if (source / ".git").exists() else None
        commit = by_dir[source]
        if commit:
            LOADED_COMMITS[tag] = commit
        else:
            LOADED_COMMITS.pop(tag, None)


def service_source_dir(tag: str) -> Path | None:
    """The directory a tag was discovered in: its repo clone, or a local services dir."""
    for path in SERVICES:
        if path.parent.stem == tag:
            return path.parent.parent
    return None


def reload_services(tags: Iterable[str]) -> list[str]:
    """Re-import the given service tags after a repo refresh; returns load errors.

    Mutates every module global in place so importers that bound ``SERVICES``,
    ``MODULES`` or ``ALIASES`` by name see the swap. Drops a tag that discovery no
    longer finds instead of reloading it.
    """
    wanted = set(tags)
    if not wanted:
        return []
    with RELOAD_LOCK:
        for tag in wanted:
            for name in [n for n in sys.modules if n == tag or n.startswith(f"{tag}.")]:
                del sys.modules[name]
            LOAD_ERRORS[:] = [err for err in LOAD_ERRORS if not err.startswith(f"{tag}: ")]

        paths, shadowed = discover_services()
        SERVICES[:] = paths
        SHADOWED[:] = shadowed

        errors: list[str] = []
        imported: list[str] = []
        found = {path.parent.stem: path for path in paths}
        for tag in wanted:
            if tag not in found:
                MODULES.pop(tag, None)
                ALIASES.pop(tag, None)
                continue
            try:
                MODULES[tag] = load_service(found[tag])
                ALIASES[tag] = getattr(MODULES[tag], "ALIASES", ())
                imported.append(tag)
            except Exception as e:
                errors.append(str(e))
        LOAD_ERRORS.extend(errors)
        register_service_binaries(MODULES)
        PENDING.difference_update(wanted)
        for tag in wanted:
            PENDING_SINCE.pop(tag, None)
        # Only the tags that imported: a failed re-import keeps the old module running, so
        # stamping it with the new HEAD would name code that is not running.
        record_loaded_commits(imported)
        return errors


def repo_specs() -> list[str]:
    """The git repo specs configured under ``directories.services``."""
    raw = config.directories.services
    entries: list[Any] = raw if isinstance(raw, list) else [raw]
    return [e for e in entries if isinstance(e, str) and is_repo_spec(e)]


def refresh_and_reload(busy: set[str] | None = None) -> list[dict[str, Any]]:
    """Force-sync every configured service repo and re-import the services that changed.

    Tags in ``busy`` (services with a download job that has not finished) go to ``PENDING``
    instead and appear as ``deferred``; ``apply_pending`` swaps them in later.
    Blocking (git subprocess): callers wrap it in ``asyncio.to_thread``.
    """
    busy = busy or set()
    repos: list[dict[str, Any]] = []
    for spec in repo_specs():
        dest, changes = refresh_repo(spec)
        tags = {line[1:] for line in changes if line[:1] in "+~-!"}
        if dest and "cloned (new)" in changes:
            tags.update(p.parent.stem for p in service_paths(dest))
        deferred = sorted(tags & busy)
        PENDING.update(deferred)
        now = time.time()
        for tag in deferred:
            PENDING_SINCE.setdefault(tag, now)
        errors = reload_services(tags - busy)
        repos.append(
            {
                "spec": spec,
                "updated": dest is not None,
                "changes": list(changes),
                "deferred": deferred,
                "load_errors": errors,
            }
        )
    return repos


def failed_tags(errors: Iterable[str]) -> set[str]:
    """The tags named by a list of load errors, which are all formatted ``TAG: reason``."""
    return {err.split(":", 1)[0] for err in errors if ":" in err}


def staged_max_age() -> float:
    """Seconds a staged tag may wait for its jobs and sessions before it swaps in anyway; 0 waits forever."""
    return float((config.serve or {}).get("services_staged_max_age", 0) or 0)


def apply_pending(busy: set[str] | None = None) -> list[str]:
    """Reload every staged tag whose service is no longer busy; returns the tags now running.

    A tag staged for longer than ``serve.services_staged_max_age`` reloads even while busy:
    its live sessions keep the old class objects they already hold, and a popular tag would
    otherwise never see a quiet moment. A tag whose re-import failed is not counted as
    running: the old module keeps serving, so calling it applied would tell the dashboard
    that code is live when it is not.
    """
    max_age = staged_max_age()
    now = time.time()
    overdue = {tag for tag, since in PENDING_SINCE.items() if max_age and now - since >= max_age}
    ready = sorted((PENDING - (busy or set())) | (PENDING & overdue))
    if not ready:
        return []
    errors = reload_services(ready)
    for err in errors:
        log.error("Service reload failed: %s", err)
    failed = failed_tags(errors)
    return [tag for tag in ready if tag not in failed]


SUMMARY_LOGGED = False


def log_load_issues() -> None:
    """Log every service load problem without raising - for long-running hosts like serve.

    The loader skips broken services (the rest keep working), so the admin needs the log
    line the CLI would otherwise render as an error box.
    """
    log.info(f"Loaded {len(MODULES)} services" + (f" ({len(SHADOWED)} duplicate(s) ignored)" if SHADOWED else ""))
    for shadow in SHADOWED:
        log.debug("%s", shadow)
    for path in DIRTY_REPOS:
        log.warning(f"Service repo has local changes, not refreshed: {path}")
    for err in LOAD_ERRORS:
        log.error(f"Service skipped: {err}")


def check_load_errors(tag: str | None = None) -> None:
    """Log a one-line load summary (once) and raise a single clean error on failures.

    unshackle calls this when it needs the services (listing/resolving), so Click
    renders the message once, without a traceback and without cascading through every
    command that imports this module. This function summarises the duplicate services
    (a tag that an earlier, higher-priority source also gives, and which unshackle
    ignores). The full list - naming the path used and the duplicate ignored - is
    debug-only. With *tag*, only that service's load error counts, and the summary names
    only a duplicate of that tag.
    """
    if DIRTY_REPOS:
        joined = "\n".join(f"  - {p}" for p in DIRTY_REPOS)
        raise click.ClickException("Service repo has local changes, not refreshing:\n" + joined)
    errors = [err for err in LOAD_ERRORS if tag is None or err.startswith(f"{tag}: ")]
    if errors:
        joined = "\n".join(f"  - {err}" for err in errors)
        raise click.ClickException(f"Failed to load {len(errors)} service(s):\n{joined}")
    global SUMMARY_LOGGED
    if SUMMARY_LOGGED:
        return
    SUMMARY_LOGGED = True
    shadows = SHADOWED if tag is None else [shadow for shadow in SHADOWED if shadow.startswith(f"{tag}: ")]
    if tag is None:
        log.info(f"Loaded {len(MODULES)} services" + (f" ({len(SHADOWED)} duplicate(s) ignored)" if SHADOWED else ""))
    elif shadows:
        log.info(f"{tag}: {len(shadows)} duplicate(s) ignored")
    for shadow in shadows:
        log.debug("%s", shadow)


ROUTING_PARAMS = ("remote", "server", "local_proxy")


def help_run() -> bool:
    """Whether this run shows help, so that only it fetches or renders the help texts."""
    return any(arg in HELP_OPTIONS for arg in sys.argv[1:])


def config_help(tag: str, command: click.Command) -> Text | None:
    """The ``dl:`` block of unshackle.yaml that gives each option of a service command a default, or None.

    The config key is the parameter name, which the ``dl`` default_map matches. The block takes the styles of
    the options panel from the help theme in force.
    """
    import rich_click.rich_click as styles

    from unshackle.core.wire import enum_name

    key, value, sep = styles.STYLE_OPTION, styles.STYLE_METAVAR, styles.STYLE_METAVAR_SEPARATOR
    block = Text.assemble(("unshackle.yaml", styles.STYLE_OPTIONS_PANEL_TITLE_STYLE), ":\n  ", ("dl", key), ":\n    ")
    block.append(tag, key).append(":")
    empty = len(block)
    for param in command.params:
        # Not isinstance: the rich-click patch makes click.Option a subclass that service options are not.
        if param.param_type_name != "option" or getattr(param, "hidden", False) or not param.name:
            continue
        if isinstance(param.type, click.types.BoolParamType):
            values = ["true", "false"]
        elif isinstance(param.type, click.Choice):
            values = [enum_name(c) for c in param.type.choices]
        else:
            values = [f"<{param.type.name}>"]
        block.append("\n      ").append(param.name, key).append(": ")
        if param.multiple:
            block.append("[", sep)
        for i, v in enumerate(values):
            block.append("|" if i else "", sep).append(v, value)
        if param.multiple:
            block.append("]", sep)
    return block if len(block) > empty else None


class Services(click.Group):
    """Lazy-loaded command group of project services."""

    def format_help(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        """Name the commands panel ``Services``, because this group's commands are services."""
        config = getattr(formatter, "config", None)
        if config is not None:
            config.commands_panel_title = "Services"
        super().format_help(ctx, formatter)

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        """Preprocess ``--slow`` and ``--sample`` so each can take an optional range value before Click parses."""
        defaults = {"--slow": "60-120", "--sample": "{}-{}".format(*DEFAULT_SAMPLE)}
        processed = []
        i = 0
        while i < len(args):
            if args[i] in defaults:
                if i + 1 < len(args) and re.match(r"^\d+-\d+$", args[i + 1]):
                    processed.append(f"{args[i]}={args[i + 1]}")
                    i += 2
                else:
                    processed.append(f"{args[i]}={defaults[args[i]]}")
                    i += 1
            else:
                processed.append(args[i])
                i += 1
        return super().parse_args(ctx, processed)

    def list_commands(self, ctx: click.Context) -> list[str]:
        """Returns a list of all available Services as command names for Click.

        In remote mode, fetches the service list from the remote server
        so the user sees exactly what's available remotely.
        """
        remote = ctx.params.get("remote") or (ctx.parent and ctx.parent.params.get("remote"))
        if remote:
            remote_services = Services.fetch_remote_services(ctx.params.get("server"))
            if remote_services is not None:
                return [s["tag"] for s in remote_services]
            tags = Services.get_tags()
            for svc_cfg in config.remote_services.values():
                for remote_tag in (svc_cfg.get("services") or {}).keys():
                    if remote_tag not in tags:
                        tags.append(remote_tag)
            return tags
        load_all()
        check_load_errors()
        return Services.get_tags()

    def get_command(self, ctx: click.Context, name: str) -> click.Command:
        """Load the Service and return the Click CLI method."""
        tag = Services.get_tag(name)

        if Services.is_import(ctx):
            return Services.make_import_command(tag, ctx)

        routing = Services.routing(ctx, tag)
        remote = routing.get("remote") or (ctx.parent and ctx.parent.params.get("remote"))
        if remote:
            return Services.with_config_help(ctx, name, Services.make_remote_command(name, routing.get("server")))

        ensure_loaded(tag)
        check_load_errors(tag)
        try:
            service = Services.load(tag)
        except KeyError as e:
            available_services = self.list_commands(ctx)
            if not available_services:
                raise click.ClickException(
                    f"There are no Services added yet, therefore the '{name}' Service could not be found."
                ) from None
            raise click.ClickException(f"{e}, available: {', '.join(available_services)}") from e

        if hasattr(service, "cli"):
            cli = service.cli
            cli.name = tag
            doc = service.__doc__
            if doc and doc.strip() and cli.help in (None, "", doc):
                cli.help = Services.docstring_help(doc)
            return Services.with_config_help(ctx, name, cli)

        raise click.ClickException(f"Service '{tag}' has no 'cli' method configured.")

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        """Resolve the service, then store its routing in ``ctx.params`` for the callback.

        ``get_command`` has already computed it, but help and shell completion call ``get_command`` on its own,
        so only this path may store it.
        """
        cmd_name, cmd, rest = super().resolve_command(ctx, args)
        if cmd_name:
            ctx.params.update(Services.routing(ctx, Services.get_tag(cmd_name)))
        return cmd_name, cmd, rest

    @staticmethod
    def with_config_help(ctx: click.Context, name: str, cli: click.Command) -> click.Command:
        """End the help of a ``dl`` help run with the service's config block; a service's own epilog wins.

        The block takes the name as typed, because the ``dl`` default_map looks the service up by it.
        ``search`` shares this group but has no dl config, and other runs skip the work.
        """
        if ctx.info_name == "dl" and not cli.epilog and help_run() and (block := config_help(name, cli)):
            # rich-click joins the lines of a plain-string epilog; a Text keeps them.
            cli.epilog = cast(str, block)
        return cli

    @staticmethod
    def is_import(ctx: click.Context) -> bool:
        return bool(ctx.params.get("import_file") or (ctx.parent and ctx.parent.params.get("import_file")))

    @staticmethod
    def routing(ctx: click.Context, tag: str) -> dict[str, Any]:
        """The ``ROUTING_PARAMS`` values for one service: CLI/env, then ``services.<TAG>.dl``, then defaults.

        Built from the parameter sources, never read back from ``ctx.params``: help and shell completion resolve
        every service on one context, so a value stored for one service must not route the next one.
        A config value keeps its default source, which tells ``require_alone_local_proxy`` it was not typed.
        An import never routes: it turns off ``remote`` and ``server`` and leaves ``local_proxy`` to
        ``require_alone_local_proxy``.
        """
        if Services.is_import(ctx):
            return {"remote": False, "server": None}
        service_dl = (ci_get(config.services, tag) or {}).get("dl") or {}
        routing: dict[str, Any] = {}
        for param in ctx.command.params:
            name = param.name
            if name not in ROUTING_PARAMS or name not in ctx.params:
                continue
            if ctx.get_parameter_source(name) not in (ParameterSource.DEFAULT, ParameterSource.DEFAULT_MAP):
                routing[name] = ctx.params[name]
                continue
            value = service_dl.get(name)
            try:
                routing[name] = param.type_cast_value(ctx, param.get_default(ctx) if value is None else value)
            except click.BadParameter as e:
                raise click.ClickException(f"services.{tag}.dl.{name}: {e.format_message()}") from e
        return routing

    @staticmethod
    def docstring_help(doc: str) -> str:
        """Format a service docstring for Click help, one \\b per paragraph so Click keeps the layout.

        The first paragraph stays unprefixed: it is the summary line, and a \\b there
        renders as a stray blank line and empties click's derived short help.
        """
        doc = inspect.cleandoc(doc)
        if "\b" in doc:
            return doc
        first, *rest = doc.split("\n\n")
        return "\n\n".join([first] + [f"\b\n{p}" for p in rest])

    @staticmethod
    def fetch_remote_services(server_name: str | None) -> list[dict] | None:
        """Fetch the service list from the remote server (cached); None when it is unreachable.

        The help texts come only for a run that shows help, as nothing else reads them.
        """
        from unshackle.core.remote_service import remote_service_list, resolve_server

        resolve_server(server_name)  # a bad --server raises its ClickException, not "unreachable"
        return remote_service_list(server_name, lean=not help_run())

    @staticmethod
    def remote_entry(server_name: str | None, name: str) -> dict:
        """The catalogue entry of service ``name`` on the remote server; empty when the list fails or lacks it."""
        from unshackle.core.remote_service import find_remote_service

        try:
            services = Services.fetch_remote_services(server_name) or []
        except click.ClickException:
            return {}
        return find_remote_service(services, name) or {}

    @staticmethod
    def make_remote_command(name: str, server_name: str | None) -> click.Command:
        """Make a Click command for a remote service, with the options the remote server gives."""
        # A failed fetch (None) means the remote server was unreachable, not that the name is
        # invalid - fall through to a bare stub so `-h` keeps working offline.
        services = Services.fetch_remote_services(server_name)
        if services is None:
            svc_info = None
            tag = Services.get_tag(name)
        else:
            # Resolve against the remote server's tags and aliases, not the local tables: the
            # two drift apart as soon as either side's services change. Tags win over aliases,
            # as in local get_tag.
            from unshackle.core.remote_service import find_remote_service

            svc_info = find_remote_service(services, name)
            if svc_info is None:
                if services:
                    available = ", ".join(sorted(svc["tag"] for svc in services))
                    raise click.ClickException(
                        f"The remote server does not offer a service named '{name}', available: {available}"
                    )
                raise click.ClickException("The remote server offers no services to your API key.")
            tag = svc_info["tag"]
        short_help = svc_info.get("url") if svc_info else None
        help_text = svc_info.get("help") if svc_info else None
        if help_text:
            help_text = Services.docstring_help(help_text)
        cli_params = svc_info.get("cli_params") if svc_info else None

        title_arg = next(
            (p for p in cli_params or [] if p.get("kind") == "argument" and p.get("name") == "title"), None
        )

        @click.command(name=tag, short_help=short_help, help=help_text)
        @click.argument("title", type=str, required=bool(title_arg.get("required", True)) if title_arg else True)
        @click.pass_context
        def remote_cli(ctx: click.Context, title: str, **kwargs: object) -> object:
            from unshackle.core.remote_service import make_remote_service

            return make_remote_service(ctx, server_name, tag, title, {"service_params": kwargs})

        if cli_params:
            for param in cli_params:
                if param.get("kind") == "option":
                    opts = param.get("opts", [f"--{param['name']}"])
                    opts = [*opts, *(f" /{s}" for s in param.get("secondary_opts") or [])]
                    kwargs: dict = {}
                    if param.get("is_flag"):
                        kwargs["is_flag"] = True
                        kwargs["default"] = param.get("default", False)
                    else:
                        kwargs["default"] = param.get("default")
                        choices = param.get("choices")
                        kwargs["type"] = click.Choice(choices, case_sensitive=False) if choices else str
                        if param.get("multiple"):
                            kwargs["multiple"] = True
                    if param.get("help"):
                        kwargs["help"] = param["help"]
                    remote_cli = click.option(param["name"], *opts, **kwargs)(remote_cli)

        return remote_cli

    @staticmethod
    def make_import_command(tag: str, ctx: click.Context) -> click.Command:
        """Make a synthetic command that yields an ImportService from an export JSON.

        Mirrors how unshackle wires remote services, so dl.py's result() runs unchanged.
        """

        @click.command(name=tag, short_help="Reconstruct a download from an export JSON.")
        @click.argument("title", type=str, required=False, default="")
        @click.pass_context
        def import_cli(ctx: click.Context, title: str, **kwargs: object) -> object:
            from unshackle.core.import_service import ImportService

            import_file = ctx.params.get("import_file") or (
                ctx.parent.params.get("import_file") if ctx.parent else None
            )
            return ImportService(ctx, tag, title, import_file)

        return import_cli

    @staticmethod
    def get_tags() -> list[str]:
        """Returns a list of service tags from all available Services."""
        return [x.parent.stem for x in SERVICES]

    @staticmethod
    def get_path(name: str) -> Path:
        """Get the directory path of a command."""
        tag = Services.get_tag(name)

        for service in SERVICES:
            if service.parent.stem == tag:
                return service.parent
        raise KeyError(f"There is no Service added by the Tag '{name}'")

    @staticmethod
    def get_tag(value: str) -> str:
        """
        Get the Service Tag (the name of the service's directory, not one of its aliases) by an Alias.
        Input value can be of any case-sensitivity, and so can the alias it matches.
        A real tag always wins over an alias: services do declare aliases that collide with another service's tag.
        This method returns the original input value if it does not match a service tag.
        """
        value_lower = value.lower()
        tags = [path.parent.stem for path in SERVICES]

        for tag in tags:
            if value_lower == tag.lower():
                return tag

        for tag in tags:
            if tag not in ALIASES:
                ensure_loaded(tag)
            if any(value_lower == alias.lower() for alias in ALIASES.get(tag, ())):
                return tag

        return value

    @staticmethod
    def load(tag: str) -> type[Service]:
        """Load a Service module by Service tag."""
        module = ensure_loaded(tag)
        if module:
            return module

        raise KeyError(f"There is no Service added by the Tag '{tag}'")

    @staticmethod
    def get_vault_tag(name: str) -> str:
        """Find the key-vault namespace tag for a service.

        Returns the service's VAULT_TAG override when set, otherwise its own tag.
        Falls back to the resolved tag for non-local services (remote/import).
        """
        tag = Services.get_tag(name)
        try:
            service = Services.load(tag)
        except KeyError:
            return tag
        return getattr(service, "VAULT_TAG", None) or tag


__all__ = ("Services",)
