"""The title cache: when titles are fetched again, when stale titles stand in, and the metadata kept next to them."""

from __future__ import annotations

import errno
from collections.abc import Callable
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from unshackle.core import cacher, title_cacher
from unshackle.core.config import config
from unshackle.core.service import Service
from unshackle.core.title_cacher import TitleCacher
from unshackle.core.titles import Movie, Movies

pytestmark = pytest.mark.unit


class Clock(datetime):
    """The clock of both cache modules; it moves only when a test calls ``forward``."""

    current = datetime(2026, 1, 15, 12)

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
        return cls.current

    @classmethod
    def forward(cls, **delta: float) -> None:
        cls.current += timedelta(**delta)


class Api:
    """A title API that numbers its answers, so a test sees which fetch a title comes from."""

    def __init__(self) -> None:
        self.fetches = 0
        self.error: Exception | None = None

    def __call__(self) -> Movies:
        self.fetches += 1
        if self.error:
            raise self.error
        return Movies([Movie("example-movie", Service, f"EXAMPLE {self.fetches}")])


@pytest.fixture(autouse=True)
def cache_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config.directories, "cache", tmp_path)
    monkeypatch.setattr(config, "title_cache_enabled", True)
    monkeypatch.setattr(config, "title_cache_time", 1800)
    monkeypatch.setattr(config, "title_cache_max_retention", 86400)
    monkeypatch.setattr(Clock, "current", Clock.current)
    monkeypatch.setattr(title_cacher, "datetime", Clock)
    monkeypatch.setattr(cacher, "time", SimpleNamespace(time=lambda: Clock.current.timestamp()))
    return tmp_path


@pytest.fixture
def api() -> Api:
    return Api()


def titles(fetch: Callable[[], Movies], title_id: str = "title-1", **kwargs: Any) -> str:
    """The name of the title that a new run gets."""
    return TitleCacher("EXAMPLE").get_cached_titles(title_id, fetch, **kwargs)[0].name


def test_titles_are_fetched_again_only_after_the_cache_time(api: Api) -> None:
    assert titles(api) == "EXAMPLE 1"
    Clock.forward(minutes=29)
    assert titles(api) == "EXAMPLE 1"
    Clock.forward(minutes=2)
    assert titles(api) == "EXAMPLE 2"
    assert titles(api) == "EXAMPLE 2"


def test_an_empty_answer_does_not_replace_the_stored_titles(api: Api) -> None:
    titles(api)
    Clock.forward(hours=1)
    assert not TitleCacher("EXAMPLE").get_cached_titles("title-1", Movies)
    api.error = ConnectionError("down")
    assert titles(api) == "EXAMPLE 1"


def test_stale_titles_stand_in_for_a_failed_fetch(api: Api) -> None:
    """They then count as fresh for five minutes, so a run in that time does not ask the API again."""
    titles(api)
    Clock.forward(hours=23, minutes=50)
    api.error = ConnectionError("down")
    assert titles(api) == "EXAMPLE 1"
    Clock.forward(minutes=4)
    assert titles(api) == "EXAMPLE 1"
    assert api.fetches == 2


DAMAGE: dict[str, Callable[[bytes], bytes]] = {
    "empty": lambda content: b"",
    "cut": lambda content: content[:40],
    "checksum": lambda content: content.replace(b"EXAMPLE 1", b"EXAMPLE 9"),
    "not_utf8": lambda content: b"\xff" + content,
    "not_an_object": lambda content: b"[]",
}


def damage_file(cache_dir: Path, change: Callable[[bytes], bytes]) -> Path:
    """Rewrite the bytes of the one cache file."""
    [path] = cache_dir.rglob("*.json")
    content = path.read_bytes()
    path.write_bytes(change(content))
    assert path.read_bytes() != content
    return path


@pytest.mark.parametrize("change", DAMAGE.values(), ids=DAMAGE)
def test_an_unreadable_file_is_fetched_again_and_written_new(
    api: Api, cache_dir: Path, caplog: pytest.LogCaptureFixture, change: Callable[[bytes], bytes]
) -> None:
    titles(api)
    path = damage_file(cache_dir, change)
    assert titles(api) == "EXAMPLE 2"
    assert titles(api) == "EXAMPLE 2"
    [warning] = warnings(caplog)
    assert path.stem in warning and "\n" not in warning


def test_a_failed_fetch_after_an_unreadable_file_raises_the_fetch_error(api: Api, cache_dir: Path) -> None:
    titles(api)
    damage_file(cache_dir, DAMAGE["cut"])
    api.error = ConnectionError("down")
    with pytest.raises(ConnectionError, match="down"):
        titles(api)


def break_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make each write and delete below the cache folder fail, as on a full disk."""

    def full(path: Path, *args: Any, **kwargs: Any) -> None:
        raise OSError(errno.ENOSPC, "No space left on device", str(path))

    monkeypatch.setattr(Path, "write_text", full)
    monkeypatch.setattr(Path, "unlink", full)


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]


def test_new_titles_that_cannot_be_stored_are_still_returned(
    api: Api, cache_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    titles(api)
    Clock.forward(hours=1)
    break_writes(monkeypatch)
    assert titles(api) == "EXAMPLE 2"
    [warning] = warnings(caplog)
    assert "cannot be written: No space left on device" in warning
    assert str(cache_dir) not in warning and "\n" not in warning


def test_stale_titles_stand_in_when_their_extra_time_cannot_be_stored(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    titles(api)
    Clock.forward(hours=1)
    break_writes(monkeypatch)
    api.error = ConnectionError("down")
    assert titles(api) == "EXAMPLE 1"


def test_reset_cache_ignores_stored_titles_that_cannot_be_deleted(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    titles(api)
    break_writes(monkeypatch)
    assert titles(api, reset_cache=True) == "EXAMPLE 2"


def test_stale_titles_never_outlive_the_retention_time(api: Api) -> None:
    """Less than five minutes before its end, a fallback gives the stale titles no extra time."""
    titles(api)
    Clock.forward(hours=23, minutes=57)
    api.error = ConnectionError("down")
    assert titles(api) == "EXAMPLE 1"
    Clock.forward(minutes=4)
    with pytest.raises(ConnectionError, match="down"):
        titles(api)


@pytest.mark.parametrize("bypass", ["no_cache", "disabled"])
def test_a_bypassed_cache_is_neither_read_nor_written(api: Api, monkeypatch: pytest.MonkeyPatch, bypass: str) -> None:
    titles(api)
    run = TitleCacher("EXAMPLE")
    run.cache_provider("omdb", "title-1", {"Title": "EXAMPLE"})

    monkeypatch.setattr(config, "title_cache_enabled", bypass != "disabled")
    assert run.get_cached_titles("title-1", api, no_cache=bypass == "no_cache")[0].name == "EXAMPLE 2"
    assert run.get_cached_provider("omdb", "title-1") is None
    run.cache_provider("omdb", "title-1", {"Title": "OTHER"})

    monkeypatch.setattr(config, "title_cache_enabled", True)
    assert titles(api) == "EXAMPLE 1"
    assert TitleCacher("EXAMPLE").get_cached_provider("omdb", "title-1") == {"Title": "EXAMPLE"}


def test_reset_cache_fetches_again_and_stores_the_answer(api: Api) -> None:
    titles(api)
    assert titles(api, reset_cache=True) == "EXAMPLE 2"
    assert titles(api) == "EXAMPLE 2"


def test_reset_cache_deletes_the_stored_titles_before_the_fetch(api: Api, cache_dir: Path) -> None:
    titles(api)
    api.error = ConnectionError("down")
    with pytest.raises(ConnectionError, match="down"):
        titles(api, reset_cache=True)
    assert list(cache_dir.rglob("*.json")) == []


def test_each_title_region_and_account_has_its_own_entry(api: Api) -> None:
    entries: list[dict[str, Any]] = [
        {},
        {"title_id": "title-2"},
        {"region": "us"},
        {"region": "gb"},
        {"region": "us", "account_hash": "a" * 40},
        {"region": "us", "account_hash": "b" * 40},
    ]
    first = [titles(api, **entry) for entry in entries]
    assert first == [f"EXAMPLE {n}" for n in range(1, 7)]
    assert [titles(api, **entry) for entry in entries] == first
    assert titles(api, region="US") == "EXAMPLE 3"


TMDB = {"detail": {"id": 1, "title": "EXAMPLE"}, "external_ids": {"imdb_id": "tt0000001"}}
SIMKL = {"type": "movie", "movie": {"title": "EXAMPLE"}}
OMDB = {"Title": "EXAMPLE", "imdbID": "tt0000001"}


@pytest.mark.parametrize(
    ("provider", "data", "kind"), [("tmdb", TMDB, "movie"), ("simkl", SIMKL, None), ("omdb", OMDB, "movie")]
)
def test_provider_data_expires_after_seven_days(
    api: Api, provider: str, data: dict[str, Any], kind: str | None
) -> None:
    titles(api)
    TitleCacher("EXAMPLE").cache_provider(provider, "title-1", data, kind)

    Clock.forward(days=6, hours=23)
    cached = TitleCacher("EXAMPLE").get_cached_provider(provider, "title-1", kind)
    assert cached and data.items() <= cached.items()
    Clock.forward(hours=2)
    assert TitleCacher("EXAMPLE").get_cached_provider(provider, "title-1", kind) is None


def test_provider_data_belongs_to_one_region_and_account(api: Api) -> None:
    identity: dict[str, Any] = {"region": "us", "account_hash": "a" * 40}
    titles(api, **identity)
    titles(api)
    cache = TitleCacher("EXAMPLE")
    cache.cache_provider("omdb", "title-1", OMDB, **identity)
    assert cache.get_cached_provider("omdb", "title-1", **identity) == OMDB
    assert cache.get_cached_provider("omdb", "title-1") is None


def test_provider_data_of_another_kind_is_not_used(api: Api) -> None:
    titles(api)
    cache = TitleCacher("EXAMPLE")
    cache.cache_provider("omdb", "title-1", OMDB, "movie")
    assert cache.get_cached_provider("omdb", "title-1", "tv") is None


def test_provider_data_does_not_keep_the_titles_longer(api: Api) -> None:
    titles(api)
    Clock.forward(minutes=20)
    TitleCacher("EXAMPLE").cache_provider("omdb", "title-1", OMDB, "movie")
    Clock.forward(minutes=11)
    assert titles(api) == "EXAMPLE 2"


def test_provider_data_without_cached_titles_is_not_stored(cache_dir: Path) -> None:
    cache = TitleCacher("EXAMPLE")
    cache.cache_provider("omdb", "title-1", OMDB, "movie")
    assert cache.get_cached_provider("omdb", "title-1", "movie") is None
    assert list(cache_dir.rglob("*.json")) == []


def test_provider_data_next_to_an_unreadable_file_is_not_stored(
    api: Api, cache_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    titles(api)
    path = damage_file(cache_dir, DAMAGE["cut"])
    content = path.read_bytes()
    cache = TitleCacher("EXAMPLE")
    cache.cache_provider("omdb", "title-1", OMDB, "movie")
    assert cache.get_cached_provider("omdb", "title-1", "movie") is None
    assert path.read_bytes() == content
    assert warnings(caplog) == []


def test_provider_data_that_cannot_be_stored_does_not_raise(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    titles(api)
    break_writes(monkeypatch)
    cache = TitleCacher("EXAMPLE")
    cache.cache_provider("omdb", "title-1", OMDB, "movie")
    assert cache.get_cached_provider("omdb", "title-1", "movie") is None
