"""Unit tests for the path from the DV fixup to the hybrid step, which must read the
container file and not the raw stream."""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.core.test_hls_keys import decoded
from tests.core.test_hls_merge_segments import blocks
from tests.core.test_hls_merge_segments import dovi_clips as dovi_clips  # noqa: F401
from tests.core.test_hls_merge_segments import dv_records, ffmpeg, rpu_frames
from unshackle.core import binaries
from unshackle.core import temp as temp_module
from unshackle.core.config import config
from unshackle.core.manifests.hls import HLS
from unshackle.core.mux_step import hybrid_source_tracks, mux_title
from unshackle.core.placement import Placement
from unshackle.core.titles import Movie
from unshackle.core.tracks import Video
from unshackle.core.tracks import dv_fixup as dv_fixup_mod
from unshackle.core.tracks.dv_fixup import apply_dv_fixup
from unshackle.core.tracks.dv_signal import DVSignal, free_dvvc, read_dv

pytestmark = pytest.mark.unit


def fake_video(tmp_path: Path, track_id: str, range_: Video.Range, height: int = 2160) -> Any:
    path = tmp_path / f"{track_id}.mp4"
    path.write_bytes(b"x")
    return SimpleNamespace(
        id=track_id,
        path=path,
        height=height,
        range=range_,
        codec=Video.Codec.HEVC,
        dv_compatible_bitstream=True,
        in_band_join=False,
    )


@pytest.fixture
def fake_demux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dv_fixup_mod, "FFMPEG", "ffmpeg")
    monkeypatch.setattr(dv_fixup_mod, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(dv_fixup_mod, "run_step", lambda args, **k: Path(args[-1]).write_bytes(b"y"))


@pytest.mark.parametrize("keep_source", [False, True])
def test_dv_fixup_keeps_the_source_on_request(fake_demux: None, tmp_path: Path, keep_source: bool) -> None:
    video = fake_video(tmp_path, "abc", Video.Range.HDR10P)
    video.id = "a/../../../outside"
    source = video.path

    kept = apply_dv_fixup(video, keep_source=keep_source)

    assert video.path == tmp_path / "abc.dv.hevc"
    assert source.exists() is keep_source
    assert kept == (source if keep_source else None)


def test_a_file_that_another_program_locks_takes_the_demux(
    fake_demux: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The in-place write of free_dvvc fails on Windows while a virus scanner holds the file."""

    def locked(path: Path) -> None:
        raise PermissionError(13, "The process cannot access the file")

    monkeypatch.setattr(dv_fixup_mod, "read_dv", lambda path: DVSignal(box=True, rpu=False))
    monkeypatch.setattr(dv_fixup_mod, "free_dvvc", locked)
    video = fake_video(tmp_path, "EXAMPLE", Video.Range.HDR10)

    with caplog.at_level("DEBUG", logger="dv-fixup"):
        apply_dv_fixup(video)

    assert video.path == tmp_path / "EXAMPLE.dv.hevc" and "Could not read the DV signalling" in caplog.text


def test_dv_fixup_that_falls_back_keeps_nothing(
    fake_demux: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed fixup leaves the track on its source, so there is no second file to clean up."""

    def failed_demux(args: list[Any], **kwargs: Any) -> None:
        raise RuntimeError("ffmpeg failed")

    monkeypatch.setattr(dv_fixup_mod, "run_step", failed_demux)
    video = fake_video(tmp_path, "abc", Video.Range.HDR10P)
    source = video.path

    assert apply_dv_fixup(video, keep_source=True) is None
    assert video.path == source and source.exists()


def test_hybrid_step_reads_the_container_after_the_fixup(fake_demux: None, tmp_path: Path) -> None:
    base = fake_video(tmp_path, "base", Video.Range.HDR10P)
    dv = fake_video(tmp_path, "dv", Video.Range.DV)
    container = apply_dv_fixup(base, keep_source=True)
    assert container is not None

    hybrid_base, hybrid_dv = hybrid_source_tracks(base, dv, container)

    assert base.path == tmp_path / "base.dv.hevc"
    assert hybrid_base.path == tmp_path / "base.mp4"
    assert hybrid_dv.path == dv.path


VUI_FIX = "hevc_metadata=colour_primaries=9:transfer_characteristics=16:matrix_coefficients=9"


def joined(tmp_path: Path, clips: dict[str, Path], names: tuple[str, ...], **flags: Any) -> tuple[Video, list[str]]:
    """A video of `names` joined as HLS merge blocks, with the colour fix that dl runs before the mux, and its frames."""
    folder = tmp_path / f"{len(list(tmp_path.iterdir()))}"
    folder.mkdir()
    sources = blocks(folder, clips, names)
    frames = [frame for source in sources for frame in decoded(source)]
    video = Video(
        f"https://example.com/{folder.name}.m3u8", "en", codec=Video.Codec.HEVC, width=640, height=360, **flags
    )
    video.path = folder / "Video.mp4"
    video.in_band_join = HLS.merge_segments(sources, video.path)
    video.repackage(VUI_FIX)
    return video, frames


def muxed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, videos: list[Video], range_: Video.Range) -> Path:
    """The file that mux_title makes of `videos`, with its raw H.265 stream next to it."""
    monkeypatch.setattr(config.directories, "temp", tmp_path / "temp", raising=False)
    monkeypatch.setattr(temp_module, "LOW_FREE_SPACE", 0)
    (tmp_path / "temp").mkdir()
    movie = Movie(id_="movie-0001", service=type("EXAMPLE", (), {}), name="Some Movie", year=2024)
    for video in videos:
        movie.tracks.add(video)
    outputs, _ = mux_title(
        movie,
        Placement(movie, root=tmp_path / "out", no_folder=True, no_source=True, sample=False),
        log=logging.getLogger("dl"),
        service_tag="EXAMPLE",
        split_audio=None,
        merge_video=None,
        audio_expected=False,
        skip_subtitles=True,
        quality=[],
        range_=[range_],
        vcodec=[],
        generate_dv=False,
        progress_sink=None,
        write_sidecars=None,
    )
    [(output, _)] = outputs
    ffmpeg("-i", output, "-c:v", "copy", "-f", "hevc", output.with_suffix(".hevc"))
    return output


def parameter_sets(path: Path) -> set[int]:
    """The NAL types in the hvcC that a Matroska file has for its video."""
    run = subprocess.run([str(binaries.MKVToolNix), "-J", str(path)], check=True, capture_output=True)  # nosec B603
    hvcc = bytes.fromhex(json.loads(run.stdout)["tracks"][0]["properties"]["codec_private_data"])
    found, at = set(), 23
    for _ in range(hvcc[22]):
        found.add(hvcc[at] & 63)
        count, at = int.from_bytes(hvcc[at + 1 : at + 3], "big"), at + 3
        for _ in range(count):
            at += 2 + int.from_bytes(hvcc[at : at + 2], "big")
    return found


@pytest.mark.parametrize("box", [True, False], ids=["box", "no box"])
@pytest.mark.parametrize("names", [("dv-a", "dv-c", "dv-a"), ("dv-a", "dv-a", "dv-a")], ids=["in band", "equal"])
def test_a_joined_dv_composite_track_keeps_every_frame_and_rpu_through_the_mux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dovi_clips: dict[str, Path], names: tuple[str, ...], box: bool
) -> None:
    """With no dvvC box, the DV fixup takes the joined file as a raw H.265 stream. The leading pictures of each
    open-GOP CRA must survive the parameter sets of the hvcC, also after the colour fix writes them there again. With
    the box, the MP4 goes to mkvmerge and must keep those parameter sets."""
    video, frames = joined(tmp_path, dovi_clips, names, range_=Video.Range.HDR10, dv_compatible_bitstream=True)
    assert video.path is not None
    if not box:
        free_dvvc(video.path)
    assert read_dv(video.path) == DVSignal(box=box, rpu=True)
    demuxed: list[Any] = []
    run_step = dv_fixup_mod.run_step
    monkeypatch.setattr(dv_fixup_mod, "run_step", lambda args, **k: (demuxed.append(args), run_step(args, **k)))

    output = muxed(tmp_path, monkeypatch, [video], Video.Range.HDR10)

    assert len(demuxed) == (not box) and parameter_sets(output) >= {32, 33, 34}
    assert decoded(output) == frames
    assert rpu_frames(output.with_suffix(".hevc")) == f"Frames: {len(frames)}"
    assert dv_records(output) == ["8.1"]


def test_a_hybrid_of_joined_open_gop_tracks_keeps_every_frame_and_rpu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dovi_clips: dict[str, Path]
) -> None:
    """The hybrid takes the base as a raw H.265 stream, so its RPUs fit the wrong frames when the leading pictures
    of an open-GOP CRA are lost."""
    base, frames = joined(tmp_path, dovi_clips, ("hdr-a", "hdr-c", "hdr-a"), range_=Video.Range.HDR10)
    dv, _ = joined(tmp_path, dovi_clips, ("dv-a", "dv-a", "dv-a"), range_=Video.Range.DV)
    for video in (base, dv):
        video.hybrid_ingredient = video.hybrid_base_only = True

    output = muxed(tmp_path, monkeypatch, [base, dv], Video.Range.HYBRID)

    assert decoded(output) == frames
    assert rpu_frames(output.with_suffix(".hevc")) == f"Frames: {len(frames)}"
    assert dv_records(output) == ["8.1"]


def test_a_hev1_file_with_its_parameter_sets_only_in_the_hvcc_keeps_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dovi_clips: dict[str, Path]
) -> None:
    """A service can send hev1 with no parameter sets in band, so the hev1 tag alone allows no cut."""
    video = Video("https://example.com/v.m3u8", "en", codec=Video.Codec.HEVC, range_=Video.Range.HDR10)
    video.dv_compatible_bitstream = True
    video.path = tmp_path / "Video.mp4"
    ffmpeg(
        "-i", dovi_clips["dv-a"], "-c", "copy", "-bsf:v", "filter_units=remove_types=32|33|34", "-tag:v", "hev1",
        video.path,
    )  # fmt: skip
    assert read_dv(video.path) == DVSignal(box=False, rpu=True), "the file must take the demux"

    output = muxed(tmp_path, monkeypatch, [video], Video.Range.HDR10)

    assert decoded(output) == decoded(dovi_clips["dv-a"])
