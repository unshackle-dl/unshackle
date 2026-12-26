"""The subtitles of a title are prepared once, beside its video download, and their outcome shows after it."""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from threading import Event, Thread, current_thread
from threading import enumerate as enumerate_threads
from threading import main_thread
from typing import Any

import pytest

import unshackle.commands.dl as dl_module
from tests.core.test_download_archive_loop import EXAMPLE, patch_dl, run_dl
from unshackle.commands.dl import dl
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED, SUBTITLES_CANCELLED, DownloadCancelled, RunCancel
from unshackle.core.early_subtitles import EarlySubtitles
from unshackle.core.tracks import Subtitle, Track, Tracks, Video
from unshackle.core.utils.subprocess import run_tool

WAIT = 20.0
VTT = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello\n"


@pytest.fixture(autouse=True)
def clear_cancel() -> Iterator[None]:
    DOWNLOAD_CANCELLED.clear()
    yield
    DOWNLOAD_CANCELLED.clear()


def subtitles(tmp_path: Path, count: int = 2) -> list[Subtitle]:
    subs = []
    for n in range(count):
        sub = Subtitle(url="https://example.invalid/s", language="en", codec=Subtitle.Codec.WebVTT, id_=f"s{n}")
        sub.path = tmp_path / f"s{n}.vtt"
        sub.path.write_text(VTT, "utf8")
        subs.append(sub)
    return subs


def test_the_last_subtitle_starts_the_one_preparation(tmp_path: Path) -> None:
    subs = subtitles(tmp_path)
    started, go, calls = Event(), Event(), []

    def prepare() -> list[Path]:
        calls.append(current_thread())
        started.set()
        assert go.wait(WAIT)
        return [tmp_path / "s0.srt"]

    early = EarlySubtitles(subs, prepare)
    early.downloaded(subs[1])
    assert early.thread is None
    early.downloaded(subs[0])
    assert started.wait(WAIT)
    early.downloaded(subs[0])
    go.set()
    early.finish()
    assert early.files() == [tmp_path / "s0.srt"]
    assert len(calls) == 1 and calls[0] is not main_thread()


@pytest.mark.parametrize("state", ["drm", "no file", "cancelled", "skipped"])
def test_a_subtitle_that_is_not_ready_leaves_the_preparation_to_finish(tmp_path: Path, state: str) -> None:
    subs = subtitles(tmp_path)
    if state == "drm":
        subs[0].drm = [object()]  # type: ignore[list-item]
    elif state == "no file":
        subs[0].path = None
    elif state == "cancelled":
        DOWNLOAD_CANCELLED.set()
    calls: list[Thread] = []
    early = EarlySubtitles(subs, lambda: calls.append(current_thread()) or [])
    for sub in subs[state == "skipped" :]:
        early.downloaded(sub)
    with pytest.raises(RuntimeError, match="a subtitle is not ready"):
        early.files()
    assert not calls
    early.finish()
    assert calls == [main_thread()]


def test_a_failure_is_raised_by_finish_and_only_named_before_it(tmp_path: Path) -> None:
    subs = subtitles(tmp_path, 1)
    calls = []

    def prepare() -> list[Path]:
        calls.append(1)
        raise NotImplementedError("Cannot convert WebVTT to MPL2.")

    early = EarlySubtitles(subs, prepare)
    early.downloaded(subs[0])
    with pytest.raises(RuntimeError, match="Cannot convert WebVTT to MPL2."):
        early.files()
    with pytest.raises(NotImplementedError, match="Cannot convert WebVTT to MPL2."):
        early.finish()
    assert calls == [1] and early.error is None


def test_the_log_lines_wait_for_finish(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    subs = subtitles(tmp_path, 1)
    log = logging.getLogger("Subtitle")

    def prepare() -> list[Path]:
        log.warning("first")
        helper = Thread(target=log.warning, args=("second",), name=f"{current_thread().name}_0")
        helper.start()
        helper.join()
        return []

    early = EarlySubtitles(subs, prepare)
    early.downloaded(subs[0])
    early.files()
    log.warning("download")
    assert caplog.messages == ["download"]
    early.finish()
    log.warning("mux")
    assert caplog.messages == ["download", "first", "second", "mux"]


def test_a_cancel_kills_the_tool_that_runs_and_drops_the_lines(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    subs = subtitles(tmp_path, 1)
    ready, ended = tmp_path / "ready", tmp_path / "ended"
    code = f"import pathlib, time; pathlib.Path({str(ready)!r}).touch(); time.sleep(60); pathlib.Path({str(ended)!r}).touch()"
    raised = []

    def prepare() -> list[Path]:
        logging.getLogger("Subtitle").warning("dropped")
        try:
            run_tool("tool", [sys.executable, "-c", code], "tool step", cancel=SUBTITLES_CANCELLED)
        except DownloadCancelled:
            raised.append(1)
            raise
        return []

    early = EarlySubtitles(subs, prepare)
    early.downloaded(subs[0])
    for _ in range(int(WAIT * 100)):
        if ready.exists():
            break
        Event().wait(0.01)
    assert ready.exists() and early.thread
    early.cancel()
    assert raised == [1] and not early.thread.is_alive() and not ended.exists()
    assert not caplog.messages and early.error is None


def test_a_ctrl_c_in_finish_stops_the_preparation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    subs = subtitles(tmp_path, 1)
    stopped = []
    early = EarlySubtitles(subs, lambda: stopped.append(SUBTITLES_CANCELLED.wait(WAIT)) or [])
    early.downloaded(subs[0])
    wait = EarlySubtitles.wait
    presses = [KeyboardInterrupt()]

    def pressed(thread: Thread) -> None:
        if presses:
            raise presses.pop()
        wait(thread)

    monkeypatch.setattr(EarlySubtitles, "wait", staticmethod(pressed))
    with pytest.raises(KeyboardInterrupt):
        early.finish()
    assert stopped == [True] and early.thread and not early.thread.is_alive()


class SubtitledExample(EXAMPLE):
    """The EXAMPLE title with two WebVTT subtitles beside its video."""

    NO_SUBTITLES = False

    def get_tracks(self, title: Any) -> Tracks:
        tracks = Tracks(super().get_tracks(title).videos)
        for language in ("en", "fr"):
            tracks.add(
                Subtitle(
                    id_=f"s-{language}", url="https://example.invalid/s", language=language, codec=Subtitle.Codec.WebVTT
                )
            )
        return tracks


Run = Callable[..., tuple[dl, list[str]]]


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Run:
    """Run dl.result over the title. ``video`` is called while the video downloads, before its file is there."""
    patch_dl(monkeypatch, tmp_path)
    monkeypatch.setattr(config, "subtitle", {"conversion_method": "subby"})
    monkeypatch.setattr(RunCancel, "pressed", False)

    def invoke(video: Callable[[], None], **flags: Any) -> tuple[dl, list[str]]:
        steps: list[str] = []

        def download(track: Any, *a: Any, **k: Any) -> None:
            config.directories.temp.mkdir(parents=True, exist_ok=True)
            path = config.directories.temp / f"{track.id}.{'vtt' if isinstance(track, Subtitle) else 'mp4'}"
            if isinstance(track, Video):
                video()
                steps.append("video")
            path.write_text(VTT, "utf8")
            track.path = path

        def mux(self: Tracks, *a: Any, **k: Any) -> tuple[Path, int, list[str]]:
            steps.append("mux " + " ".join(s.path.name for s in self.subtitles if s.path))
            path = config.directories.temp / "mux.mkv"
            path.write_bytes(b"test mux")
            return path, 0, []

        monkeypatch.setattr(Track, "download", download)
        monkeypatch.setattr(Subtitle, "download", download)
        monkeypatch.setattr(Tracks, "mux", mux)
        cmd = run_dl(SubtitledExample(), s_lang=["all"], sub_format=Subtitle.Codec.SubRip, **flags)
        return cmd, steps

    return invoke


def patch_convert(monkeypatch: pytest.MonkeyPatch, before: Callable[[Subtitle], None]) -> None:
    convert = Subtitle.convert

    def patched(self: Subtitle, codec: Subtitle.Codec, *, forced: bool = False) -> Path:
        before(self)
        return convert(self, codec, forced=forced)

    monkeypatch.setattr(Subtitle, "convert", patched)


def test_dl_converts_the_subtitles_while_the_video_downloads(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    converted: list[str] = []
    both = Event()

    def before(subtitle: Subtitle) -> None:
        converted.append(subtitle.id)
        if len(converted) == 2:
            both.set()

    patch_convert(monkeypatch, before)
    waited = []
    cmd, steps = run(lambda: waited.append(both.wait(WAIT)))
    assert waited == [True]
    assert steps == ["video", "mux s-en.srt s-fr.srt"]
    assert sorted(converted) == ["s-en", "s-fr"] and cmd.completed_files


def test_dl_reports_a_failed_conversion_after_the_video(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    failed = Event()

    def before(subtitle: Subtitle) -> None:
        failed.set()
        raise ValueError("bad subtitle")

    patch_convert(monkeypatch, before)
    ended = []

    def video() -> None:
        assert failed.wait(WAIT)
        ended.append("video")

    with pytest.raises(ValueError, match="bad subtitle"):
        run(video)
    assert ended == ["video"]


@pytest.mark.parametrize(
    "error", [OSError("video failed"), KeyboardInterrupt(), SystemExit(3)], ids=lambda e: type(e).__name__
)
def test_dl_stops_the_conversion_when_the_video_ends_early(
    run: Run, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, error: BaseException
) -> None:
    started, stopped = Event(), []

    def before(subtitle: Subtitle) -> None:
        started.set()
        stopped.append(SUBTITLES_CANCELLED.wait(WAIT))

    patch_convert(monkeypatch, before)

    def video() -> None:
        assert started.wait(WAIT)
        raise error

    if isinstance(error, SystemExit):
        with pytest.raises(SystemExit):
            run(video)
    else:
        cmd, steps = run(video)
        assert not steps and not cmd.completed_files
    assert stopped and all(stopped)
    assert not [thread for thread in enumerate_threads() if thread.name.startswith("early-subtitles")]
    assert not list((tmp_path / "temp").glob("task_*"))


def test_dl_exports_each_subtitle_before_its_conversion_and_stops_when_the_export_fails(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded, stopped, started = [], [], Event()

    class Export:
        def record(self, title: Any, track: Any, held: Any) -> None:
            recorded.append((track.id, started.is_set()))

        def log_title(self, title: Any) -> None:
            assert started.wait(WAIT)
            raise OSError("disk full")

        def __getattr__(self, name: str) -> Any:
            return lambda *a, **k: None

    def before(subtitle: Subtitle) -> None:
        started.set()
        stopped.append(SUBTITLES_CANCELLED.wait(WAIT))

    patch_convert(monkeypatch, before)
    monkeypatch.setattr(dl_module, "ExportWriter", lambda *a, **k: Export())
    with pytest.raises(OSError, match="disk full"):
        run(lambda: None, export=True)
    assert {("s-en", False), ("s-fr", False)} < set(recorded)
    assert stopped and all(stopped)
