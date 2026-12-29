"""The mux step of a title: a failed mkvmerge, the hybrid loop and the sidecar files."""

import logging
from copy import copy
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest

from tests.core.test_atmos_naming import media_info
from tests.core.test_tool_failed import stub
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


def stub_muxer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    """Replace mkvmerge and MP4Box with the shell script."""
    if not Path("/bin/sh").exists():
        pytest.skip("needs a POSIX shell for the muxer stub")
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    muxer = stub(tmp_path, "muxer", script)
    monkeypatch.setattr(binaries, "MKVToolNix", muxer)
    monkeypatch.setattr(binaries, "MP4Box", muxer)
    monkeypatch.setattr(tracks_module, "file_track_ids", lambda path: {"video": 0})


def mux(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str, *videos: Video) -> None:
    stub_muxer(tmp_path, monkeypatch, script)
    run(tmp_path, *(videos or [video("v")]))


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
    assert (tmp_path / "v.mp4").exists()


def test_a_killed_muxer_stops_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(RunStopped) as raised:
        mux(tmp_path, monkeypatch, "kill -9 $$")

    assert raised.value.reason == "mkvmerge failed (signal 9)"


@pytest.mark.parametrize(
    ("script", "stereo", "reason"),
    [
        ("exit 0", False, "mkvmerge failed (exit 0): wrote no file"),
        ("echo '#GUI#warning a minor thing'\nexit 1", False, "mkvmerge failed (exit 1): wrote no file"),
        ("echo '#GUI#error a bad thing'\nexit 0", False, "mkvmerge failed (exit 0): a bad thing"),
        ("exit 0", True, "MP4Box failed (exit 0): wrote no file"),
    ],
)
def test_a_muxer_that_writes_no_file_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str, stereo: bool, reason: str
) -> None:
    rpu = tmp_path / "RPU.bin"
    rpu.write_bytes(b"rpu")
    track = video("v")
    track.stereo = stereo
    with pytest.raises(RunStopped) as raised:
        mux(tmp_path, monkeypatch, script, track)

    assert raised.value.reason == reason
    assert not rpu.exists()
    assert track.path and track.path.exists()


@pytest.mark.parametrize(
    ("uhd", "fhd", "reason"),
    [
        (': > "${0%/*}/uhd.muxed.1.mkv"', "exit 0", "mkvmerge failed (exit 0): wrote no file"),
        ("exit 0", "exit 2", "mkvmerge failed (exit 2)"),
    ],
    ids=["one-file-missing", "a-failing-exit-comes-first"],
)
def test_one_failed_file_of_a_title_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uhd: str, fhd: str, reason: str
) -> None:
    script = f'case "$*" in *uhd.muxed*) {uhd};; *) {fhd};; esac'
    with pytest.raises(RunStopped) as raised:
        mux(tmp_path, monkeypatch, script, video("uhd"), video("fhd", height=1080))

    assert raised.value.reason == reason


def test_a_path_line_with_the_word_progress_is_not_a_percentage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = "echo \"The file '/x/in.progress/out.mkv' has been opened for writing.\"\necho '#GUI#progress 42%'"
    stub_muxer(tmp_path, monkeypatch, script)
    track = video("v")
    track.path = tmp_path / "v.mp4"
    track.path.write_bytes(b"video")
    seen: list[int] = []

    _, returncode, errors = Tracks([track]).mux(
        "Some Movie", progress=partial(lambda total, completed: seen.append(completed))
    )

    assert (returncode, errors, seen) == (0, [], [42])


def test_a_warning_of_an_mp4_mux_names_mp4box(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def mp4_mux(self: Tracks, *args: Any, output_path: Path, **kwargs: Any) -> tuple[Path, int, list[str]]:
        output_path.with_suffix(".mp4").write_bytes(b"mp4")
        return output_path.with_suffix(".mp4"), 1, []

    monkeypatch.setattr(Tracks, "mux", mp4_mux)
    mux(tmp_path, monkeypatch, "exit 0")

    assert "MP4Box had at least one warning or error, continuing anyway..." in caplog.messages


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
        output_path.write_bytes(b"muxed")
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

    def step(tracks: list[Video], source: str, output_name: str, sources_read: Any = None) -> str | None:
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
    assert {path for path in tmp_path.rglob("*") if path.is_file()} == set(muxed)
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


def sidecar_writer(calls: list[tuple[str, Path]], *tails: str) -> Any:
    def write(base: str, folder: Path) -> list[Path]:
        calls.append((base, folder))
        paths = [folder / f"{base}{tail}" for tail in tails or [".en.srt"]]
        for path in paths:
            path.write_text(f"cue{path.name.removeprefix(base)}")
        return paths

    return write


def test_the_sidecars_of_a_split_audio_mux_are_written_once_and_copied_for_the_second_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, muxed: dict[Path, list[Any]]
) -> None:
    monkeypatch.setattr(config, "output_template", {"movies": "{title}.{audio}"})
    monkeypatch.setattr(config, "folder_templates", {"movies": "{audio}"})
    tracks = [video("v"), audio(Audio.Codec.AAC), audio(Audio.Codec.FLAC)]
    calls: list[tuple[str, Path]] = []

    outputs, sidecars = run(tmp_path, *tracks, split_audio=True, write_sidecars=sidecar_writer(calls))

    out = tmp_path / "out"
    assert [final for _, final in outputs] == [out / "AAC" / "Some.Movie.AAC.mkv", out / "FLAC" / "Some.Movie.FLAC.mkv"]
    assert calls == [("Some.Movie.AAC", out / "AAC")]
    copied = out / "FLAC" / "Some.Movie.FLAC.en.srt"
    assert sidecars == {outputs[0][0]: [out / "AAC" / "Some.Movie.AAC.en.srt"], outputs[1][0]: [copied]}
    assert copied.read_text() == "cue.en.srt"


AAC, FLAC = Audio.Codec.AAC, Audio.Codec.FLAC


@pytest.mark.parametrize(
    ("heights", "codecs", "on_disk", "stems"),
    [
        ([2160], [AAC], [], ["Some.Movie.v1.5"]),
        ([2160], [AAC, FLAC], [], ["Some.Movie.v1.5", "Some.Movie.v1.5.FLAC"]),
        ([2160, 1080], [], [], ["Some.Movie.v1.5", "Some.Movie.v1.5.2"]),
        (
            [2160, 1080],
            [AAC, FLAC],
            [],
            ["Some.Movie.v1.5", "Some.Movie.v1.5.FLAC", "Some.Movie.v1.5.AAC", "Some.Movie.v1.5.FLAC.2"],
        ),
        ([2160], [AAC, FLAC], ["Some.Movie.v1.5.mkv"], ["Some.Movie.v1.5.AAC", "Some.Movie.v1.5.FLAC"]),
    ],
    ids=["one", "split-audio", "two-videos", "split-audio-two-videos", "split-audio-on-disk"],
)
def test_each_muxed_file_of_one_name_has_sidecars_of_its_own_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    muxed: dict[Path, list[Any]],
    heights: list[int],
    codecs: list[Audio.Codec],
    on_disk: list[str],
    stems: list[str],
) -> None:
    monkeypatch.setattr(config, "output_template", {"movies": "{title}.v1.5"})
    monkeypatch.setattr(config, "folder_templates", {})
    monkeypatch.setattr(config, "folder_template", "")
    out = tmp_path / "out"
    out.mkdir()
    for name in on_disk:
        (out / name).touch()
    tracks = [*(video(f"v{height}", height=height) for height in heights), *map(audio, codecs)]
    calls: list[tuple[str, Path]] = []

    outputs, sidecars = run(tmp_path, *tracks, split_audio=bool(codecs), write_sidecars=sidecar_writer(calls))

    assert [final for _, final in outputs] == [out / f"{stem}.mkv" for stem in stems]
    assert [sidecars[path] for path, _ in outputs] == [[out / f"{stem}.en.srt"] for stem in stems]
    assert calls == [(stems[0], out)]
    assert {path.read_text() for path in out.glob("*.srt")} == {"cue.en.srt"}


def test_a_sidecar_of_a_numbered_file_does_not_replace_a_numbered_sidecar_of_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, muxed: dict[Path, list[Any]]
) -> None:
    """The second English sidecar of Name.mkv and the first one of Name.2.mkv both want Name.2.en.srt."""
    monkeypatch.setattr(config, "output_template", {"movies": "{title}"})
    monkeypatch.setattr(config, "folder_templates", {})
    monkeypatch.setattr(config, "folder_template", "")
    write = sidecar_writer([], ".en.srt", ".2.en.srt")

    outputs, sidecars = run(tmp_path, video("uhd"), video("fhd", height=1080), write_sidecars=write)

    files = [sidecars[path] for path, _ in outputs]
    assert [[path.read_text() for path in paths] for paths in files] == [["cue.en.srt", "cue.2.en.srt"]] * 2
    assert len({path for paths in files for path in paths}) == 4
    assert all(path.name.startswith("Some.Movie.2.") for path in files[1])
