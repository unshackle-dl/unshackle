"""AniList provider: search, ID lookup, title-variant config and derived fields."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import requests

from unshackle.core.cacher import Cacher
from unshackle.core.config import config
from unshackle.core.providers import anilist
from unshackle.core.providers.anilist import AniListProvider, parse_anilist_ref

real_id_map = anilist.western_id_map

ONE_PIECE = {
    "id": 21,
    "idMal": 21,
    "title": {"romaji": "ONE PIECE", "english": "One Piece", "native": "ONE PIECE"},
    "format": "TV",
    "startDate": {"year": 1999},
    "countryOfOrigin": "JP",
}

ONE_PIECE_MOVIE = {
    "id": 459,
    "idMal": 459,
    "title": {"romaji": "ONE PIECE (Movie)", "english": "One Piece: The Movie", "native": "ONE PIECE (Movie)"},
    "format": "MOVIE",
    "startDate": {"year": 2000},
    "countryOfOrigin": "JP",
}


class FakeResponse:
    def __init__(self, body: Any) -> None:
        self._body = body

    def raise_for_status(self) -> None:
        pass

    def json(self) -> Any:
        return self._body


def _provider(monkeypatch: pytest.MonkeyPatch, body: dict) -> tuple[AniListProvider, list[dict]]:
    """An AniListProvider whose every POST answers `body`; returns the sent payloads."""
    provider = AniListProvider()
    sent: list[dict] = []

    def fake_post(url: str, json: dict | None = None, **kwargs: Any) -> FakeResponse:
        sent.append(json or {})
        return FakeResponse(body)

    monkeypatch.setattr(provider, "_session", type("S", (), {"post": staticmethod(fake_post)})())
    return provider, sent


@pytest.fixture(autouse=True)
def default_title_language(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "anilist_title_language", "english")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (21, ("id", 21)),
        ("21", ("id", 21)),
        (" 21 ", ("id", 21)),
        ("mal:21", ("mal", 21)),
        ("MAL:21", ("mal", 21)),
        ("mal:007", ("mal", 7)),
        ("tt1375666", None),
        ("anilist:21", None),
        ("mal:", None),
        ("", None),
        (0, None),
        ("0", None),
        ("mal:0", None),
        (-3, None),
        ("21.5", None),
        ("²", None),  # superscript two passes isdigit() but crashes int()
    ],
)
def test_parse_anilist_ref(value: Any, expected: tuple[str, int] | None) -> None:
    assert parse_anilist_ref(value) == expected


def test_search_returns_the_best_match(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sent = _provider(monkeypatch, {"data": {"Page": {"media": [ONE_PIECE, ONE_PIECE_MOVIE]}}})

    result = provider.search("one piece", None, "tv")

    assert result is not None
    assert result.title == "One Piece"
    assert result.year == 1999
    assert result.kind == "tv"
    assert result.original_language == "ja"
    assert result.external_ids.anilist_id == 21
    assert result.source == "anilist"
    assert sent[0]["variables"] == {"search": "one piece"}


def test_search_prefers_the_requested_year(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, _ = _provider(monkeypatch, {"data": {"Page": {"media": [ONE_PIECE, ONE_PIECE_MOVIE]}}})

    result = provider.search("one piece", 2000, "movie")

    assert result is not None
    assert result.year == 2000
    assert result.kind == "movie"
    assert result.external_ids.anilist_id == 459


def test_search_prefers_the_requested_kind_without_a_year(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, _ = _provider(monkeypatch, {"data": {"Page": {"media": [ONE_PIECE, ONE_PIECE_MOVIE]}}})

    result = provider.search("one piece", None, "movie")

    assert result is not None
    assert result.kind == "movie"
    assert result.external_ids.anilist_id == 459


def test_search_for_tv_is_not_shadowed_by_a_movie(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, _ = _provider(monkeypatch, {"data": {"Page": {"media": [ONE_PIECE_MOVIE, ONE_PIECE]}}})

    result = provider.search("one piece", None, "tv")

    assert result is not None
    assert result.kind == "tv"
    assert result.external_ids.anilist_id == 21


def test_search_falls_back_when_no_node_matches_the_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, _ = _provider(monkeypatch, {"data": {"Page": {"media": [ONE_PIECE]}}})

    result = provider.search("one piece", None, "movie")

    assert result is not None
    assert result.external_ids.anilist_id == 21


def test_search_of_a_non_anime_title_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, _ = _provider(monkeypatch, {"data": {"Page": {"media": []}}})
    assert provider.search("The Walking Dead", None, "tv") is None


def test_graphql_errors_are_a_miss_not_a_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, _ = _provider(monkeypatch, {"errors": [{"message": "Not Found."}], "data": {"Media": None}})
    assert provider.search("one piece", None, "tv") is None
    assert provider.get_by_id(21, "tv") is None


def test_get_by_id_queries_the_anilist_id(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sent = _provider(monkeypatch, {"data": {"Media": ONE_PIECE}})

    result = provider.get_by_id(21, "tv")

    assert result is not None
    assert result.title == "One Piece"
    assert sent[0]["variables"] == {"id": 21}


def test_get_by_id_resolves_a_mal_reference_natively(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sent = _provider(monkeypatch, {"data": {"Media": ONE_PIECE}})

    result = provider.get_by_id("mal:21", "tv")

    assert result is not None
    assert sent[0]["variables"] == {"idMal": 21}
    assert result.external_ids.anilist_id == 21


def test_get_by_id_rejects_a_foreign_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sent = _provider(monkeypatch, {"data": {"Media": ONE_PIECE}})
    assert provider.get_by_id("tt1375666", "tv") is None
    assert sent == []


def test_get_external_ids_needs_no_lookup_for_a_bare_id(monkeypatch: pytest.MonkeyPatch) -> None:
    provider, sent = _provider(monkeypatch, {"data": {"Media": ONE_PIECE}})

    assert provider.get_external_ids(21, "tv").anilist_id == 21
    assert sent == []
    assert provider.get_external_ids("mal:21", "tv").anilist_id == 21
    assert sent[0]["variables"] == {"idMal": 21}


@pytest.mark.parametrize(
    ("configured", "expected"),
    [("english", "One Piece"), ("romaji", "ONE PIECE"), ("native", "ONE PIECE"), ("klingon", "One Piece")],
)
def test_title_language_config(monkeypatch: pytest.MonkeyPatch, configured: str, expected: str) -> None:
    monkeypatch.setattr(config, "anilist_title_language", configured)
    provider, _ = _provider(monkeypatch, {"data": {"Media": ONE_PIECE}})

    result = provider.get_by_id(21, "tv")

    assert result is not None
    assert result.title == expected


def test_title_language_falls_back_when_the_variant_is_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    node = {**ONE_PIECE, "title": {"romaji": "Koisuru ONE PIECE", "english": None, "native": "恋するワンピース"}}
    provider, _ = _provider(monkeypatch, {"data": {"Media": node}})

    result = provider.get_by_id(21, "tv")

    assert result is not None
    assert result.title == "Koisuru ONE PIECE"


def test_a_title_with_no_variant_at_all_is_a_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    node = {**ONE_PIECE, "title": {"romaji": None, "english": None, "native": None}}
    provider, _ = _provider(monkeypatch, {"data": {"Media": node}})
    assert provider.get_by_id(21, "tv") is None


@pytest.mark.parametrize(
    ("country", "language"),
    [("JP", "ja"), ("KR", "ko"), ("CN", "zh"), ("TW", "zh"), ("US", None), (None, None)],
)
def test_country_of_origin_maps_to_a_language(
    monkeypatch: pytest.MonkeyPatch, country: str | None, language: str | None
) -> None:
    provider, _ = _provider(monkeypatch, {"data": {"Media": {**ONE_PIECE, "countryOfOrigin": country}}})

    result = provider.get_by_id(21, "tv")

    assert result is not None
    assert result.original_language == language


@pytest.mark.parametrize(
    ("format_", "kind"), [("MOVIE", "movie"), ("TV", "tv"), ("ONA", "tv"), ("SPECIAL", "tv"), (None, "tv")]
)
def test_format_maps_to_kind(monkeypatch: pytest.MonkeyPatch, format_: str | None, kind: str) -> None:
    provider, _ = _provider(monkeypatch, {"data": {"Media": {**ONE_PIECE, "format": format_}}})

    result = provider.get_by_id(21, "tv")

    assert result is not None
    assert result.kind == kind


def test_the_provider_needs_no_api_key() -> None:
    assert AniListProvider().is_available() is True
    assert AniListProvider.REQUIRES_KEY is False
    assert AniListProvider.ID_KIND == "anilist"


def test_a_cached_node_rebuilds_with_the_read_time_title_language(monkeypatch: pytest.MonkeyPatch) -> None:
    """The raw node is cached; which title variant it yields follows the config at read time."""
    from unshackle.core.providers import cached_to_result

    node = {**ONE_PIECE, "title": {"romaji": "WAN PIISU", "english": "One Piece", "native": "ワンピース"}}

    monkeypatch.setattr(config, "anilist_title_language", "native")
    result = cached_to_result(node, "anilist", "tv")

    assert result is not None
    assert result.title == "ワンピース"
    assert result.year == 1999
    assert result.kind == "tv"
    assert result.external_ids.anilist_id == 21
    assert result.original_language == "ja"


def test_a_cached_node_keeps_the_ids_enrichment_filled() -> None:
    from unshackle.core.providers import cached_to_result

    enriched = {"imdb_id": "tt0388629", "tmdb_id": 37854, "tmdb_kind": "tv", "tvdb_id": 81797, "anilist_id": 21}
    result = cached_to_result({**ONE_PIECE, "_enriched_ids": enriched}, "anilist", "tv")

    assert result is not None
    assert result.external_ids == anilist.ExternalIds("tt0388629", 37854, "tv", 81797, 21)


MAP_ENTRIES: list[Any] = [
    {"anilist_id": 21, "imdb_id": ["tt0388629"], "themoviedb_id": {"tv": 37854}, "tvdb_id": 81797},
    {"anilist_id": 199, "imdb_id": ["tt0245429"], "themoviedb_id": {"movie": [129]}},
    {"anilist_id": 3269, "imdb_id": ["tt1164545"], "themoviedb_id": {"tv": 8864}, "tvdb_id": 79099},
    {"anilist_id": 500, "imdb_id": ["tt1", "tt2"], "themoviedb_id": {"movie": [1, 2]}},
    {"anilist_id": 600, "tvdb_id": "81797", "themoviedb_id": [37854], "imdb_id": ["tt12x"]},
    {"mal_id": 7, "tvdb_id": 1},
]


@pytest.fixture
def id_map(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[list[str]]:
    """The real ID map loader with its cache in tmp_path and its download stubbed; returns the fetched URLs."""
    fetched: list[str] = []
    monkeypatch.setattr(config.directories, "cache", tmp_path)
    monkeypatch.setattr(
        requests.Session, "get", lambda self, url, **kwargs: fetched.append(url) or FakeResponse(MAP_ENTRIES)
    )
    monkeypatch.setattr(anilist, "western_id_map", real_id_map)
    real_id_map.cache_clear()
    yield fetched
    real_id_map.cache_clear()


def test_the_id_map_keeps_only_unambiguous_western_ids(id_map: list[str]) -> None:
    assert anilist.western_id_map() == {
        "21": {"imdb": "tt0388629", "tmdb_tv": 37854, "tvdb": 81797},
        "199": {"imdb": "tt0245429", "tmdb_movie": 129},
        "3269": {"imdb": "tt1164545", "tmdb_tv": 8864, "tvdb": 79099},
    }


def test_the_id_map_downloads_once_and_then_reads_the_cache(id_map: list[str]) -> None:
    first = anilist.western_id_map()
    real_id_map.cache_clear()

    assert anilist.western_id_map() == first
    assert id_map == [anilist.ID_MAP_URL]


def test_a_failed_download_gives_an_empty_map(monkeypatch: pytest.MonkeyPatch, id_map: list[str]) -> None:
    def down(self: requests.Session, url: str, **kwargs: Any) -> FakeResponse:
        raise requests.ConnectionError("down")

    monkeypatch.setattr(requests.Session, "get", down)

    assert anilist.western_id_map() == {}


def test_an_expired_map_still_answers_when_the_download_fails(
    monkeypatch: pytest.MonkeyPatch, id_map: list[str]
) -> None:
    stale = {"21": {"imdb": "tt0388629", "tmdb_tv": 37854, "tvdb": 81797}}
    Cacher("global", anilist.ID_MAP_CACHE_KEY).set(stale, expiration=datetime.now() - timedelta(days=1))
    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kwargs: FakeResponse("not a list"))

    assert anilist.western_id_map() == stale


def test_a_damaged_map_cache_is_downloaded_again(id_map: list[str]) -> None:
    path = Cacher("global", anilist.ID_MAP_CACHE_KEY).path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")

    assert "21" in anilist.western_id_map()
    assert id_map == [anilist.ID_MAP_URL]


@pytest.mark.parametrize(
    ("anilist_id", "kind", "expected"),
    [
        (21, "tv", anilist.ExternalIds("tt0388629", 37854, "tv", 81797)),
        (199, "movie", anilist.ExternalIds("tt0245429", 129, "movie")),
        (199, "tv", anilist.ExternalIds("tt0245429")),
        (3269, "movie", anilist.ExternalIds("tt1164545")),
        (500, "movie", anilist.ExternalIds()),
        (999, "tv", anilist.ExternalIds()),
    ],
)
def test_western_ids_never_cross_the_kind(
    id_map: list[str], anilist_id: int, kind: str, expected: anilist.ExternalIds
) -> None:
    assert anilist.western_ids(anilist_id, kind) == expected


def test_a_map_entry_keeps_its_season_numbers() -> None:
    entry = {"themoviedb_id": {"tv": 1429}, "tvdb_id": 267440, "season": {"tvdb": 0, "tmdb": 2}}

    assert anilist.reduce_map_entry(entry) == {"tmdb_tv": 1429, "tvdb": 267440, "tmdb_season": 2, "tvdb_season": 0}
    assert anilist.reduce_map_entry({"season": {"tvdb": 1}}) == {}


REVERSE_MAP = {
    "21": {"imdb": "tt0388629", "tmdb_tv": 37854, "tvdb": 81797},
    "459": {"tmdb_movie": 19576, "tvdb": 81797, "tvdb_season": 0},
    "460": {"tmdb_movie": 23446, "tvdb": 81797},
    "527": {"tmdb_tv": 60572},
    "1564": {"tmdb_tv": 60572, "tmdb_season": 6},
    "700": {"tmdb_tv": 7, "tvdb": 8, "tmdb_season": 1, "tvdb_season": 1},
    "701": {"tmdb_tv": 7, "tvdb": 8, "tmdb_season": 1, "tvdb_season": 2},
    "900": {"tmdb_tv": 9, "tvdb": 10, "tmdb_season": 2, "tvdb_season": 1},
    "901": {"tmdb_tv": 9, "tvdb": 10, "tmdb_season": 1, "tvdb_season": 2},
    "16498": {"tmdb_tv": 1429, "tvdb": 267440, "tmdb_season": 1, "tvdb_season": 1},
    "20958": {"tmdb_tv": 1429, "tvdb": 267440, "tmdb_season": 2, "tvdb_season": 2},
    "99147": {"tmdb_tv": 1429, "tvdb": 267440, "tmdb_season": 3, "tvdb_season": 3},
    "104578": {"tmdb_tv": 1429, "tvdb": 267440, "tmdb_season": 3, "tvdb_season": 3},
    "199": {"imdb": "tt0245429", "tmdb_movie": 129},
}


@pytest.mark.parametrize(
    ("ids", "kind", "season", "expected"),
    [
        (anilist.ExternalIds(tmdb_id=37854), "tv", None, 21),
        (anilist.ExternalIds(tvdb_id=81797), "tv", 1, 21),
        (anilist.ExternalIds(tmdb_id=1429, tvdb_id=267440), "tv", 2, 20958),
        (anilist.ExternalIds(tmdb_id=1429), "tv", None, None),
        (anilist.ExternalIds(tmdb_id=1429), "tv", 3, None),
        (anilist.ExternalIds(tmdb_id=1429), "tv", 5, None),
        (anilist.ExternalIds(tmdb_id=37854, tvdb_id=1), "tv", None, None),
        (anilist.ExternalIds(imdb_id="tt9", tmdb_id=37854), "tv", None, None),
        (anilist.ExternalIds(tmdb_id=129), "movie", None, 199),
        (anilist.ExternalIds(tmdb_id=37854), "movie", None, None),
        (anilist.ExternalIds(tmdb_id=129), "tv", None, None),
        (anilist.ExternalIds(tvdb_id=81797), "movie", None, None),
        (anilist.ExternalIds(tvdb_id=81797), "tv", None, 21),
        (anilist.ExternalIds(tmdb_id=19576), "movie", None, 459),
        (anilist.ExternalIds(tmdb_id=60572), "tv", None, None),
        (anilist.ExternalIds(tmdb_id=60572), "tv", 6, 1564),
        (anilist.ExternalIds(tmdb_id=60572), "tv", 3, None),
        (anilist.ExternalIds(tmdb_id=7, tvdb_id=8), "tv", 1, 700),
        (anilist.ExternalIds(tmdb_id=7, tvdb_id=8), "tv", 2, 701),
        (anilist.ExternalIds(tmdb_id=7), "tv", 1, None),
        (anilist.ExternalIds(tmdb_id=9, tvdb_id=10), "tv", 1, None),
        (anilist.ExternalIds(tmdb_id=9), "tv", 1, 901),
    ],
    ids=[
        "series-entry",
        "movie-entries-on-the-same-tvdb-drop-out",
        "season-picks-one",
        "several-seasons-without-a-season",
        "two-entries-for-one-season",
        "no-entry-for-the-season",
        "tvdb-disagrees",
        "imdb-disagrees",
        "movie",
        "tv-id-for-a-movie",
        "movie-id-for-a-series",
        "tvdb-id-for-a-movie",
        "movie-entries-without-a-season-drop-out",
        "movie-entry-with-a-season",
        "whole-series-entry-beside-season-entries",
        "season-entry-beside-a-whole-series-entry",
        "whole-series-entry-of-a-split-series",
        "tvdb-numbering-picks-season-1",
        "tvdb-numbering-picks-season-2",
        "tmdb-numbering-alone-is-ambiguous",
        "tmdb-and-tvdb-numbering-disagree",
        "tmdb-numbering-picks",
    ],
)
def test_a_western_match_takes_the_one_anilist_entry_that_fits(
    monkeypatch: pytest.MonkeyPatch, ids: anilist.ExternalIds, kind: str, season: int | None, expected: int | None
) -> None:
    monkeypatch.setattr(anilist, "western_id_map", lambda: REVERSE_MAP)

    assert anilist.anilist_id_for(ids, kind, season) == expected
