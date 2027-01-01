"""Which DV track gives a hybrid its RPU: a DV track that the run delivers, else the lowest one as before."""

from __future__ import annotations

from typing import Any

import pytest

from tests.lang_selection.test_track_selection import episode, selection
from unshackle.core.mux_step import hybrid_plan
from unshackle.core.tracks import Video

R = Video.Range
HEVC, AV1 = Video.Codec.HEVC, Video.Codec.AV1


def video(id_: str, range_: Video.Range, height: int, codec: Video.Codec = HEVC, **attrs: Any) -> Video:
    return Video(
        id_=id_,
        url=f"https://cdn.example/{id_}",
        language="en",
        codec=codec,
        range_=range_,
        width=height * 16 // 9,
        height=height,
        bitrate=height * 10_000,
        **attrs,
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


@pytest.mark.parametrize("quality", [[2160], []], ids=["q2160", "no q"])
@pytest.mark.parametrize("ranges", [[R.DV, R.HYBRID], [R.HYBRID, R.DV]], ids=["DV,HYBRID", "HYBRID,DV"])
@pytest.mark.parametrize("carries", [{"hdr10_base": True}, {"hdr10plus": True}], ids=["hdr10_base", "hdr10plus"])
def test_a_delivered_finished_hybrid_is_the_rpu_source_of_a_built_hybrid(
    carries: dict[str, Any], ranges: list[Video.Range], quality: list[int]
) -> None:
    title = episode(video("dv-2160", R.DV, 2160, **carries), video("hdr-2160", R.HDR10, 2160))

    kept = selection(range_=ranges, quality=quality).select(title, False)

    videos = {v.id: v for v in kept.tracks.videos}  # type: ignore[union-attr]
    assert set(videos) == {"dv-2160", "hdr-2160"}
    dv, base = videos["dv-2160"], videos["hdr-2160"]
    assert dv.hybrid_ingredient and not dv.native_hybrid and not dv.hybrid_base_only
    assert base.hybrid_base_only
    assert hybrid_plan(list(videos.values()), False) == ([base], dv)


def test_a_delivered_finished_hybrid_replaces_the_lowest_dv_track() -> None:
    title = episode(
        video("dv-2160", R.DV, 2160, hdr10_base=True),
        video("dv-1080", R.DV, 1080, hdr10_base=True),
        video("hdr-2160", R.HDR10, 2160),
    )

    kept = selection(range_=[R.DV, R.HYBRID], quality=[2160]).select(title, False)

    assert {v.id for v in kept.tracks.videos} == {"dv-2160", "hdr-2160"}  # type: ignore[union-attr]
    assert [v.id for v in kept.tracks.videos if v.rpu_source] == ["dv-2160"]  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("ranges", "dv", "others"),
    [
        ([R.DV, R.HYBRID], {}, []),
        ([R.HYBRID], {}, [video("hdr-2160", R.HDR10, 2160)]),
        ([R.DV, R.HYBRID], {"fps": 24}, [video("hdr-2160", R.HDR10, 2160, fps=25)]),
        (
            [R.DV, R.HYBRID],
            {"fps": 24},
            [video("hdr10p-2160", R.HDR10P, 2160, fps=25), video("hdr-2160", R.HDR10, 2160, fps=24)],
        ),
        ([R.DV, R.HYBRID], {"codec": AV1}, [video("hdr-2160", R.HDR10, 2160)]),
    ],
    ids=["no base", "hybrid alone", "other frame rate", "first base range at another frame rate", "AV1 DV"],
)
def test_a_finished_hybrid_stays_the_hybrid_without_a_base_for_its_rpu(
    ranges: list[Video.Range], dv: dict[str, Any], others: list[Video]
) -> None:
    title = episode(video("dv-2160", R.DV, 2160, **{"hdr10_base": True, **dv}), *others)

    kept = selection(range_=ranges).select(title, False)

    assert [(v.id, v.native_hybrid) for v in kept.tracks.videos] == [("dv-2160", True)]  # type: ignore[union-attr]
    assert hybrid_plan(kept.tracks.videos, False)[0] == []  # type: ignore[union-attr]


@pytest.mark.parametrize("base", [[], [video("hdr-2160", R.HDR10, 2160)]], ids=["composite only", "beside a base"])
def test_a_composite_is_the_hybrid_beside_a_delivered_finished_hybrid(base: list[Video]) -> None:
    title = episode(
        video("dv-2160", R.DV, 2160, hdr10plus=True),
        video("composite-2160", R.HDR10, 2160, dv_compatible_bitstream=True),
        *base,
    )

    kept = selection(range_=[R.DV, R.HYBRID]).select(title, False)

    assert sorted((v.id, v.native_hybrid) for v in kept.tracks.videos) == [  # type: ignore[union-attr]
        ("composite-2160", True),
        ("dv-2160", False),
    ]


@pytest.mark.parametrize(
    ("ranges", "files"),
    [
        ([R.HYBRID, R.HDR10], {"composite-2160", "hdr-2160"}),
        ([R.HYBRID, R.HDR10, R.DV, R.SDR], {"composite-2160", "hdr-2160", "dv-2160", "sdr-2160"}),
    ],
    ids=["hybrid hdr10", "four files"],
)
def test_a_composite_is_only_the_hybrid_and_each_other_range_takes_its_own_track(
    ranges: list[Video.Range], files: set[str]
) -> None:
    composite = video("composite-2160", R.HDR10, 2160, dv_compatible_bitstream=True)
    composite.bitrate = 30_000_000
    title = episode(composite, *ladder())

    kept = selection(range_=ranges, quality=[2160]).select(title, False)

    assert {v.id for v in kept.tracks.videos} == files  # type: ignore[union-attr]
    assert [v.id for v in kept.tracks.videos if v.native_hybrid] == ["composite-2160"]  # type: ignore[union-attr]
    assert not any(v.hybrid_base_only for v in kept.tracks.videos)  # type: ignore[union-attr]


def test_a_title_with_no_other_hdr10_track_writes_the_composite_once() -> None:
    title = episode(
        video("composite-2160", R.HDR10, 2160, dv_compatible_bitstream=True), video("sdr-2160", R.SDR, 2160)
    )

    kept = selection(range_=[R.HYBRID, R.HDR10, R.SDR]).select(title, False)

    assert {v.id for v in kept.tracks.videos} == {"composite-2160", "sdr-2160"}  # type: ignore[union-attr]
