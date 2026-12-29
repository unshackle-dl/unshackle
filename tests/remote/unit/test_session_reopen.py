"""A remote session the server lost, as on a restart, reopens and the failed call runs again."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from threading import Event, Lock
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import click
import pytest
import requests
import responses
from aiohttp import web
from langcodes import Language

from tests.remote.sessions import hold_session, in_thread
from tests.remote.unit.test_remote_loopback import KEY, StubService, forget, server  # noqa: F401
from tests.remote.unit.test_tunnel import wait_until
from unshackle.commands.dl import replace_sdh_tracks
from unshackle.core import remote_service
from unshackle.core.api import handlers
from unshackle.core.api.routes import setup_routes
from unshackle.core.api.stats import stats
from unshackle.core.config import config
from unshackle.core.constants import DownloadCancelled, RunCancel
from unshackle.core.remote_protocol import LicensingMode, Licensor
from unshackle.core.remote_service import RemoteClient, RemoteError, RemoteService, quiet, recovering
from unshackle.core.title_metadata import TitleMetadata, apply_enrich
from unshackle.core.titles import Episode, Series, Titles_T
from unshackle.core.tracks import Audio, Subtitle, Tracks
from unshackle.core.tracks.track import Track
from unshackle.core.utils import bitrate
from unshackle.core.wire import build_title, serialize_tracks

pytestmark = pytest.mark.unit

SERVER = "http://srv:8786"
GONE = {"status": "error", "error_code": "SESSION_NOT_FOUND", "message": "Remote session not found: s1"}


def audio(id_: str) -> Audio:
    return Audio(
        url="https://cdn.test/a.m3u8",
        language=Language.get("en"),
        descriptor=Track.Descriptor.HLS,
        codec=Audio.Codec.AAC,
        bitrate=128_000,
        channels=2,
        id_=id_,
    )


def make_service() -> RemoteService:
    service = RemoteService.__new__(RemoteService)
    service.client = RemoteClient(server_url=SERVER, api_key="k")
    service.log = logging.getLogger("test")
    service.credential = None
    service.service_tag = service.title_id = "TEST"
    hold_session(service, "s1")
    service.lifetime.reopen_lock = WatchedLock()  # type: ignore[assignment]
    service._segment_filters = {}
    service._tracks_by_title = {}
    service._first_tracks = {}
    service._chapters_by_title = {}
    service._titles = None
    service._first_ids = {}
    service._title_alias = {}
    service._moved_ids = set()
    service._track_alias = {}
    service._current_title = None
    service.licensing = LicensingMode(Licensor.CLIENT_DEVICE)
    return service


def on_episode(service: RemoteService) -> Audio:
    """Put the service on episode 3, with one held track whose client id is a-old."""
    held = audio("a-old")
    service._current_title = build_title(rest_episode("ep3-aaaa", 3), "TEST", "x")
    service._tracks_by_title["ep3-aaaa"] = service._first_tracks["ep3-aaaa"] = [held]
    return held


def first_listing(service: RemoteService, titles: list[dict]) -> Titles_T:
    """Let the service load *titles* as the listing of its first remote session, s1."""
    responses.add(responses.GET, f"{SERVER}/api/session/s1/titles", json={"titles": titles})
    return service.get_titles()


def license_call(service: RemoteService, track: Track) -> dict:
    return service.session_call(
        lambda sid: service.client.post(f"/api/session/{sid}/license", {"track_id": service.server_track_id(track.id)})
    )


@responses.activate
def test_a_lost_session_reopens_and_replays_the_call_under_the_new_ids(monkeypatch):
    service = make_service()
    held = on_episode(service)
    first_listing(service, [rest_episode("ep3-aaaa", 3)])

    def authenticate(credential=None):
        service.lifetime.session_id = "s2"

    monkeypatch.setattr(service, "authenticate", authenticate)
    monkeypatch.setattr(service, "get_tracks", lambda t: [audio("a-new")])
    responses.add(responses.POST, f"{SERVER}/api/session/s1/license", json=GONE, status=404)
    responses.add(responses.GET, f"{SERVER}/api/health", json={"status": "ok", "draining": False})
    responses.add(responses.GET, f"{SERVER}/api/session/s1", json=GONE, status=404)
    responses.add(responses.GET, f"{SERVER}/api/session/s2/titles", json={"titles": [rest_episode("ep3-bbbb", 3)]})
    replay = responses.add(responses.POST, f"{SERVER}/api/session/s2/license", json={"license": "AA=="})

    assert license_call(service, held) == {"license": "AA=="}
    assert json.loads(replay.calls[0].request.body) == {"track_id": "a-new"}
    assert service._tracks_by_title["ep3-aaaa"] == [held]
    assert service._title_alias == {"ep3-aaaa": "ep3-bbbb"}


def rest_song(id_: str, album: str, position: Any = None, track: int = 1, name: str = "N") -> dict:
    return {
        "type": "song",
        "id": id_,
        "name": name,
        "artist": "A",
        "album": album,
        "track": track,
        "position": position,
    }


def rest_episode(id_: Any, number: int, season: int = 1) -> dict:
    return {"type": "episode", "id": id_, "season": season, "number": number}


def rest_movie(id_: str, year: int, name: str = "N") -> dict:
    return {"type": "movie", "id": id_, "name": name, "year": year}


def two_seasons(prefix: str) -> list[dict]:
    """Three episodes of season 1 and six of season 2, so a season 2 moved by three lands on numbers it also had."""
    return [rest_episode(f"{prefix}-s{s}e{n}", n, s) for s, last in ((1, 3), (2, 6)) for n in range(1, last + 1)]


def reopens_with(
    monkeypatch: pytest.MonkeyPatch, service: RemoteService, titles: list[dict], session_id: str = "s2"
) -> None:
    """Let the service open the remote session *session_id*, whose listing is *titles*."""
    monkeypatch.setattr(service, "authenticate", lambda credential=None: hold_session(service, session_id))
    responses.add(responses.GET, f"{SERVER}/api/health", json={"status": "ok", "draining": False})
    responses.add(responses.GET, f"{SERVER}/api/session/{session_id}/titles", json={"titles": titles})


@pytest.mark.parametrize(
    ("before", "after", "alias"),
    [
        pytest.param(
            [rest_song("song-z", "Z", 1), rest_song("song-b", "B", 2)],
            [rest_song("song-b", "B", 1), rest_song("song-z", "Z", 2)],
            {},
            id="reordered-playlist",
        ),
        pytest.param(
            [rest_song("song-clean", "Z", 1), rest_song("song-explicit", "Z", 2)],
            [rest_song("song-explicit", "Z", 1)],
            {},
            id="two-versions-of-one-single",
        ),
        pytest.param(
            [rest_song("song-z", "Z"), rest_song("song-b", "B")],
            [rest_song("song-z", "Z", 1), rest_song("song-b", "B", 2)],
            {},
            id="server-updated",
        ),
        pytest.param(
            [rest_song("song-x-old", "X"), rest_song("song-y-old", "X", track=2)],
            [rest_song("song-x-new", "X"), rest_song("song-y-new", "X", track=2)],
            {"song-x-old": "song-x-new", "song-y-old": "song-y-new"},
            id="album-without-positions",
        ),
    ],
)
@responses.activate
def test_a_reopened_session_never_takes_another_song_for_a_playlist_song(monkeypatch, before, after, alias):
    service = make_service()
    first_listing(service, before)
    reopens_with(monkeypatch, service, after)

    assert service.reopen()
    assert service._title_alias == alias


def set_year_of_the_first(titles: Titles_T) -> None:
    titles[0].year = 2021


@pytest.mark.parametrize(
    ("before", "after", "change", "alias"),
    [
        pytest.param(two_seasons("a"), two_seasons("a"), TitleMetadata().apply_continuous_episodes, {}, id="same-ids"),
        pytest.param(
            two_seasons("a"),
            two_seasons("b"),
            TitleMetadata().apply_continuous_episodes,
            {old["id"]: new["id"] for old, new in zip(two_seasons("a"), two_seasons("b"), strict=True)},
            id="new-ids",
        ),
        pytest.param(
            [rest_movie("movie-a", 2020), rest_movie("movie-b", 2021)],
            [rest_movie("movie-a", 2020), rest_movie("movie-b", 2021)],
            set_year_of_the_first,
            {},
            id="movie-year",
        ),
        pytest.param(
            [rest_movie("movie-a", 2020), rest_movie("movie-b", 2021)],
            [rest_movie("movie-c", 2020), rest_movie("movie-d", 2021)],
            set_year_of_the_first,
            {"movie-a": "movie-c", "movie-b": "movie-d"},
            id="movie-year-new-ids",
        ),
    ],
)
@responses.activate
def test_a_reopen_matches_the_titles_as_the_server_first_listed_them(monkeypatch, before, after, change, alias):
    """dl changes the title objects in place after the listing."""
    service = make_service()
    change(first_listing(service, before))
    reopens_with(monkeypatch, service, after)

    assert service.reopen()
    assert service._title_alias == alias


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(
            [rest_movie("movie-a", 2020), rest_movie("movie-b", 2020)],
            [rest_movie("movie-b", 2020)],
            id="movie-of-the-same-year",
        ),
        pytest.param(
            [rest_movie("movie-a", 2020), rest_movie("movie-b", 2020)],
            [rest_movie("movie-c", 2020)],
            id="two-old-movies-of-one-year",
        ),
        pytest.param(
            [rest_movie("movie-a", 2020, "A"), rest_movie("movie-b", 2021, "B")],
            [rest_movie("movie-c", 2020, "C"), rest_movie("movie-b", 2021, "B")],
            id="another-movie-of-the-year",
        ),
        pytest.param(
            [rest_song("song-a", "X", name="A"), rest_song("song-b", "X", track=2, name="B")],
            [rest_song("song-c", "X", name="C"), rest_song("song-b", "X", track=2, name="B")],
            id="another-song-on-the-track",
        ),
        pytest.param(
            [rest_song("song-a", "X"), rest_song("song-b", "Y", name="B")],
            [rest_song("song-c", "Z"), rest_song("song-b", "Y", name="B")],
            id="same-song-name-on-another-album",
        ),
        pytest.param(
            [rest_song("song-a", "X")],
            [{**rest_song("song-c", "X"), "artist": "B"}],
            id="same-song-name-by-another-artist",
        ),
        pytest.param(
            [rest_song("song-a", "X")],
            [{**rest_song("song-c", "X"), "disc": 2}],
            id="same-song-name-on-another-disc",
        ),
        pytest.param(
            [rest_episode("ep-a", 1), rest_episode("ep-b", 2)],
            [rest_episode("ep-b", 1), rest_episode("ep-c", 2)],
            id="numbers-moved-up",
        ),
    ],
)
@responses.activate
def test_a_title_that_is_gone_on_reopen_never_becomes_another_one(monkeypatch, before, after):
    service = make_service()
    first_listing(service, before)
    reopens_with(monkeypatch, service, after)

    assert service.reopen()
    assert service._title_alias == {}


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(rest_movie("old-id", 2020), rest_movie("new-id", 2020), id="movie"),
        pytest.param(rest_song("old-id", "X"), rest_song("new-id", "X"), id="song"),
    ],
)
@responses.activate
def test_a_reopen_matches_the_name_the_server_listed(monkeypatch, before, after):
    """title_map and --enrich rename the title on the client only."""
    service = make_service()
    monkeypatch.setattr(config, "services", {"TEST": {"title_map": {"N": "Mapped"}}})
    responses.add(responses.GET, f"{SERVER}/api/session/s1/titles", json={"titles": [before]})
    title = service.get_titles_cached()[0]
    assert title.name == "Mapped"
    apply_enrich(title, "Enriched", 1999, None)
    reopens_with(monkeypatch, service, [after])

    assert service.reopen()
    assert service._title_alias == {"old-id": "new-id"}


@responses.activate
def test_a_second_reopen_matches_the_first_listing_again(monkeypatch):
    service = make_service()
    TitleMetadata().apply_continuous_episodes(first_listing(service, two_seasons("a")))
    reopens_with(monkeypatch, service, two_seasons("b"))
    assert service.reopen()
    responses.replace(responses.GET, f"{SERVER}/api/session/s2/titles", json={"titles": two_seasons("c")[:4]})

    assert service.reopen()
    assert service._title_alias == {f"a-{title}": f"c-{title}" for title in ("s1e1", "s1e2", "s1e3", "s2e1")}


@responses.activate
def test_a_reopen_after_a_relist_matches_the_new_listing(monkeypatch):
    """A relay drops the titles of a pooled remote session to list them again."""
    service = make_service()
    first_listing(service, [rest_episode("ep-a", 1)])
    relist(service, "s1", [rest_episode("ep-b", 1)])
    reopens_with(monkeypatch, service, [rest_episode("ep-c", 1)])

    assert service.reopen()
    assert service._title_alias == {"ep-b": "ep-c"}


def answer_tracks(session_id: str, sent: list[str], hold: Callable[[str], None] = lambda title_id: None) -> None:
    """Let remote session *session_id* give each title one track and one chapter, both with the title id in them.

    *sent* gets the title id of each tracks call, and *hold* runs before its answer.
    """

    def answer(request: Any) -> tuple[int, dict, str]:
        title_id = json.loads(request.body)["title_id"]
        sent.append(title_id)
        hold(title_id)
        reply: dict[str, Any] = dict(serialize_tracks(Tracks([audio(f"{title_id}-audio")]), None, include_url=True))
        return 200, {}, json.dumps({**reply, "chapters": [{"timestamp": "00:00:01.000", "name": title_id}]})

    responses.add_callback(responses.POST, f"{SERVER}/api/session/{session_id}/tracks", callback=answer)


def relist(service: RemoteService, session_id: str, titles: list[dict]) -> Titles_T:
    """List the titles again on the open remote session, as a relay does for a pooled one."""
    service._titles = None
    responses.upsert(responses.GET, f"{SERVER}/api/session/{session_id}/titles", json={"titles": titles})
    return service.get_titles()


def find_title(titles: Titles_T, title_id: str) -> Any:
    return next(title for title in titles if title.id == title_id)


def moved_title(monkeypatch: pytest.MonkeyPatch, sent: list[str], load: str = "") -> RemoteService:
    """A service on s2 that sends ep-b for ep-a, with the tracks of ep-a loaded *load* that reopen.

    The tracks of ep-c, which keeps its id, are loaded on s1.
    """
    service = make_service()
    service.session = requests.Session()  # type: ignore[assignment]
    answer_tracks("s1", sent)
    answer_tracks("s2", sent)
    old, kept = first_listing(service, [rest_episode("ep-a", 1), rest_episode("ep-c", 3)])
    service.get_tracks(kept)
    if load == "before":
        service.get_tracks(old)
    reopens_with(monkeypatch, service, [rest_episode("ep-b", 1), rest_episode("ep-c", 3)])
    assert service.reopen()
    if load == "after":
        service.get_tracks(old)
    assert service._title_alias == {"ep-a": "ep-b"}
    sent.clear()
    return service


@pytest.mark.parametrize("load", ["before", "after", ""], ids=["loaded-before", "loaded-after", "not-loaded"])
@responses.activate
def test_a_relisted_id_loses_its_alias_and_what_was_loaded_for_it(monkeypatch, load):
    sent: list[str] = []
    service = moved_title(monkeypatch, sent, load)
    kept = service._tracks_by_title["ep-c"]
    for track in service._first_tracks.get("ep-a", []):
        service._segment_filters[str(track.id)] = lambda segment: True

    listed = relist(service, "s2", [rest_episode("ep-a", 2), rest_episode("ep-b", 5), rest_episode("ep-c", 3)])
    chapters = list(service.get_chapters(find_title(listed, "ep-a")))
    tracks = {str(title.id): [track.id for track in service.get_tracks(title)] for title in listed}

    assert chapters[-1].name == "ep-a"
    assert tracks == {title_id: [f"{title_id}-audio"] for title_id in ("ep-a", "ep-b", "ep-c")}
    assert sorted(sent) == ["ep-a", "ep-b"]
    assert service.server_track_id("ep-a-audio") == "ep-a-audio"
    assert not service._segment_filters and not service._moved_ids
    assert service._tracks_by_title["ep-c"] is kept


@responses.activate
def test_a_relist_without_the_old_id_keeps_its_alias(monkeypatch):
    sent: list[str] = []
    service = moved_title(monkeypatch, sent)

    relist(service, "s2", [rest_episode("ep-b", 1)])
    service.get_tracks(build_title(rest_episode("ep-a", 1), "TEST", "x"))

    assert sent == ["ep-b"]


@pytest.mark.parametrize(
    "found",
    [
        pytest.param([rest_episode("ep-d", 1)], id="another-alias"),
        pytest.param([rest_episode("ep-a", 2), rest_episode("ep-b", 1)], id="the-old-id-is-back"),
    ],
)
@responses.activate
def test_a_relist_that_reopens_the_session_drops_the_aliases_of_its_own_listing(monkeypatch, found):
    """The reopen reads *found*, and the repeated listing call then has ep-a for another title."""
    sent: list[str] = []
    service = moved_title(monkeypatch, sent, "after")
    responses.replace(responses.GET, f"{SERVER}/api/session/s2/titles", json=GONE, status=404)
    responses.add(responses.GET, f"{SERVER}/api/session/s2", json=GONE, status=404)
    reopens_with(monkeypatch, service, found, "s3")
    listing = [rest_episode("ep-a", 2), rest_episode("ep-b", 1)]
    responses.add(responses.GET, f"{SERVER}/api/session/s3/titles", json={"titles": listing})
    answer_tracks("s3", sent)

    service._titles = None
    listed = service.get_titles()
    sent.clear()

    assert [track.id for track in service.get_tracks(find_title(listed, "ep-a"))] == ["ep-a-audio"]
    assert sent == ["ep-a"]


@responses.activate
def test_a_tracks_call_that_ends_after_a_relist_does_not_store_its_tracks_for_the_relisted_id(monkeypatch):
    sent: list[str] = []
    service = moved_title(monkeypatch, sent)
    listed: list[Any] = []

    def relist_once(title_id: str) -> None:
        if not listed:
            listed.extend(relist(service, "s2", [rest_episode("ep-a", 2)]))

    responses.remove(responses.POST, f"{SERVER}/api/session/s2/tracks")
    answer_tracks("s2", sent, relist_once)

    assert [track.id for track in service.get_tracks(build_title(rest_episode("ep-a", 1), "TEST", "x"))] == [
        "ep-b-audio"
    ]
    assert "ep-a" not in service._first_tracks
    assert list(service.get_chapters(listed[0]))[-1].name == "ep-a"
    assert [track.id for track in service.get_tracks(listed[0])] == ["ep-a-audio"]
    assert sent == ["ep-b", "ep-a"]


@responses.activate
def test_a_reopen_that_ends_after_a_relist_does_not_put_back_the_tracks_of_the_relisted_id(monkeypatch):
    service = moved_title(monkeypatch, [], "after")
    reopens_with(monkeypatch, service, [rest_episode("ep-d", 1)], "s3")
    listed: list[Any] = []

    def relist_once(title_id: str) -> None:
        if not listed:
            listed.extend(relist(service, "s3", [rest_episode("ep-a", 2)]))

    answer_tracks("s3", [], relist_once)

    assert service.reopen()
    assert "ep-a" not in service._first_tracks
    assert [track.id for track in service.get_tracks(listed[0])] == ["ep-a-audio"]


@pytest.mark.parametrize("loaded", [True, False], ids=["tracks-loaded", "tracks-not-loaded"])
async def test_a_relay_gives_the_tracks_of_a_title_id_that_its_server_lists_again(
    server: SimpleNamespace,  # noqa: F811
    aiohttp_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    loaded: bool,
) -> None:
    """The real routes of a server that relays to a second one, which forgets the remote session and changes its ids."""
    listing: list[tuple[str, int]] = [("example-a", 1)]
    monkeypatch.setattr(StubService, "authenticate", lambda self, cookies, credential: None)
    monkeypatch.setattr(
        StubService,
        "get_titles",
        lambda self: Series([Episode(i, StubService, "Example", 1, number) for i, number in listing]),
    )
    monkeypatch.setattr(stats, "mode", "full")
    monkeypatch.setattr(config, "serve", {"session_ttl": 60})
    monkeypatch.setattr(config, "remote_services", {"srv": {"url": server.url, "api_key": KEY}})
    monkeypatch.setattr(remote_service, "remote_service_list", lambda name, lean=False: [{"tag": "EXAMPLE"}])
    monkeypatch.setattr(handlers, "_remote_pool", {})
    app = web.Application()
    setup_routes(app)
    relay = await aiohttp_client(app)

    async def ask(route: str, **body: Any) -> dict[str, Any]:
        data = {"service": "EXAMPLE", "title_id": "example", "remote": "srv", "no_proxy": True, **body}
        reply = await relay.post(f"/api/{route}", json=data)
        assert reply.status == 200, await reply.text()
        return await reply.json()

    await ask("list-titles")
    if loaded:
        await ask("list-tracks", wanted="s1e1")
    (lease,) = handlers._remote_pool.values()
    await asyncio.to_thread(forget, server, lease.service._session_id)
    listing[:] = [("example-b", 1)]
    await ask("list-titles")
    assert lease.service._title_alias == {"example-a": "example-b"}

    listing[:] = [("example-a", 1), ("example-b", 2)]
    assert [title["id"] for title in (await ask("list-titles"))["titles"]] == ["example-a", "example-b"]
    for number, title_id in enumerate(("example-a", "example-b"), 1):
        tracks = await ask("list-tracks", wanted=f"s1e{number}")
        assert (tracks["title"]["id"], tracks["audio"][0]["id"]) == (title_id, f"{title_id}-login2")


@responses.activate
def test_a_reopen_reads_each_title_key_once(monkeypatch):
    """Episode 1 is gone, episode 2 is there twice and episode 3 keeps its id, so only episode 4 gets an alias.

    The new listing sends each id as a number, and an alias is always text.
    """
    service = make_service()
    before = [rest_episode("1001", 1), rest_episode("1002", 2), rest_episode("1003", 3), rest_episode("1004", 4)]
    after = [rest_episode(2002, 2), rest_episode(3002, 2), rest_episode(1003, 3), rest_episode(2004, 4)]
    key = Mock(wraps=remote_service.title_key)
    monkeypatch.setattr(remote_service, "title_key", key)
    first_listing(service, before)
    reopens_with(monkeypatch, service, after)

    assert service.reopen()
    assert service._title_alias == {"1004": "2004"}
    assert key.call_count == len(before) + len(after)


@pytest.mark.parametrize(
    "malformed",
    [
        {"type": "movie", "id": "movie-a", "name": "N", "year": [2020]},
        {**rest_song("song-a", "A"), "disc": []},
        {**rest_song("song-a", "A", 1), "id": ["a", "b", "c", "d"]},
    ],
    ids=["movie-year", "song-disc", "playlist-song-id"],
)
@pytest.mark.parametrize("reopened", [False, True], ids=["first-listing", "reopen"])
@responses.activate
def test_a_title_key_that_does_not_hash_is_one_error_line(monkeypatch, malformed, reopened):
    service = make_service()
    if reopened:
        first_listing(service, [rest_episode("ep-1", 1)])
        reopens_with(monkeypatch, service, [malformed])

    with pytest.raises(RemoteError, match="The remote server sent malformed titles: "):
        service.reopen() if reopened else first_listing(service, [malformed])


@responses.activate
def test_a_malformed_song_position_on_reopen_is_one_error_line(monkeypatch):
    service = make_service()
    reopens_with(monkeypatch, service, [rest_song("song-z", "Z", "x")])

    with pytest.raises(RemoteError, match="The remote server sent malformed titles: Expected position"):
        service.reopen()


@pytest.mark.parametrize(
    "broken",
    [
        requests.ConnectionError("reset"),
        requests.exceptions.ChunkedEncodingError("cut"),
        requests.exceptions.ContentDecodingError("cut"),
    ],
    ids=["reset", "cut-body", "cut-gzip"],
)
@responses.activate
def test_a_connect_error_on_a_live_session_runs_again_on_the_same_session(broken):
    service = make_service()
    url = f"{SERVER}/api/session/s1/license"
    responses.add(responses.POST, url, body=broken)
    responses.add(responses.POST, url, json={"license": "AA=="})
    responses.add(responses.GET, f"{SERVER}/api/health", json={"status": "ok"})
    responses.add(responses.GET, f"{SERVER}/api/session/s1", json={"valid": True})

    assert license_call(service, audio("a1")) == {"license": "AA=="}
    assert service._session_id == "s1"


@responses.activate
def test_a_timeout_on_a_live_session_is_not_sent_again():
    service = make_service()
    url = f"{SERVER}/api/session/s1/license"
    responses.add(responses.POST, url, body=requests.Timeout())
    responses.add(responses.GET, f"{SERVER}/api/health", json={"status": "ok"})
    responses.add(responses.GET, f"{SERVER}/api/session/s1", json={"valid": True})

    with pytest.raises(RemoteError) as exc:
        license_call(service, audio("a1"))

    assert exc.value.kind == "TIMEOUT"
    assert len([c for c in responses.calls if c.request.url == url]) == 1


@responses.activate
def test_a_gateway_error_page_counts_as_an_unreachable_server():
    client = RemoteClient(server_url=SERVER, api_key="k")
    page = "<html><title>Origin is unreachable</title></html>"
    responses.add(responses.GET, f"{SERVER}/api/session/s1/titles", body=page, status=530, content_type="text/html")

    with pytest.raises(RemoteError) as exc:
        client.get("/api/session/s1/titles")

    assert exc.value.kind == "CONNECT"


def fail_reopen(session_id, kind):
    raise RemoteError("Server error [NOT_FOUND]: no title", "NOT_FOUND")


@pytest.mark.parametrize("recover", [lambda session_id, kind: False, fail_reopen], ids=["lost", "reopen-failed"])
@responses.activate
def test_a_session_lost_under_quiet_is_left_to_the_caller(monkeypatch, caplog, recover):
    service = make_service()
    monkeypatch.setattr(service, "recover", recover)
    responses.add(responses.POST, f"{SERVER}/api/session/s1/license", json=GONE, status=404)

    with quiet(), pytest.raises(RemoteError):
        license_call(service, audio("a-old"))

    assert not [r for r in caplog.records if r.levelname == "ERROR"]


@responses.activate
def test_a_certificate_the_server_fails_to_fetch_is_no_certificate():
    service = make_service()
    error = {"status": "error", "error_code": "SERVICE_ERROR", "message": "no certificate"}
    responses.add(responses.POST, f"{SERVER}/api/session/s1/license", json=error, status=422)

    track = audio("a1")
    assert service.get_widevine_service_certificate(challenge=b"c", title=None, track=track) is None


@responses.activate
def test_a_certificate_call_whose_session_is_gone_is_one_click_error(monkeypatch):
    service = make_service()
    monkeypatch.setattr(service, "recover", lambda session_id, kind: False)
    responses.add(responses.POST, f"{SERVER}/api/session/s1/license", json=GONE, status=404)

    with pytest.raises(click.ClickException, match="Remote session not found"):
        service.get_widevine_service_certificate(challenge=b"c", title=None, track=audio("a1"))


class WatchedLock:
    """The reopen lock, which tells the test that a second thread waits for it."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.contended = Event()

    def __enter__(self) -> None:
        if self.lock.locked():
            self.contended.set()
        self.lock.acquire()

    def __exit__(self, *exc: object) -> None:
        self.lock.release()

    def locked(self) -> bool:
        return self.lock.locked()


def refused_login(service: RemoteService) -> None:
    raise RemoteError("Server error [AUTH_FAILED]: login refused", "AUTH_FAILED")


def lose_s1() -> None:
    responses.add(responses.POST, f"{SERVER}/api/session/s1/license", json=GONE, status=404)
    responses.add(responses.GET, f"{SERVER}/api/health", json={"status": "ok", "draining": False})
    responses.add(responses.GET, f"{SERVER}/api/session/s1", json=GONE, status=404)


def sent_urls() -> list[str]:
    return [str(c.request.url) for c in responses.calls]


@pytest.mark.parametrize("muted", [False, True], ids=["reported", "quiet"])
@responses.activate
def test_a_call_after_a_failed_reopen_sends_nothing(monkeypatch, caplog, muted):
    service = make_service()
    monkeypatch.setattr(service, "authenticate", lambda credential=None: refused_login(service))
    lose_s1()
    with pytest.raises(RemoteError, match="login refused"):
        license_call(service, audio("a1"))
    sent = sent_urls()
    caplog.clear()

    with quiet(lambda: muted), pytest.raises(RemoteError) as exc:
        license_call(service, audio("a2"))

    assert (exc.value.kind, exc.value.message) == ("SESSION_NOT_FOUND", "No remote session is open")
    assert sent_urls() == sent
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errors == ([] if muted else ["No remote session is open"])


@responses.activate
def test_a_call_on_an_ended_owner_sends_nothing():
    service = make_service()
    service.lifetime.ended = True
    service.lifetime.session_id = None

    with pytest.raises(RemoteError, match="The remote session has ended"):
        license_call(service, audio("a1"))

    assert sent_urls() == []


def reopen_in_progress(monkeypatch, login: Callable[[RemoteService], None]) -> tuple[RemoteService, Event, Callable]:
    """Lose s1; the first call then reopens and stops in its login until the Event is set. The last item waits for it."""
    service = make_service()
    in_login, go_on = Event(), Event()

    def authenticate(credential=None):
        in_login.set()
        assert go_on.wait(10)
        login(service)

    monkeypatch.setattr(service, "authenticate", authenticate)
    lose_s1()
    responses.add(responses.GET, f"{SERVER}/api/session/s2/titles", json={"titles": []})
    responses.add(responses.POST, f"{SERVER}/api/session/s2/license", json={"license": "AA=="})
    first = in_thread(lambda: license_call(service, audio("a1")))
    assert in_login.wait(10)
    assert service._session_id is None and service.lifetime.reopen_lock.locked()
    return service, go_on, first


def second_call_waits(reopen: tuple[RemoteService, Event, Callable], call: Callable[[], Any]) -> Any:
    """Start *call* during the reopen, check it sends nothing while it waits, let both calls end and return its result."""
    service, go_on, first = reopen
    second = in_thread(call)
    assert service.lifetime.reopen_lock.contended.wait(10)  # type: ignore[attr-defined]
    health = f"{SERVER}/api/health"
    assert sent_urls() == [f"{SERVER}/api/session/s1/license", health, f"{SERVER}/api/session/s1", health]
    go_on.set()
    first()
    return second()


@responses.activate
def test_a_call_during_a_reopen_waits_and_runs_once_on_the_new_session(monkeypatch):
    reopen = reopen_in_progress(monkeypatch, lambda s: s.lifetime.adopt("s2"))

    out = second_call_waits(reopen, lambda: license_call(reopen[0], audio("a2")))

    assert out == {"license": "AA=="}
    replays = [json.loads(c.request.body) for c in responses.calls if c.request.url.endswith("/s2/license")]
    assert sorted(r["track_id"] for r in replays) == ["a1", "a2"]
    assert not [u for u in sent_urls() if "/None/" in u]


@responses.activate
def test_a_call_after_the_new_session_opens_waits_for_the_new_track_ids(monkeypatch):
    """The reopen opens the new session before it maps the old track ids to the new ones."""
    service = make_service()
    held = on_episode(service)
    in_tracks, go_on = Event(), Event()

    def tracks(title: Any) -> list[Audio]:
        in_tracks.set()
        assert go_on.wait(10)
        return [audio("a-new")]

    monkeypatch.setattr(service, "authenticate", lambda credential=None: service.lifetime.adopt("s2"))
    monkeypatch.setattr(service, "get_tracks", tracks)
    lose_s1()
    responses.add(responses.GET, f"{SERVER}/api/session/s2/titles", json={"titles": []})
    responses.add(responses.POST, f"{SERVER}/api/session/s2/license", json={"license": "AA=="})

    def sent_track_ids() -> list[str]:
        return [
            json.loads(c.request.body)["track_id"] for c in responses.calls if c.request.url.endswith("/s2/license")
        ]

    first = in_thread(lambda: license_call(service, held))
    assert in_tracks.wait(10)
    assert service._session_id == "s2"
    second = in_thread(lambda: license_call(service, held))
    assert wait_until(lambda: service.lifetime.reopen_lock.contended.is_set() or bool(sent_track_ids()), 10)  # type: ignore[attr-defined]
    assert sent_track_ids() == []
    go_on.set()

    assert first() == second() == {"license": "AA=="}
    assert sent_track_ids() == ["a-new", "a-new"]


@responses.activate
def test_a_reopen_whose_tracks_step_fails_keeps_its_session_for_the_next_title(monkeypatch):
    service = make_service()
    service.session = requests.Session()  # type: ignore[assignment]
    held = on_episode(service)
    load_tracks = RemoteService.get_tracks

    def tracks(title: Any) -> Any:
        if str(title.id) == "ep3-aaaa":
            raise RemoteError("EXAMPLE server is down", "CONNECT")
        return load_tracks(service, title)

    monkeypatch.setattr(service, "authenticate", lambda credential=None: service.lifetime.adopt("s2"))
    monkeypatch.setattr(service, "get_tracks", tracks)
    lose_s1()
    responses.add(responses.GET, f"{SERVER}/api/session/s2/titles", json={"titles": []})
    loaded = responses.add(
        responses.POST, f"{SERVER}/api/session/s2/tracks", json={"video": [], "audio": [], "subtitles": []}
    )

    with quiet(), pytest.raises(RemoteError):
        license_call(service, held)
    service.get_tracks(build_title({"type": "episode", "id": "ep4-aaaa", "season": 1, "number": 4}, "TEST", "x"))

    assert json.loads(loaded.calls[0].request.body)["title_id"] == "ep4-aaaa"


@responses.activate
def test_a_second_reopen_maps_the_track_ids_again(monkeypatch):
    service = make_service()
    held = on_episode(service)
    sessions, fresh = iter(["s2", "s3"]), iter([[audio("a-new")], [audio("a-old")]])
    monkeypatch.setattr(service, "authenticate", lambda credential=None: service.lifetime.adopt(next(sessions)))
    monkeypatch.setattr(service, "get_tracks", lambda title: next(fresh))
    lose_s1()
    responses.add(responses.GET, f"{SERVER}/api/session/s2/titles", json={"titles": []})
    responses.add(responses.POST, f"{SERVER}/api/session/s2/license", json={"license": "AA=="})
    responses.add(responses.POST, f"{SERVER}/api/session/s2/license", json=GONE, status=404)
    responses.add(responses.GET, f"{SERVER}/api/session/s2", json=GONE, status=404)
    responses.add(responses.GET, f"{SERVER}/api/session/s3/titles", json={"titles": []})
    replay = responses.add(responses.POST, f"{SERVER}/api/session/s3/license", json={"license": "AA=="})

    license_call(service, held)
    license_call(service, held)

    assert json.loads(replay.calls[0].request.body) == {"track_id": "a-old"}


def serve_tracks(session_id: str) -> None:
    """Let remote session *session_id* list two audio tracks and an SDH subtitle, with ids of its own."""
    high, low = audio(f"high-{session_id}"), audio(f"low-{session_id}")
    high.bitrate = 256_000
    sdh = Subtitle(
        url="https://cdn.example/s.vtt",
        language=Language.get("en"),
        codec=Subtitle.Codec.WebVTT,
        sdh=True,
        id_=f"sdh-{session_id}",
    )
    reply = serialize_tracks(Tracks([high, low, sdh]), None, include_url=True)
    responses.add(responses.POST, f"{SERVER}/api/session/{session_id}/tracks", json=reply)


@pytest.mark.parametrize("measured", [128_200, 190_000], ids=["bitrate-of-the-other-track", "bitrate-of-no-track"])
@responses.activate
def test_each_reopen_matches_the_tracks_as_the_server_first_listed_them(monkeypatch, measured):
    """--real-audio-bitrate and subtitle.strip_sdh: replace change the held track objects in place."""
    service = make_service()
    service.session = requests.Session()  # type: ignore[assignment]
    title = build_title(rest_episode("ep3-aaaa", 3), "TEST", "x")
    serve_tracks("s1")
    held = service.get_tracks(title)
    monkeypatch.setattr(bitrate, "measure_real_bitrate", lambda t, s, **_: measured if t.id == "high-s1" else 127_900)
    bitrate.apply_real_bitrates(held.audio, service.session, log=service.log, group_key=lambda t: t.codec)
    assert replace_sdh_tracks(held, held.subtitles) == held.subtitles

    for session_id in ("s2", "s3"):
        reopens_with(monkeypatch, service, [], session_id)
        serve_tracks(session_id)

        assert service.reopen()
        assert {t.id: service.server_track_id(t.id) for t in held} == {
            f"{name}-s1": f"{name}-{session_id}" for name in ("high", "low", "sdh")
        }
        assert service.get_tracks(title) is held
    assert held.audio[0].bitrate == measured


@responses.activate
def test_a_call_during_a_reopen_that_fails_sends_nothing(monkeypatch):
    reopen = reopen_in_progress(monkeypatch, refused_login)

    out = second_call_waits(reopen, lambda: license_call(reopen[0], audio("a2")))

    assert isinstance(out, RemoteError)
    assert (out.kind, out.message) == ("SESSION_NOT_FOUND", "No remote session is open")
    assert [u for u in sent_urls() if u.endswith("/license")] == [f"{SERVER}/api/session/s1/license"]


@responses.activate
def test_a_call_waiting_for_a_reopen_in_a_cancelled_run_sends_nothing(monkeypatch):
    def cancel_then_open(service: RemoteService) -> None:
        monkeypatch.setattr(RunCancel, "pressed", True)
        service.lifetime.adopt("s2")

    reopen = reopen_in_progress(monkeypatch, cancel_then_open)
    service = reopen[0]

    out = second_call_waits(
        reopen,
        lambda: service.track_call(lambda sid: service.client.post(f"/api/session/{sid}/license", {"track_id": "a2"})),
    )

    assert isinstance(out, DownloadCancelled)
    assert [u for u in sent_urls() if u.endswith("/license")] == [f"{SERVER}/api/session/s1/license"]


@responses.activate
def test_a_replay_whose_new_session_is_lost_again_sends_nothing(monkeypatch):
    service = make_service()
    ran_with: list[str | None] = []

    def lost_after_another_reopen(sid: str | None) -> dict:
        ran_with.append(sid)
        service.lifetime.adopt("s2")  # another thread reopened while this call ran
        raise RemoteError("Server error [SESSION_NOT_FOUND]: Remote session not found: s1", "SESSION_NOT_FOUND")

    def released_by_a_third_thread() -> None:
        service.lifetime.session_id = None

    monkeypatch.setattr("unshackle.core.remote_service.require_run", released_by_a_third_thread)

    with pytest.raises(RemoteError, match="No remote session is open"):
        service.session_call(lost_after_another_reopen)

    assert ran_with == ["s1"]


@responses.activate
def test_a_call_inside_a_reopen_whose_session_is_gone_sends_nothing():
    service = make_service()
    service.lifetime.session_id = None

    with recovering(), pytest.raises(RemoteError, match="No remote session is open"):
        license_call(service, audio("a1"))

    assert sent_urls() == []


@responses.activate
def test_a_drain_that_starts_during_a_reopen_waits_for_the_next_title(monkeypatch):
    service = make_service()
    service.session = requests.Session()  # type: ignore[assignment]
    on_episode(service)
    logins = []

    def authenticate(credential=None):
        logins.append(credential)
        service.lifetime.adopt("s2")
        service.lifetime.channel = SimpleNamespace(draining_now=True, close=lambda: None)  # type: ignore[assignment]

    monkeypatch.setattr(service, "authenticate", authenticate)
    lose_s1()
    responses.add(responses.GET, f"{SERVER}/api/session/s2/titles", json={"titles": [rest_episode("ep3-aaaa", 3)]})
    no_tracks = {"video": [], "audio": [], "subtitles": []}
    responses.add(responses.POST, f"{SERVER}/api/session/s2/tracks", json=no_tracks)
    responses.add(responses.POST, f"{SERVER}/api/session/s2/license", json={"license": "AA=="})

    drained: list[bool] = []
    following = build_title({"type": "episode", "id": "ep4-aaaa", "season": 1, "number": 4}, "TEST", "x")

    def call_then_next_title() -> dict:
        answer = license_call(service, audio("a1"))
        monkeypatch.setattr(service, "reopen_after_drain", lambda: drained.append(True))
        service.get_tracks(following)  # on the thread that reopened
        return answer

    assert in_thread(call_then_next_title)() == {"license": "AA=="}
    assert len(logins) == 1
    assert drained == [True]


@responses.activate
def test_a_released_title_keeps_no_tracks_and_loads_again():
    service = make_service()
    service.session = requests.Session()  # type: ignore[assignment]
    title = build_title({"type": "episode", "id": "ep3-aaaa", "season": 1, "number": 3}, "TEST", "x")
    route = responses.add(
        responses.POST, f"{SERVER}/api/session/s1/tracks", json={"video": [], "audio": [], "subtitles": []}
    )
    assert service.get_tracks(title) is service.get_tracks(title)
    service.release_tracks(title)
    assert not service._tracks_by_title and not service._first_tracks and not service._chapters_by_title
    service.get_tracks(title)
    assert route.call_count == 2
