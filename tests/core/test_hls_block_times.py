import re
import struct
from collections.abc import Sequence
from itertools import accumulate
from pathlib import Path

import pytest

from unshackle.core.downloaders.helper import MergeRefused
from unshackle.core.manifests.dash import tfdt_fields
from unshackle.core.manifests.hls_block_times import Block, block_shifts, join_blocks, join_or_cut, read_blocks
from unshackle.core.manifests.ism_init import box, full_box

B_FRAMES = [2000, 5000, 2000, 0]
"""The composition offsets of an I, a P and two B frames of 1000 ticks each."""


def init_segment(duration: int = 0) -> bytes:
    """An init segment whose trex gives track 1 a default sample duration."""
    trex = full_box(b"trex", 0, 0, struct.pack(">5I", 1, 1, duration, 0, 0))
    return box(b"ftyp", b"iso6") + box(b"moov", box(b"mvex", trex))


def tfhd(duration: int | None = None, track: int = 1, spare: bool = False) -> bytes:
    """A tfhd; `spare` puts a base data offset and a sample description index before the default duration."""
    fields = struct.pack(">QI", 1 << 40, 1) if spare else b""
    flags = 0x3 * spare | 0x8 * (duration is not None)
    default = b"" if duration is None else struct.pack(">I", duration)
    return full_box(b"tfhd", 0, flags, struct.pack(">I", track) + fields + default)


def tfdt(time: int, wide: bool = True) -> bytes:
    return full_box(b"tfdt", int(wide), 0, struct.pack(">Q" if wide else ">I", time))


def trun(samples: int, duration: int | None = 1000, offsets: Sequence[int] = (), more: int = 0) -> bytes:
    """A trun with a data offset, the first sample flags and a size per sample; its count claims `more` samples."""
    entries = b""
    for i in range(samples):
        entries += b"" if duration is None else struct.pack(">I", duration)
        entries += struct.pack(">I", 7) + (struct.pack(">i", offsets[i]) if offsets else b"")
    flags = 0x205 | 0x100 * (duration is not None) | 0x800 * bool(offsets)
    signed = int(any(offset < 0 for offset in offsets))
    return full_box(b"trun", signed, flags, struct.pack(">IiI", samples + more, 0, 0) + entries)


def moof(*trafs: bytes) -> bytes:
    """A segment of one moof with the given traf bodies."""
    return box(b"styp", b"iso6") + box(b"moof", b"".join(box(b"traf", traf) for traf in trafs)) + box(b"mdat", b"tfdt")


def segment(time: int, wide: bool = True, offsets: Sequence[int] = B_FRAMES) -> bytes:
    """A segment of four samples of 1000 ticks."""
    return moof(tfhd() + tfdt(time, wide) + trun(4, offsets=offsets))


def merged(path: Path, segments: list[bytes], init: bytes = init_segment()) -> list[int]:
    """Write the merged file and give the offsets of its segments."""
    path.write_bytes(init + b"".join(segments))
    return list(accumulate(map(len, segments), initial=len(init)))


def times(path: Path) -> list[int]:
    return [value for _, _, value in tfdt_fields(path.read_bytes())]


@pytest.mark.parametrize("wide", [False, True], ids=["32-bit", "64-bit"])
@pytest.mark.parametrize("offsets", [(), B_FRAMES, [0, 3000, 0, -2000]], ids=["no-b-frames", "b-frames", "negative"])
@pytest.mark.parametrize(
    "starts",
    [
        pytest.param([0, 4000, 0, 0, 4000], id="restart"),
        pytest.param([0, 4000, 8000, 12000, 16000], id="continue"),
        pytest.param([0, 4000, 9000, 90000, 94000], id="continue-after-a-gap"),
        pytest.param([70000, 74000, 70000, 0, 4000], id="late-start"),
    ],
)
def test_each_block_starts_where_the_block_before_it_ends(
    tmp_path: Path, starts: list[int], offsets: list[int], wide: bool
) -> None:
    path = tmp_path / "video.mp4"
    bounds = merged(path, [segment(time, wide, offsets) for time in starts])
    join_blocks(path, bounds, [2, 3])
    assert path.read_bytes() == init_segment() + b"".join(segment(i * 4000, wide, offsets) for i in range(5))


@pytest.mark.parametrize(
    ("init", "traf", "length"),
    [
        pytest.param(init_segment(7), tfhd(9) + tfdt(0) + trun(3, 11), 33, id="trun"),
        pytest.param(init_segment(7), tfhd(9) + tfdt(0) + trun(3, None, [0, 5, 0]), 27, id="tfhd"),
        pytest.param(init_segment(7), tfhd(9, spare=True) + tfdt(0) + trun(3, None), 27, id="tfhd-after-other-fields"),
        pytest.param(init_segment(7), tfhd() + tfdt(0) + trun(3, None), 21, id="trex"),
        pytest.param(init_segment(7), tfhd(9) + tfdt(0) + trun(3, 11) + trun(2, None), 51, id="two-truns"),
    ],
)
def test_the_length_of_a_block_comes_from_its_sample_durations(
    tmp_path: Path, init: bytes, traf: bytes, length: int
) -> None:
    path = tmp_path / "video.mp4"
    bounds = merged(path, [moof(traf), moof(traf)], init)
    join_blocks(path, bounds, [1])
    assert times(path) == [0, length]


def test_a_block_holds_the_times_of_each_traf() -> None:
    head = init_segment()
    pair = moof(tfhd() + tfdt(500) + trun(4, offsets=[-3, 0, 0, 0]), tfhd() + tfdt(4500, wide=False) + trun(1))
    data = head + pair + segment(5500) + segment(0)
    bounds = list(accumulate(map(len, (head, pair, segment(5500), segment(0)))))
    fields = tfdt_fields(data)
    assert read_blocks(data, bounds, [2]) == [Block(500, 9500, -3, fields[:3]), Block(0, 4000, 2000, fields[3:])]


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        pytest.param(segment(0, wide=False), "does not fit its 32-bit field", id="does-not-fit"),
        pytest.param(moof(tfhd() + tfdt(0) + trun(4, offsets=B_FRAMES, more=1)), "trun .* is cut", id="cut-trun"),
        pytest.param(moof(full_box(b"tfhd", 0, 8, b"\0\0\0\1") + tfdt(0) + trun(4)), "tfhd .* is cut", id="cut-tfhd"),
        pytest.param(moof(tfhd() + box(b"tfdt", bytes(4)) + trun(4)), "does not time each sample", id="cut-tfdt"),
        pytest.param(moof(tfhd() + tfdt(0) + trun(4) + trun(4)[:-4]), "do not end at byte", id="cut-traf-child"),
        pytest.param(segment(0) + box(b"moof", box(b"traf", b"")[:-1]), "do not end at byte", id="cut-traf"),
        pytest.param(segment(0)[:-1], "do not end at byte", id="cut-mdat"),
        pytest.param(moof(tfhd() + trun(4)), "does not time each sample", id="no-tfdt"),
        pytest.param(moof(tfhd() + tfdt(0)), "does not time each sample", id="no-samples"),
        pytest.param(moof(tfhd() + tfdt(0) + trun(4, None)), "does not time each sample", id="no-duration"),
        pytest.param(moof(tfhd(track=2) + tfdt(0) + trun(4)), "2 tracks", id="two-tracks"),
        pytest.param(box(b"free", b""), "has no fragment", id="no-fragment"),
        pytest.param(segment(0) + segment(4001), "starts at 4001, not at 4000", id="gap"),
        pytest.param(segment(0) + segment(3999), "starts at 3999, not at 4000", id="overlap"),
    ],
)
def test_a_refused_file_stays_as_it_is(tmp_path: Path, bad: bytes, reason: str) -> None:
    path = tmp_path / "video.mp4"
    long = moof(tfhd() + tfdt(9) + trun(2, (1 << 32) - 1, [2000, 0]))
    bounds = merged(path, [long, segment(0), bad])
    before = path.read_bytes()
    with pytest.raises(MergeRefused, match=reason):
        join_blocks(path, bounds, [1, 2])
    assert path.read_bytes() == before


SPS, PPS = b"\x67sps", b"\x68pps"


def sample(*nals: bytes, width: int) -> bytes:
    """A segment whose first sample holds the NAL units, behind lengths of `width` bytes."""
    head = box(b"moof", box(b"traf", tfhd() + tfdt(0) + trun(4, offsets=B_FRAMES)))
    at = head.index(b"trun") + 12
    data = b"".join(len(nal).to_bytes(width, "big") + nal for nal in nals)
    return head[:at] + struct.pack(">I", len(head) + 8) + head[at + 4 :] + box(b"mdat", data)


@pytest.mark.parametrize("width", [2, 4])
@pytest.mark.parametrize(
    ("nals", "own"),
    [
        pytest.param([b"\x65slice"], False, id="none"),
        pytest.param([b"\x09aud", SPS, PPS, b"\x65slice"], False, id="those-of-the-init"),
        pytest.param([b"\x67other", PPS, b"\x65slice"], True, id="other-sps"),
        pytest.param([b"\x09aud", SPS, b"\x06sei", b"\x68other", b"\x65slice"], True, id="other-pps"),
    ],
)
def test_a_block_with_parameter_sets_of_its_own_is_refused(
    tmp_path: Path, nals: list[bytes], own: bool, width: int
) -> None:
    path = tmp_path / "video.mp4"
    head = init_segment() + box(b"avcC", bytes([1, 100, 0, 40, 0xFC | width - 1]) + SPS + PPS)
    bounds = merged(path, [segment(0), sample(*nals, width=width), segment(0)], head)
    if own:
        with pytest.raises(MergeRefused, match="parameter sets of its own"):
            join_blocks(path, bounds, [1, 2])
    else:
        join_blocks(path, bounds, [1, 2])
    assert times(path) == ([0, 0, 0] if own else [0, 4000, 8000])


def test_a_cut_trex_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "video.mp4"
    bounds = merged(path, [segment(0), segment(0)], box(b"moov", box(b"mvex", box(b"trex", bytes(8)))))
    with pytest.raises(MergeRefused, match="cannot join the merge blocks in place"):
        join_blocks(path, bounds, [1])


def test_a_file_shorter_than_its_offsets_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "video.mp4"
    bounds = merged(path, [segment(0), segment(0)])
    path.write_bytes(path.read_bytes()[: bounds[1] + 60])
    with pytest.raises(MergeRefused, match=re.escape("cannot join the merge blocks in place")):
        join_blocks(path, bounds, [1])


def test_blocks_of_other_composition_offsets_join_only_when_one_starts_late() -> None:
    first, second = Block(0, 4000, 2000, []), Block(0, 6000, 0, [])
    with pytest.raises(ValueError, match="composition offsets"):
        block_shifts([first, second, first])
    assert block_shifts([first, second._replace(start=500, end=6500), first]) == [0, 3500, 10000]


def test_a_file_that_is_not_refused_joins_and_stays_whole(tmp_path: Path) -> None:
    path = tmp_path / "video.mp4"
    bounds = merged(path, [segment(0), segment(0)])
    assert join_or_cut(path, bounds, [1], tmp_path) is None
    assert times(path) == [0, 4000] and list(tmp_path.iterdir()) == [path]


def test_a_refused_file_goes_back_to_its_segment_files(tmp_path: Path) -> None:
    path = tmp_path / "video.mp4"
    folder = tmp_path / "segments"
    folder.mkdir()
    segments = [segment(0), segment(0), segment(4001)] + [segment(i * 4000) for i in range(9)]
    bounds = merged(path, segments)
    assert join_or_cut(path, bounds, [1, 3], folder) == init_segment()
    assert not path.exists()
    assert {file.name: file.read_bytes() for file in folder.iterdir()} == {
        f"{i}.mp4": s for i, s in enumerate(segments)
    }
