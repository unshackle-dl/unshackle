"""Put SPS that FFmpeg rewrote over the ones in the sample entry of an MP4, in place, with no copy of the video."""

from __future__ import annotations

import os
import struct
from pathlib import Path
from typing import BinaryIO, NamedTuple

from unshackle.core.drm.verify import ENTRY_FIELDS, children, read_top_boxes, walk

CONFIGS = {b"hvc1": b"hvcC", b"avc1": b"avcC"}
"""The sample entries that allow no parameter sets in the samples, and the box that holds the parameter sets."""


class SampleEntry(NamedTuple):
    """The one sample entry of an MP4: its place in the file, its bytes, the span in it of each SPS, the place in it of
    the codes of each nclx or nclc colr box, the size of a NAL length in the samples, and if the file has fragments."""

    kind: bytes
    at: int
    data: bytes
    sps: list[tuple[int, int]]
    colours: list[int]
    length_size: int
    fragmented: bool = False


UNREADABLE = (OSError, struct.error, IndexError, ValueError, MemoryError, OverflowError, RecursionError)
"""What `read_entry` and `write_sps` raise for a file that needs another way to its new SPS."""


def read_entry(path: Path) -> SampleEntry:
    """The sample entry of an MP4 of one H.265 or H.264 track that has each SPS in that entry only.

    Raises ValueError for another layout, and one of `UNREADABLE` for a damaged box. The first picture of every mdat is
    read, because a joined file can have an SPS in the samples of a later part only.
    """
    with path.open("rb") as f:
        start, entry, mdats, fragmented = 0, None, [], False
        for kind, body in read_top_boxes(f):
            end = f.tell()
            if kind == b"moov":
                if entry or not body:
                    raise ValueError("not one moov")
                entry = parse_entry(body, end - len(body))
            elif kind == b"mdat":
                mdats.append((start, end))
            fragmented |= kind == b"moof"
            start = end
        if not entry or not mdats or start != os.fstat(f.fileno()).st_size:
            raise ValueError("not a whole MP4")
        for start, end in mdats:
            refuse_in_band_sps(f, start, end, entry)
    return entry._replace(fragmented=fragmented)


def parse_entry(moov: bytes, at: int) -> SampleEntry:
    """The sample entry of the body of a moov that starts at ``at`` in its file."""
    boxes = list(walk(moov))
    entries = [e for kind, body, end in boxes if kind == b"stsd" for e in children(moov, body + 8, end)]
    if sum(kind == b"trak" for kind, _, _ in boxes) != 1 or len(entries) != 1 or entries[0][0] not in CONFIGS:
        raise ValueError(f"not one hvc1 or avc1 entry: {b' '.join(kind for kind, _, _ in entries)!r}")
    kind, start, stop = entries[0]
    data = moov[start:stop]
    inner = list(children(data, *ENTRY_FIELDS[b"encv"]))
    configs = [(body, end) for name, body, end in inner if name == CONFIGS[kind]]
    if len(configs) != 1:
        raise ValueError(f"{len(configs)} {CONFIGS[kind]!r} boxes")
    config, end = configs[0]
    if kind == b"avc1":
        length_size = data[config + 4]
        sps, pos = nal_spans(data, config + 6, data[config + 5] & 0x1F)
    else:
        length_size = data[config + 21]
        sps, pos = [], config + 23
        for _ in range(data[config + 22]):
            nal_type = data[pos] & 0x3F
            spans, pos = nal_spans(data, pos + 3, int.from_bytes(data[pos + 1 : pos + 3], "big"))
            sps += spans if nal_type == 33 else []
    if not sps or pos > end:
        raise ValueError(f"no SPS in the {CONFIGS[kind]!r} box")
    colours = [
        body + 4
        for name, body, stop in inner
        if name == b"colr" and data[body : body + 4] in (b"nclx", b"nclc") and stop - body >= 10
    ]
    return SampleEntry(kind, at + start, data, sps, colours, (length_size & 3) + 1)


def nal_spans(data: bytes, pos: int, count: int) -> tuple[list[tuple[int, int]], int]:
    """The span of each of the ``count`` NALs at ``pos``, each after its 16-bit length, and the end of the last one."""
    spans = []
    for _ in range(count):
        start = pos + 2
        pos = start + int.from_bytes(data[pos:start], "big")
        spans.append((start, pos))
    return spans, pos


def refuse_in_band_sps(f: BinaryIO, start: int, end: int, entry: SampleEntry) -> None:
    """Raise ValueError when the mdat at ``start`` has an SPS before its first picture, or no sample at its start."""
    hevc, size = entry.kind == b"hvc1", entry.length_size
    f.seek(start)
    at = start + (16 if f.read(4) == b"\0\0\0\1" else 8)
    while at < end:
        f.seek(at)
        head = f.read(size + 1)
        nal_type = head[size] >> 1 & 0x3F if hevc else head[size] & 0x1F
        if nal_type == (33 if hevc else 7):
            raise ValueError("an SPS in the samples")
        at += size + int.from_bytes(head[:size], "big")
        if at > end or not any(head[:size]):
            raise ValueError("an mdat that does not start with a sample")
        if nal_type < 32 if hevc else 1 <= nal_type <= 5:
            return


def write_sps(path: Path, entry: SampleEntry, source: SampleEntry, codes: tuple[int, int, int]) -> None:
    """Write the SPS of ``source`` and the colour ``codes`` of the colr box over those of ``entry`` in ``path``.

    Raises ValueError, before it writes anything, when an SPS has another length, or when ``path`` is not fragmented: a
    joined flat MP4 has one mdat, and an SPS in the samples of its later parts is not seen.
    """
    if not entry.fragmented:
        raise ValueError("not a fragmented MP4")
    if [end - start for start, end in source.sps] != [end - start for start, end in entry.sps]:
        raise ValueError("an SPS of another length")
    data = bytearray(entry.data)
    for (start, end), (new, new_end) in zip(entry.sps, source.sps, strict=True):
        data[start:end] = source.data[new:new_end]
    for at in entry.colours:
        struct.pack_into(">3H", data, at, *codes)
    with path.open("r+b") as f:
        f.seek(entry.at)
        f.write(data)
