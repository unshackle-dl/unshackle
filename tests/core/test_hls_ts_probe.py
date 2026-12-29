"""The size and codec that the HLS TS probe reads from the SPS of a segment."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
import requests

from tests.core.key_resolver import fake_response
from unshackle.core.manifests.hls import HLS
from unshackle.core.tracks import Video

HEVC_1080P = "420101016000000300900000030000030078a003c08010e596566924caf0168080000003008000000c84"
HEVC_1080P_3_SUB_LAYERS = (
    "4201040160000003009000000300000300780000a003c08010e5965652b295964932bc05a02000000300200000030321"
)
HEVC_1080P_SUB_LAYER_LEVELS = (
    "420104016000000300900000030000030078f000"
    "01600000030090000003000003005d"
    "0160000003009000000300000300"
    "5da003c08010e596566924caf0168080000003008000000c84"
)
HEVC_1918X1078 = "420101016000000300900000030000030078a003c08010e75596566924caf0168080000003008000000c84"
H264_1080P = "67640028acd940780227e5c044000003000400000300c83c60c658"
H264_1080I = "67640028acd94078044fde0220000003002000000643e2c5b2c0"
H264_1080I_422 = "677a0028bcd94078044fcb808800000300080000030190f8b16cb0"
H264_1080P_SCALING_LISTS = (
    "67640028ad84134d34d34d3508269a69a69a6a104d34d34d34d4209a69a69a69a84134d34d34d3508269a69a69a6a10"
    "4d34d34d34d34d34d34d34d34d34d34d34d34d34d34d34d4209a69a69a69a69a69a69a69a69a69a69a69a69a69a69a69"
    "ad940780227e540"
)


def segment(sps: str) -> bytes:
    """The SPS between two other NAL units, as in an Annex B stream."""
    start = b"\x00\x00\x00\x01"
    return b"\x47\x40\x00\x10" + start + b"\x09\xf0" + start + bytes.fromhex(sps) + start + b"\x68\xeb"


@pytest.mark.parametrize(
    ("sps", "size"),
    [
        pytest.param(HEVC_1080P, (1920, 1080), id="one-layer"),
        pytest.param(HEVC_1080P_3_SUB_LAYERS, (1920, 1080), id="three-sub-layers"),
        pytest.param(HEVC_1080P_SUB_LAYER_LEVELS, (1920, 1080), id="sub-layers-with-profile-and-level"),
        pytest.param(HEVC_1918X1078, (1918, 1078), id="cropped"),
    ],
)
def test_hevc_size(sps: str, size: tuple[int, int]) -> None:
    assert HLS.parse_ts_video_info(segment(sps)) == (*size, Video.Codec.HEVC)


@pytest.mark.parametrize(
    "sps",
    [
        pytest.param(H264_1080P, id="progressive"),
        pytest.param(H264_1080I, id="interlaced"),
        pytest.param(H264_1080I_422, id="interlaced-422"),
        pytest.param(H264_1080P_SCALING_LISTS, id="scaling-lists"),
    ],
)
def test_h264_cropped_size(sps: str) -> None:
    assert HLS.parse_ts_video_info(segment(sps)) == (1920, 1080, Video.Codec.AVC)


@pytest.mark.parametrize("stream_id", [0xC2, 0xC7])
def test_a_pes_header_is_not_an_sps(stream_id: int) -> None:
    pes = b"\x00\x00\x01" + bytes([stream_id]) + b"\x00\x40\x80\x80\x05\x21\x00\x01\x00\x01" + b"\xff\xf1\x50\x80" * 16
    assert HLS.parse_ts_video_info(pes + segment(HEVC_1080P)) == (1920, 1080, Video.Codec.HEVC)


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"\x47\x40\x00\x10" + b"\xff" * 184, id="no-sps"),
        pytest.param(b"\x00\x00\x01" + bytes.fromhex(HEVC_1080P)[:20], id="truncated-hevc"),
        pytest.param(b"\x00\x00\x01" + bytes.fromhex(H264_1080P)[:10], id="truncated-h264"),
    ],
)
def test_no_readable_sps(data: bytes) -> None:
    assert HLS.parse_ts_video_info(data) is None


def test_a_variant_with_no_resolution_takes_the_probed_size() -> None:
    bodies = {
        "https://cdn.example/v.m3u8": b"#EXTM3U\n#EXTINF:6,\ns.ts\n#EXT-X-ENDLIST\n",
        "https://cdn.example/s.ts": segment(HEVC_1080P),
    }

    def get(url: str, **_: Any) -> requests.Response:
        return fake_response(body=bodies[url])

    master = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,CODECS="hvc1.1.6.L120.90"\nv.m3u8\n'
    hls = HLS.from_text(master, "https://cdn.example/master.m3u8")
    hls.session = SimpleNamespace(get=get)  # type: ignore[assignment]

    (video,) = hls.to_tracks(language="en").videos
    assert (video.width, video.height, video.codec) == (1920, 1080, Video.Codec.HEVC)
