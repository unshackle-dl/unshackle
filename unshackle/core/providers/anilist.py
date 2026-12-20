from __future__ import annotations

import dataclasses
import functools
import re

import requests

from unshackle.core.providers._base import ExternalIds, MetadataProvider, MetadataResult, best_ratio, log

GRAPHQL_URL = "https://graphql.anilist.co"

MEDIA_FIELDS = "id idMal title { romaji english native } format startDate { year } countryOfOrigin"

SEARCH_QUERY = (
    "query UnshackleAniListSearch($search: String) { Page(perPage: 10) "
    f"{{ media(search: $search, type: ANIME, sort: SEARCH_MATCH) {{ {MEDIA_FIELDS} }} }} }}"
)
MEDIA_QUERY = f"query UnshackleAniListMedia($id: Int) {{ Media(id: $id, type: ANIME) {{ {MEDIA_FIELDS} }} }}"
MAL_QUERY = f"query UnshackleAniListMal($idMal: Int) {{ Media(idMal: $idMal, type: ANIME) {{ {MEDIA_FIELDS} }} }}"

TITLE_LANGUAGES: tuple[str, ...] = ("english", "romaji", "native")

ID_MAP_URL = "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-mini.json"
ID_MAP_CACHE_KEY = "anilist_id_map_v2"
ID_MAP_LIFETIME = 7 * 24 * 3600
SEASON_KEYS = ("tmdb_season", "tvdb_season")

# AniList records where a title was produced, not what it is spoken in; these are the
# production countries whose anime output is reliably in the country's own language
COUNTRY_TO_LANGUAGE: dict[str, str] = {"JP": "ja", "KR": "ko", "CN": "zh", "TW": "zh", "HK": "zh"}


def parse_anilist_ref(value: int | str) -> tuple[str, int] | None:
    """Split an AniList reference into its namespace and number.

    A bare number is an AniList ID. ``mal:12345`` is a MyAnimeList ID, which AniList
    resolves natively. Returns None for anything else.
    """
    text = str(value).strip().lower()
    namespace = "id"
    if ":" in text:
        prefix, _, text = text.partition(":")
        if prefix != "mal":
            return None
        namespace = "mal"
    # isdecimal, not isdigit: superscripts pass isdigit but crash int()
    if not text.isdecimal() or len(text) > 18:
        return None
    number = int(text)
    return (namespace, number) if number > 0 else None


class AniListProvider(MetadataProvider):
    """Anime metadata provider using AniList's public GraphQL API (no API key)."""

    NAME = "anilist"
    REQUIRES_KEY = False
    ID_KIND = "anilist"

    def is_available(self) -> bool:
        return True

    def graphql(self, query: str, variables: dict) -> dict | None:
        try:
            r = self.session.post(GRAPHQL_URL, json={"query": query, "variables": variables}, timeout=30)
            body = r.json()
        except (requests.RequestException, ValueError) as exc:
            self.log.debug("AniList GraphQL request failed: %s", exc)
            return None

        if body.get("errors"):
            # a miss is a 404 with an error body, not an empty result
            self.log.debug("AniList GraphQL errors: %s", [e.get("message") for e in body["errors"]][:3])
            return None
        return body.get("data")

    def title_variant(self, titles: dict) -> str | None:
        from unshackle.core.config import config

        configured = (config.anilist_title_language or "english").lower()
        for variant in [configured, *(v for v in TITLE_LANGUAGES if v != configured)]:
            value = titles.get(variant)
            if value:
                return str(value)
        return None

    def to_result(self, node: dict) -> MetadataResult | None:
        title = self.title_variant(node.get("title") or {})
        if not title:
            return None
        return MetadataResult(
            title=title,
            year=(node.get("startDate") or {}).get("year"),
            kind="movie" if node.get("format") == "MOVIE" else "tv",
            external_ids=ExternalIds(anilist_id=node.get("id")),
            original_language=COUNTRY_TO_LANGUAGE.get(node.get("countryOfOrigin") or ""),
            source="anilist",
            raw=node,
            names=media_names(node),
        )

    def search(self, title: str, year: int | None, kind: str) -> MetadataResult | None:
        self.log.debug("Searching AniList for %r (%s, %s)", title, kind, year)

        data = self.graphql(SEARCH_QUERY, {"search": title})
        nodes = ((data or {}).get("Page") or {}).get("media") or []
        if not nodes:
            self.log.debug("AniList returned no results for %r", title)
            return None

        # soft filters with fallback: other providers search kind-scoped endpoints, here
        # one ANIME search covers both kinds, so a TV hit must not shadow a movie search
        matching = [n for n in nodes if (n.get("format") == "MOVIE") == (kind == "movie")]
        nodes = matching or nodes
        if year:
            dated = [n for n in nodes if (n.get("startDate") or {}).get("year") == year]
            nodes = dated or nodes

        best = max(nodes, key=lambda n: best_ratio(title, media_names(n)))
        result = self.to_result(best)
        if result:
            self.log.debug("AniList -> %s (ID %s)", result.title, result.external_ids.anilist_id)
        return result

    def get_by_id(self, provider_id: int | str, kind: str) -> MetadataResult | None:
        """Fetch metadata by AniList ID, or by MyAnimeList ID when given as 'mal:12345'."""
        ref = parse_anilist_ref(provider_id)
        if not ref:
            self.log.debug("Not an AniList reference: %r", provider_id)
            return None

        namespace, number = ref
        self.log.debug("Fetching AniList media %s:%d", namespace, number)
        if namespace == "mal":
            data = self.graphql(MAL_QUERY, {"idMal": number})
        else:
            data = self.graphql(MEDIA_QUERY, {"id": number})

        node = (data or {}).get("Media")
        if not node:
            return None
        return self.to_result(node)

    def get_external_ids(self, provider_id: int | str, kind: str) -> ExternalIds:
        """Return the AniList ID only; ``fill_anime_ids`` adds the western IDs from the AniList ID map."""
        ref = parse_anilist_ref(provider_id)
        if not ref:
            return ExternalIds()
        namespace, number = ref
        if namespace == "id":
            return ExternalIds(anilist_id=number)
        result = self.get_by_id(provider_id, kind)
        return result.external_ids if result else ExternalIds()


def as_id(value: object, low: int = 1) -> int | None:
    """An integer of at least ``low``, or None for anything else."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= low else None


def single(values: object) -> object:
    """The one item of a list, or None for an empty or ambiguous list."""
    return values[0] if isinstance(values, list) and len(values) == 1 else None


def reduce_map_entry(entry: dict) -> dict[str, int | str]:
    """The western IDs and season numbers that one anime-lists entry sets; a list that holds several IDs gives none."""
    tmdb = entry.get("themoviedb_id")
    tmdb = tmdb if isinstance(tmdb, dict) else {}
    season = entry.get("season")
    season = season if isinstance(season, dict) else {}
    imdb = single(entry.get("imdb_id"))
    ids: dict[str, int | str | None] = {
        "imdb": imdb if isinstance(imdb, str) and re.fullmatch(r"tt\d+", imdb) else None,
        "tmdb_tv": as_id(tmdb.get("tv")),
        "tmdb_movie": as_id(single(tmdb.get("movie"))),
        "tvdb": as_id(entry.get("tvdb_id")),
    }
    if not any(ids.values()):
        return {}
    ids |= {"tmdb_season": as_id(season.get("tmdb"), 0), "tvdb_season": as_id(season.get("tvdb"), 0)}
    return {key: value for key, value in ids.items() if value is not None}


@functools.cache
def western_id_map() -> dict[str, dict]:
    """The anime-lists map from AniList ID to western IDs, downloaded once a week; empty when it cannot load."""
    from unshackle.core.cacher import Cacher

    cache = Cacher("global", ID_MAP_CACHE_KEY)
    try:
        cache = cache.get(ID_MAP_CACHE_KEY)
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
        log.debug("Ignoring the unreadable AniList ID map cache: %s", exc)
    if cache.data and not cache.expired:
        return cache.data

    try:
        r = AniListProvider().session.get(ID_MAP_URL, timeout=30)
        r.raise_for_status()
        id_map: dict[str, dict] = {}
        for entry in r.json():
            anilist_id = as_id(entry.get("anilist_id"))
            ids = reduce_map_entry(entry)
            if anilist_id and ids:
                id_map[str(anilist_id)] = ids
    except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
        log.debug("AniList ID map download failed: %s", exc)
        return cache.data or {}
    try:
        cache.set(id_map, expiration=ID_MAP_LIFETIME)
    except OSError as exc:
        log.debug("AniList ID map not cached: %s", exc)
    return id_map


def western_ids(anilist_id: int, kind: str) -> ExternalIds:
    """The TMDB, IMDb and TVDB IDs that the ID map gives an AniList ID of ``kind`` ("movie" or "tv").

    A movie takes only a TMDB movie ID, and a series only a TMDB TV ID and the TVDB series ID.
    """
    entry = western_id_map().get(str(anilist_id)) or {}
    tmdb_id = entry.get("tmdb_movie") if kind == "movie" else entry.get("tmdb_tv")
    return ExternalIds(
        imdb_id=entry.get("imdb"),
        tmdb_id=tmdb_id,
        tmdb_kind=kind if tmdb_id else None,
        tvdb_id=None if kind == "movie" else entry.get("tvdb"),
    )


def fits(entry: dict, ids: ExternalIds, kind: str) -> bool:
    """Whether a map entry is the entry of a western match of ``kind`` whose IDs all agree with it.

    A movie entry fits only from its TMDB movie ID, and a series entry from its TMDB TV or TVDB ID.
    """
    if kind == "movie":
        keys: tuple[tuple[object, str], ...] = ((ids.tmdb_id, "tmdb_movie"),)
    elif "tmdb_movie" in entry:
        return False
    else:
        keys = ((ids.tmdb_id, "tmdb_tv"), (ids.tvdb_id, "tvdb"))
    if not any(have and entry.get(key) == have for have, key in keys):
        return False
    return not any(have and entry.get(key, have) != have for have, key in ((ids.imdb_id, "imdb"), *keys))


def season_hits(hits: dict[str, dict], ids: ExternalIds, season: int | None) -> dict[str, dict]:
    """The series entries that the TMDB or the TVDB season numbering picks for ``season`` on its own.

    An entry without a season covers every season only when no entry of the series names a season past 0,
    since anime-lists also leaves out the season of an entry in absolute numbering.
    """
    split = any(entry.get(key) for entry in hits.values() for key in SEASON_KEYS)

    def covers(entry: dict, season_key: str) -> bool:
        if season_key in entry:
            return bool(entry[season_key] == season)
        return not split and not any(key in entry for key in SEASON_KEYS)

    picks: dict[str, dict] = {}
    for have, id_key, season_key in ((ids.tmdb_id, "tmdb_tv", "tmdb_season"), (ids.tvdb_id, "tvdb", "tvdb_season")):
        fit = {
            key: entry
            for key, entry in hits.items()
            if have and entry.get(id_key) == have and covers(entry, season_key)
        }
        if len(fit) == 1:
            picks |= fit
    return picks


def anilist_id_for(ids: ExternalIds, kind: str, season: int | None = None) -> int | None:
    """The AniList ID that the ID map gives a western match of ``kind``, or None unless exactly one entry fits.

    When the TMDB and the TVDB numbering each pick an entry, they must agree. Without a ``season``, a series
    takes an ID only when the map holds one entry for it.
    """
    if ids.tmdb_kind not in (None, kind):
        ids = dataclasses.replace(ids, tmdb_id=None, tmdb_kind=None)
    hits = {key: entry for key, entry in western_id_map().items() if fits(entry, ids, kind)}
    if kind != "movie":
        hits = season_hits(hits, ids, season) if season is not None or len(hits) == 1 else {}
    return int(next(iter(hits))) if len(hits) == 1 else None


def media_names(node: dict) -> tuple[str, ...]:
    """Every title variant of an AniList media node that is set."""
    return tuple(str(n) for n in (node.get("title") or {}).values() if n)
