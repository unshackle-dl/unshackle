"""mux_title deletes each temp video after the last step that reads it, and keeps it when that step fails."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import click
import pytest
from rich.progress import Progress

from unshackle.core import mux_step
from unshackle.core import temp as temp_module
from unshackle.core.config import config
from unshackle.core.mux_step import mux_title
from unshackle.core.placement import Placement
from unshackle.core.run_plan import RunStopped
from unshackle.core.titles import Movie
from unshackle.core.tracks import Audio, Tracks, Video

DEADLINE = 10.0


def gone(path: Path) -> bool:
    """Wait for path to go, up to DEADLINE; whether it went."""
    end = time.monotonic() + DEADLINE
    while path.exists() and time.monotonic() < end:
        time.sleep(0.01)
    return not path.exists()


def video(tmp_path: Path, id_: str, range_: Video.Range = Video.Range.SDR, **flags: bool) -> Video:
    track = Video(url=f"https://x.example/{id_}.m3u8", language="en", codec=Video.Codec.HEVC, range_=range_, id_=id_)
    track.path = tmp_path / f"{id_}.mp4"
    track.path.write_bytes(b"video")
    for name, value in flags.items():
        setattr(track, name, value)
    return track


def run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    videos: list[Video],
    range_: list[Video.Range],
    mux: Callable[[list[Video]], int],
    hybrid: Callable[[list[Any], Callable[[], None]], None] = lambda tracks, sources_read: sources_read(),
    audio: list[Audio] | None = None,
) -> None:
    """mux_title with mkvmerge replaced by mux, which gets the videos of each task and returns its exit code.

    hybrid gets the tracks of each hybrid step and the call that tells mux_title the step has read them.
    """
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    monkeypatch.setattr(temp_module, "LOW_FREE_SPACE", 0)

    def fake_mux(self: Tracks, title: str, output_path: Path, **kwargs: Any) -> tuple[Path, int, list[str]]:
        code = mux(self.videos)
        output_path.write_bytes(b"muxed")
        return output_path, code, []

    def fake_hybrid(tracks: list[Any], source: str, output_name: str, sources_read: Callable[[], None]) -> None:
        hybrid(tracks, sources_read)
        (tmp_path / output_name).write_bytes(b"hybrid")

    monkeypatch.setattr(Tracks, "mux", fake_mux)
    monkeypatch.setattr(mux_step, "Hybrid", fake_hybrid)
    movie = Movie(id_="movie-0001", service=type("EXAMPLE", (), {}), name="Some Movie", year=2024)
    for track in [*videos, *(audio or [])]:
        movie.tracks.add(track)
    mux_title(
        movie,
        Placement(movie, root=tmp_path / "out", no_folder=True, no_source=True, sample=False),
        log=logging.getLogger("dl"),
        service_tag="EXAMPLE",
        split_audio=bool(audio),
        merge_video=None,
        audio_expected=False,
        skip_subtitles=True,
        quality=[],
        range_=range_,
        vcodec=[],
        generate_dv=False,
        progress_sink=None,
        write_sidecars=None,
    )


def test_a_video_goes_when_its_mux_ends_while_the_next_mux_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = video(tmp_path, "first"), video(tmp_path, "second")
    seen: dict[str, bool] = {}

    def mux(videos: list[Video]) -> int:
        if videos == [second]:
            seen["first gone while second muxes"] = gone(tmp_path / "first.mp4")
            seen["second still there"] = (tmp_path / "second.mp4").exists()
        return 0

    run(tmp_path, monkeypatch, [first, second], [], mux)

    assert seen == {"first gone while second muxes": True, "second still there": True}


def test_a_failed_mux_keeps_its_video(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    good, bad = video(tmp_path, "good"), video(tmp_path, "bad")

    with pytest.raises(RunStopped):
        run(tmp_path, monkeypatch, [good, bad], [], lambda videos: 2 if videos == [bad] else 0)

    assert (tmp_path / "bad.mp4").exists()
    assert not (tmp_path / "good.mp4").exists()


@pytest.mark.parametrize("dv_mux_first", [True, False], ids=["dv mux first", "rpu step first"])
def test_the_delivered_dv_track_stays_until_its_mux_and_the_hybrid_step_are_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dv_mux_first: bool
) -> None:
    base = video(tmp_path, "base", Video.Range.HDR10, hybrid_ingredient=True, hybrid_base_only=True)
    dv = video(tmp_path, "dv", Video.Range.DV, rpu_source=True)
    dv_muxed, hybrid_done = threading.Event(), threading.Event()
    seen: dict[str, bool] = {}

    def mux(videos: list[Video]) -> int:
        if videos == [dv]:
            if not dv_mux_first:
                seen["hybrid step ended"] = hybrid_done.wait(DEADLINE)
            dv_muxed.set()
        else:
            seen["sources gone while the hybrid muxes"] = gone(tmp_path / "dv.mp4") and gone(tmp_path / "base.mp4")
        return 0

    def hybrid(tracks: list[Any], sources_read: Callable[[], None]) -> None:
        if dv_mux_first:
            seen["dv mux ended"] = dv_muxed.wait(DEADLINE)
        seen["the step reads the dv track"] = [t.path for t in tracks] == [base.path, dv.path] and (
            tmp_path / "dv.mp4"
        ).exists()
        sources_read()
        if dv_mux_first:
            seen["sources gone before the step ends"] = gone(tmp_path / "dv.mp4") and gone(tmp_path / "base.mp4")
        hybrid_done.set()

    run(tmp_path, monkeypatch, [base, dv], [Video.Range.HYBRID, Video.Range.DV], mux, hybrid)

    assert set(seen.values()) == {True} and len(seen) == (4 if dv_mux_first else 3)


def test_a_failed_hybrid_step_keeps_its_sources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = video(tmp_path, "base", Video.Range.HDR10, hybrid_ingredient=True, hybrid_base_only=True)
    dv = video(tmp_path, "dv", Video.Range.DV, rpu_source=True)

    def hybrid(tracks: list[Any], sources_read: Callable[[], None]) -> None:
        raise ValueError("Failed extracting RPU from Dolby Vision stream")

    with pytest.raises(click.ClickException):
        run(tmp_path, monkeypatch, [base, dv], [Video.Range.HYBRID, Video.Range.DV], lambda videos: 0, hybrid)

    assert (tmp_path / "base.mp4").exists() and (tmp_path / "dv.mp4").exists()


@pytest.mark.parametrize(("made", "fix"), [("HDR10-DV-0p.mp4", False), ("HDR10-DV-0p.hevc", True)])
def test_the_mux_takes_the_file_that_the_hybrid_step_made_and_deletes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, made: str, fix: bool
) -> None:
    """Only raw H.265 takes the frame rate of the manifest, because an MP4 has timestamps."""
    base = video(tmp_path, "base", Video.Range.HDR10, hybrid_ingredient=True, hybrid_base_only=True)
    dv = video(tmp_path, "dv", Video.Range.DV, rpu_source=True, hybrid_base_only=True)
    seen: list[tuple[str, bool]] = []

    def hybrid(tracks: list[Any], sources_read: Callable[[], None]) -> None:
        (tmp_path / made).write_bytes(b"hybrid")

    def mux(videos: list[Video]) -> int:
        seen.extend((v.path.name, v.needs_duration_fix) for v in videos if v.path)
        return 0

    run(tmp_path, monkeypatch, [base, dv], [Video.Range.HYBRID], mux, hybrid)

    assert seen == [(made, fix)]
    assert not any((tmp_path / f"HDR10-DV-0p.{suffix}").exists() for suffix in ("mp4", "hevc"))


def test_a_failed_mux_deletes_the_hybrid_mp4(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = video(tmp_path, "base", Video.Range.HDR10, hybrid_ingredient=True, hybrid_base_only=True)
    dv = video(tmp_path, "dv", Video.Range.DV, rpu_source=True, hybrid_base_only=True)
    made = tmp_path / "HDR10-DV-0p.mp4"

    with pytest.raises(RunStopped):
        run(
            tmp_path,
            monkeypatch,
            [base, dv],
            [Video.Range.HYBRID],
            lambda videos: 2,
            lambda tracks, sources_read: made.write_bytes(b"hybrid") and None,
        )

    assert not made.exists()


def test_split_audio_keeps_the_video_until_its_last_mux_even_when_the_first_ends_before_the_next_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    only = video(tmp_path, "only")
    tracks = []
    for codec in (Audio.Codec.AAC, Audio.Codec.EC3):
        track = Audio(url=f"https://x.example/{codec.name}.m3u8", language="en", codec=codec, id_=codec.name)
        track.path = tmp_path / f"{codec.name}.mp4"
        track.path.write_bytes(b"audio")
        tracks.append(track)
    first_muxed = threading.Event()
    seen: list[bool] = []
    add_task = Progress.add_task

    def slow_second_task(self: Progress, description: str, *args: Any, **kwargs: Any) -> Any:
        if "EC3" in description:
            first_muxed.wait(DEADLINE)
            end = time.monotonic() + 1
            while (tmp_path / "only.mp4").exists() and time.monotonic() < end:
                time.sleep(0.01)
        return add_task(self, description, *args, **kwargs)

    def mux(videos: list[Video]) -> int:
        seen.append((tmp_path / "only.mp4").exists())
        first_muxed.set()
        return 0

    monkeypatch.setattr(Progress, "add_task", slow_second_task)
    run(tmp_path, monkeypatch, [only], [], mux, audio=tracks)

    assert seen == [True, True]
    assert not (tmp_path / "only.mp4").exists()
