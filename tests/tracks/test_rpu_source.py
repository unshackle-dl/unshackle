"""Which DV track gives a hybrid its RPU: a DV track that the run delivers, else the lowest one as before."""

from __future__ import annotations

import pytest

from tests.lang_selection.test_track_selection import episode, selection
from unshackle.core.mux_step import hybrid_plan
from unshackle.core.tracks import Video

R = Video.Range
HEVC, AV1 = Video.Codec.HEVC, Video.Codec.AV1


def video(id_: str, range_: Video.Range, height: int, codec: Video.Codec = HEVC, stereo: bool = False) -> Video:
    return Video(
        id_=id_,
        url=f"https://cdn.example/{id_}",
        language="en",
        codec=codec,
        range_=range_,
        width=height * 16 // 9,
        height=height,
        bitrate=height * 10_000,
        stereo=stereo,
    )


def ladder(*extra: Video) -> list[Video]:
    return [
        video("hdr-2160", R.HDR10, 2160),
        video("hdr-1080", R.HDR10, 1080),
        video("dv-2160", R.DV, 2160),
        video("dv-1080", R.DV, 1080),
        video("dv-360", R.DV, 360),
        video("sdr-2160", R.SDR, 2160),
        *extra,
    ]


@pytest.mark.parametrize(
    ("ranges", "quality", "worst", "videos", "rpu_source"),
    [
        ([R.HYBRID], [], False, {"hdr-2160", "dv-360"}, None),
        ([R.HYBRID, R.HDR10], [], False, {"hdr-2160", "dv-360"}, None),
        ([R.HYBRID, R.DV], [], False, {"hdr-2160", "dv-2160"}, "dv-2160"),
        ([R.HYBRID, R.DV, R.HDR10, R.SDR], [], False, {"hdr-2160", "dv-2160", "sdr-2160"}, "dv-2160"),
        ([R.HYBRID, R.DV], [2160, 1080], False, {"hdr-2160", "hdr-1080", "dv-2160", "dv-1080"}, "dv-1080"),
        ([R.HYBRID, R.DV], [1080], True, {"hdr-1080", "dv-1080"}, "dv-1080"),
    ],
    ids=["hybrid", "hybrid hdr10", "hybrid dv", "four files", "two resolutions", "worst"],
)
def test_a_delivered_dv_track_replaces_the_lowest_one(
    ranges: list[Video.Range], quality: list[int], worst: bool, videos: set[str], rpu_source: str | None
) -> None:
    title = episode(*ladder())

    kept = selection(range_=ranges, quality=quality, worst=worst).select(title, False)

    assert {v.id for v in kept.tracks.videos} == videos  # type: ignore[union-attr]
    assert [v.id for v in kept.tracks.videos if v.rpu_source] == ([rpu_source] if rpu_source else [])  # type: ignore[union-attr]
    _, matching_dv = hybrid_plan([v for v in title.tracks.videos if v.hybrid_ingredient or v.rpu_source], False)
    assert matching_dv and matching_dv.id == (rpu_source or "dv-360")


@pytest.mark.parametrize(
    "delivered", [video("dv-3d", R.DV, 2160, stereo=True), video("dv-av1", R.DV, 2160, AV1)], ids=["3D", "AV1"]
)
def test_a_dv_track_that_dovi_tool_cannot_read_leaves_the_lowest_one(delivered: Video) -> None:
    title = episode(video("hdr-2160", R.HDR10, 2160), delivered, video("dv-360", R.DV, 360))

    kept = selection(range_=[R.HYBRID, R.DV]).select(title, False)

    assert {v.id for v in kept.tracks.videos} == {"hdr-2160", delivered.id, "dv-360"}  # type: ignore[union-attr]
    assert not any(v.rpu_source for v in title.tracks.videos)


def test_a_single_dv_track_is_both_the_file_and_the_ingredient() -> None:
    title = episode(video("hdr-2160", R.HDR10, 2160), video("dv-2160", R.DV, 2160))

    kept = selection(range_=[R.HYBRID, R.DV]).select(title, False)

    dv = next(v for v in kept.tracks.videos if v.id == "dv-2160")  # type: ignore[union-attr]
    assert dv.hybrid_ingredient and not dv.hybrid_base_only and not dv.rpu_source


def test_a_second_selection_starts_without_the_rpu_source() -> None:
    videos = ladder()
    title = episode(*videos)
    selection(range_=[R.HYBRID, R.DV]).select(title, False)
    assert any(v.rpu_source for v in videos)
    title.tracks.videos = list(videos)

    selection(range_=[R.HYBRID]).select(title, False)

    assert not any(v.rpu_source for v in videos)
