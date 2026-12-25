"""The Dolby Vision box (dvvC) of an HEVC MP4 with profile 8.1 RPUs in its samples: add it to a header, find it in a file
and free it there."""

from __future__ import annotations

import struct
from pathlib import Path
from typing import BinaryIO, NamedTuple

from unshackle.core.drm.verify import (
    ENTRY_FIELDS,
    Moov,
    children,
    clear_entry,
    hevc_config,
    read_top_boxes,
)

RPU = 62
"""The NAL type of an RPU."""
UNREADABLE = (struct.error, LookupError, ValueError, MemoryError, OverflowError, RecursionError)
"""What the functions of this module raise: ValueError for a layout they refuse, any of these for a damaged box."""

LEVELS = {
    1: 1280 * 720 * 24,
    2: 1280 * 720 * 30,
    3: 1920 * 1080 * 24,
    4: 1920 * 1080 * 30,
    5: 1920 * 1080 * 60,
    6: 3840 * 2160 * 24,
    7: 3840 * 2160 * 30,
    8: 3840 * 2160 * 48,
    9: 3840 * 2160 * 60,
    10: 3840 * 2160 * 120,
    12: 7680 * 4320 * 60,
}
"""The most pixels each second of each Dolby Vision level; 11 is level 10 for a picture wider than 3840."""


class DVSignal(NamedTuple):
    """Whether the sample entry of a file has a dvvC box, and whether the first video sample holds an RPU."""

    box: bool
    rpu: bool


class HevcEntry(NamedTuple):
    """The one sample entry of the video track of a moov: the (body, end) of each box from the moov down to the entry,
    and of each box in the entry by its type."""

    parents: list[tuple[int, int]]
    boxes: dict[bytes, tuple[int, int]]


def is_video(trak: bytes) -> bool:
    track = Moov()
    track.read(trak)
    return b"vide" in track.handlers.values()


def hevc_entry(data: bytes) -> HevcEntry:
    """Find the sample entry in bytes that hold a moov box. An encv entry of H.265 is one too.

    Refuses an hvcC with no parameter sets, as ``drop_hvcc_arrays`` leaves it, or with SEI only: only a raw H.265 file
    makes mkvmerge take them from the samples.
    """
    start, end, parents = 0, len(data), []
    for name in (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stsd"):
        found = [(body, stop) for kind, body, stop in children(data, start, end) if kind == name]
        if name == b"trak":
            found = [(body, stop) for body, stop in found if is_video(data[body - 8 : stop])]
        if len(found) != 1:
            raise ValueError(f"{len(found)} {name.decode()} boxes")
        start, end = found[0]
        parents.append((start, end))
    entries = [clear_entry(data, *entry) for entry in children(data, start + 8, end)]
    if len(entries) != 1 or entries[0][:4] not in (b"hvc1", b"hev1"):
        raise ValueError(f"sample entries {[entry[:4] for entry in entries]}")
    config = hevc_config(entries[0]) or b""
    if len(config) <= 22 or config[21] & 3 != 3:
        raise ValueError("an hvcC with no parameter sets or with short NAL lengths")
    _, start, end = next(children(data, start + 8, end))
    parents.append((start, end))
    boxes = {kind: (body, stop) for kind, body, stop in children(data, start + ENTRY_FIELDS[b"encv"][0], end)}
    return HevcEntry(parents, boxes)


def size_level(width: int, height: int, rate: float) -> int:
    """The level of a picture size and frame rate, as mkvmerge sets it for raw H.265."""
    if not 0 < rate <= 120:
        raise ValueError(f"a frame rate of {rate}")
    level = next((level for level, pixels in LEVELS.items() if width * height * rate <= pixels), 13)
    return 11 if level == 10 and width > 3840 else level


def add_dvvc(init: bytes, rate: float | None) -> bytes:
    """The header of a fragmented MP4 with a dvvC box (profile 8, compatibility 1) behind the hvcC box of its video
    sample entry, 32 bytes longer. The level comes from the picture size and ``rate``.

    The caller makes sure that the base is PQ. Some sample entries end in four zero bytes, and a box behind those is
    lost.
    """
    parents, boxes = hevc_entry(init)
    if b"dvcC" in boxes or b"dvvC" in boxes:
        raise ValueError("the sample entry signals Dolby Vision")
    if b"lhvC" in boxes:
        raise ValueError("a second video layer")
    if not any(kind == b"mvex" for kind, _, _ in children(init, *parents[0])):
        raise ValueError("a moov with no mvex, whose chunk offsets a longer header makes wrong")
    width, height = struct.unpack_from(">HH", init, parents[-1][0] + 24)
    level = size_level(width, height, rate or 0)
    out = bytearray(init)
    at = boxes[b"hvcC"][1]
    out[at:at] = struct.pack(">I4sBBHB19x", 32, b"dvvC", 1, 0, 8 << 9 | level << 3 | 0b101, 1 << 4)
    for body, stop in parents:
        if struct.unpack_from(">I", init, body - 8)[0] != stop - body + 8:
            raise ValueError("a 64-bit box size in the moov")
        struct.pack_into(">I", out, body - 8, stop - body + 40)
    return bytes(out)


def read_moov(f: BinaryIO) -> tuple[bytes, int]:
    """The moov box of a file with a 32-bit header, and what to add to an offset in it for the place in the file."""
    body = next((body for kind, body in read_top_boxes(f) if kind == b"moov"), None)
    if not body:
        raise ValueError("no moov box")
    return struct.pack(">I4s", len(body) + 8, b"moov") + body, f.tell() - len(body) - 8


def first_sample(f: BinaryIO, moov: bytes, entry: HevcEntry) -> tuple[int, int]:
    """The place in the file and the size of the first video sample, from the sample table or the first fragment."""
    table = {kind: body for kind, body, _ in children(moov, *entry.parents[4])}
    size, count = struct.unpack_from(">II", moov, table[b"stsz"] + 4) if b"stsz" in table else (0, 0)
    if count:
        width, chunks = (">Q", table[b"co64"]) if b"co64" in table else (">I", table[b"stco"])
        size = size or struct.unpack_from(">I", moov, table[b"stsz"] + 12)[0]
        return struct.unpack_from(width, moov, chunks + 8)[0], size

    video = [track for track, handler in Moov.of(moov).handlers.items() if handler == b"vide"][0]
    f.seek(0)
    for kind, moof in read_top_boxes(f):
        if kind != b"moof" or not moof:
            continue
        for _, start, end in (box for box in children(moof) if box[0] == b"traf"):
            boxes = [(name, body) for name, body, _ in children(moof, start, end)]
            tfhd = dict(boxes)[b"tfhd"]
            defaults, track = struct.unpack_from(">II", moof, tfhd)
            for trun in (body for name, body in boxes if name == b"trun" and track == video):
                flags, count, offset = struct.unpack_from(">IIi", moof, trun)
                if not count:
                    continue
                if defaults & 0x01 or not flags & 0x01 or not (flags & 0x200 or defaults & 0x10):
                    raise ValueError("a base data offset, or no data offset or sample sizes")
                if flags & 0x200:
                    at = trun + 12 + 4 * (flags & 0x104).bit_count()
                else:
                    at = tfhd + 8 + 4 * (defaults & 0x0A).bit_count()
                return f.tell() - len(moof) - 8 + offset, struct.unpack_from(">I", moof, at)[0]
    raise ValueError("no video sample")


def holds_rpu(f: BinaryIO, at: int, size: int) -> bool:
    """Whether the sample of ``size`` bytes at ``at`` holds an RPU. Reads only the head of each NAL."""
    end, found = at + size, False
    while at < end:
        f.seek(at)
        length, header = struct.unpack(">IB", f.read(5))
        found |= header >> 1 & 0x3F == RPU
        at += 4 + length
        if length < 2 or at > end:
            raise ValueError("a sample with an empty NAL or with a NAL longer than the sample")
    return found


def read_dv(path: Path) -> DVSignal:
    """What a decrypted HEVC MP4, fragmented or not, tells of its Dolby Vision. Reads the headers only."""
    with path.open("rb") as f:
        moov, _ = read_moov(f)
        entry = hevc_entry(moov)
        start = entry.parents[-1][0]
        if moov[start - 4 : start] == b"encv":
            raise ValueError("an encrypted sample entry")
        return DVSignal(b"dvvC" in entry.boxes, holds_rpu(f, *first_sample(f, moov, entry)))


def free_dvvc(path: Path) -> None:
    """Rename the dvvC box of the sample entry to free, in place, so that the file reads as its base layer. A file
    without the box stays as it is."""
    with path.open("r+b") as f:
        moov, base = read_moov(f)
        boxes = hevc_entry(moov).boxes
        if b"dvvC" in boxes:
            f.seek(base + boxes[b"dvvC"][0] - 4)
            f.write(b"free")
