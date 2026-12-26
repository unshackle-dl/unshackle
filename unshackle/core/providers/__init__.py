from __future__ import annotations

import functools
from collections.abc import Callable, Hashable
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

import requests

from unshackle.core.providers._base import (
    ADAPTER,
    ExternalIds,
    MetadataProvider,
    MetadataResult,
    fuzzy_match,
    log,
    result_matches,
)
from unshackle.core.providers.anilist import (
    COUNTRY_TO_LANGUAGE,
    AniListProvider,
    anilist_id_for,
    parse_anilist_ref,
    western_ids,
)
from unshackle.core.providers.imdb import IMDBProvider, title_to_result
from unshackle.core.providers.omdb import OMDBProvider
from unshackle.core.providers.simkl import SimklProvider
from unshackle.core.providers.tmdb import TMDBProvider
from unshackle.core.providers.tvdb import TVDBProvider
from unshackle.core.utilities import spoken_language

if TYPE_CHECKING:
    from unshackle.core.title_cacher import TitleCacher

P = ParamSpec("P")
R = TypeVar("R")

MAX_ANSWERS = 32
ANSWERS: dict[Hashable, Any] = {}

REGISTRY: dict[str, type[MetadataProvider]] = {
    cls.NAME: cls for cls in (AniListProvider, IMDBProvider, OMDBProvider, SimklProvider, TMDBProvider, TVDBProvider)
}

# legacy `metadata_providers` names, still accepted
ALIASES: dict[str, str] = {"imdbapi": "imdb"}

# used when `metadata_providers` is unset; anilist answers for anime only, so it costs
# nothing at the end of the order
DEFAULT_ORDER: tuple[str, ...] = ("imdb", "omdb", "simkl", "tmdb", "tvdb", "anilist")


def remember(found: Callable[[Any], bool]) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Keep the answers of a lookup in memory, by its arguments. The callers share the object and must not change it.

    An answer that ``found`` refuses, or that a failed request can have left incomplete, is not kept.
    """

    def decorate(lookup: Callable[P, R]) -> Callable[P, R]:
        @functools.wraps(lookup)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            key = (lookup, args, frozenset(kwargs.items()))
            if (kept := ANSWERS.get(key)) is not None:
                return kept
            failures = ADAPTER.failures
            answer = lookup(*args, **kwargs)
            if found(answer) and ADAPTER.failures == failures:
                if len(ANSWERS) >= MAX_ANSWERS:
                    ANSWERS.clear()
                ANSWERS[key] = answer
            return answer

        return wrapper

    return decorate


def provider_name(name: object) -> str:
    """A `metadata_providers` entry as its registry name."""
    return ALIASES.get(str(name).lower(), str(name).lower())


def provider_order(
    kind: str | None = None, anime: bool = False, prefer: str | None = None
) -> list[type[MetadataProvider]]:
    """Metadata provider classes in the order configured by `metadata_providers`.

    `metadata_providers` is either a flat list applying to both kinds, or a mapping of
    kind ("tv"/"movie") to its own list. A kind the mapping omits uses `DEFAULT_ORDER`.
    An `anime` title puts AniList first. The rest of the order stays behind it to
    fall back on. `prefer` (a service's `METADATA_PROVIDER`) moves that metadata provider
    in front of both, so an anime title asks it first and AniList second. Neither hint adds a
    metadata provider the config left out.
    """
    from unshackle.core.config import config

    configured = config.metadata_providers
    selected = (configured.get(kind) if kind else None) if isinstance(configured, dict) else configured

    names = [provider_name(n) for n in (selected or DEFAULT_ORDER)]
    if anime and AniListProvider.NAME in names:
        names = [AniListProvider.NAME, *names]
    if prefer and (wanted := provider_name(prefer)) in names:
        names = [wanted, *names]
    unknown = [n for n in names if n not in REGISTRY]
    if unknown:
        log.warning("Ignoring unknown metadata_providers entries: %s", ", ".join(unknown))
    return [REGISTRY[n] for n in dict.fromkeys(names) if n in REGISTRY]


def get_available_providers() -> list[MetadataProvider]:
    """Return instantiated metadata providers that have valid credentials."""
    return [cls() for cls in provider_order() if cls().is_available()]


def get_provider(name: str) -> MetadataProvider | None:
    """Get one specific metadata provider by name."""
    cls = REGISTRY.get(name)
    if not cls:
        return None
    p = cls()
    return p if p.is_available() else None


def search_metadata(
    title: str,
    year: int | None,
    kind: str,
    title_cacher: TitleCacher | None = None,
    cache_title_id: str | None = None,
    cache_region: str | None = None,
    cache_account_hash: str | None = None,
    anime: bool = False,
    prefer: str | None = None,
) -> MetadataResult | None:
    """Find metadata in every available metadata provider. Returns the best result."""
    from unshackle.core.config import config

    # the one gate for `disable_metadata`: every automatic lookup reaches a provider through
    # here, while a user-supplied ID goes straight to `resolve_by_ids` and stays allowed
    if config.disable_metadata:
        log.debug("Metadata lookups are disabled by config; not searching for %r", title)
        return None

    ordered = provider_order(kind, anime, prefer)

    if title_cacher and cache_title_id:
        for cls in ordered:
            p = cls()
            if not p.is_available():
                continue
            cached = title_cacher.get_cached_provider(p.NAME, cache_title_id, kind, cache_region, cache_account_hash)
            if cached:
                result = cached_to_result(cached, p.NAME, kind)
                if result and result_matches(result, title):
                    log.debug("Using cached %s data for %r", p.NAME, title)
                    return result

    for cls in ordered:
        p = cls()
        if not p.is_available():
            continue
        try:
            result = p.search(title, year, kind)
        except (requests.RequestException, ValueError, KeyError) as exc:
            log.debug("%s search failed: %s", p.NAME, exc)
            continue
        if result and result_matches(result, title):
            fill_anime_ids(result, kind)
            enrich_ids(result)
            if title_cacher and cache_title_id and result.raw:
                try:
                    cache_data = result.raw
                    if result.external_ids.tmdb_id or result.external_ids.imdb_id or result.external_ids.tvdb_id:
                        cache_data = {
                            **result.raw,
                            "_enriched_ids": external_ids_to_dict(result.external_ids),
                        }
                    title_cacher.cache_provider(
                        p.NAME, cache_title_id, cache_data, kind, cache_region, cache_account_hash
                    )
                except Exception as exc:
                    log.debug("Failed to cache %s data: %s", p.NAME, exc)
            return result

    return None


def get_title_by_id(
    tmdb_id: int,
    kind: str,
    title_cacher: TitleCacher | None = None,
    cache_title_id: str | None = None,
    cache_region: str | None = None,
    cache_account_hash: str | None = None,
) -> str | None:
    """Get title name by TMDB ID."""
    if title_cacher and cache_title_id:
        cached = title_cacher.get_cached_provider("tmdb", cache_title_id, kind, cache_region, cache_account_hash)
        if cached and cached.get("detail"):
            detail = cached["detail"]
            tmdb_title = detail.get("title") or detail.get("name")
            if tmdb_title:
                log.debug("Using cached TMDB title: %r", tmdb_title)
                return tmdb_title

    tmdb = get_provider("tmdb")
    if not tmdb:
        return None
    result = tmdb.get_by_id(tmdb_id, kind)
    if not result:
        return None

    if title_cacher and cache_title_id and result.raw:
        try:
            ext_ids = tmdb.get_external_ids(tmdb_id, kind)
            title_cacher.cache_provider(
                "tmdb",
                cache_title_id,
                {"detail": result.raw, "external_ids": external_ids_to_dict(ext_ids)},
                kind,
                cache_region,
                cache_account_hash,
            )
        except Exception as exc:
            log.debug("Failed to cache TMDB data: %s", exc)

    return result.title


def get_year_by_id(
    tmdb_id: int,
    kind: str,
    title_cacher: TitleCacher | None = None,
    cache_title_id: str | None = None,
    cache_region: str | None = None,
    cache_account_hash: str | None = None,
) -> int | None:
    """Get release year by TMDB ID."""
    if title_cacher and cache_title_id:
        cached = title_cacher.get_cached_provider("tmdb", cache_title_id, kind, cache_region, cache_account_hash)
        if cached and cached.get("detail"):
            detail = cached["detail"]
            date = detail.get("release_date") or detail.get("first_air_date")
            if date and len(date) >= 4 and date[:4].isdigit():
                year = int(date[:4])
                log.debug("Using cached TMDB year: %d", year)
                return year

    tmdb = get_provider("tmdb")
    if not tmdb:
        return None
    result = tmdb.get_by_id(tmdb_id, kind)
    if not result:
        return None

    if title_cacher and cache_title_id and result.raw:
        try:
            ext_ids = tmdb.get_external_ids(tmdb_id, kind)
            title_cacher.cache_provider(
                "tmdb",
                cache_title_id,
                {"detail": result.raw, "external_ids": external_ids_to_dict(ext_ids)},
                kind,
                cache_region,
                cache_account_hash,
            )
        except Exception as exc:
            log.debug("Failed to cache TMDB data: %s", exc)

    return result.year


@remember(found=lambda ids: bool(ids.imdb_id or ids.tvdb_id))
def fetch_external_ids(
    tmdb_id: int,
    kind: str,
    title_cacher: TitleCacher | None = None,
    cache_title_id: str | None = None,
    cache_region: str | None = None,
    cache_account_hash: str | None = None,
) -> ExternalIds:
    """Get external IDs by TMDB ID."""
    if title_cacher and cache_title_id:
        cached = title_cacher.get_cached_provider("tmdb", cache_title_id, kind, cache_region, cache_account_hash)
        if cached and cached.get("external_ids"):
            log.debug("Using cached TMDB external IDs")
            raw = cached["external_ids"]
            return ExternalIds(
                imdb_id=raw.get("imdb_id"),
                tmdb_id=tmdb_id,
                tmdb_kind=kind,
                tvdb_id=raw.get("tvdb_id"),
            )

    tmdb = get_provider("tmdb")
    if not tmdb:
        return ExternalIds()
    ext = tmdb.get_external_ids(tmdb_id, kind)

    if title_cacher and cache_title_id:
        try:
            detail = None
            result = tmdb.get_by_id(tmdb_id, kind)
            if result and result.raw:
                detail = result.raw
            if detail:
                title_cacher.cache_provider(
                    "tmdb",
                    cache_title_id,
                    {"detail": detail, "external_ids": external_ids_to_dict(ext)},
                    kind,
                    cache_region,
                    cache_account_hash,
                )
        except Exception as exc:
            log.debug("Failed to cache TMDB data: %s", exc)

    return ext


@remember(found=lambda result: bool(result and result.source))
def resolve_by_ids(
    tmdb_id: int | None = None,
    imdb_id: str | None = None,
    tvdb_id: int | None = None,
    anilist_id: int | str | None = None,
    *,
    title: str | None = None,
    year: int | None = None,
    kind: str = "movie",
    title_cacher: TitleCacher | None = None,
    cache_title_id: str | None = None,
    cache_region: str | None = None,
    cache_account_hash: str | None = None,
    anime: bool = False,
    prefer: str | None = None,
    season: int | None = None,
) -> MetadataResult | None:
    """Get metadata from user-supplied external IDs, and find the title by name only without them.

    A supplied ID is authoritative. unshackle looks it up directly through the metadata
    providers that consume its namespace, in `metadata_providers` order for `kind`, and it
    always survives into `external_ids` whatever a metadata provider answers. Without any
    supplied ID, unshackle finds the title by a fuzzy name comparison.
    """
    supplied: dict[str, int | str] = {}
    if tmdb_id is not None:
        supplied["tmdb"] = tmdb_id
    if imdb_id:
        supplied["imdb"] = imdb_id
    if tvdb_id is not None:
        supplied["tvdb"] = tvdb_id
    if anilist_id is not None:
        supplied["anilist"] = anilist_id

    if not supplied:
        if not title:
            return None
        found = search_metadata(
            title, year, kind, title_cacher, cache_title_id, cache_region, cache_account_hash, anime, prefer=prefer
        )
        if found:
            fill_anilist_id(found, kind, anime, season)
        return found

    result: MetadataResult | None = None
    for cls in provider_order(kind, anime, prefer):
        provider_id = supplied.get(cls.ID_KIND or "")
        if provider_id is None:
            continue
        p = get_provider(cls.NAME)
        if not p:
            continue
        try:
            result = p.get_by_id(provider_id, kind)
        except Exception as exc:
            log.debug("%s lookup of %s failed: %s", cls.NAME, provider_id, exc)
            continue
        if result:
            break

    if not result:
        result = MetadataResult(title=title, year=year, kind=kind)

    ids = result.external_ids
    if tmdb_id is not None:
        ids.tmdb_id = tmdb_id
        ids.tmdb_kind = kind
    if imdb_id:
        ids.imdb_id = imdb_id
    if tvdb_id is not None:
        ids.tvdb_id = tvdb_id
    if anilist_id is not None and ids.anilist_id is None:
        ref = parse_anilist_ref(anilist_id)
        if ref and ref[0] == "id":
            ids.anilist_id = ref[1]

    if ids.tmdb_id and not (ids.imdb_id and ids.tvdb_id):
        ext = fetch_external_ids(ids.tmdb_id, kind, title_cacher, cache_title_id, cache_region, cache_account_hash)
        if ext.imdb_id and not ids.imdb_id:
            ids.imdb_id = ext.imdb_id
        if ext.tvdb_id and not ids.tvdb_id:
            ids.tvdb_id = ext.tvdb_id
    fill_anime_ids(result, kind)
    enrich_ids(result)
    fill_anilist_id(result, kind, anime, season)

    return result


# trust ranking for cross-validating enrichments; `metadata_providers` filters this
# set but sets search order only, not the ranking
ENRICHMENT_AUTHORITY: tuple[str, ...] = ("tmdb", "simkl", "tvdb")


def enrichment_providers(kind: str | None = None) -> list[str]:
    """Names of the configured metadata providers that can find a title by IMDB ID, most trusted first."""
    configured = {cls.NAME for cls in provider_order(kind) if hasattr(cls, "find_by_imdb_id")}
    return [name for name in ENRICHMENT_AUTHORITY if name in configured]


def fill_anime_ids(result: MetadataResult, kind: str) -> None:
    """Fill the western IDs that an AniList match of ``kind`` lacks from the AniList ID map.

    The map is used only when every western ID the match already has agrees with it, and never
    when AniList gives the match another kind, so a mapped ID never replaces or mixes with another one.
    """
    ids = result.external_ids
    complete = ids.tmdb_id and ids.imdb_id and (ids.tvdb_id or kind == "movie")
    if not ids.anilist_id or complete or (result.kind or kind) != kind:
        return
    mapped = western_ids(ids.anilist_id, kind)
    pairs = ((ids.imdb_id, mapped.imdb_id), (ids.tmdb_id, mapped.tmdb_id), (ids.tvdb_id, mapped.tvdb_id))
    if any(have and have != got for have, got in pairs):
        return
    ids.imdb_id = ids.imdb_id or mapped.imdb_id
    ids.tmdb_id = ids.tmdb_id or mapped.tmdb_id
    ids.tmdb_kind = ids.tmdb_kind or mapped.tmdb_kind
    ids.tvdb_id = ids.tvdb_id or mapped.tvdb_id


def fill_anilist_id(result: MetadataResult, kind: str, anime: bool = False, season: int | None = None) -> None:
    """Fill the AniList ID that a TMDB or TVDB match of ``kind`` lacks from the AniList ID map.

    Only an anime lookup, or a match in Japanese, Korean or Chinese, reads the map, so a run outside them never downloads it.
    """
    ids = result.external_ids
    if ids.anilist_id or not (ids.tmdb_id or ids.tvdb_id) or (result.kind or kind) != kind:
        return
    if not anime and spoken_language(result.original_language) not in COUNTRY_TO_LANGUAGE.values():
        return
    ids.anilist_id = anilist_id_for(ids, kind, season)


def enrich_ids(result: MetadataResult) -> None:
    """Enrich a MetadataResult by cross-referencing IMDB ID with the available metadata providers.

    Queries all available metadata providers, cross-validates tmdb_id as anchor.
    If a metadata provider returns a different tmdb_id than the authoritative source,
    unshackle drops ALL of that metadata provider's data (it likely found the wrong title).
    """
    ids = result.external_ids
    if not ids.imdb_id:
        return
    if ids.tmdb_id and ids.tvdb_id:
        return  # already have everything

    kind = result.kind or "movie"

    authority = {name: i for i, name in enumerate(enrichment_providers(kind))}
    enrichments: list[tuple[str, ExternalIds]] = []
    for provider_name in authority:
        p = get_provider(provider_name)
        if not p:
            continue
        try:
            enriched = p.find_by_imdb_id(ids.imdb_id, kind)  # type: ignore[attr-defined]
        except Exception as exc:
            log.debug("Enrichment via %s failed: %s", provider_name, exc)
            continue
        if enriched:
            enrichments.append((provider_name, enriched))

    if not enrichments:
        return

    validated = validate_enrichments(enrichments, authority)

    for _provider_name, ext in validated:
        if not ids.tmdb_id and ext.tmdb_id:
            ids.tmdb_id = ext.tmdb_id
            ids.tmdb_kind = ext.tmdb_kind or kind
        if not ids.tvdb_id and ext.tvdb_id:
            ids.tvdb_id = ext.tvdb_id


def validate_enrichments(
    enrichments: list[tuple[str, ExternalIds]],
    authority: dict[str, int],
) -> list[tuple[str, ExternalIds]]:
    """Drop the metadata providers whose tmdb_id conflicts with the authoritative value.

    If metadata providers disagree on tmdb_id, the more authoritative source wins.
    unshackle discards ALL data from a metadata provider that disagrees, because a
    different tmdb_id means that metadata provider likely found a different title.
    """
    from collections import Counter

    tmdb_votes: dict[str, int] = {}
    for provider_name, ext in enrichments:
        if ext.tmdb_id is not None:
            tmdb_votes[provider_name] = ext.tmdb_id

    if len(set(tmdb_votes.values())) <= 1:
        return enrichments  # all agree or only one voted, no conflict

    value_counts = Counter(tmdb_votes.values())
    most_common_val, most_common_count = value_counts.most_common(1)[0]

    if most_common_count > 1:
        anchor_tmdb_id = most_common_val
    else:
        # No majority, so pick the most authoritative provider
        best_provider = min(
            tmdb_votes.keys(),
            key=lambda name: authority.get(name, 99),
        )
        anchor_tmdb_id = tmdb_votes[best_provider]

    validated: list[tuple[str, ExternalIds]] = []
    for provider_name, ext in enrichments:
        if ext.tmdb_id is not None and ext.tmdb_id != anchor_tmdb_id:
            log.debug(
                "Dropping %s enrichment data: tmdb_id %s conflicts with "
                "authoritative value %s (likely resolved to wrong title)",
                provider_name,
                ext.tmdb_id,
                anchor_tmdb_id,
            )
            continue
        validated.append((provider_name, ext))

    return validated


def external_ids_to_dict(ext: ExternalIds) -> dict:
    """Convert ExternalIds to a dict for caching."""
    result: dict = {}
    if ext.imdb_id:
        result["imdb_id"] = ext.imdb_id
    if ext.tmdb_id:
        result["tmdb_id"] = ext.tmdb_id
    if ext.tmdb_kind:
        result["tmdb_kind"] = ext.tmdb_kind
    if ext.tvdb_id:
        result["tvdb_id"] = ext.tvdb_id
    if ext.anilist_id:
        result["anilist_id"] = ext.anilist_id
    return result


def cached_to_result(cached: dict, provider_name: str, kind: str) -> MetadataResult | None:
    """Convert a cached metadata provider dict back to a MetadataResult."""
    if provider_name == "tmdb":
        detail = cached.get("detail", {})
        ext_raw = cached.get("external_ids", {})
        title = detail.get("title") or detail.get("name")
        date = detail.get("release_date") or detail.get("first_air_date")
        year = int(date[:4]) if date and len(date) >= 4 and date[:4].isdigit() else None
        tmdb_id = detail.get("id")
        return MetadataResult(
            title=title,
            year=year,
            kind=kind,
            external_ids=ExternalIds(
                imdb_id=ext_raw.get("imdb_id"),
                tmdb_id=tmdb_id,
                tmdb_kind=kind,
                tvdb_id=ext_raw.get("tvdb_id"),
            ),
            source="tmdb",
            raw=cached,
        )
    elif provider_name == "simkl":
        response = cached.get("response", cached)
        if response.get("type") == "episode" and "show" in response:
            info = response["show"]
        elif response.get("type") == "movie" and "movie" in response:
            info = response["movie"]
        else:
            return None
        ids = info.get("ids", {})
        tmdb_id = ids.get("tmdbtv") or ids.get("tmdb") or ids.get("moviedb")
        if tmdb_id:
            tmdb_id = int(tmdb_id)
        return MetadataResult(
            title=info.get("title"),
            year=info.get("year"),
            kind=kind,
            external_ids=ExternalIds(
                imdb_id=ids.get("imdb"),
                tmdb_id=tmdb_id,
                tmdb_kind=kind,
                tvdb_id=ids.get("tvdb"),
            ),
            source="simkl",
            raw=cached,
        )
    elif provider_name == "omdb":
        title = cached.get("Title")
        year_str = cached.get("Year")
        year = int(year_str[:4]) if year_str and len(year_str) >= 4 and year_str[:4].isdigit() else None
        enriched = cached.get("_enriched_ids", {})
        return MetadataResult(
            title=title,
            year=year,
            kind=kind,
            external_ids=ExternalIds(
                imdb_id=cached.get("imdbID"),
                tmdb_id=enriched.get("tmdb_id"),
                tmdb_kind=enriched.get("tmdb_kind"),
                tvdb_id=enriched.get("tvdb_id"),
            ),
            source="omdb",
            raw=cached,
        )
    elif provider_name == "tvdb":
        from unshackle.core.providers.tvdb import ids_from_remote, parse_int, result_names

        tvdb_id = parse_int(cached.get("tvdb_id") or cached.get("id"))
        ext = ids_from_remote(cached.get("remote_ids") or cached.get("remoteIds"), tvdb_id)
        # restore IDs that enrichment filled in beyond the raw remote_ids
        enriched = cached.get("_enriched_ids", {})
        ext.imdb_id = ext.imdb_id or enriched.get("imdb_id")
        ext.tmdb_id = ext.tmdb_id or enriched.get("tmdb_id")
        if ext.tmdb_id:
            ext.tmdb_kind = kind
        return MetadataResult(
            title=cached.get("name"),
            year=parse_int(cached.get("year")),
            kind=kind,
            external_ids=ext,
            source="tvdb",
            raw=cached,
            names=result_names(cached),
        )
    elif provider_name in ("anilist", "imdb"):
        result = AniListProvider().to_result(cached) if provider_name == "anilist" else title_to_result(cached, kind)
        if result:
            enriched = cached.get("_enriched_ids", {})
            result.external_ids.imdb_id = result.external_ids.imdb_id or enriched.get("imdb_id")
            result.external_ids.tmdb_id = enriched.get("tmdb_id")
            result.external_ids.tmdb_kind = enriched.get("tmdb_kind")
            result.external_ids.tvdb_id = enriched.get("tvdb_id")
        return result
    return None


__all__ = [
    "DEFAULT_ORDER",
    "REGISTRY",
    "ExternalIds",
    "MetadataProvider",
    "MetadataResult",
    "enrich_ids",
    "fetch_external_ids",
    "fuzzy_match",
    "get_available_providers",
    "get_provider",
    "get_title_by_id",
    "get_year_by_id",
    "provider_order",
    "resolve_by_ids",
    "result_matches",
    "search_metadata",
]
