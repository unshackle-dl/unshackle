"""The media playlist that the FairPlay check of the selection fetched is the one that the HLS download reads."""

from __future__ import annotations

import pickle
from copy import copy, deepcopy
from functools import partial
from types import SimpleNamespace
from typing import Any

import click
import pytest
import requests

from tests.core.test_rolling_merge_hls_ism import PARTS, base, no_cancel, server  # noqa: F401
from tests.core.test_segment_store import Routes
from tests.core.test_wire import json_copy, movie
from tests.remote.unit.test_hls_playlist_text import media_playlist, video
from unshackle.core.config import config
from unshackle.core.drm.discovery import ensure_track_drm, fairplay_only
from unshackle.core.session import WreqSession
from unshackle.core.tracks import Tracks, Video
from unshackle.core.tracks import track as track_module
from unshackle.core.wire import serialize_tracks_reply


@pytest.fixture
def routes(server, tmp_path, monkeypatch) -> Routes:  # noqa: F811
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    server.routes = Routes({**server.routes, "/media.m3u8": media_playlist().encode()})
    return server.routes


@pytest.fixture
def track(server, routes) -> Video:  # noqa: F811
    return video(base(server) + "media.m3u8")


def fetches(routes: Routes) -> int:
    return routes.hits["/media.m3u8"]


def download(track: Video, session: requests.Session, **kwargs: Any) -> None:
    track.download(session, prepare_drm=partial(pytest.fail, "a licence"), progress=partial(lambda **_: None), **kwargs)


@pytest.mark.parametrize("session_type", [requests.Session, WreqSession])
def test_the_download_reads_the_playlist_of_the_check(track, routes, session_type: type) -> None:
    session = session_type()

    assert not fairplay_only(track, session)
    download(track, session)

    assert fetches(routes) == 1
    assert routes.hits["/part0.m4s"] == 1
    assert track.path and PARTS[-1] in track.path.read_bytes()


def test_the_kept_playlist_is_given_once(track, routes) -> None:
    """A second download of the track, as after a failure, fetches the playlist again."""
    session = requests.Session()
    fairplay_only(track, session)

    download(track, session)
    download(track, session)

    assert fetches(routes) == 2


@pytest.mark.parametrize("age, expected", [(60, 1), (61, 2)])
def test_a_kept_playlist_is_used_for_60_seconds(track, routes, monkeypatch, age: int, expected: int) -> None:
    session = requests.Session()
    clock = 1000.0
    monkeypatch.setattr(track_module, "time", SimpleNamespace(monotonic=lambda: clock))
    fairplay_only(track, session)
    clock += age

    download(track, session)

    assert fetches(routes) == expected


def test_a_changed_url_drops_the_kept_playlist(track, routes) -> None:
    routes["/other.m3u8"] = routes["/media.m3u8"]
    session = requests.Session()
    fairplay_only(track, session)
    track.url = track.url.replace("media", "other")

    download(track, session)

    assert routes.hits["/other.m3u8"] == 1


def test_a_download_through_another_proxy_fetches_again(server, track, routes) -> None:  # noqa: F811
    session, proxy = requests.Session(), base(server)[:-1]
    routes.update({proxy + path: body for path, body in routes.items()})
    fairplay_only(track, session)

    download(track, session, proxy_download=proxy)

    assert routes.hits["/media.m3u8"] == routes.hits[f"{proxy}/media.m3u8"] == 1


def test_a_download_with_no_proxy_fetches_again(server, track, routes) -> None:  # noqa: F811
    session, proxy = requests.Session(), base(server)[:-1]
    session.trust_env = False
    session.proxies["http"] = proxy
    routes[f"{proxy}/media.m3u8"] = routes["/media.m3u8"]
    fairplay_only(track, session)

    download(track, session, no_proxy_download=True)

    assert routes.hits["/media.m3u8"] == routes.hits[f"{proxy}/media.m3u8"] == 1


@pytest.mark.parametrize(
    "body, message",
    [
        pytest.param(None, "Failed to request the invariant M3U8 playlist: 404", id="status"),
        pytest.param(b"<html></html>", "Track's HLS playlist has no segments", id="no-segments"),
    ],
)
def test_a_reply_the_download_refuses_is_not_kept(track, routes, body: bytes | None, message: str) -> None:
    session = requests.Session()
    routes["/media.m3u8"] = body
    fairplay_only(track, session)

    with pytest.raises(click.ClickException, match=message):
        download(track, session)

    assert fetches(routes) == 2


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(media_playlist().replace("#EXTINF:4.0,", "#EXTINF:six,", 1), id="unparseable"),
        pytest.param(media_playlist().replace("#EXT-X-ENDLIST", ""), id="no-end-tag"),
    ],
)
def test_a_playlist_that_can_change_is_fetched_again(track, routes, body: str) -> None:
    session = requests.Session()
    whole = routes["/media.m3u8"]
    routes["/media.m3u8"] = body.encode()
    fairplay_only(track, session)
    routes["/media.m3u8"] = whole

    download(track, session)

    assert fetches(routes) == 2
    assert track.path and PARTS[-1] in track.path.read_bytes()


def test_a_response_of_another_type_is_not_kept(track) -> None:
    session = SimpleNamespace(get=lambda url: SimpleNamespace(text=media_playlist(), ok=True))

    assert track.playlist_text(session, keep=True) == media_playlist()
    assert track.take_playlist(session) is None


def test_the_kept_playlist_stays_on_the_track(track, routes) -> None:
    """No export, snapshot, reply, copy, pickle or repr holds it, and the server route for the DRM of a track keeps none."""
    session = requests.Session()
    before = repr(track)
    fairplay_only(track, session)
    tracks = Tracks(track)
    reply = serialize_tracks_reply(movie(), tracks, [], None, lambda data: data)

    assert repr(track) == before
    assert "#EXTINF" not in str(json_copy({**reply, "dict": track.to_dict()}))
    assert track.held_playlist() is None
    for other in (copy(track), deepcopy(track), pickle.loads(pickle.dumps(track))):
        assert other.take_playlist(session) is None
    assert track.take_playlist(session)

    ensure_track_drm(track, session)
    assert track.take_playlist(session) is None
