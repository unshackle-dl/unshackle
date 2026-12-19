"""A remote session the server lost, as on a restart, reopens and the failed call runs again."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from threading import Event, Lock
from types import SimpleNamespace
from typing import Any

import click
import pytest
import requests
import responses
from langcodes import Language

from tests.remote.sessions import hold_session, in_thread
from tests.remote.unit.test_tunnel import wait_until
from unshackle.core.constants import DownloadCancelled, RunCancel
from unshackle.core.remote_protocol import LicensingMode, Licensor
from unshackle.core.remote_service import RemoteClient, RemoteError, RemoteService, quiet, recovering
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
    service.lifetime.reopen_lock = WatchedLock()  # type: ignore[assignment]
    service._segment_filters = {}
    service._tracks_by_title = {}
    service._titles = None
    service._title_alias = {}
    service._track_alias = {}
    service._current_title = None
    service.licensing = LicensingMode(Licensor.CLIENT_DEVICE)
    return service


def on_episode(service: RemoteService) -> Audio:
    """Put the service on episode 3, with one held track whose client id is a-old."""
    held = audio("a-old")
    title = build_title({"type": "episode", "id": "ep3-aaaa", "season": 1, "number": 3}, "TEST", "x")
    service._titles, service._current_title = [title], title
    service._tracks_by_title["ep3-aaaa"] = [held]
    return held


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
    service._chapters_by_title = {}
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
    service._chapters_by_title = {}
    service.session = requests.Session()  # type: ignore[assignment]
    episode = {"type": "episode", "id": "ep3-aaaa", "season": 1, "number": 3}
    title = build_title(episode, "TEST", "x")
    service._titles, service._current_title = [title], title
    service._tracks_by_title["ep3-aaaa"] = [audio("a1")]
    logins = []

    def authenticate(credential=None):
        logins.append(credential)
        service.lifetime.adopt("s2")
        service.lifetime.channel = SimpleNamespace(draining_now=True, close=lambda: None)  # type: ignore[assignment]

    monkeypatch.setattr(service, "authenticate", authenticate)
    lose_s1()
    responses.add(responses.GET, f"{SERVER}/api/session/s2/titles", json={"titles": [episode]})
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
