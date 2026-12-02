"""A remote session the server lost, as on a restart, reopens and the failed call runs again."""

from __future__ import annotations

import json
import logging
from threading import Lock
from typing import Any

import click
import pytest
import requests
import responses
from langcodes import Language

from tests.remote.sessions import hold_session
from unshackle.core.remote_protocol import LicensingMode, Licensor
from unshackle.core.remote_service import RemoteClient, RemoteError, RemoteService, quiet
from unshackle.core.tracks import Audio
from unshackle.core.tracks.track import Track
from unshackle.core.wire import build_title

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
    service._reopen_lock = Lock()
    service._segment_filters = {}
    service._tracks_by_title = {}
    service._titles = None
    service._title_alias = {}
    service._track_alias = {}
    service._current_title = None
    service.licensing = LicensingMode(Licensor.CLIENT_DEVICE)
    return service


def license_call(service: RemoteService, track: Track) -> dict:
    return service.session_call(
        lambda sid: service.client.post(f"/api/session/{sid}/license", {"track_id": service.server_track_id(track.id)})
    )


@responses.activate
def test_a_lost_session_reopens_and_replays_the_call_under_the_new_ids(monkeypatch):
    service = make_service()
    held = audio("a-old")
    title = build_title({"type": "episode", "id": "ep3-aaaa", "season": 1, "number": 3}, "TEST", "x")
    service._titles = [title]
    service._current_title = title
    service._tracks_by_title["ep3-aaaa"] = [held]

    def authenticate(credential=None):
        service.lifetime.session_id = "s2"

    monkeypatch.setattr(service, "authenticate", authenticate)
    monkeypatch.setattr(service, "get_tracks", lambda t: [audio("a-new")])
    responses.add(responses.POST, f"{SERVER}/api/session/s1/license", json=GONE, status=404)
    responses.add(responses.GET, f"{SERVER}/api/health", json={"status": "ok", "draining": False})
    responses.add(responses.GET, f"{SERVER}/api/session/s1", json=GONE, status=404)
    renamed = {"type": "episode", "id": "ep3-bbbb", "season": 1, "number": 3}
    responses.add(responses.GET, f"{SERVER}/api/session/s2/titles", json={"titles": [renamed]})
    replay = responses.add(responses.POST, f"{SERVER}/api/session/s2/license", json={"license": "AA=="})

    assert license_call(service, held) == {"license": "AA=="}
    assert json.loads(replay.calls[0].request.body) == {"track_id": "a-new"}
    assert service._tracks_by_title["ep3-aaaa"] == [held]
    assert service._title_alias == {"ep3-aaaa": "ep3-bbbb"}


def rest_song(id_: str, album: str, position: Any = None, track: int = 1) -> dict:
    return {"type": "song", "id": id_, "name": "N", "artist": "A", "album": album, "track": track, "position": position}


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
    service._titles = [build_title(info, "TEST", "x") for info in before]
    monkeypatch.setattr(service, "authenticate", lambda credential=None: hold_session(service, "s2"))
    responses.add(responses.GET, f"{SERVER}/api/health", json={"status": "ok", "draining": False})
    responses.add(responses.GET, f"{SERVER}/api/session/s2/titles", json={"titles": after})

    assert service.reopen()
    assert service._title_alias == alias


@responses.activate
def test_a_malformed_song_position_on_reopen_is_one_error_line(monkeypatch):
    service = make_service()
    monkeypatch.setattr(service, "authenticate", lambda credential=None: hold_session(service, "s2"))
    responses.add(responses.GET, f"{SERVER}/api/health", json={"status": "ok", "draining": False})
    listing = {"titles": [rest_song("song-z", "Z", "x")]}
    responses.add(responses.GET, f"{SERVER}/api/session/s2/titles", json=listing)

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
def test_closing_a_session_the_server_lost_logs_no_error(caplog):
    service = make_service()
    responses.add(responses.DELETE, f"{SERVER}/api/session/s1", json=GONE, status=404)

    service.close()

    assert service._session_id is None
    assert not [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")]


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
