"""The `disable_metadata` config switch stops automatic lookups but keeps supplied IDs working."""

from __future__ import annotations

import pytest

from unshackle.core import providers
from unshackle.core.config import config
from unshackle.core.providers import anilist
from unshackle.core.providers._base import ExternalIds, MetadataProvider, MetadataResult


class FakeProvider(MetadataProvider):
    """Stands in for a real provider; fails the test if it is searched."""

    def __init__(self, name: str, result: MetadataResult | None = None) -> None:
        self.NAME = name
        self._result = result
        self.asked: list[int | str] = []
        super().__init__()

    def is_available(self) -> bool:
        return True

    def search(self, title: str, year: int | None, kind: str) -> MetadataResult | None:
        raise AssertionError("no provider may be searched while disable_metadata is set")

    def get_by_id(self, provider_id: int | str, kind: str) -> MetadataResult | None:
        self.asked.append(provider_id)
        return self._result

    def get_external_ids(self, provider_id: int | str, kind: str) -> ExternalIds:
        return ExternalIds()


@pytest.fixture(autouse=True)
def disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn metadata off and keep every test off the network."""
    monkeypatch.setattr(config, "disable_metadata", True)
    monkeypatch.setattr(config, "metadata_providers", [])
    monkeypatch.setattr(providers, "fetch_external_ids", lambda *a, **kw: ExternalIds())
    monkeypatch.setattr(providers, "enrich_ids", lambda result: None)


def test_search_metadata_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(providers, "get_provider", lambda name: FakeProvider(name))

    assert providers.search_metadata("Futurama", 1999, "tv") is None


def test_supplied_id_still_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    tmdb = FakeProvider("tmdb", MetadataResult(title="Inception", year=2010, kind="movie"))
    monkeypatch.setattr(providers, "get_provider", lambda name: {"tmdb": tmdb}.get(name))

    result = providers.resolve_by_ids(27205, kind="movie")

    assert result is not None
    assert result.title == "Inception"
    assert result.external_ids.tmdb_id == 27205
    assert tmdb.asked == [27205]


def test_no_ids_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(providers, "get_provider", lambda name: FakeProvider(name))

    assert providers.resolve_by_ids(title="Futurama", year=1999, kind="tv") is None


def test_a_supplied_anilist_id_still_takes_the_mapped_western_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    anilist_provider = FakeProvider("anilist", MetadataResult(kind="tv", external_ids=ExternalIds(anilist_id=21)))
    monkeypatch.setattr(providers, "get_provider", lambda name: {"anilist": anilist_provider}.get(name))
    monkeypatch.setattr(
        anilist, "western_id_map", lambda: {"21": {"imdb": "tt0388629", "tmdb_tv": 37854, "tvdb": 81797}}
    )

    result = providers.resolve_by_ids(anilist_id=21, kind="tv")

    assert result is not None
    assert result.external_ids == ExternalIds("tt0388629", 37854, "tv", 81797, 21)
