"""The dvvC box of an HEVC MP4: the headers that take it, the level, what a file tells, and the box freed in place."""

from __future__ import annotations

import struct
import subprocess
from pathlib import Path
from uuid import UUID

import pytest

from tests.core.test_hls_merge_segments import FRAGMENTED
from tests.core.test_hls_merge_segments import dovi_clips as dovi_clips  # noqa: F401
from tests.core.test_hls_merge_segments import dv_records, ffmpeg
from tests.core.test_kid_windows import box
from tests.core.test_rpu_inject import EOS, HEAD, HVCC, RPU, SLICE, fragment, frames, interleaved, moov, nal, trak
from unshackle.core import binaries
from unshackle.core.drm.verify import Moov, children, header_shape, protection_boxes
from unshackle.core.tracks.dv_signal import (
    UNREADABLE,
    DVSignal,
    add_dvvc,
    free_dvvc,
    hevc_entry,
    read_dv,
    size_level,
)

pytestmark = pytest.mark.unit

KID = UUID("11111111-2222-3333-4444-555555555555")
FTYP = box(b"ftyp", b"iso6", bytes(4))
MVEX = box(b"mvex", box(b"trex", struct.pack(">6I", 0, 1, 1, 1, 0, 0)))
WITH_RPU = [nal(SLICE) + nal(RPU, b"\x19rpu") + nal(EOS), *frames(4)]


def sinf(original: bytes) -> bytes:
    tenc = box(b"tenc", bytes(6), b"\1\x08", KID.bytes)
    return box(b"sinf", box(b"frma", original), box(b"schm", bytes(4), b"cenc", bytes(4)), box(b"schi", tenc))


def dvvc(level: int) -> bytes:
    return box(b"dvvC", bytes([1, 0]), (8 << 9 | level << 3 | 0b101).to_bytes(2, "big"), b"\x10", bytes(19))


def wide(data: bytes, depth: int) -> bytes:
    """The header with a 64-bit size in the box `depth` levels below the moov, on the way to the sample entry."""
    parents = hevc_entry(data).parents
    out = bytearray(data)
    for body, stop in parents[:depth]:
        struct.pack_into(">I", out, body - 8, stop - body + 16)
    body, stop = parents[depth]
    struct.pack_into(">I", out, body - 8, 1)
    out[body:body] = struct.pack(">Q", stop - body + 16)
    return bytes(out)


def progressive(path: Path, samples: list[bytes], offsets: bytes = b"stco", extra: bytes = b"") -> Path:
    """An MP4 with its samples in one chunk ahead of the moov, as FFmpeg writes it."""
    at = struct.pack(">I" if offsets == b"stco" else ">Q", len(FTYP) + 8)
    entry = box(b"hvc1", bytes(24), struct.pack(">HH", 3840, 2160), bytes(50), box(b"hvcC", HVCC), extra)
    sizes = [len(sample).to_bytes(4, "big") for sample in samples]
    table = [
        box(b"stsd", bytes(4), struct.pack(">I", 1), entry),
        box(b"stsz", bytes(8), struct.pack(">I", len(samples)), *sizes),
        box(offsets, bytes(4), struct.pack(">I", 1), at),
    ]
    path.write_bytes(FTYP + box(b"mdat", *samples) + box(b"moov", trak(1, b"vide", b"".join(table))))
    return path


@pytest.mark.parametrize(
    "init",
    [
        FTYP + moov(),
        moov(entry=b"hev1", extra=bytes(4)),
        FTYP + moov(entry=b"encv", extra=sinf(b"hvc1")) + box(b"sidx", bytes(24)),
        moov(entry=b"encv", extra=sinf(b"hev1"), others=trak(2, b"clcp", b"")),
    ],
    ids=["hvc1", "hev1-with-a-zero-tail", "encv", "encv-with-a-caption-track"],
)
def test_the_header_grows_by_one_box_and_states_the_same_encryption(init: bytes) -> None:
    signalled = add_dvvc(init, 24000 / 1001)

    at = init.index(HVCC) + len(HVCC)
    assert signalled[at : at + 32] == dvvc(6) and signalled.count(b"dvvC") == 1
    before, after = hevc_entry(init), hevc_entry(signalled)
    assert [stop - body for body, stop in after.parents] == [stop - body + 32 for body, stop in before.parents]
    assert list(after.boxes) == [b"hvcC", b"dvvC", *list(before.boxes)[1:]]

    restored = bytearray(signalled[:at] + signalled[at + 32 :])
    for body, stop in before.parents:
        struct.pack_into(">I", restored, body - 8, stop - body + 8)
    assert restored == init

    assert protection_boxes(signalled) == protection_boxes(init)
    assert Moov.of(signalled).kids == Moov.of(init).kids == ({KID} if b"encv" in init else set())
    assert header_shape(signalled) is not None


@pytest.mark.parametrize("depth", range(7), ids=["moov", "trak", "mdia", "minf", "stbl", "stsd", "entry"])
def test_a_64_bit_size_on_the_way_to_the_entry_is_refused(depth: int) -> None:
    init = wide(FTYP + moov(entry=b"encv", extra=sinf(b"hvc1")), depth)
    assert [kind for kind, _, _ in children(init)] == [b"ftyp", b"moov"]

    with pytest.raises(ValueError, match="64-bit|0 trak"):
        add_dvvc(init, 24)


@pytest.mark.parametrize(
    ("init", "reason"),
    [
        (b"", "0 moov"),
        (moov() * 2, "2 moov"),
        (moov(others=trak(2, b"vide", b"")), "2 trak"),
        (moov(entries=2), "sample entries"),
        (moov(entry=b"avc1"), "sample entries"),
        (moov(entry=b"dvh1"), "sample entries"),
        (moov(entry=b"encv"), "sample entries"),
        (moov(entry=b"encv", extra=sinf(b"dvh1")), "sample entries"),
        (moov(extra=dvvc(6)), "signals Dolby Vision"),
        (moov(extra=box(b"dvcC", bytes(24))), "signals Dolby Vision"),
        (moov(extra=box(b"lhvC", bytes(24))), "second video layer"),
        (moov(hvcc=HVCC[:22] + b"\0"), "no parameter sets"),
        (moov(hvcc=HVCC[:23] + b"\x27\0\1\0\3\x4e\1\5"), "no parameter sets"),
        (moov(hvcc=HVCC[:21] + b"\xfd" + HVCC[22:]), "short NAL lengths"),
        (moov().replace(b"mvex", b"free"), "no mvex"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_another_header_is_refused(init: bytes, reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        add_dvvc(init, 24)


def test_a_cut_header_gives_an_error_that_the_module_names() -> None:
    init = moov(entry=b"encv", extra=sinf(b"hvc1"))
    for end in range(len(init)):
        with pytest.raises(UNREADABLE):
            add_dvvc(init[:end], 24)


@pytest.mark.parametrize(
    ("size", "rate", "level"),
    [
        ((1280, 720), 24, 1),
        ((1920, 1080), 25, 4),
        ((3840, 2160), 24000 / 1001, 6),
        ((3840, 2160), 25, 7),
        ((3840, 2160), 60, 9),
        ((3840, 2160), 120, 10),
        ((4096, 2160), 100, 11),
        ((7680, 4320), 120, 13),
    ],
)
def test_the_level_of_a_size_and_rate(size: tuple[int, int], rate: float, level: int) -> None:
    assert size_level(*size, rate) == level


@pytest.mark.parametrize("rate", [None, 0, 90000.0])
def test_a_rate_that_no_picture_has_is_refused(rate: float | None) -> None:
    with pytest.raises(ValueError, match="frame rate"):
        add_dvvc(moov(), rate)


@pytest.mark.parametrize("signalled", [True, False])
@pytest.mark.parametrize("rpu", [True, False])
@pytest.mark.parametrize(
    "layout", ["sizes", "default-size", "empty-first-trun", "caption-traf-first", "stco", "co64", "wide-moov"]
)
def test_the_box_and_the_rpu_of_the_first_sample(tmp_path: Path, layout: str, rpu: bool, signalled: bool) -> None:
    samples = WITH_RPU if rpu else [frames(1)[0], *WITH_RPU]
    extra = dvvc(6) if signalled else b""
    path = tmp_path / "track.mp4"
    head = FTYP + moov(extra=extra)
    if layout in ("stco", "co64"):
        progressive(path, samples, layout.encode(), extra)
    elif layout == "caption-traf-first":
        path.write_bytes(head + interleaved(0, samples[:5]))
    elif layout == "default-size":
        default = struct.pack(">IIII", 0x02001A, 1, 1, 1) + struct.pack(">I", len(samples[0]))
        path.write_bytes(head + fragment(0, samples[:1], tfhd=default, flags=0x801))
    elif layout == "empty-first-trun":
        path.write_bytes(head + fragment(0, []) + fragment(0, samples[:5]))
    else:
        path.write_bytes((wide(head, 0) if layout == "wide-moov" else head) + fragment(0, samples[:5]))

    assert read_dv(path) == DVSignal(box=signalled, rpu=rpu)


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"", "no moov"),
        (HEAD, "no video sample"),
        (HEAD + fragment(0, frames(), tfhd=struct.pack(">II", 0, 2)), "no video sample"),
        (moov(entry=b"encv", extra=sinf(b"hvc1")) + fragment(0, WITH_RPU), "encrypted sample entry"),
        (moov(hvcc=HVCC[:22] + b"\0") + fragment(0, WITH_RPU), "no parameter sets"),
        (HEAD + fragment(0, WITH_RPU, tfhd=struct.pack(">IIQ", 1, 1, 0)), "base data offset"),
        (HEAD + fragment(0, WITH_RPU, flags=0xA00), "no data offset"),
        (HEAD + fragment(0, WITH_RPU, flags=0x801), "sample sizes"),
        (HEAD + fragment(0, [nal(RPU)[:-1]]), "longer than the sample"),
        (HEAD + fragment(0, [nal(RPU) + bytes(5)]), "empty NAL"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_a_file_that_cannot_tell_is_refused(tmp_path: Path, data: bytes, reason: str) -> None:
    path = tmp_path / "track.mp4"
    path.write_bytes(data)

    with pytest.raises(ValueError, match=reason):
        read_dv(path)


def test_a_file_cut_inside_its_first_sample_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "track.mp4"
    path.write_bytes((HEAD + fragment(0, WITH_RPU[:1]))[: -len(WITH_RPU[0]) + 2])

    with pytest.raises(UNREADABLE):
        read_dv(path)


@pytest.mark.parametrize("depth", [None, 0], ids=["32-bit", "wide-moov"])
def test_only_the_name_of_the_box_changes_when_it_is_freed(tmp_path: Path, depth: int | None) -> None:
    head = FTYP + moov(extra=dvvc(6))
    data = box(b"free", b"dvvC") + (head if depth is None else wide(head, depth)) + fragment(0, frames())
    path = tmp_path / "track.mp4"
    path.write_bytes(data)

    free_dvvc(path)

    at = data.rindex(b"dvvC")
    assert path.read_bytes() == data[:at] + b"free" + data[at + 4 :]
    assert read_dv(path) == DVSignal(box=False, rpu=False)

    free_dvvc(path)
    assert path.read_bytes() == data[:at] + b"free" + data[at + 4 :]


@pytest.mark.parametrize("name", ["dv-a", "hdr-a"])
def test_mkvmerge_takes_the_record_of_a_signalled_track_and_none_of_a_freed_one(
    tmp_path: Path,
    dovi_clips: dict[str, Path],  # noqa: F811
    name: str,
) -> None:
    """FFmpeg without `-strict unofficial` leaves the box out, as a service with a composite track does."""

    def record(source: Path) -> list[str]:
        output = source.with_suffix(".mkv")
        subprocess.run([str(binaries.MKVToolNix), "-q", "-o", str(output), str(source)], check=True)  # nosec B603
        return dv_records(output)

    track, rpu = tmp_path / "track.mp4", name == "dv-a"
    ffmpeg("-i", dovi_clips[name], "-c", "copy", "-tag:v", "hvc1", *FRAGMENTED, track)
    assert read_dv(track) == DVSignal(box=False, rpu=rpu) and record(track) == []

    data = track.read_bytes()
    header = next(body - 8 for kind, body, _ in children(data) if kind == b"moof")
    track.write_bytes(add_dvvc(data[:header], 24) + data[header:])
    assert read_dv(track) == DVSignal(box=True, rpu=rpu) and record(track) == ["8.1"]

    free_dvvc(track)
    assert read_dv(track) == DVSignal(box=False, rpu=rpu) and record(track) == []
