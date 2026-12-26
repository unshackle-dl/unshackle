"""An error that the run handles leaves no reference cycle, so the caller's track goes without a full collection."""

import contextlib
import gc
import logging
import weakref
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import rnet

from tests.core.test_cenc import KEY_LINE, TRACK_KID, kid_pssh, playlist_track
from tests.core.test_tool_failed import exits
from tests.downloaders.test_helper import BATCH, stand_in
from unshackle.core.downloaders import helper
from unshackle.core.early_subtitles import EarlySubtitles
from unshackle.core.remote_service import RemoteError, RemoteService
from unshackle.core.service import Service
from unshackle.core.session import MaxRetriesError, RnetSession
from unshackle.core.tracks import Subtitle, Tracks, Video
from unshackle.core.utils.subprocess import ToolFailed, run_tool

pytestmark = pytest.mark.unit


def failing(times: int, error: Exception) -> Callable[..., Any]:
    """A call that raises ``error`` the first ``times`` times, then gives a 200 response."""
    left = [error] * times

    def call(*args: Any, **kwargs: Any) -> Any:
        if left:
            raise left.pop()
        return SimpleNamespace(status_code=200)

    return call


def tool(monkeypatch: pytest.MonkeyPatch, track: Video) -> None:
    with contextlib.suppress(ToolFailed):
        run_tool("tool", exits(10), "tool step", handled=(10,))


def retried_request(monkeypatch: pytest.MonkeyPatch, track: Video) -> None:
    monkeypatch.setattr(RnetSession, "send_attempt", failing(1, rnet.BodyError("cut")))
    assert RnetSession(max_retries=1, backoff_factor=0).get("https://example.invalid/").status_code == 200


def failed_request(monkeypatch: pytest.MonkeyPatch, track: Video) -> None:
    monkeypatch.setattr(RnetSession, "send_attempt", failing(2, rnet.BodyError("cut")))
    with contextlib.suppress(MaxRetriesError):
        RnetSession(max_retries=1, backoff_factor=0).get("https://example.invalid/")


def failed_batch(monkeypatch: pytest.MonkeyPatch, track: Video) -> None:
    stand_in(monkeypatch, [b'{"ev": "fatal", "message": "first"}\n'])
    with contextlib.suppress(OSError):
        list(helper.run(dict(BATCH)))


def skipped_hdr10(monkeypatch: pytest.MonkeyPatch, track: Video) -> None:
    request = SimpleNamespace(codecs=[], ranges=[Video.Range.HYBRID], best_available=True, generate_dv=False)
    service: Any = SimpleNamespace(track_request=request, log=logging.getLogger("test"))

    def fetch(title: Any, codec: Any, range_: Any) -> Tracks:
        if range_ == Video.Range.HDR10:
            raise ValueError("no HDR10")
        return Tracks()

    assert not list(Service.get_tracks_for_variants(service, track, fetch))  # type: ignore[arg-type]


def skipped_key_tag(monkeypatch: pytest.MonkeyPatch, track: Video) -> None:
    keys = f"{KEY_LINE.format(pssh=kid_pssh(TRACK_KID))}\n{KEY_LINE.format(pssh='AAAA')}"
    track.session = playlist_track(f"#EXTM3U\n{keys}\n#EXTINF:6.0,\na.m4s\n#EXT-X-ENDLIST\n").session
    assert track.load_drm_from_playlist() is True


def recovered_session(monkeypatch: pytest.MonkeyPatch, track: Video) -> None:
    service = RemoteService.__new__(RemoteService)
    monkeypatch.setattr(service, "live_session_id", lambda: "s1", raising=False)
    monkeypatch.setattr(service, "recover", lambda session_id, kind: True, raising=False)
    monkeypatch.setattr(RemoteError, "session_broke", True)
    assert service.session_call(failing(1, RemoteError("SESSION_NOT_FOUND", "lost"))).status_code == 200


def failed_subtitles(monkeypatch: pytest.MonkeyPatch, track: Video) -> None:
    def prepare() -> list[Path]:
        raise ValueError(track.id)

    subtitle = Subtitle(url="https://example.invalid/s", language="en", codec=Subtitle.Codec.WebVTT)
    subtitle.path = Path("s.vtt")
    early = EarlySubtitles([subtitle], prepare)
    early.downloaded(subtitle)
    with contextlib.suppress(ValueError):
        early.finish()


@pytest.mark.parametrize(
    "step",
    [
        tool,
        retried_request,
        failed_request,
        failed_batch,
        skipped_hdr10,
        skipped_key_tag,
        recovered_session,
        failed_subtitles,
    ],
    ids=lambda step: step.__name__,
)
def test_a_handled_error_does_not_keep_the_track_of_the_caller(monkeypatch: pytest.MonkeyPatch, step: Any) -> None:
    def caller() -> weakref.ref[Video]:
        track = playlist_track("#EXTM3U\n")
        step(monkeypatch, track)
        return weakref.ref(track)

    gc.disable()
    try:
        assert caller()() is None
    finally:
        gc.enable()
