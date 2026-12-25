"""The injection of an RPU file into the samples of a fragmented MP4: the frame that each RPU goes to, the boxes, the
layouts it refuses, and the muxed hybrid against the one of dovi_tool."""

from __future__ import annotations

import json
import struct
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.core.test_hls_keys import decoded
from tests.core.test_hls_merge_segments import blocks
from tests.core.test_hls_merge_segments import dovi_clips as dovi_clips  # noqa: F401
from tests.core.test_hls_merge_segments import dv_records
from tests.core.test_hybrid_dv_fixup import muxed
from tests.core.test_kid_windows import box
from unshackle.core import binaries
from unshackle.core.drm.verify import children
from unshackle.core.tracks import Video
from unshackle.core.tracks import hybrid as hybrid_mod
from unshackle.core.tracks import rpu_inject
from unshackle.core.tracks.rpu_inject import RpuInjection
from unshackle.core.utils import dovi

pytestmark = pytest.mark.unit

SLICE, EOS, RPU = 1, 36, 62
HVCC = bytes(21) + b"\xff\1" + b"\xa1\0\1\0\3\x42\1\1"
SHOWN = (0, 4, 2, 1, 3)
"""The place of each sample of a fragment in presentation order."""


def nal(kind: int, payload: bytes = b"data") -> bytes:
    body = bytes([kind << 1, 1]) + payload
    return struct.pack(">I", len(body)) + body


def nals(sample: bytes) -> list[tuple[int, bytes]]:
    """The type and the payload of each NAL of a sample."""
    found, at = [], 0
    while at < len(sample):
        end = at + 4 + int.from_bytes(sample[at : at + 4], "big")
        found.append((sample[at + 4] >> 1 & 63, sample[at + 6 : end]))
        at = end
    return found


def trak(track: int, handler: bytes, stsd: bytes) -> bytes:
    media = box(b"mdhd", bytes(12), struct.pack(">I", 24), bytes(8)), box(b"hdlr", bytes(8), handler, bytes(13))
    header = box(b"tkhd", bytes(12), struct.pack(">I", track), bytes(68))
    return box(b"trak", header, box(b"mdia", *media, box(b"minf", box(b"stbl", stsd))))


def moov(
    entry: bytes = b"hvc1", hvcc: bytes = HVCC, extra: bytes = b"", entries: int = 1, others: bytes = b""
) -> bytes:
    size = struct.pack(">HH", 3840, 2160)
    sample_entry = box(entry, bytes(24), size, bytes(50), box(b"hvcC", hvcc), extra)
    stsd = box(b"stsd", bytes(4), struct.pack(">I", entries), sample_entry * entries)
    return box(
        b"moov", others, trak(1, b"vide", stsd), box(b"mvex", box(b"trex", struct.pack(">6I", 0, 1, 1, 1, 0, 0)))
    )


def fragment(
    time: int,
    samples: list[bytes],
    *,
    tfhd: bytes = struct.pack(">II", 0x020000, 1),
    flags: int = 0xA01,
    extra: bytes = b"",
    trafs: int = 1,
    truns: int = 1,
    between: bytes = b"",
) -> bytes:
    """A moof and mdat of `samples`, shown as SHOWN says, with one fault when an argument gives one."""
    size = 4 if flags & 0x200 else 0
    rows = b"".join(len(s).to_bytes(4, "big")[:size] + struct.pack(">i", SHOWN[i] - i) for i, s in enumerate(samples))

    def moof(offset: int) -> bytes:
        trun = box(b"trun", struct.pack(">IIi", 1 << 24 | flags, len(samples), offset), rows)
        tfdt = box(b"tfdt", struct.pack(">IQ", 1 << 24, time))
        return box(b"moof", box(b"mfhd", bytes(8)), box(b"traf", box(b"tfhd", tfhd), tfdt, trun * truns, extra) * trafs)

    return moof(len(moof(0)) + len(between) + 8) + between + box(b"mdat", *samples)


def interleaved(time: int, samples: list[bytes], *, tfhd_flags: int = 0x020000, extra: bytes = b"") -> bytes:
    """A moof with the traf of a caption track first, and a trun for the frames before and after its sample."""
    caption, split = b"caption", 2
    rows = [struct.pack(">Ii", len(s), SHOWN[i] - i) for i, s in enumerate(samples)]
    before = sum(map(len, samples[:split]))

    def moof(at: int) -> bytes:
        def trun(offset: int, run: list[bytes], flags: int = 0xA01) -> bytes:
            return box(b"trun", struct.pack(">IIi", 1 << 24 | flags, len(run), offset), *run)

        tfdt = box(b"tfdt", struct.pack(">IQ", 1 << 24, time))
        captions = trun(at + before, [struct.pack(">I", len(caption))], 0x201)
        video = trun(at, rows[:split]), trun(at + before + len(caption), rows[split:])
        return box(
            b"moof",
            box(b"mfhd", bytes(8)),
            box(b"traf", box(b"tfhd", struct.pack(">II", 0x020000, 2)), tfdt, captions),
            box(b"traf", box(b"tfhd", struct.pack(">II", tfhd_flags, 1)), tfdt, *video, extra),
        )

    return moof(len(moof(0)) + 8) + box(b"mdat", *samples[:split], caption, *samples[split:])


def frames(count: int = 5, last: bytes = b"") -> list[bytes]:
    return [nal(SLICE, b"frame%d" % i) + (last if i == count - 1 else b"") for i in range(count)]


def shifted(data: bytes, old: int, new: int) -> bytes:
    """The fragment with the one composition offset `old` changed to `new`."""
    assert data.count(struct.pack(">i", old)) == 1
    return data.replace(struct.pack(">i", old), struct.pack(">i", new))


HEAD = box(b"ftyp", b"iso6", bytes(4)) + moov()
CLIP = HEAD + box(b"sidx", bytes(24)) + fragment(10, frames()) + fragment(15, frames(last=nal(EOS))) + box(b"mfra")


def rpu_file(path: Path, count: int = 10) -> Path:
    path.write_bytes(b"".join(b"\0\0\0\1" + b"\x19rpu%d\x80" % i for i in range(count)))
    return path


def samples_of(data: bytes) -> list[bytes]:
    """The samples of an MP4 of `fragment` or `interleaved`, found through the data offset and the sizes of each trun."""
    found = []
    for kind, moof, moof_end in children(data):
        if kind != b"moof":
            continue
        for start, end in [(body, end) for name, body, end in children(data, moof, moof_end) if name == b"traf"]:
            for trun in [body for name, body, _ in children(data, start, end) if name == b"trun"]:
                _, count, offset = struct.unpack_from(">IIi", data, trun)
                at = moof - 8 + offset
                for size in struct.unpack_from(f">{count * 2}I", data, trun + 12)[::2]:
                    found.append(data[at : at + size])
                    at += size
        assert data[at + 4 : at + 8] in (b"moof", b"")
    return found


@pytest.mark.parametrize(
    "clip",
    [
        CLIP,
        HEAD
        + fragment(10, frames(), tfhd=struct.pack(">III", 0x020010, 1, 12), flags=0x801)
        + fragment(15, frames(last=nal(EOS))),
        moov(extra=bytes(4), others=trak(2, b"clcp", b""))
        + interleaved(10, frames())
        + interleaved(15, frames(last=nal(EOS))),
    ],
    ids=["one-track", "a-default-sample-size", "with-a-caption-track-and-two-truns"],
)
def test_each_rpu_goes_to_its_frame_in_presentation_order_and_an_end_nal_stays_last(
    tmp_path: Path, clip: bytes
) -> None:
    source, output = tmp_path / "base.mp4", tmp_path / "out.mp4"
    source.write_bytes(clip)

    RpuInjection(source, rpu_file(tmp_path / "RPU.bin")).write(output)

    data = output.read_bytes()
    assert [kind for kind, _, _ in children(data) if kind != b"ftyp"] == [b"moov"] + [b"moof", b"mdat"] * 2
    assert data.count(b"trak") == 1 and data.count(b"traf") == 2
    expected = [[(SLICE, b"frame%d" % i), (RPU, b"\x19rpu%d\x80" % (at + SHOWN[i]))] for at in (0, 5) for i in range(5)]
    expected[-1].append((EOS, b"data"))
    assert [nals(sample) for sample in samples_of(data)] == expected
    entry = data.index(b"hvc1") + 4 + 78
    record = next(data[body:end] for kind, body, end in children(data, entry) if kind == b"dvvC")
    assert len(record) == 24 and record[:5] == bytes([1, 0, 8 << 1, 6 << 3 | 0b101, 1 << 4])


@pytest.mark.parametrize(
    ("clip", "reason"),
    [
        (b"", "no fragments"),
        (HEAD + box(b"mdat", b"x"), "no moof"),
        (CLIP[:-20], "inside a box"),
        (HEAD + fragment(0, frames()) + CLIP, "not one moov"),
        (HEAD + fragment(0, frames(), trafs=2), "2 traf"),
        (HEAD + fragment(0, frames(), truns=2), "not in order"),
        (moov(others=trak(2, b"vide", b"")) + fragment(0, frames()) + fragment(5, frames()), "2 trak"),
        (HEAD + fragment(0, frames(), tfhd=struct.pack(">IIQ", 1, 1, 0)), "base data offset"),
        (HEAD + fragment(0, frames(), tfhd=struct.pack(">II", 0, 2)), "no fragments"),
        (HEAD + interleaved(0, frames(), tfhd_flags=0), "base data offset"),
        (HEAD + interleaved(0, frames(), extra=box(b"tfdt", bytes(8))), "one tfhd and one tfdt"),
        (HEAD + fragment(0, frames(), flags=0xA00), "without a data offset"),
        (HEAD + fragment(0, frames(), flags=0x801), "or sample sizes"),
        (HEAD + fragment(0, frames(), between=box(b"free", b"x")), "between moof and mdat"),
        (HEAD + fragment(0, frames()).replace(b"\x44mdat", b"\x43mdat")[:-1], "past the mdat"),
        (HEAD + fragment(0, frames(), extra=box(b"senc", bytes(8))), "layout of the samples"),
        (HEAD + fragment(0, frames()) + fragment(4, frames()), "goes back"),
        (HEAD + fragment(0, frames()) + fragment(5, [nal(RPU), *frames(4)]), "holds an RPU"),
        (HEAD + fragment(0, frames()) + fragment(5, [b"\0\0\0\x40\2\1", *frames(4)]), "longer than the sample"),
        (HEAD + fragment(0, frames()) + fragment(5, [*frames(4), b""]), "with no picture"),
        (moov(entries=2) + fragment(0, frames()) + fragment(5, frames()), "sample entries"),
        (moov(entry=b"dvh1") + fragment(0, frames()) + fragment(5, frames()), "sample entries"),
        (moov(extra=box(b"dvvC", bytes(24))) + fragment(0, frames()) + fragment(5, frames()), "signals Dolby Vision"),
        (moov(hvcc=bytes(21) + b"\xfd\1") + fragment(0, frames()) + fragment(5, frames()), "short NAL lengths"),
        (moov(hvcc=bytes(21) + b"\xff\0") + fragment(0, frames()) + fragment(5, frames()), "no parameter sets"),
        (HEAD + fragment(0, frames()), "10 RPUs for 5 frames"),
        (HEAD + fragment(0, frames()) + shifted(fragment(5, frames()), -1, -5), "one presentation time"),
        (HEAD + shifted(fragment(0, frames()), 3, 9) + fragment(5, [nal(19), *frames(4)]), "overlap in time"),
        (HEAD + shifted(fragment(0, frames()), 3, 9) + fragment(5, [nal(21), *frames(4)]), "overlap in time"),
        (HEAD + fragment(0, frames(), tfhd=struct.pack(">III", 0x020010, 1, 1 << 30), flags=0x801), "past the mdat"),
        (HEAD + struct.pack(">I4sQ", 1, b"free", (1 << 63) - 1), "no file can have|inside a box"),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_another_layout_is_refused_and_leaves_no_file(tmp_path: Path, clip: bytes, reason: str) -> None:
    source, output = tmp_path / "base.mp4", tmp_path / "out.mp4"
    source.write_bytes(clip)
    rpu = rpu_file(tmp_path / "RPU.bin")

    with pytest.raises(ValueError, match=reason):
        RpuInjection(source, rpu).write(output)
    assert not output.exists()


def packets(path: Path) -> list[tuple[float, bytes]]:
    """The presentation time and the bytes of each video packet, in decode order."""
    run = subprocess.run(  # nosec B603
        [str(binaries.FFProbe), "-v", "error", "-select_streams", "v", "-show_packets", "-show_data", "-of", "json"]
        + [str(path)],
        capture_output=True,
        check=True,
    )
    return [
        (
            float(packet["pts_time"]),
            b"".join(bytes.fromhex(line[10:50]) for line in packet["data"].strip().splitlines()),
        )
        for packet in json.loads(run.stdout)["packets"]
    ]


@pytest.fixture
def per_frame_rpus(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The RPU step gives an RPU with another L1 for each of the 96 frames, so a wrong order shows."""

    def extract(self: Any, video: Any) -> None:
        shots = [
            {
                "start": i,
                "duration": 1,
                "metadata_blocks": [{"Level1": {"min_pq": 0, "max_pq": 2100 + i, "avg_pq": 900}}],
            }
            for i in range(96)
        ]
        level6 = {"max_display_mastering_luminance": 1000, "min_display_mastering_luminance": 1}
        level6 |= {"max_content_light_level": 1000, "max_frame_average_light_level": 400}
        spec = tmp_path / "generate.json"
        spec.write_text(json.dumps({"cm_version": "V29", "profile": "8.1", "level6": level6, "shots": shots}))
        dovi.generate(spec, hybrid_mod.config.directories.temp / "RPU.bin", status=None)

    monkeypatch.setattr(hybrid_mod.Hybrid, "extract_rpu", extract)


@pytest.fixture
def hybrid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dovi_clips: dict[str, Path], per_frame_rpus: None
) -> Callable[[str], tuple[Path, list[str]]]:
    """Mux a hybrid of an open-GOP base with B-frames; its file, and the paths that dovi_tool wrote."""

    def build(name: str) -> tuple[Path, list[str]]:
        folder = tmp_path / name
        folder.mkdir()
        videos = []
        for clip, range_ in (("hdr-a", Video.Range.HDR10), ("dv-a", Video.Range.DV)):
            video = Video(f"https://example.com/{clip}.m3u8", "en", codec=Video.Codec.HEVC, range_=range_, fps=24)
            video.hybrid_ingredient = video.hybrid_base_only = True
            video.path = folder / f"{clip}.mp4"
            (folder / clip).mkdir()
            parts = [part.read_bytes() for part in blocks(folder / clip, dovi_clips, (clip, clip))]
            header = next(body - 8 for kind, body, _ in children(parts[1]) if kind == b"moof")
            video.path.write_bytes(parts[0] + parts[1][header:])
            videos.append(video)
        raw: list[str] = []
        inject = dovi.inject_rpu

        def recorded(source: Path, rpu: Path, output: Path, **kwargs: Any) -> bytes:
            raw.append(output.name)
            return inject(source, rpu, output, **kwargs)

        monkeypatch.setattr(dovi, "inject_rpu", recorded)
        return muxed(folder, monkeypatch, videos, Video.Range.HYBRID), raw

    return build


def test_the_muxed_hybrid_equals_the_one_of_dovi_tool(
    hybrid: Callable[[str], tuple[Path, list[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The raw stream of the dovi_tool path also has an access unit delimiter (type 35) in each frame and the parameter
    sets of the hvcC box before those of each random access point."""
    injected, raw = hybrid("mp4")
    assert raw == []
    monkeypatch.setattr(rpu_inject, "LARGEST_FRAGMENT", 0)
    reference, raw = hybrid("raw")
    assert raw == ["HDR10-DV-0p.hevc"]

    ours, theirs = packets(injected), packets(reference)
    # the clips have a clock of 1 ms, so a frame of the second block can start 1 ms off the exact rate
    assert len(ours) == 96 and [time for time, _ in ours] == pytest.approx([time for time, _ in theirs], abs=0.0011)
    for (_, sample), (_, expected) in zip(ours, theirs, strict=True):
        assert set(nals(sample)) == {unit for unit in nals(expected) if unit[0] != 35}
    rpus = [unit for _, sample in ours for unit in nals(sample) if unit[0] == RPU]
    assert len(rpus) == len(set(rpus)) == 96
    assert dv_records(injected) == dv_records(reference) == ["8.1"]
    assert decoded(injected) == decoded(reference)


def test_a_fragment_refused_during_the_write_sends_the_base_to_dovi_tool(
    hybrid: Callable[[str], tuple[Path, list[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    injected, calls = RpuInjection.injected, []

    def refused(self: RpuInjection, *args: Any) -> bytes:
        calls.append(1)
        if len(calls) == 2:
            raise ValueError("a sample with no picture")
        return injected(self, *args)

    monkeypatch.setattr(RpuInjection, "injected", refused)
    output, raw = hybrid("refused")

    assert raw == ["HDR10-DV-0p.hevc"] and len(packets(output)) == 96
    assert dv_records(output) == ["8.1"]
