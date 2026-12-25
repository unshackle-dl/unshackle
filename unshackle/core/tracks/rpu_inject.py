"""Put the RPUs of a dovi_tool RPU file into the samples of a fragmented HEVC MP4, with no raw H.265 copy of the video."""

from __future__ import annotations

import errno
import os
import struct
from collections.abc import Iterator
from itertools import accumulate
from pathlib import Path
from typing import BinaryIO, NamedTuple

from unshackle.core.drm.verify import ENTRY_FIELDS, Moov, children, read_top_boxes

START_CODE = b"\0\0\0\1"
RPU_HEADER = b"\x7c\x01"
"""The NAL header of an RPU (type 62), which an RPU file leaves out."""
RPU, END_OF_STREAM = 62, (36, 37)
CLOSED, OPEN = range(16, 21), 21
"""The NAL types of a random access point: after an IDR or BLA no picture is shown before the pictures ahead of it, and
after a CRA the leading pictures can be."""
LARGEST_FRAGMENT = 256 * 1024 * 1024
"""A fragment is read into memory whole."""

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


class Run(NamedTuple):
    """The samples of one trun box: their place in the file, their sizes, the flags of the trun, the bytes of its first
    sample flags, and its rows as one list, in which each ``fields``-th word from ``column`` is a sample size."""

    samples_at: int
    sizes: list[int]
    flags: int
    first_flags: bytes
    rows: list[int]
    column: int
    fields: int


class Fragment(NamedTuple):
    """The bytes of a moof before its traf, those of the traf before its trun boxes, and the samples."""

    moof: bytes
    traf: bytes
    runs: list[Run]


def box(kind: bytes, *body: bytes) -> bytes:
    return struct.pack(">I4s", sum(map(len, body)) + 8, kind) + b"".join(body)


def parts(body: bytes) -> Iterator[tuple[bytes, bytes, bytes]]:
    """Yield (type, whole box, body) for each box of ``body``."""
    start = 0
    for kind, at, stop in children(body):
        yield kind, body[start:stop], body[at:stop]
        start = stop


def is_video(trak: bytes) -> bool:
    track = Moov()
    track.read(trak)
    return b"vide" in track.handlers.values()


class RpuInjection:
    """The injection of an RPU file into an MP4, one RPU for each sample of its video track in presentation order.

    The output holds only the video track, as the raw H.265 of the dovi_tool path does.

    Raises ValueError, before it writes anything, for a layout it does not know and for an RPU count that is not the
    frame count. A damaged box can also raise one of `UNREADABLE`. The presentation times are in decode order.
    """

    UNREADABLE = (struct.error, IndexError, ValueError, MemoryError, OverflowError, RecursionError)

    def __init__(self, source: Path, rpu: Path) -> None:
        self.source = source
        self.ftyp = b""
        self.moov = b""
        self.track = Moov()
        self.fragments: list[Fragment] = []
        self.presentation_times: list[int] = []
        self.last_decode_time = -1
        try:
            self.read_layout()
        except OSError as e:
            if e.errno != errno.EINVAL:
                raise
            raise ValueError("a box size that no file can have") from None

        lead, *rpus = rpu.read_bytes().split(START_CODE)
        if lead or len(rpus) != len(self.presentation_times):
            raise ValueError(f"{len(rpus)} RPUs for {len(self.presentation_times)} frames")
        if len(set(self.presentation_times)) != len(self.presentation_times):
            raise ValueError("two frames have one presentation time")
        self.nals = [b""] * len(rpus)
        for frame, payload in zip(sorted(range(len(rpus)), key=self.presentation_times.__getitem__), rpus, strict=True):
            self.nals[frame] = (len(payload) + 2).to_bytes(4, "big") + RPU_HEADER + payload
        self.latest_before = [-1 << 63, *accumulate(self.presentation_times, max)]
        self.earliest_from = list(accumulate(reversed(self.presentation_times), min))[::-1]
        self.moov = self.signalled_moov()

    def read_layout(self) -> None:
        """Read the header and the place of each sample. Every other box is left out of the output, because the new
        sample sizes make an index (sidx, mfra) wrong."""
        with self.source.open("rb") as f:
            start, moof, moof_at = 0, None, 0
            for kind, body in read_top_boxes(f):
                end = f.tell()
                if moof is not None and kind != b"mdat":
                    raise ValueError(f"{kind!r} box between moof and mdat")
                if kind == b"ftyp":
                    f.seek(start)
                    self.ftyp = f.read(end - start)
                elif kind == b"moov":
                    if self.moov or not body:
                        raise ValueError("not one moov")
                    self.moov = b"".join(part for name, part, _ in parts(body) if name != b"trak" or is_video(part))
                    self.track.read(self.moov)
                elif kind == b"moof":
                    moof, moof_at = body, start
                elif kind == b"mdat":
                    if moof is None or not self.moov:
                        raise ValueError("mdat with no moof")
                    self.add_fragment(moof, moof_at, start, end)
                    moof = None
                start = end
            if moof is not None or start != os.fstat(f.fileno()).st_size:
                raise ValueError("the file ends inside a box")
        if not self.presentation_times:
            raise ValueError("no fragments")

    def add_fragment(self, moof: bytes, moof_at: int, mdat_at: int, end: int) -> None:
        """Record the video samples of a moof, whose mdat box is at ``mdat_at`` and stops at ``end``."""
        ours = [self.of_video(body) for kind, _, body in parts(moof) if kind == b"traf"]
        if not any(ours):
            return
        if ours.count(True) != 1:
            raise ValueError(f"{ours.count(True)} traf boxes of the video in a moof")
        traf = next(body for kind, _, body in parts(moof) if kind == b"traf" and self.of_video(body))
        boxes = [(kind, body) for kind, _, body in parts(traf)]
        kinds = [kind for kind, _ in boxes]
        if any(kinds.count(kind) != 1 for kind in (b"tfhd", b"tfdt")):
            raise ValueError("a traf without one tfhd and one tfdt box")
        if {b"senc", b"saiz", b"saio", b"subs"}.intersection(kinds):
            raise ValueError("a box that holds the layout of the samples")
        found = dict(boxes)

        flags, track = struct.unpack_from(">II", found[b"tfhd"])
        if flags & 0x01 or not (ours[0] or flags & 0x020000) or track not in self.track.defaults:
            raise ValueError("a tfhd with a base data offset or an unknown track")
        at = 12 if flags & 0x02 else 8
        duration = struct.unpack_from(">I", found[b"tfhd"], at)[0] if flags & 0x08 else self.track.defaults[track][1]
        at += 4 if flags & 0x08 else 0
        default_size = struct.unpack_from(">I", found[b"tfhd"], at)[0] if flags & 0x10 else 0
        time = struct.unpack_from(">Q" if found[b"tfdt"][0] == 1 else ">I", found[b"tfdt"], 4)[0]
        if time <= self.last_decode_time:
            raise ValueError("a decode time that goes back")

        runs = []
        samples_end = mdat_at + 8
        for trun in (body for kind, body in boxes if kind == b"trun"):
            flags, count, offset = struct.unpack_from(">IIi", trun)
            column, fields = (flags & 0x100).bit_count(), (flags & 0xF00).bit_count()
            rows = list(struct.unpack_from(f">{count * fields}I", trun, 16 if flags & 0x04 else 12))
            if not flags & 0x200 and default_size:
                if count * default_size > end - mdat_at:
                    raise ValueError("samples that go past the mdat")
                for at in range(count):
                    rows.insert(at * (fields + 1) + column, default_size)
                flags, fields = flags | 0x200, fields + 1
            if not flags & 0x01 or not flags & 0x200:
                raise ValueError("a trun without a data offset or sample sizes")
            sizes = rows[column::fields]
            if moof_at + offset < samples_end:
                raise ValueError("samples that are not in order in the mdat")
            samples_end = moof_at + offset + sum(sizes)

            durations = rows[::fields] if flags & 0x100 else [duration] * count
            shifts = rows[fields - 1 :: fields] if flags & 0x800 else [0] * count
            for length, shift in zip(durations, shifts, strict=True):
                # some encoders write a negative composition offset in a version 0 trun too
                self.presentation_times.append(time + (shift - (1 << 32) if shift >> 31 else shift))
                self.last_decode_time = time
                time += length
            runs.append(Run(moof_at + offset, sizes, flags, trun[12:16] if flags & 0x04 else b"", rows, column, fields))
        if samples_end > end:
            raise ValueError("samples that go past the mdat")
        if samples_end - mdat_at > LARGEST_FRAGMENT:
            raise ValueError("a fragment too large to read whole")
        outside = b"".join(part for kind, part, _ in parts(moof) if kind != b"traf")
        inside = b"".join(part for kind, part, _ in parts(traf) if kind != b"trun")
        self.fragments.append(Fragment(outside, inside, runs))

    def of_video(self, traf: bytes) -> bool:
        """Whether the body of a traf box is of the video track, the one track that the moov still has."""
        track = next((struct.unpack_from(">I", body, 4)[0] for kind, _, body in parts(traf) if kind == b"tfhd"), 0)
        return track in self.track.timescales

    def signalled_moov(self) -> bytes:
        """The moov body with a dvvC box (profile 8.1) behind the hvcC box of its one HEVC sample entry.

        Some sample entries end in four zero bytes, and a box behind those is lost.
        """
        moov = self.moov
        start, end, parents = 0, len(moov), []
        for name in (b"trak", b"mdia", b"minf", b"stbl", b"stsd"):
            found = [(body, stop) for kind, body, stop in children(moov, start, end) if kind == name]
            if len(found) != 1:
                raise ValueError(f"{len(found)} {name.decode()} boxes")
            start, end = found[0]
            parents.append((start, end))
        entries = list(children(moov, start + 8, end))
        if len(entries) != 1 or entries[0][0] not in (b"hvc1", b"hev1"):
            raise ValueError(f"sample entries {[kind for kind, _, _ in entries]}")
        _, start, end = entries[0]
        parents.append((start, end))
        boxes = {kind: (body, stop) for kind, body, stop in children(moov, start + ENTRY_FIELDS[b"encv"][0], end)}
        if b"dvcC" in boxes or b"dvvC" in boxes:
            raise ValueError("the sample entry signals Dolby Vision")
        config = moov[slice(*boxes.get(b"hvcC", (0, 0)))]
        # drop_hvcc_arrays leaves no parameter sets, and only a raw H.265 file makes mkvmerge take them from the samples
        if len(config) < 23 or config[21] & 3 != 3 or not config[22]:
            raise ValueError("an hvcC with no parameter sets or with short NAL lengths")

        width, height = struct.unpack_from(">HH", moov, start + 24)
        record = struct.pack(">BBHB", 1, 0, 8 << 9 | self.level(width, height) << 3 | 0b101, 1 << 4)
        out = bytearray(moov)
        at = boxes[b"hvcC"][1]
        out[at:at] = box(b"dvvC", record.ljust(24, b"\0"))
        for body, stop in parents:
            if struct.unpack_from(">I", moov, body - 8)[0] != stop - body + 8:
                raise ValueError("a 64-bit box size in the moov")
            struct.pack_into(">I", out, body - 8, stop - body + 40)
        return bytes(out)

    def level(self, width: int, height: int) -> int:
        """The Dolby Vision level of the picture size and the mean frame rate, as mkvmerge sets it for raw H.265."""
        timescale = next(iter(self.track.timescales.values()))
        rate = round(
            (len(self.presentation_times) - 1)
            * timescale
            / max(max(self.presentation_times) - min(self.presentation_times), 1),
            2,
        )
        level = next((level for level, pixels in LEVELS.items() if width * height * rate <= pixels), 13)
        return 11 if level == 10 and width > 3840 else level

    def write(self, output: Path) -> None:
        """Write the MP4 with the RPUs. An error deletes the unfinished output."""
        try:
            with self.source.open("rb") as f, output.open("wb") as out:
                out.write(self.ftyp + box(b"moov", self.moov))
                frames = iter(range(len(self.nals)))
                for fragment in self.fragments:
                    out.write(self.injected(f, fragment, frames))
        except BaseException:
            output.unlink(missing_ok=True)
            raise

    def check_join(self, frame: int, kind: int) -> None:
        """Raise ValueError when pictures ahead of a random access point are shown after it: two joined streams overlap
        in time, and one sort over both would swap their RPUs."""
        first = self.presentation_times[frame] if kind == OPEN else self.earliest_from[frame]
        if (kind == OPEN or kind in CLOSED) and first <= self.latest_before[frame]:
            raise ValueError("two streams that overlap in time")

    def injected(self, source: BinaryIO, fragment: Fragment, frames: Iterator[int]) -> bytes:
        """The moof and mdat of a fragment, with the RPU of the next of ``frames`` in each sample.

        The RPU is the last NAL of its sample, but an end of sequence or end of bitstream NAL must stay after it.
        """
        outside, traf, runs = fragment
        moof_size = 16 + len(outside) + len(traf) + sum(20 + len(run.first_flags) + 4 * len(run.rows) for run in runs)
        truns = b""
        samples: list[bytes | memoryview] = []
        written = 0
        for run in runs:
            source.seek(run.samples_at)
            data = source.read(sum(run.sizes))
            view = memoryview(data)
            offset = moof_size + 8 + written
            sizes = []
            at = 0
            for size in run.sizes:
                start, end = at, at + size
                cut = at
                frame = next(frames)
                while at < end:
                    length, header = struct.unpack_from(">IB", data, at)
                    kind = header >> 1 & 0x3F
                    at += 4 + length
                    if kind == RPU or length < 2:
                        raise ValueError("a sample that holds an RPU or an empty NAL")
                    self.check_join(frame, kind)
                    if kind not in END_OF_STREAM:
                        cut = at
                if at != end or cut == start:
                    raise ValueError("a sample with no picture or with a NAL longer than the sample")
                rpu = self.nals[frame]
                samples += (view[start:cut], rpu, view[cut:end])
                sizes.append(size + len(rpu))
            written += sum(sizes)
            rows = run.rows.copy()
            rows[run.column :: run.fields] = sizes
            head = struct.pack(">IIi", run.flags, len(sizes), offset) + run.first_flags
            truns += box(b"trun", head, struct.pack(f">{len(rows)}I", *rows))
        moof = box(b"moof", outside, box(b"traf", traf, truns))
        return b"".join((moof, struct.pack(">I4s", written + 8, b"mdat"), *samples))
