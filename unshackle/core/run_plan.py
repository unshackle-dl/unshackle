"""The dl front door: one run plan from a dl click parse, a REST API job or a served service, and what the run gave back."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import click
from click.core import ParameterSource

from unshackle.core import plugins, providers
from unshackle.core.dl_options import DL_OPTION_API_NAMES, FORWARDED_DL_PARAMS, cast_dl_params
from unshackle.core.downloaders import default_max_workers, parse_speed_limit
from unshackle.core.providers.anilist import parse_anilist_ref
from unshackle.core.providers.tvdb import SEASON_TYPES
from unshackle.core.remote_protocol import APIErrorCode, SessionCreate
from unshackle.core.utilities import inherited_exclusions, kind_only_conflict, partition_exclusions

ID_PROVIDER_KEYS = {"tmdb": "tmdb_api_key", "tvdb": "tvdb_api_key", "omdb": "omdb_api_key"}
PLAN_API_NAMES = {**DL_OPTION_API_NAMES, "cdm_name": "cdm", "server": "remote"}
SESSION_DL_KEYS = ("range_", "vcodec", "quality", "best_available", "generate_dv")


class PlanError(click.ClickException):
    """A dl option value or combination that dl refuses, in one line."""

    error_code = APIErrorCode.INVALID_PARAMETERS


class RunStopped(SystemExit):
    """A run that a missing track or language or a failed mux stopped, with the reason dl logged."""

    def __init__(self, reason: str) -> None:
        super().__init__(1)
        self.reason = reason


@dataclass
class RunOutcome:
    """What a dl run gave back: the files it wrote, the subtitles it skipped, and a download failure it reported."""

    files: list[Path] = field(default_factory=list)
    skipped_subtitles: list[Any] = field(default_factory=list)
    error: BaseException | None = None


@dataclass(frozen=True)
class RunPlan:
    """The checked dl parameters of one run, by dl click name, with the source of each value."""

    params: dict[str, Any]
    sources: dict[str, ParameterSource]

    def context(self, cli: click.Command, service: str | None = None) -> click.Context:
        """A dl context for this plan, so dl and a service read the values and sources as on the CLI."""
        ctx = click.Context(cli)
        ctx.invoked_subcommand = service
        ctx.params = dict(self.params)
        for name, source in self.sources.items():
            ctx.set_parameter_source(name, source)
        return ctx


def validate_metadata_ids(
    tmdb_id: int | None,
    imdb_id: str | None,
    tvdb_id: int | None,
    anilist_id: int | str | None = None,
) -> None:
    """Reject ID flags that conflict, or that no configured metadata provider could ever find.

    --anilist stays outside the mutual exclusion: a western ID given with it wins over the
    IDs mapped from AniList.
    """
    if anilist_id and not parse_anilist_ref(anilist_id):
        raise PlanError("--anilist takes an AniList ID like 21, or a MyAnimeList ID like mal:21.")

    supplied = [
        (flag, value) for flag, value in (("--tmdb", tmdb_id), ("--imdb", imdb_id), ("--tvdb", tvdb_id)) if value
    ]
    if len(supplied) > 1:
        raise PlanError(f"{', '.join(flag for flag, _ in supplied)} cannot be used together; give one ID")
    if not supplied:
        return

    flag, _ = supplied[0]
    id_kind = flag.lstrip("-")
    ordered = {cls.NAME: cls for kind in ("tv", "movie") for cls in providers.provider_order(kind)}
    consumers = [cls for cls in ordered.values() if cls.ID_KIND == id_kind]
    if any(cls().is_available() for cls in consumers):
        return

    if consumers:
        keys = sorted({ID_PROVIDER_KEYS[cls.NAME] for cls in consumers if cls.NAME in ID_PROVIDER_KEYS})
        raise PlanError(f"{flag} needs the {consumers[0].NAME} provider: set {' or '.join(keys)} in your config")
    names = sorted({cls.NAME for cls in providers.REGISTRY.values() if cls.ID_KIND == id_kind})
    raise PlanError(f"{flag} needs the {' or '.join(names)} provider, which your metadata_providers config leaves out.")


def bitrate_range(value: str | None, flag: str, example: str) -> tuple[int, int] | None:
    """A ``MIN-MAX`` bitrate range as (low, high), in either order."""
    if not value:
        return None
    try:
        low, high = (int(part) for part in value.split("-"))
    except ValueError:
        raise PlanError(f"Invalid {flag}: expected MIN-MAX, such as {example}") from None
    return min(low, high), max(low, high)


def check_options(params: Mapping[str, Any]) -> None:
    """Refuse the dl option values and combinations that dl cannot run, from cast params by dl click name."""
    from unshackle.core.config import config
    from unshackle.core.tracks import Video
    from unshackle.core.tracks.selection import generated_dv_ranges

    validate_metadata_ids(params.get("tmdb_id"), params.get("imdb_id"), params.get("tvdb_id"), params.get("anilist_id"))
    tvdb_order = (params.get("tvdb_order") or config.tvdb_order or "").lower()
    if tvdb_order and tvdb_order not in SEASON_TYPES:
        raise PlanError(f"tvdb_order must be one of {', '.join(SEASON_TYPES)}, not {tvdb_order!r}")
    if params.get("enrich") and not any(params.get(k) for k in ("tmdb_id", "imdb_id", "tvdb_id", "anilist_id")):
        raise PlanError("--enrich requires --tmdb, --imdb, --tvdb, or --anilist to provide a metadata source.")
    if params.get("sample") and params.get("include_sample"):
        raise PlanError("--sample and --include-sample cannot be used together.")

    included: dict[str, list[str]] = {}
    excluded: dict[str, list[str]] = {}
    for name, flag in (
        ("lang", "-l/--lang"),
        ("v_lang", "-vl/--v-lang"),
        ("a_lang", "-al/--a-lang"),
        ("s_lang", "-sl/--s-lang"),
        ("forced_s_lang", "-fsl/--forced-s-lang"),
    ):
        included[name], excluded[name] = partition_exclusions(params.get(name))
        if any(token.lower() == "all" for token in excluded[name]):
            raise PlanError(f"{flag}: 'all' cannot be excluded")
    for flag, key, own, fallback in (
        ("--require-audio", "require_audio", "a_lang", "lang"),
        ("--require-video", "require_video", "v_lang", "lang"),
        ("--require-subs", "require_subs", "s_lang", None),
    ):
        excludes = inherited_exclusions(included[own], excluded[own], excluded[fallback] if fallback else [])
        required, own_excl = partition_exclusions(params.get(key))
        clash = own_excl + [t for t in required if any(t.lower() == e.lower() for e in excludes)]
        if clash:
            raise PlanError(f"{flag}: {clash[0]} cannot be required and excluded at the same time.")

    for only, drop in (("subs_only", "no_subs"), ("audio_only", "no_audio")):
        if params.get(only) and params.get(drop):
            raise PlanError(f"--{only.replace('_', '-')} cannot be used with --{drop.replace('_', '-')}.")
    conflict = kind_only_conflict(params)
    if conflict:
        first, second = (f"--{name.replace('_', '-')}" for name in conflict)
        raise PlanError(f"{first} cannot be used with {second}: {second} drops the tracks that {first} selects.")

    try:
        parse_speed_limit(params.get("speed_limit"))
    except ValueError as e:
        raise PlanError(str(e)) from None
    ceiling, start = params.get("max_adaptive_workers"), params.get("workers") or default_max_workers()
    if ceiling is not None and ceiling < start:
        raise PlanError(f"--max-adaptive-workers {ceiling} is below the {start} workers a track starts with.")

    for kind, example in (("v", "6000-7000"), ("a", "128-256")):
        if params.get(f"{kind}bitrate_range"):
            if params.get(f"{kind}bitrate"):
                raise PlanError(f"Cannot use both --{kind}bitrate and --{kind}bitrate-range at the same time.")
            bitrate_range(params[f"{kind}bitrate_range"], f"--{kind}bitrate-range", example)

    if params.get("select_titles") and params.get("wanted"):
        raise PlanError("--select-titles and -w/--wanted cannot be used together")

    ranges, _ = generated_dv_ranges(params.get("range_") or [], bool(params.get("generate_dv")))
    if Video.Range.HYBRID in ranges:
        from unshackle.core.binaries import DoviTool

        if not DoviTool:
            raise PlanError("Unable to run hybrid mode: dovi_tool not found")


def cast_plan(params: Mapping[str, Any], sent: Collection[str], relay: tuple[str, str] | None = None) -> RunPlan:
    """The run plan of ``params`` by API name, cast by the dl click types but not checked by :func:`check_options`.

    A value counts as typed on the command line when its API name is in ``sent``. ``plugin_drm`` names a loaded
    plugin with a dl flag, or for a ``relay`` (remote server, service tag) a plugin that the remote server lists for
    the service, as the CLI takes the flag. A failed remote list raises the relay error of ``handlers.remote_list``.
    """
    from unshackle.commands.dl import dl

    try:
        cast = cast_dl_params(dl.cli, dict(params))
    except click.BadParameter as e:
        raise PlanError(e.message) from None
    cast.update(cdm_name=params.get("cdm"), remote=bool(params.get("remote")), server=params.get("remote"))
    if (plugin_id := cast["plugin_drm"]) is not None and not plugins.flagged(plugin_id):
        shown = repr(str(plugin_id)[:64])
        if relay is None:
            raise PlanError(f"No loaded DRM plugin with a dl flag has the id {shown}")
        from unshackle.core.api.handlers import remote_list
        from unshackle.core.remote_service import find_remote_service

        flags = (find_remote_service(remote_list(relay[0], lean=True), relay[1]) or {}).get("plugin_flags")
        if not isinstance(plugin_id, str) or not isinstance(flags, dict) or plugin_id not in flags.values():
            raise PlanError(
                f"No DRM plugin with the id {shown} is loaded here or listed by remote server "
                f"{relay[0]!r} for {relay[1]!r}"
            )
    sources = {
        name: ParameterSource.COMMANDLINE if PLAN_API_NAMES.get(name, name) in sent else ParameterSource.DEFAULT
        for name in cast
    }
    return RunPlan(cast, sources)


def api_plan(params: Mapping[str, Any], client_keys: Collection[str] | None = None) -> RunPlan:
    """The checked run plan of a REST API job from its parameters, by API name.

    A value counts as typed on the command line when its API name is in ``client_keys`` (every parameter when None),
    so a service's ``dl`` config replaces only the values the client did not send. A job with ``remote`` is a relay to
    that server of its ``service``.
    """
    relay = (params["remote"], params.get("service") or "") if params.get("remote") else None
    plan = cast_plan(params, params.keys() if client_keys is None else client_keys, relay)
    check_options(plan.params)
    return plan


def session_request(params: Mapping[str, Any], service_params: dict[str, Any]) -> SessionCreate:
    """The dl part of a remote session create body from dl ``params``: the pair of :func:`served_plan`.

    ``SESSION_DL_KEYS`` go flat, as an older server reads them. An empty list in ``dl_params`` is sent as-is,
    because only an absent key falls back to the dl default. ``service_params`` goes even empty: without it the
    server reads service options from the flat keys.
    """
    body: SessionCreate = {}
    if params.get("profile"):
        body["profile"] = params["profile"]
    if params.get("no_proxy"):
        body["no_proxy"] = True
    for key in SESSION_DL_KEYS:
        if value := params.get(key):
            body[key] = True if isinstance(value, bool) else [getattr(v, "name", v) for v in value]  # type: ignore[literal-required]
    dl_params: dict[str, Any] = {}
    for key, option in FORWARDED_DL_PARAMS:
        if option.remote == "flag":
            if key in params:
                dl_params[key] = bool(params[key])
        elif params.get(key) is not None:
            value = params[key]
            dl_params[key] = (
                value
                if option.remote == "value"
                else [c.name if option.remote == "audio_codecs" else str(c) for c in value]
            )
    if dl_params:
        body["dl_params"] = dl_params
    body["service_params"] = service_params
    return body


def served_plan(
    data: Mapping[str, Any],
    proxy: str | None = None,
    profile: str | None = None,
    flat: Collection[str] = (),
    relay: tuple[str, str] | None = None,
) -> RunPlan:
    """The run plan of a served service from a request in the remote session wire form, with the server's ``proxy``.

    A flat ``SESSION_DL_KEYS`` key counts as :func:`service_options` reads it: with ``service_params``, or when in
    ``flat``. ``no_proxy`` counts by truth value, as the server's proxy gate reads it. :func:`check_options` does not
    run, because dl runs on the client. ``relay`` is as in :func:`cast_plan`.
    """
    forwarded = raw if isinstance(raw := data.get("dl_params"), dict) else {}
    params = {key: forwarded[key] for key, _ in FORWARDED_DL_PARAMS if key in forwarded}
    nested = isinstance(data.get("service_params"), dict)
    params.update(
        {DL_OPTION_API_NAMES.get(k, k): data[k] for k in SESSION_DL_KEYS if k in data and (nested or k in flat)}
    )
    if "no_proxy" in data:
        params["no_proxy"] = bool(data["no_proxy"])
    if proxy is not None:
        params["proxy"] = proxy
    if profile is not None:
        params["profile"] = profile
    plan = cast_plan(params, params.keys(), relay)
    if any(height <= 0 for height in plan.params["quality"]):
        raise PlanError(f"Invalid quality: every height must be above 0, not {data['quality']!r}")
    return plan
