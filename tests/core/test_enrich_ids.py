"""Filling the missing IDs of a metadata result from the other providers, and reading a cached provider answer back."""

from __future__ import annotations

from typing import Any

import pytest

from unshackle.core import providers
from unshackle.core.config import config
from unshackle.core.providers import ExternalIds, MetadataResult, cached_to_result, enrich_ids

pytestmark = pytest.mark.unit

IMDB_ID = "tt0000001"


class Provider:
    def __init__(self, answer: ExternalIds | Exception, kind: str) -> None:
        self.answer = answer
        self.kind = kind

    def find_by_imdb_id(self, imdb_id: str, kind: str) -> ExternalIds:
        assert (imdb_id, kind) == (IMDB_ID, self.kind)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def ids(tmdb_id: int | None = None, tvdb_id: int | None = None, tmdb_kind: str | None = None) -> ExternalIds:
    return ExternalIds(imdb_id=IMDB_ID, tmdb_id=tmdb_id, tmdb_kind=tmdb_kind, tvdb_id=tvdb_id)


def enriched(
    monkeypatch: pytest.MonkeyPatch, have: ExternalIds, answers: dict[str, Any], kind: str | None = "tv"
) -> ExternalIds:
    """Enrich a result that has the IDs ``have``; a provider with no answer is not available."""
    monkeypatch.setattr(config, "metadata_providers", [])
    monkeypatch.setattr(
        providers, "get_provider", lambda name: Provider(answers[name], kind or "movie") if name in answers else None
    )
    result = MetadataResult(title="EXAMPLE", kind=kind, external_ids=have)
    enrich_ids(result)
    return result.external_ids


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        pytest.param({"tmdb": ids(1, 10), "simkl": ids(2), "tvdb": ids(2, 20)}, (2, 20), id="majority"),
        pytest.param({"tmdb": ids(1), "simkl": ids(2, 20), "tvdb": ids(3, 30)}, (1, None), id="no-majority"),
        pytest.param({"tmdb": ids(1), "simkl": ids(2, 20), "tvdb": ids(None, 30)}, (1, 30), id="no-vote"),
        pytest.param({"tmdb": ids(1, 10), "simkl": ids(1, 11)}, (1, 10), id="agreement"),
        pytest.param({"tmdb": ValueError("down"), "tvdb": ids(3, 30)}, (3, 30), id="one-fails"),
    ],
)
def test_providers_that_disagree_on_the_tmdb_id_lose_all_their_ids(
    monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any], expected: tuple[int | None, int | None]
) -> None:
    """The TMDB ID of the majority wins; with no majority, that of the most trusted provider."""
    found = enriched(monkeypatch, ids(), answers)
    assert (found.tmdb_id, found.tvdb_id) == expected


@pytest.mark.parametrize(
    ("have", "answer", "expected"),
    [
        pytest.param(ids(None, 50), ids(1, 10, "movie"), ids(1, 50, "movie"), id="tmdb-missing"),
        pytest.param(ids(5, None, "tv"), ids(5, 10, "movie"), ids(5, 10, "tv"), id="tvdb-missing"),
        pytest.param(ids(), ids(1), ids(1, None, "tv"), id="kind-of-the-title"),
    ],
)
def test_only_the_missing_ids_are_filled(
    monkeypatch: pytest.MonkeyPatch, have: ExternalIds, answer: ExternalIds, expected: ExternalIds
) -> None:
    assert enriched(monkeypatch, have, {"tmdb": answer}) == expected


def test_a_result_of_no_kind_is_looked_up_as_a_movie(monkeypatch: pytest.MonkeyPatch) -> None:
    assert enriched(monkeypatch, ids(), {"tmdb": ids(1)}, kind=None) == ids(1, None, "movie")


@pytest.mark.parametrize("have", [ids(5, 50), ExternalIds(tmdb_id=5)], ids=["complete", "no-imdb-id"])
def test_no_provider_is_asked_when_there_is_nothing_to_look_up(
    monkeypatch: pytest.MonkeyPatch, have: ExternalIds
) -> None:
    monkeypatch.setattr(providers, "get_provider", lambda name: pytest.fail(f"{name} was asked"))
    enrich_ids(MetadataResult(title="EXAMPLE", kind="tv", external_ids=have))


@pytest.mark.parametrize(
    ("provider", "kind", "cached", "year", "expected"),
    [
        pytest.param(
            "tmdb",
            "movie",
            {
                "detail": {"id": 1, "title": "EXAMPLE", "release_date": "2020-02-03"},
                "external_ids": {"imdb_id": IMDB_ID, "tvdb_id": 10},
            },
            2020,
            ids(1, 10, "movie"),
            id="tmdb-movie",
        ),
        pytest.param(
            "tmdb",
            "tv",
            {"detail": {"id": 1, "name": "EXAMPLE", "first_air_date": ""}, "external_ids": {"imdb_id": IMDB_ID}},
            None,
            ids(1, None, "tv"),
            id="tmdb-show-without-a-date",
        ),
        pytest.param(
            "simkl",
            "tv",
            {
                "type": "episode",
                "show": {"title": "EXAMPLE", "year": 2020, "ids": {"imdb": IMDB_ID, "tmdbtv": "1", "tvdb": 10}},
            },
            2020,
            ids(1, 10, "tv"),
            id="simkl-show",
        ),
        pytest.param(
            "simkl",
            "movie",
            {"type": "movie", "movie": {"title": "EXAMPLE", "year": 2020, "ids": {"imdb": IMDB_ID, "tmdb": "1"}}},
            2020,
            ids(1, None, "movie"),
            id="simkl-movie",
        ),
        pytest.param(
            "omdb",
            "tv",
            {
                "Title": "EXAMPLE",
                "Year": "2020–2023",
                "imdbID": IMDB_ID,
                "_enriched_ids": {"tmdb_id": 1, "tmdb_kind": "tv", "tvdb_id": 10},
            },
            2020,
            ids(1, 10, "tv"),
            id="omdb",
        ),
    ],
)
def test_a_cached_answer_becomes_the_result_it_was(
    provider: str, kind: str, cached: dict[str, Any], year: int | None, expected: ExternalIds
) -> None:
    assert cached_to_result(cached, provider, kind) == MetadataResult(
        title="EXAMPLE", year=year, kind=kind, external_ids=expected, source=provider, raw=cached
    )


def test_a_cached_simkl_answer_with_no_title_gives_no_result() -> None:
    assert cached_to_result({"type": "episode"}, "simkl", "tv") is None
