"""The decode times of an HLS video whose merge blocks share one init segment and lie in one merged fragmented MP4.

FFmpeg concat starts each merge block where the last sample of the block before it ends. `join_blocks` gives a merged
file the same times in place: it changes the tfdt boxes only. `join_or_cut` gives a file that it refuses back to the
merge after the download.
"""

from __future__ import annotations

import logging
import mmap
import shutil
import struct
from collections.abc import Sequence
from itertools import accumulate, pairwise
from pathlib import Path
from typing import NamedTuple, cast

from unshackle.core.drm.verify import Moov, children, first_offset
from unshackle.core.manifests.dash import shifted_tfdt, tfdt_fields
from unshackle.core.manifests.trim import be32

log = logging.getLogger("HLS")


class Block(NamedTuple):
    """The times of a merge block, in ticks of the media timescale."""

    start: int
    """The decode time of the first sample."""
    end: int
    """The decode time of the last sample plus its duration."""
    offset: int
    """The composition offset of the first sample."""
    fields: list[tuple[int, int, int]]
    """The `tfdt_fields` of the block, with offsets in the file."""


def whole_boxes(data: bytes, start: int, end: int) -> list[tuple[bytes, int, int]]:
    """The `children` of ``data[start:end]``; ValueError when they do not fill it."""
    boxes = list(children(data, start, end))
    if not boxes or boxes[-1][2] != end:
        raise ValueError(f"the boxes at byte {start} do not end at byte {end}")
    return boxes


def sample_durations(data: bytes, start: int, end: int, defaults: dict[int, tuple[int, int]]) -> tuple[int, list[int]]:
    """The track ID of a traf and the duration of each sample, from its trun, its tfhd or the `Moov.defaults`."""
    track = default = 0
    durations: list[int] = []
    for kind, body, box_end in whole_boxes(data, start, end):
        flags = be32(data, body) & 0xFFFFFF
        if kind == b"tfhd":
            track, at = be32(data, body + 4), body + 8 + 8 * bool(flags & 0x1) + 4 * bool(flags & 0x2)
            if at + 4 * bool(flags & 0x8) > box_end:
                raise ValueError(f"the tfhd at byte {body} is cut")
            default = be32(data, at) if flags & 0x8 else defaults.get(track, (1, 0))[1]
        elif kind == b"trun":
            count, at = be32(data, body + 4), body + 8 + 4 * (flags & 0x5).bit_count()
            width = (flags & 0xF00).bit_count()
            if at + 4 * count * width > box_end:
                raise ValueError(f"the trun at byte {body} is cut")
            if flags & 0x100:
                durations += struct.unpack_from(f">{count * width}I", data, at)[::width]
            else:
                durations += [default] * count
    return track, durations


def own_parameter_sets(data: bytes, start: int, end: int, moof: int, init: bytes) -> bool:
    """Whether a trun of a traf starts with an H.264 SPS or PPS that the init segment does not have.

    FFmpeg concat gives the IDR frames of the next merge block the parameter sets of the init segment back. In place,
    that block would decode with the ones of the block before it.
    """
    avcc = init.find(b"avcC")
    if avcc < 0:
        return False
    width = (init[avcc + 8] & 3) + 1
    for kind, body, _ in children(data, start, end):
        if kind != b"trun" or not be32(data, body) & 0x1:
            continue
        nal = moof + be32(data, body + 8) + width
        while nal < len(data) and data[nal] & 31 in (6, 7, 8, 9):
            nal_end = nal + int.from_bytes(data[nal - width : nal], "big")
            if data[nal] & 31 in (7, 8) and data[nal:nal_end] not in init:
                return True
            nal = nal_end + width
    return False


def read_blocks(data: bytes, offsets: list[int], starts: Sequence[int]) -> list[Block]:
    """The merge blocks of a merged file. `offsets` are the `Engine.offsets` of its segments, and `starts` the
    `block_starts`.

    ValueError when a box is cut, when the fragments are not of one track, when one has `own_parameter_sets`, or when a
    fragment does not start where the fragment before it in the block ends: mkvmerge adds up the sample durations, so it
    would lose that gap.
    """
    init = data[: offsets[0]]
    defaults = Moov.of(init).defaults
    blocks: list[Block] = []
    tracks: set[int] = set()
    for start, end in pairwise([offsets[i] for i in (0, *starts)] + offsets[-1:]):
        fields: list[tuple[int, int, int]] = []
        offset = at = 0
        for moof, moof_end in ((body, stop) for kind, body, stop in whole_boxes(data, start, end) if kind == b"moof"):
            for traf, traf_end in ((b, stop) for kind, b, stop in whole_boxes(data, moof, moof_end) if kind == b"traf"):
                track, durations = sample_durations(data, traf, traf_end, defaults)
                times = tfdt_fields(data, traf, traf_end)
                if len(times) != 1 or not durations or not all(durations):
                    raise ValueError(f"the traf at byte {traf} does not time each sample")
                if own_parameter_sets(data, traf, traf_end, moof - 8, init):
                    raise ValueError(f"the traf at byte {traf} has H.264 parameter sets of its own")
                if not fields:
                    offset, at = first_offset(data[moof:moof_end]), times[0][2]
                if times[0][2] != at:
                    raise ValueError(f"the traf at byte {traf} starts at {times[0][2]}, not at {at}")
                tracks.add(track)
                fields += times
                at += sum(durations)
        if not fields:
            raise ValueError(f"the merge block at byte {start} has no fragment")
        blocks.append(Block(fields[0][2], at, offset, fields))
    if len(tracks) != 1:
        raise ValueError(f"the file has fragments of {len(tracks)} tracks")
    return blocks


def block_shifts(blocks: list[Block]) -> list[int]:
    """The ticks that each merge block moves: the first one to 0, and each next one to the end of the one before it.

    ValueError when each block starts at 0 and their composition offsets differ: FFmpeg concat then joins them by
    presentation time.
    """
    if not any(block.start for block in blocks) and len({block.offset for block in blocks}) > 1:
        raise ValueError("the composition offsets of the merge blocks differ")
    places = accumulate((block.end - block.start for block in blocks[:-1]), initial=0)
    return [place - block.start for place, block in zip(places, blocks, strict=True)]


def join_blocks(path: Path, offsets: list[int], starts: Sequence[int]) -> None:
    """Move the tfdt boxes of each merge block of a merged file in place by its `block_shifts`.

    `offsets` and `starts` are those of `read_blocks`. MergeRefused, before the first write, for a file that cannot get
    the times of FFmpeg concat this way.
    """
    from unshackle.core.downloaders.helper import MergeRefused

    try:
        with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
            blocks = read_blocks(cast(bytes, mapped), offsets, starts)
        moved = [
            (at, shifted_tfdt(value, shift, width, path.name))
            for block, shift in zip(blocks, block_shifts(blocks), strict=True)
            if shift
            for at, width, value in block.fields
        ]
    except (ValueError, struct.error, IndexError, RecursionError) as e:
        raise MergeRefused(f"cannot join the merge blocks in place: {e}") from e
    with open(path, "r+b") as out:
        for at, value in moved:
            out.seek(at)
            out.write(value)


def cut_segments(path: Path, offsets: list[int], folder: Path) -> bytes:
    """Cut a merged file back into its segment files in `folder` and return its init segment.

    It starts at the last segment and shortens the merged file after each one, so the disk holds each segment once.
    """
    with open(path, "r+b") as merged:
        for i in reversed(range(len(offsets) - 1)):
            merged.seek(offsets[i])
            with open(folder / f"{i}.mp4", "wb") as segment:
                shutil.copyfileobj(merged, segment, 1024 * 1024)
            merged.truncate(offsets[i])
        merged.seek(0)
        init = merged.read()
    path.unlink()
    return init


def join_or_cut(path: Path, offsets: list[int], starts: Sequence[int], folder: Path) -> bytes | None:
    """`join_blocks`, or for a file that it refuses the init segment that `cut_segments` gives: the segments are
    complete, so the merge after the download needs no second download."""
    from unshackle.core.downloaders.helper import MergeRefused

    try:
        join_blocks(path, offsets, starts)
    except MergeRefused as e:
        log.debug(f"{path.name} takes the merge after the download: {e}")
        return cut_segments(path, offsets, folder)
    return None
