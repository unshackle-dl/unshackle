"""Video.normalize_vui: the SPS that goes over the old one in place, and the files that take the full FFmpeg pass."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.core.test_kid_windows import box
from tests.core.test_rpu_inject import fragment, frames, moov, nal, trak
from unshackle.core import binaries
from unshackle.core.manifests.hls import HLS
from unshackle.core.tracks import Video
from unshackle.core.tracks import video as video_mod
from unshackle.core.tracks import vui
from unshackle.core.utils.subprocess import ToolFailed

pytestmark = pytest.mark.unit

SPS, PPS = 33, 34
BT709 = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
FRAGMENTED = ["-movflags", "+frag_keyframe+empty_moov+default_base_moof+write_colr"]
LONG_MOOV = b"\0\0\0\1moov"
LONG_MDAT = b"\0\0\0\1mdat" + (16 + len(nal(SPS))).to_bytes(8, "big")


def encode(path: Path, *args: str, movflags: list[str] = FRAGMENTED) -> Path:
    subprocess.run(  # nosec B603
        [
            str(binaries.FFMPEG),
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=320x180:rate=24:duration=2",
        ]
        + [*args, *movflags, str(path)],
        check=True,
    )
    return path


@pytest.fixture(scope="module")
def clips(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    if not (binaries.FFMPEG and binaries.FFProbe):
        pytest.skip("requires ffmpeg and ffprobe")
    tmp = tmp_path_factory.mktemp("vui")
    x265 = ["-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le", "-x265-params"]
    keys = "keyint=24:min-keyint=24:log-level=none"
    hvc1 = ["-tag:v", "hvc1"]
    x264 = ["-c:v", "libx264", "-g", "24", *BT709]
    found = {
        "hvc1": encode(tmp / "hvc1.mp4", *x265, keys, *hvc1, *BT709),
        "hvc1-flat": encode(tmp / "hvc1-flat.mp4", *x265, keys, *hvc1, *BT709, movflags=["-movflags", "+write_colr"]),
        "hev1": encode(tmp / "hev1.mp4", *x265, keys, "-tag:v", "hev1", *BT709),
        "no-codes": encode(tmp / "no-codes.mp4", *x265, keys, *hvc1),
        "avc1": encode(tmp / "avc1.mp4", *x264),
        "avc3": encode(tmp / "avc3.mp4", *x264, "-tag:v", "avc3"),
    }
    repeated = encode(tmp / "repeated.mp4", *x265, f"{keys}:repeat-headers=1", "-tag:v", "hev1", *BT709)
    found["in-band"] = tmp / "in-band.mp4"
    found["in-band"].write_bytes(repeated.read_bytes().replace(b"hev1", b"hvc1"))
    found["avc1-in-band"] = tmp / "avc1-in-band.mp4"
    subprocess.run(  # nosec B603
        [str(binaries.FFMPEG), "-nostdin", "-v", "error", "-i", str(found["avc1"]), "-c", "copy"]
        + ["-bsf:v", "h264_mp4toannexb", *FRAGMENTED, str(found["avc1-in-band"])],
        check=True,
    )
    found["joined"] = tmp / "joined.mp4"
    blocks = [shutil.copy(found[name], tmp / f"block-{name}.mp4") for name in ("hvc1", "in-band")]
    HLS.merge_segments(blocks, found["joined"])
    return found


def make_video(tmp_path: Path, clip: Path, range_: Video.Range = Video.Range.HDR10) -> Video:
    codec = Video.Codec.AVC if clip.stem.startswith("avc") else Video.Codec.HEVC
    video = Video(url="https://example.com/v.mp4", language="en", codec=codec, range_=range_)
    tmp_path.mkdir(exist_ok=True)
    video.path = tmp_path / "video.mp4"
    video.path.write_bytes(clip.read_bytes())
    return video


def by_full_pass(tmp_path: Path, clip: Path, range_: Video.Range, monkeypatch: pytest.MonkeyPatch) -> Path:
    video = make_video(tmp_path, clip, range_)
    with monkeypatch.context() as patch:
        patch.setattr(video_mod, "read_entry", refuse)
        assert video.normalize_vui()
    assert video.path and video.path.stem == "video_vui"
    return video.path


def refuse(path: Path) -> None:
    raise ValueError("another layout")


def muxed(path: Path) -> Path:
    if not binaries.MKVToolNix:
        pytest.skip("requires mkvmerge")
    output = path.with_suffix(".mkv")
    subprocess.run(  # nosec B603
        [str(binaries.MKVToolNix), "-q", "--no-date", "-o", str(output), str(path)], check=True
    )
    return output


def header_codes(path: Path) -> tuple[Any, ...]:
    run = subprocess.run([str(binaries.MKVToolNix), "-J", str(path)], capture_output=True, check=True)  # nosec B603
    found = json.loads(run.stdout)["tracks"][0]["properties"]
    return tuple(
        found.get(f"color_{name}") for name in ("primaries", "transfer_characteristics", "matrix_coefficients")
    )


def probed_codes(path: Path) -> list[str]:
    fields = ("color_primaries", "color_transfer", "color_space")
    run = subprocess.run(  # nosec B603
        [str(binaries.FFProbe), "-v", "error", "-show_entries", f"stream={','.join(fields)}", "-of", "json", str(path)],
        capture_output=True,
        check=True,
    )
    [stream] = json.loads(run.stdout)["streams"]
    return [stream.get(name) for name in fields]


def frame_transfers(path: Path) -> set[str]:
    run = subprocess.run(  # nosec B603
        [str(binaries.FFProbe), "-v", "error", "-show_entries", "frame=color_transfer", "-of", "json", str(path)],
        capture_output=True,
        check=True,
    )
    return {frame.get("color_transfer", "") for frame in json.loads(run.stdout)["frames"]}


def packets(path: Path) -> list[str]:
    run = subprocess.run(  # nosec B603
        [str(binaries.FFMPEG), "-nostdin", "-v", "error", "-i", str(path), "-map", "0:v", "-c", "copy"]
        + ["-f", "framemd5", "-"],
        capture_output=True,
        check=True,
    )
    return [line for line in run.stdout.decode().splitlines() if not line.startswith("#")]


def sps_of(path: Path) -> list[bytes]:
    entry = vui.read_entry(path)
    return [entry.data[start:end] for start, end in entry.sps]


@pytest.mark.parametrize(
    ("name", "range_", "transfer", "code"),
    [
        ("hvc1", Video.Range.HDR10, "smpte2084", 16),
        ("hvc1", Video.Range.HDR10P, "smpte2084", 16),
        ("avc1", Video.Range.HLG, "arib-std-b67", 18),
    ],
)
def test_a_wrong_vui_is_corrected_in_place(
    tmp_path: Path,
    clips: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    range_: Video.Range,
    transfer: str,
    code: int,
) -> None:
    video = make_video(tmp_path / "new", clips[name], range_)
    path = video.path
    assert path
    old, entry = path.read_bytes(), vui.read_entry(path)
    assert entry.colours

    assert video.normalize_vui()

    new = path.read_bytes()
    assert video.path == path and list(path.parent.iterdir()) == [path] and len(new) == len(old)
    allowed = {entry.at + i for start, end in entry.sps for i in range(start, end)}
    allowed |= {entry.at + at + i for at in entry.colours for i in range(6)}
    changed = {i for i, (a, b) in enumerate(zip(old, new, strict=True)) if a != b}
    assert changed and changed <= allowed
    assert probed_codes(path) == ["bt2020", transfer, "bt2020nc"]
    assert not video.normalize_vui()

    full = by_full_pass(tmp_path / "full", clips[name], range_, monkeypatch)
    assert sps_of(path) == sps_of(full)
    assert packets(path) == packets(full)
    assert packets(muxed(path)) == packets(muxed(full))
    assert header_codes(path.with_suffix(".mkv")) == (9, code, 9)


@pytest.mark.parametrize("name", ["hev1", "avc3", "no-codes", "in-band", "avc1-in-band", "hvc1-flat", "joined"])
def test_another_file_takes_the_full_pass(tmp_path: Path, clips: dict[str, Path], name: str) -> None:
    video = make_video(tmp_path, clips[name])

    assert video.normalize_vui()

    assert video.path == tmp_path / "video_vui.mp4" and list(tmp_path.iterdir()) == [video.path]
    assert probed_codes(video.path) == ["bt2020", "smpte2084", "bt2020nc"]
    assert frame_transfers(video.path) == {"smpte2084"}


def test_a_failed_copy_of_one_frame_takes_the_full_pass(
    tmp_path: Path, clips: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(tool: str, args: list[str], label: str) -> None:
        Path(args[-1]).write_bytes(b"part")
        raise ToolFailed(tool, 1, args)

    monkeypatch.setattr(video_mod, "run_tool", fail)
    video = make_video(tmp_path, clips["hvc1"])

    assert video.normalize_vui()

    assert video.path == tmp_path / "video_vui.mp4" and list(tmp_path.iterdir()) == [video.path]


def hvcc(sps: bytes = b"\x42\1sps") -> bytes:
    arrays = [bytes([kind, 0, 1]) + len(body).to_bytes(2, "big") + body for kind, body in ((SPS, sps), (PPS, b"pps"))]
    return bytes(21) + b"\xff\2" + b"".join(arrays)


def colr(kind: bytes) -> bytes:
    return box(b"colr", kind, bytes([0, 1, 0, 1, 0, 1]), b"\x80")


FRAGMENT = fragment(0, frames())
MOOV = moov(
    hvcc=hvcc(), extra=colr(b"nclx") + colr(b"nclc") + colr(b"prof") + box(b"colr", b"nclx") + box(b"pasp", bytes(8))
)


@pytest.mark.parametrize("long_size", [False, True])
def test_only_the_sps_and_the_codes_of_an_nclx_or_nclc_box_change(tmp_path: Path, long_size: bool) -> None:
    path, source = tmp_path / "v.mp4", tmp_path / "frame.mp4"
    head = LONG_MOOV + (len(MOOV) + 8).to_bytes(8, "big") + MOOV[8:] if long_size else MOOV
    path.write_bytes(head + FRAGMENT)
    source.write_bytes(moov(hvcc=hvcc(b"\x42\1SPS").replace(b"pps", b"PPS")) + FRAGMENT)

    vui.write_sps(path, vui.read_entry(path), vui.read_entry(source), (9, 16, 9))

    codes = bytes([0, 9, 0, 16, 0, 9])
    new = head.replace(b"sps", b"SPS")
    for kind in (b"nclx", b"nclc"):
        new = new.replace(kind + bytes([0, 1, 0, 1, 0, 1]), kind + codes)
    assert path.read_bytes() == new + FRAGMENT


@pytest.mark.parametrize(
    ("data", "sps", "reason"),
    [
        (MOOV + FRAGMENT, b"\x42\1longer", "another length"),
        (MOOV + box(b"mdat", *frames()), b"\x42\1SPS", "not a fragmented MP4"),
    ],
    ids=["length", "flat"],
)
def test_an_sps_that_does_not_fit_changes_nothing(tmp_path: Path, data: bytes, sps: bytes, reason: str) -> None:
    path, source = tmp_path / "v.mp4", tmp_path / "frame.mp4"
    path.write_bytes(data)
    source.write_bytes(moov(hvcc=hvcc(sps)) + FRAGMENT)

    with pytest.raises(ValueError, match=reason):
        vui.write_sps(path, vui.read_entry(path), vui.read_entry(source), (9, 16, 9))
    assert path.read_bytes() == data


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"", "not a whole MP4"),
        (MOOV, "not a whole MP4"),
        (FRAGMENT, "not a whole MP4"),
        ((MOOV + FRAGMENT)[:-1], "not a whole MP4"),
        (MOOV + FRAGMENT + b"\0\0\0\0mdat", "not a whole MP4"),
        (MOOV + FRAGMENT + MOOV + FRAGMENT, "not one moov"),
        (moov(hvcc=hvcc(), entries=2) + FRAGMENT, "not one hvc1 or avc1 entry"),
        (moov(hvcc=hvcc(), others=trak(2, b"soun", b"")) + FRAGMENT, "not one hvc1 or avc1 entry"),
        (moov(entry=b"dvh1", hvcc=hvcc()) + FRAGMENT, "not one hvc1 or avc1 entry"),
        (moov(hvcc=bytes(21) + b"\xff\0") + FRAGMENT, "no SPS"),
        (moov(hvcc=hvcc()[:-8], extra=colr(b"nclx")) + FRAGMENT, "no SPS"),
        (moov(hvcc=hvcc(), extra=box(b"hvcC", hvcc())) + FRAGMENT, "2 b'hvcC' boxes"),
        (MOOV + FRAGMENT + fragment(5, [nal(SPS), *frames(4)]), "an SPS in the samples"),
        (MOOV + LONG_MDAT + nal(SPS), "an SPS in the samples"),
        (MOOV + FRAGMENT + fragment(5, [b"caption", *frames(4)]), "does not start with a sample"),
        (MOOV + FRAGMENT + fragment(5, [bytes(8), *frames(4)]), "does not start with a sample"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_a_layout_that_can_have_an_sps_elsewhere_is_refused(tmp_path: Path, data: bytes, reason: str) -> None:
    path = tmp_path / "v.mp4"
    path.write_bytes(data)

    with pytest.raises(ValueError, match=reason):
        vui.read_entry(path)
