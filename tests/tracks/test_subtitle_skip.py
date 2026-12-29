"""Tests for ``download_tracks_in_passes`` - the two-pass track download used by
``dl.result()`` when ``--skip-subtitle-errors`` is set.

The behaviour under test is the cancel-event interaction: a failed track sets the
process-global ``DOWNLOAD_CANCELLED`` event, which makes other in-flight tracks
early-return without raising. Running the fatal video/audio tracks to completion
*before* the skippable subtitles removes that race, so a subtitle failure can no
longer truncate the video/audio that still gets muxed.
"""

from __future__ import annotations

import os
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from unshackle.commands import dl as dl_module
from unshackle.commands.dl import SUBTITLE_DOWNLOADS, download_tracks_in_passes
from unshackle.core import process_exit
from unshackle.core.constants import DOWNLOAD_CANCELLED, RunCancel
from unshackle.core.tracks import Audio, Subtitle, Video


def make_video(track_id: str = "v") -> Video:
    return Video(
        id_=track_id,
        url=f"https://example.test/{track_id}.m3u8",
        language="en",
        codec=Video.Codec.AVC,
        range_=Video.Range.SDR,
        width=1920,
        height=1080,
        bitrate=5_000_000,
    )


def make_audio(track_id: str = "a") -> Audio:
    return Audio(
        id_=track_id,
        url=f"https://example.test/{track_id}.m3u8",
        language="en",
        codec=Audio.Codec.AAC,
        bitrate=128_000,
    )


def make_subtitle(track_id: str, language: str) -> Subtitle:
    return Subtitle(
        id_=track_id,
        url=f"https://example.test/{track_id}.vtt",
        language=language,
        codec=Subtitle.Codec.WebVTT,
    )


WAIT = 10.0


class Harness:
    """Mimics how ``dl.result`` drives the helper, with a controllable downloader.

    ``run_one`` mirrors ``Track.download``: it early-returns (without recording a
    completion) when the cancel event is already set, and a track flagged to fail
    sets the event and raises - exactly what the real cancel sites do.
    """

    def __init__(self, fail_ids: set[str]):
        self.fail_ids = fail_ids
        self.completed: list[str] = []
        self.early_returned: list[str] = []
        self.skipped: list[Subtitle] = []

    def run_one(self, track, _index):
        if DOWNLOAD_CANCELLED.is_set():
            self.early_returned.append(track.id)
            return
        if track.id in self.fail_ids:
            DOWNLOAD_CANCELLED.set()
            raise RuntimeError(f"{track.id} failed")
        self.completed.append(track.id)

    def on_subtitle_skipped(self, track):
        self.skipped.append(track)


def test_a_failed_track_is_not_a_cancel_of_the_user():
    """A child process that the cancel of the failed track ends can look like Ctrl+C."""

    def run_one(track, _index):
        raise KeyboardInterrupt if track.id == "a" else ValueError("EXAMPLE failed")

    with pytest.raises(ValueError):
        download_tracks_in_passes(
            [make_video(), make_audio()],
            1,
            run_one,
            skip_subtitle_errors=False,
            on_subtitle_skipped=lambda track: None,
        )

    assert not RunCancel.pressed and not DOWNLOAD_CANCELLED.is_set()


@pytest.mark.parametrize("tracks", [[make_video()], [make_subtitle("s-en", "en")]], ids=["pool", "subtitle"])
def test_a_track_that_ends_while_the_process_stops_is_not_finished(monkeypatch, tracks):
    with pytest.raises(KeyboardInterrupt):
        download_tracks_in_passes(
            tracks,
            1,
            lambda track, _index: monkeypatch.setattr(process_exit.Stop, "signum", 15),
            skip_subtitle_errors=True,
            on_subtitle_skipped=lambda track: None,
        )


@pytest.fixture(autouse=True)
def clear_event():
    DOWNLOAD_CANCELLED.clear()
    yield
    DOWNLOAD_CANCELLED.clear()


def test_failed_subtitle_does_not_truncate_video_or_audio():
    """A subtitle that fails *and sets the cancel event* must not stop the video/audio."""
    video, audio = make_video(), make_audio()
    sub = make_subtitle("s-he", "he")
    h = Harness(fail_ids={"s-he"})

    download_tracks_in_passes(
        [video, audio, sub],
        4,
        h.run_one,
        skip_subtitle_errors=True,
        on_subtitle_skipped=h.on_subtitle_skipped,
    )

    assert set(h.completed) == {"v", "a"}  # both fatal tracks fully downloaded
    assert h.early_returned == []  # nothing early-returned because of the subtitle
    assert h.skipped == [sub]  # the subtitle was recorded as skipped


def test_subtitle_failure_stays_fatal_without_flag():
    """Default behaviour (flag off) is unchanged: a subtitle failure aborts the title."""
    video = make_video()
    sub = make_subtitle("s-he", "he")
    h = Harness(fail_ids={"s-he"})

    with pytest.raises(RuntimeError):
        download_tracks_in_passes(
            [video, sub],
            4,
            h.run_one,
            skip_subtitle_errors=False,
            on_subtitle_skipped=h.on_subtitle_skipped,
        )

    assert not DOWNLOAD_CANCELLED.is_set()  # the finally clears the event even on the fatal path


def test_cancel_event_is_reset_between_titles():
    """A cancel left set by a previous title must not skip this title's tracks."""
    DOWNLOAD_CANCELLED.set()
    video, audio = make_video(), make_audio()
    h = Harness(fail_ids=set())

    download_tracks_in_passes(
        [video, audio],
        4,
        h.run_one,
        skip_subtitle_errors=True,
        on_subtitle_skipped=h.on_subtitle_skipped,
    )

    assert set(h.completed) == {"v", "a"}
    assert h.early_returned == []


def test_the_subtitles_download_beside_the_video():
    """With one video or audio track at a time, SUBTITLE_DOWNLOADS subtitles run together and none waits for the video."""
    subtitles = [make_subtitle(f"s{i}", "en") for i in range(SUBTITLE_DOWNLOADS * 2)]
    together = threading.Barrier(SUBTITLE_DOWNLOADS)
    all_subtitles = threading.Semaphore(0)
    media_threads: set[int] = set()
    subtitle_threads: set[int] = set()

    def run_one(track, _index):
        if isinstance(track, Subtitle):
            subtitle_threads.add(threading.get_ident())
            together.wait(WAIT)
            all_subtitles.release()
            return
        media_threads.add(threading.get_ident())
        if track.id == "v":
            assert all(all_subtitles.acquire(timeout=WAIT) for _ in subtitles)

    download_tracks_in_passes(
        [make_video(), make_audio(), *subtitles],
        1,
        run_one,
        skip_subtitle_errors=False,
        on_subtitle_skipped=lambda track: None,
    )

    assert (len(media_threads), len(subtitle_threads)) == (1, SUBTITLE_DOWNLOADS)


@pytest.mark.parametrize(("failing", "error"), [("v", RuntimeError), ("s0", RuntimeError), ("v", SystemExit)])
def test_a_failure_in_one_pool_cancels_the_other(failing, error):
    """The failed track raises its error, the other pool sees the cancel, and no waiting track downloads."""
    tracks = [make_video(), make_audio(), *(make_subtitle(f"s{i}", "en") for i in range(SUBTITLE_DOWNLOADS * 2))]
    others = {"v", *(f"s{i}" for i in range(SUBTITLE_DOWNLOADS))}
    in_flight = threading.Barrier(len(others))
    cancelled: list[str] = []

    def run_one(track, _index):
        if track.id in others:
            in_flight.wait(WAIT)
        if track.id == failing:
            raise error(f"{track.id} failed")
        assert DOWNLOAD_CANCELLED.wait(WAIT)
        cancelled.append(track.id)

    with pytest.raises(error, match=f"{failing} failed"):
        download_tracks_in_passes(
            tracks,
            1,
            run_one,
            skip_subtitle_errors=False,
            on_subtitle_skipped=lambda track: None,
        )

    assert sorted(cancelled) == sorted(t.id for t in tracks if t.id != failing)
    assert not DOWNLOAD_CANCELLED.is_set()


@pytest.mark.skipif(os.name != "posix", reason="the test sends SIGINT to the main thread")
def test_a_second_ctrl_c_ends_the_wait_for_both_pools(monkeypatch):
    main = threading.main_thread().ident
    waiting, release, pressed = threading.Event(), threading.Event(), threading.Event()
    submitted = threading.Semaphore(0)
    ended: list[str] = []

    class Pool(ThreadPoolExecutor):
        def submit(self, *args, **kwargs):
            future = super().submit(*args, **kwargs)
            submitted.release()
            return future

        def shutdown(self, *args, **kwargs):
            """Join after the second SIGINT is sent: one that arrives while the join starts to block does not end it."""
            waiting.set()
            deadline = time.monotonic() + WAIT
            while not pressed.is_set() and time.monotonic() < deadline:
                time.sleep(0.001)
            super().shutdown(*args, **kwargs)

    monkeypatch.setattr(dl_module, "ThreadPoolExecutor", Pool)

    def run_one(track, _index):
        if isinstance(track, Subtitle):
            assert submitted.acquire(timeout=WAIT) and submitted.acquire(timeout=WAIT)
            signal.pthread_kill(main, signal.SIGINT)
            assert waiting.wait(WAIT) and DOWNLOAD_CANCELLED.is_set()
            signal.pthread_kill(main, signal.SIGINT)
            pressed.set()
        release.wait(WAIT)
        ended.append(track.id)

    try:
        with pytest.raises(KeyboardInterrupt):
            download_tracks_in_passes(
                [make_video(), make_subtitle("s", "en")],
                1,
                run_one,
                skip_subtitle_errors=False,
                on_subtitle_skipped=lambda track: None,
            )
        assert ended == [] and RunCancel.pressed and DOWNLOAD_CANCELLED.is_set()
    finally:
        release.set()
