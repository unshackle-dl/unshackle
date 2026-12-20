"""The title fields that cross the remote wire: air_date, absolute, anime and daily.

Covers serialize_title's conditional keys, the service-class ANIME/DAILY stamp, and the
serialize_title / title_to_meta round trips through wire.build_title.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date
from typing import Any

import pytest
from langcodes import Language

from unshackle.core.api import handlers
from unshackle.core.api.errors import APIError
from unshackle.core.titles.episode import Episode
from unshackle.core.titles.movie import Movie
from unshackle.core.titles.music import Song
from unshackle.core.tracks import Tracks
from unshackle.core.wire import build_title, serialize_title, title_to_meta

pytestmark = pytest.mark.unit


class _FakeSvc:
    pass


def ep(**overrides: Any) -> Episode:
    base: dict[str, Any] = dict(
        id_="ep-0001",
        service=_FakeSvc,
        title="My Show",
        season=1,
        number=1,
        name="Pilot",
        year=2024,
        language=None,
    )
    base.update(overrides)
    return Episode(**base)


def _movie(**overrides: Any) -> Movie:
    base: dict[str, Any] = dict(id_="movie-0001", service=_FakeSvc, name="Film", year=2024, language=Language.get("en"))
    base.update(overrides)
    return Movie(**base)


NEW_KEYS = ("air_date", "absolute", "daily", "anime", "metadata_provider")


def test_a_plain_episode_gains_no_new_keys() -> None:
    d = serialize_title(ep(), None)
    assert not [k for k in NEW_KEYS if k in d]


@pytest.mark.parametrize("value", [True, False])
def test_per_title_daily_and_anime_are_serialized_both_ways(value: bool) -> None:
    episode = ep()
    episode.daily = value
    episode.anime = value
    d = serialize_title(episode, None)
    assert (d["daily"], d["anime"]) == (value, value)


def test_a_movie_carries_the_anime_flag_but_never_daily() -> None:
    movie = _movie()
    movie.anime = True
    d = serialize_title(movie, None)
    assert d["anime"] is True
    assert "daily" not in d


class _AnimeDailySvc:
    ANIME = True
    DAILY = True


def test_the_stamp_fills_both_flags_from_the_service_class() -> None:
    d = serialize_title(ep(), _AnimeDailySvc())
    assert (d["anime"], d["daily"]) == (True, True)


def test_the_stamp_never_overrides_a_per_title_false() -> None:
    episode = ep()
    episode.anime = False
    episode.daily = False
    d = serialize_title(episode, _AnimeDailySvc())
    assert (d["anime"], d["daily"]) == (False, False)


class _ProviderSvc:
    METADATA_PROVIDER = "tmdb"


@pytest.mark.parametrize("make", [ep, _movie], ids=["episode", "movie"])
def test_the_stamp_fills_the_metadata_provider_from_the_service_class(make: Any) -> None:
    assert serialize_title(make(), _ProviderSvc())["metadata_provider"] == "tmdb"


def test_the_stamp_keeps_a_per_title_metadata_provider() -> None:
    episode = ep()
    episode.metadata_provider = "tvdb"
    assert serialize_title(episode, _ProviderSvc())["metadata_provider"] == "tvdb"


def test_the_metadata_provider_survives_the_round_trip() -> None:
    assert round_trip(ep(), stamp=_ProviderSvc()).metadata_provider == "tmdb"
    assert round_trip(ep()).metadata_provider is None


class _FakeService:
    ANIME = True
    DAILY = True

    def __init__(self, titles: list[Episode]) -> None:
        self._titles = titles

    def get_titles(self) -> list[Episode]:
        return self._titles

    def get_tracks(self, title: Episode) -> Tracks:
        return Tracks()


@pytest.mark.parametrize("wanted", [None, "S01"], ids=["one-title", "episodes"])
def test_list_tracks_stamps_the_service_flags(monkeypatch: pytest.MonkeyPatch, wanted: str | None) -> None:
    monkeypatch.setattr(handlers, "validate_service", lambda tag, request=None: "FAKE")
    monkeypatch.setattr(
        handlers, "launch_served", lambda *a, **kw: handlers.Launched(_FakeService([ep(), ep(number=2)]), None, None)
    )
    response = asyncio.run(handlers.list_tracks_handler({"service": "FAKE", "title_id": "t1", "wanted": wanted}))
    body = json.loads(response.body)
    titles = [e["title"] for e in body["episodes"]] if wanted else [body["title"]]
    assert len(titles) == (2 if wanted else 1)
    assert all((t["anime"], t["daily"]) == (True, True) for t in titles)


def test_list_tracks_selects_a_playlist_song_by_position(monkeypatch: pytest.MonkeyPatch) -> None:
    songs = [
        Song(f"song-{album}", _FakeSvc, "Track", "Artist", album, track, disc, position=position)
        for album, track, disc, position in (("Z", 1, 1, 1), ("B", 6, 2, 2), ("A", 2, 1, 3))
    ]
    monkeypatch.setattr(handlers, "validate_service", lambda tag, request=None: "FAKE")
    monkeypatch.setattr(handlers, "launch_served", lambda *a, **kw: handlers.Launched(_FakeService(songs), None, None))

    response = asyncio.run(handlers.list_tracks_handler({"service": "FAKE", "title_id": "t1", "wanted": "2"}))

    title = json.loads(response.body)["title"]
    assert (title["id"], title["position"], title["track"]) == ("song-B", 2, 6)


def test_a_long_service_error_is_cut_in_the_log_line_of_its_episode(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class Failing(_FakeService):
        def get_tracks(self, title: Episode) -> Tracks:
            raise ValueError("no tracks for\n" + "9" * 900_000)

    monkeypatch.setattr(handlers, "validate_service", lambda tag, request=None: "FAKE")
    monkeypatch.setattr(
        handlers, "launch_served", lambda *a, **kw: handlers.Launched(Failing([ep(), ep(number=2)]), None, None)
    )
    with caplog.at_level("DEBUG", logger="api"), pytest.raises(APIError, match="No available episodes found"):
        asyncio.run(handlers.list_tracks_handler({"service": "FAKE", "title_id": "t1", "wanted": "S01"}))
    errors = [line for line in caplog.messages if line.startswith("Error getting tracks for 1x")]
    assert len(errors) == 2
    assert all("no tracks for999" in line and len(line) < 2100 for line in errors)


def round_trip(episode: Episode, stamp: Any | None = None) -> Episode:
    return build_title(serialize_title(episode, stamp), "FAKE", "fallback-id")


def test_serialize_round_trip_keeps_the_new_fields() -> None:
    episode = ep(air_date=date(2026, 8, 11), absolute=57)
    episode.daily = True
    episode.anime = True
    rebuilt = round_trip(episode)
    assert rebuilt.air_date == date(2026, 8, 11)
    assert rebuilt.absolute == 57
    assert (rebuilt.daily, rebuilt.anime) == (True, True)


def test_serialize_round_trip_leaves_unset_flags_inheriting() -> None:
    rebuilt = round_trip(ep())
    assert rebuilt.air_date is None
    assert rebuilt.absolute is None
    assert (rebuilt.daily, rebuilt.anime) == (None, None)


def test_the_stamped_service_flags_survive_the_round_trip() -> None:
    rebuilt = round_trip(ep(), stamp=_AnimeDailySvc())
    assert (rebuilt.daily, rebuilt.anime) == (True, True)


def test_a_per_title_false_survives_the_round_trip() -> None:
    episode = ep()
    episode.daily = False
    rebuilt = round_trip(episode)
    assert rebuilt.daily is False


def test_title_to_meta_round_trip_keeps_the_new_fields() -> None:
    episode = ep(air_date=date(2026, 8, 11), absolute=57)
    episode.daily = True
    episode.anime = True
    rebuilt = build_title(title_to_meta(episode), "FAKE", "fallback-id")
    assert rebuilt.air_date == date(2026, 8, 11)
    assert rebuilt.absolute == 57
    assert (rebuilt.daily, rebuilt.anime) == (True, True)


def test_song_tag_data_survives_the_remote_round_trip() -> None:
    song = Song(
        id_="song-0001",
        service=_FakeSvc,
        name="Track 1",
        artist="A",
        album="B",
        track=1,
        data={
            "release_date": "2020-01-02",
            "composer": "C",
            "track_id": "123",
            "hires": True,
            "atmos": True,
            "unrelated": object(),
        },
    )

    rebuilt = build_title(json.loads(json.dumps(serialize_title(song, None))), "EXAMPLE", "song-0001")

    assert rebuilt.data["release_date"] == "2020-01-02"
    assert rebuilt.data["composer"] == "C"
    assert rebuilt.data["track_id"] == "123"
    assert rebuilt.data["hires"] is True and rebuilt.data["atmos"] is True
    assert "unrelated" not in rebuilt.data


@pytest.mark.parametrize(
    "music_data",
    [["not", "a", "dict"], {"metadata": {"title": "Replaced"}, "composer": "C"}],
    ids=["not-a-dict", "unknown-key"],
)
def test_the_client_keeps_only_known_music_data_keys(music_data: Any) -> None:
    song = Song(id_="song-0001", service=_FakeSvc, name="Track 1", artist="A", album="B", track=1)
    info = json.loads(json.dumps(serialize_title(song, None)))
    info["music_data"] = music_data

    rebuilt = build_title(info, "EXAMPLE", "song-0001")

    assert "metadata" not in (rebuilt.data or {})
    assert rebuilt.name == "Track 1"
