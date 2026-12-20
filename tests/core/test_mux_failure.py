"""The mux step of a title: a failed mkvmerge, the hybrid loop and the sidecar files."""

import logging
from copy import copy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest

from tests.core.test_atmos_naming import media_info
from unshackle.core import binaries, mux_step
from unshackle.core import temp as temp_module
from unshackle.core.config import config
from unshackle.core.mux_step import mux_title
from unshackle.core.placement import Placement
from unshackle.core.run_plan import RunStopped
from unshackle.core.titles import Movie
from unshackle.core.tracks import Audio, Tracks, Video
from unshackle.core.tracks import tracks as tracks_module


@pytest.fixture(autouse=True)
def roomy_temp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(temp_module, "LOW_FREE_SPACE", 0)


def video(id_: str, range_: Video.Range = Video.Range.SDR, height: int = 2160) -> Video:
    return Video(
        url=f"https://x.example/{id_}.m3u8",
        language="en",
        codec=Video.Codec.HEVC,
        range_=range_,
        height=height,
        id_=id_,
    )


def audio(codec: Audio.Codec) -> Audio:
    return Audio(url=f"https://x.example/{codec.name}.m3u8", language="en", codec=codec, id_=codec.name)


def run(tmp_path: Path, *tracks: Video | Audio, **options: Any) -> Any:
    """What mux_title returns for a movie with these tracks, each with a file in the temp folder."""
    movie = Movie(id_="movie-0001", service=type("EXAMPLE", (), {}), name="Some Movie", year=2024)
    for track in tracks:
        track.path = tmp_path / f"{track.id}.mp4"
        track.path.write_bytes(b"track")
        movie.tracks.add(track)
    defaults: dict[str, Any] = dict(
        log=logging.getLogger("dl"),
        service_tag="EXAMPLE",
        split_audio=None,
        merge_video=None,
        audio_expected=False,
        skip_subtitles=True,
        quality=[],
        range_=[],
        vcodec=[],
        generate_dv=False,
        progress_sink=None,
        write_sidecars=None,
    )
    placement = Placement(movie, root=tmp_path / "out", no_folder=False, no_source=True, sample=False)
    return mux_title(movie, placement, **defaults | options)


def mux(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    if not Path("/bin/sh").exists():
        pytest.skip("needs a POSIX shell for the mkvmerge stub")
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    stub = tmp_path / "mkvmerge"
    stub.write_text(f"#!/bin/sh\n{script}\n")
    stub.chmod(0o755)
    monkeypatch.setattr(binaries, "MKVToolNix", stub)
    monkeypatch.setattr(tracks_module, "file_track_ids", lambda path: {"video": 0})
    run(tmp_path, video("v"))


def test_a_write_error_is_the_reason_of_the_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    error = "The drive may be full. Exception details: No space left to write to"
    with pytest.raises(RunStopped) as raised:
        mux(tmp_path, monkeypatch, f"echo '#GUI#warning a minor thing'\necho '#GUI#error {error}'\nexit 2")

    assert raised.value.reason == f"mkvmerge failed (exit 2): {error}"
    assert [r.levelno for r in caplog.records if r.name == "dl" and r.levelno > logging.DEBUG] == [logging.WARNING]


def test_a_failure_with_no_error_line_names_the_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RunStopped) as raised:
        mux(tmp_path, monkeypatch, "exit 2")

    assert raised.value.reason == "mkvmerge failed (exit 2)"


def test_a_killed_muxer_stops_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RunStopped) as raised:
        mux(tmp_path, monkeypatch, "kill -9 $$")

    assert raised.value.reason == "mkvmerge failed (signal 9)"


def test_the_stop_names_a_nearly_full_temp_volume_read_before_the_temp_files_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rpu = tmp_path / "RPU.bin"
    rpu.write_bytes(b"rpu")
    seen: list[bool] = []

    def usage(path: Any) -> Any:
        seen.append(rpu.exists())
        return SimpleNamespace(free=38_000_000)

    monkeypatch.setattr(temp_module, "LOW_FREE_SPACE", 1024**3)
    monkeypatch.setattr(temp_module.shutil, "disk_usage", usage)
    with pytest.raises(RunStopped) as raised:
        mux(tmp_path, monkeypatch, "exit 2")

    assert raised.value.reason == f"mkvmerge failed (exit 2), 38.0 MB free on {tmp_path}"
    assert seen == [True]
    assert not rpu.exists()


@pytest.fixture
def muxed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[Path, list[Any]]:
    """The tracks of each muxed file as the muxer got them; MediaInfo shows their audio."""
    files: dict[Path, list[Any]] = {}

    def record(self: Tracks, *args: Any, output_path: Path, **kwargs: Any) -> tuple[Path, int, list[str]]:
        files[output_path] = [copy(track) for track in self]
        return output_path, 0, []

    def parse(path: Path) -> Any:
        return media_info(*(track.id for track in files[path] if isinstance(track, Audio)))

    monkeypatch.setattr(Tracks, "mux", record)
    monkeypatch.setattr(mux_step, "MediaInfo", SimpleNamespace(parse=parse))
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    return files


def stub_hybrid_step(monkeypatch: pytest.MonkeyPatch, *failing: int) -> list[list[str]]:
    """Replace the hybrid step, which then fails at these heights; the track ids of each call."""
    steps: list[list[str]] = []

    def step(tracks: list[Video], source: str, output_name: str) -> str | None:
        steps.append([track.id for track in tracks])
        (config.directories.temp / output_name).write_bytes(b"hevc")
        return "dovi_tool failed" if tracks[0].height in failing else None

    monkeypatch.setattr(mux_step, "hybrid_step_error", step)
    return steps


def test_a_hybrid_is_muxed_apart_from_the_file_of_its_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, muxed: dict[Path, list[Any]]
) -> None:
    steps = stub_hybrid_step(monkeypatch)
    base, dv = video("base", Video.Range.HDR10), video("dv", Video.Range.DV, 360)
    Tracks.flag_hybrid_ingredients([base, dv], [base])

    outputs, _ = run(tmp_path, base, dv, range_=[Video.Range.HYBRID, Video.Range.HDR10])

    assert steps == [["base", "dv"]]
    assert not list(tmp_path.iterdir())
    assert [[(t.path.name, t.range, t.needs_duration_fix) for t in muxed[path]] for path, _ in outputs] == [
        [("base.mp4", Video.Range.HDR10, False)],
        [("HDR10-DV-2160p.hevc", Video.Range.DV, True)],
    ]


def test_a_failed_resolution_leaves_the_other_files_of_the_title(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    muxed: dict[Path, list[Any]],
) -> None:
    stub_hybrid_step(monkeypatch, 2160)
    uhd, fhd = video("uhd", Video.Range.HDR10), video("fhd", Video.Range.HDR10, 1080)
    dv = video("dv", Video.Range.DV, 360)
    Tracks.flag_hybrid_ingredients([uhd, fhd, dv], [])

    tracks = [uhd, fhd, dv, video("sdr"), audio(Audio.Codec.AAC)]
    outputs, _ = run(tmp_path, *tracks, range_=[Video.Range.HYBRID, Video.Range.SDR])

    assert [[t.path.name for t in muxed[path]] for path, _ in outputs] == [
        ["sdr.mp4", "AAC.mp4"],
        ["HDR10-DV-1080p.hevc", "AAC.mp4"],
    ]
    errors = [r.getMessage() for r in caplog.records if r.name == "dl" and r.levelno == logging.ERROR]
    assert len(errors) == 1 and "2160p" in errors[0] and "dovi_tool failed" in errors[0]


def test_a_title_with_no_hybrid_stops_and_leaves_no_hybrid_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, muxed: dict[Path, list[Any]]
) -> None:
    steps = stub_hybrid_step(monkeypatch, 2160)
    base, dv = video("base", Video.Range.HDR10), video("dv", Video.Range.DV, 360)
    Tracks.flag_hybrid_ingredients([base, dv], [])

    with pytest.raises(click.ClickException):
        run(tmp_path, base, dv, range_=[Video.Range.HYBRID])

    assert steps and not list(tmp_path.glob("*.hevc"))


def test_a_native_hybrid_counts_as_made(tmp_path: Path, muxed: dict[Path, list[Any]]) -> None:
    native = video("native", Video.Range.DV)
    native.native_hybrid = True
    Tracks.flag_hybrid_ingredients([native], [])

    outputs, _ = run(tmp_path, native, range_=[Video.Range.HYBRID])

    assert [[t.id for t in muxed[path]] for path, _ in outputs] == [["native"]]


def sidecar_writer(calls: list[tuple[str, Path]]) -> Any:
    def write(base: str, folder: Path) -> list[Path]:
        calls.append((base, folder))
        path = folder / f"{base}.en.srt"
        path.write_text("cue")
        return [path]

    return write


def test_the_sidecars_of_a_split_audio_mux_are_written_once_and_copied_for_the_second_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, muxed: dict[Path, list[Any]]
) -> None:
    monkeypatch.setattr(config, "output_template", {"movies": "{title}.{audio}"})
    monkeypatch.setattr(config, "folder_templates", {"movies": "{audio}"})
    tracks = [video("v"), audio(Audio.Codec.AAC), audio(Audio.Codec.FLAC)]
    calls: list[tuple[str, Path]] = []

    outputs, sidecars = run(tmp_path, *tracks, split_audio=True, write_sidecars=sidecar_writer(calls))

    assert [codec for _, codec in outputs] == [Audio.Codec.AAC, Audio.Codec.FLAC]
    out = tmp_path / "out"
    assert calls == [("Some.Movie.AAC", out / "AAC")]
    copied = out / "FLAC" / "Some.Movie.FLAC.en.srt"
    assert sidecars == {outputs[0][0]: [out / "AAC" / "Some.Movie.AAC.en.srt"], outputs[1][0]: [copied]}
    assert copied.read_text() == "cue"


def test_two_muxed_files_of_one_name_keep_the_sidecar_of_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, muxed: dict[Path, list[Any]]
) -> None:
    monkeypatch.setattr(config, "output_template", {})
    monkeypatch.setattr(config, "folder_templates", {})
    monkeypatch.setattr(config, "folder_template", "")
    tracks = [video("v"), audio(Audio.Codec.AAC), audio(Audio.Codec.FLAC)]

    outputs, sidecars = run(tmp_path, *tracks, split_audio=True, write_sidecars=sidecar_writer([]))

    sidecar = tmp_path / "out" / "Some Movie (2024).en.srt"
    assert len(outputs) == 2 and sidecars[outputs[0][0]] == [sidecar]
    assert sidecar.read_text() == "cue"
