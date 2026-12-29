"""HLS.merge_segments must keep the ffmpeg child off the terminal.

merge_segments runs while the download progress tree is live. A child that inherits the
terminal moves the cursor out from under rich, which leaves an orphaned copy of the tree
on screen. Real trigger: ffmpeg refuses DTS-UHD audio with "Cannot map stream #0:0".
"""

import json
import logging
import os
import subprocess
import tempfile
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import Any

import click
import pytest
import requests

from tests.core.test_hls_keys import decoded, timeline
from tests.core.test_resume_hls_integration import server as server  # noqa: F401
from unshackle.core import binaries
from unshackle.core.api.errors import categorize_exception
from unshackle.core.config import config
from unshackle.core.drm.verify import (
    children,
    drop_hvcc_arrays,
    find_child_box,
    first_entry,
    media_span,
    read_top_level_box,
    walk,
)
from unshackle.core.manifests.dash import retime
from unshackle.core.manifests.hls import HLS
from unshackle.core.manifests.ism_init import build_dvcc
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.tracks import Video
from unshackle.core.tracks.track import Track
from unshackle.core.utils import dovi

FFMPEG_ERROR = "[out#0/mp4 @ 0x0] Cannot map stream #0:0 - unsupported type."


@pytest.fixture
def segments(tmp_path: Path) -> list[Path]:
    save_dir = tmp_path / "Audio_segments"
    save_dir.mkdir()
    paths = []
    for i in range(3):
        path = save_dir / f"{i:05}.mp4"
        path.write_bytes(f"segment-{i}".encode())
        paths.append(path)
    return paths


def _capture_fd(fd: int):
    """Redirect a raw file descriptor to a temp file, returning (restore, read)."""
    sink = tempfile.TemporaryFile()
    saved = os.dup(fd)
    os.dup2(sink.fileno(), fd)

    def restore() -> bytes:
        os.dup2(saved, fd)
        os.close(saved)
        sink.seek(0)
        data = sink.read()
        sink.close()
        return data

    return restore


def test_failed_ffmpeg_concat_writes_nothing_to_the_terminal(
    tmp_path: Path, segments: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(args, **kwargs):
        # emulate the child: with no capture it writes straight to the inherited terminal
        if not kwargs.get("capture_output") and kwargs.get("stderr") is None:
            os.write(2, (FFMPEG_ERROR + "\n").encode())
            raise subprocess.CalledProcessError(1, args)
        raise subprocess.CalledProcessError(1, args, output="", stderr=FFMPEG_ERROR)

    monkeypatch.setattr("unshackle.core.manifests.hls.binaries.FFMPEG", Path("ffmpeg"))
    monkeypatch.setattr("unshackle.core.manifests.hls.subprocess.run", fake_run)

    save_path = tmp_path / "Audio.mp4"
    read_stderr = _capture_fd(2)
    try:
        HLS.merge_segments(segments=segments, save_path=save_path)
    finally:
        leaked = read_stderr()

    assert leaked == b"", f"ffmpeg output reached the terminal: {leaked!r}"
    assert save_path.read_bytes() == b"segment-0segment-1segment-2"


def test_binary_concat_advances_progress_per_segment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """FFmpeg concat reports nothing, so the fallback is the only place a count can come from."""
    segments = []
    for i in range(4):
        seg = tmp_path / f"seg{i}.mp4"
        seg.write_bytes(b"\x00" * 16)
        segments.append(seg)

    calls: list[dict] = []
    # no ffmpeg binary means merge_segments takes the binary fallback
    monkeypatch.setattr("unshackle.core.manifests.hls.binaries.FFMPEG", None)
    HLS.merge_segments(
        segments=segments,
        save_path=tmp_path / "out.mp4",
        progress=lambda **kwargs: calls.append(kwargs),
    )

    assert calls.count({"advance": 1}) == len(segments), f"expected one advance per segment, got {calls}"
    assert (tmp_path / "out.mp4").stat().st_size == 4 * 16


def test_cleanup_never_climbs_past_the_segment_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A download directory may itself say "_segments". Only the track's own segment store
    may be removed, never a parent that merely contains the word.
    """
    library = tmp_path / "media_segments"
    store = library / "temp" / "task_x" / "Audio_1.mp4_segments" / "segments"
    store.mkdir(parents=True)
    keep = library / "Some Other Movie.mkv"
    keep.write_bytes(b"do not delete me")

    segments = []
    for i in range(2):
        seg = store / f"{i:05}.mp4"
        seg.write_bytes(b"\x00" * 8)
        segments.append(seg)

    monkeypatch.setattr("unshackle.core.manifests.hls.binaries.FFMPEG", None)
    HLS.merge_segments(segments=segments, save_path=library / "out.mp4")

    assert keep.exists(), "cleanup deleted an unrelated file in the download directory"
    assert library.exists()
    assert not (library / "temp" / "task_x" / "Audio_1.mp4_segments").exists(), "the segment store was left behind"


@pytest.fixture
def ffmpeg_ok(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Patch in an ffmpeg that writes b"merged" and succeeds; gives the kwargs of each call."""
    calls: list[dict] = []

    def fake_run(args, **kwargs):
        calls.append(kwargs)
        Path(args[-1]).write_bytes(b"merged")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr("unshackle.core.manifests.hls.binaries.FFMPEG", Path("ffmpeg"))
    monkeypatch.setattr("unshackle.core.manifests.hls.subprocess.run", fake_run)
    return calls


def test_segment_delete_error_after_ffmpeg_success_keeps_the_output(
    tmp_path: Path, segments: list[Path], ffmpeg_ok: list[dict], monkeypatch: pytest.MonkeyPatch
) -> None:
    real_unlink = Path.unlink

    def locked_unlink(self, *args, **kwargs):
        if self == segments[1]:
            raise PermissionError(13, "The process cannot access the file", str(self))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked_unlink)

    save_path = tmp_path / "out.mp4"
    HLS.merge_segments(segments=segments, save_path=save_path)

    assert save_path.read_bytes() == b"merged"


HDR10 = (
    ":hdr10=1:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc"
    ":master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1):max-cll=1000,400"
)
HEVC = {
    "a": ("640x360", "yuv420p", ""),
    "b": ("320x180", "yuv420p", ""),
    "c": ("640x360", "yuv420p", ":ctu=16:no-sao=1:ref=1"),
    "a-rate": ("640x360", "yuv420p", ":bitrate=300"),
    "hdr": ("640x360", "yuv420p10le", HDR10),
    "hdr-small": ("320x180", "yuv420p10le", HDR10),
}
TONES = {
    "tone": ("48000", "2", "128k"),
    "rate": ("44100", "2", "128k"),
    "surround": ("48000", "6", "128k"),
    "tone-rate": ("48000", "2", "96k"),
}
FRAGMENTED = ["-movflags", "frag_keyframe+empty_moov+default_base_moof"]


def ffmpeg(*args: str | Path) -> None:
    subprocess.run([str(binaries.FFMPEG), "-nostdin", "-v", "error", *map(str, args)], check=True)  # nosec B603


def dolby_vision(clip: Path, out: Path) -> Path:
    """`clip` as a dvh1 track whose sample entry carries a dvcC box after its hvcC."""
    data = clip.read_bytes()
    stsd = next((body, end) for kind, body, end in walk(data) if kind == b"stsd")
    _, entry, entry_end = next(children(data, stsd[0] + 8, stsd[1]))
    dvcc = build_dvcc(640, 360, 24.0, None)
    grown = bytearray(data[:entry_end] + dvcc + data[entry_end:])
    grown[entry - 4 : entry] = b"dvh1"
    for start in [body - 8 for _, body, end in walk(data) if body - 8 < entry_end <= end] + [entry - 8]:
        grown[start : start + 4] = (int.from_bytes(grown[start : start + 4], "big") + len(dvcc)).to_bytes(4, "big")
    out.write_bytes(grown)
    return out


@pytest.fixture(scope="module")
def clips(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Fragmented 2 s clips: H.265 with other configs, H.265 with Dolby Vision, H.264 and AAC tones."""
    if not binaries.FFMPEG:
        pytest.skip("requires ffmpeg")
    tmp = tmp_path_factory.mktemp("hevc-join")
    for name, (size, pix, x265) in HEVC.items():
        ffmpeg(
            "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=24:duration=2", "-c:v", "libx265", "-preset", "ultrafast",
            "-tag:v", "hvc1", "-pix_fmt", pix, "-x265-params", f"keyint=24:min-keyint=24:log-level=none{x265}",
            *FRAGMENTED, tmp / f"{name}.mp4",
        )  # fmt: skip
    for name in ("a", "b"):
        dolby_vision(tmp / f"{name}.mp4", tmp / f"dv-{name}.mp4")
    for name, source, codec in (
        (
            "long-h265",
            "testsrc2=size=640x360:rate=24",
            ["-c:v", "libx265", "-preset", "fast", "-x265-params", "keyint=24:open-gop=0:log-level=none"],
        ),
        ("long-h264", "testsrc2=size=640x360:rate=24", ["-c:v", "libx264", "-g", "24"]),
        ("long-aac", "sine=frequency=440:sample_rate=48000", ["-c:a", "aac", "-frag_duration", "1000000"]),
    ):
        ffmpeg("-f", "lavfi", "-i", f"{source}:duration=4", *codec, *FRAGMENTED, tmp / f"{name}.mp4")  # fmt: skip
    for name, size in (("avc-a", "640x360"), ("avc-b", "320x180")):
        ffmpeg("-f", "lavfi", "-i", f"testsrc2=size={size}:rate=24:duration=2", "-c:v", "libx264", *FRAGMENTED, tmp / f"{name}.mp4")  # fmt: skip
    for name, codec, flags in (
        ("avc-b0", ["-bf", "0"], FRAGMENTED),
        ("avc-edit", ["-bf", "3"], ["-movflags", "frag_keyframe+empty_moov+default_base_moof+delay_moov"]),
        ("ts", ["-f", "mpegts"], []),
    ):
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=2", "-c:v", "libx264", "-g", "24", *codec, *flags, tmp / f"{name}.{'ts' if name == 'ts' else 'mp4'}")  # fmt: skip
    for name, (rate, channels, bitrate) in TONES.items():
        ffmpeg(
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={rate}:duration=2", "-ac", channels, "-c:a", "aac",
            "-b:a", bitrate, "-aac_pns", "0", *FRAGMENTED, tmp / f"{name}.mp4",
        )  # fmt: skip
    return {path.stem: path for path in tmp.iterdir()}


OPEN_GOP = "keyint=24:min-keyint=24:scenecut=0:open-gop=1:bframes=4:repeat-headers=0:log-level=none" + HDR10


@pytest.fixture(scope="module")
def dovi_clips(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Fragmented 2 s HDR10 clips with open GOPs: plain, with a profile 8.1 RPU and with a profile 5 RPU, for two
    encoder settings that give other parameter sets."""
    if not (binaries.FFMPEG and binaries.DoviTool and binaries.MKVToolNix):
        pytest.skip("requires ffmpeg, dovi_tool and mkvmerge")
    tmp = tmp_path_factory.mktemp("dovi-join")
    level6 = {"max_display_mastering_luminance": 1000, "min_display_mastering_luminance": 1}
    level6 |= {"max_content_light_level": 1000, "max_frame_average_light_level": 400}
    for profile in ("8.1", "5"):
        meta = tmp / f"{profile}.json"
        meta.write_text(json.dumps({"cm_version": "V40", "profile": profile, "length": 48, "level6": level6}))
        dovi.generate(meta, tmp / f"{profile}.rpu")
    clips = {}
    for name, extra in (("a", ""), ("c", ":ctu=16:no-sao=1:ref=1")):
        raw = tmp / f"{name}.hevc"
        ffmpeg(
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=2", "-c:v", "libx265", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p10le", "-x265-params", OPEN_GOP + extra, "-f", "hevc", raw,
        )  # fmt: skip
        for variant, profile, tag in (
            (f"hdr-{name}", None, "hvc1"),
            (f"dv-{name}", "8.1", "hvc1"),
            (f"dv5-{name}", "5", "dvh1"),
        ):
            stream = raw
            if profile:
                stream = tmp / f"{variant}.hevc"
                dovi.inject_rpu(raw, tmp / f"{profile}.rpu", stream)
            subprocess.run(  # nosec B603
                [str(binaries.MKVToolNix), "-q", "-o", str(tmp / f"{variant}.mkv"), "--default-duration", "0:24fps"]
                + [str(stream)],
                check=True,
            )
            clips[variant] = tmp / f"{variant}.mp4"
            ffmpeg("-i", tmp / f"{variant}.mkv", "-c", "copy", "-tag:v", tag, "-strict", "unofficial", *FRAGMENTED, clips[variant])  # fmt: skip
    return clips


def dv_records(path: Path) -> list[str]:
    """The Dolby Vision profile and compatibility ID of each configuration record of the video of `path`."""
    run = subprocess.run(  # nosec B603
        [str(binaries.FFProbe), "-v", "error", "-select_streams", "v", "-show_streams", "-of", "json", str(path)],
        capture_output=True,
        check=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    side_data = [data for stream in json.loads(run.stdout)["streams"] for data in stream.get("side_data_list", [])]
    return [
        f"{data['dv_profile']}.{data['dv_bl_signal_compatibility_id']}" for data in side_data if "dv_profile" in data
    ]


def mkv(path: Path) -> Path:
    """`path` muxed by mkvmerge."""
    if not binaries.MKVToolNix:
        pytest.skip("requires mkvmerge")
    out = path.with_suffix(".mkv")
    subprocess.run([str(binaries.MKVToolNix), "-q", "-o", str(out), str(path)], check=True)  # nosec B603
    return out


def rpu_frames(stream: Path) -> str:
    """The frame count line of the summary of the RPUs of a raw H.265 stream."""
    rpu = stream.with_suffix(".rpu")
    dovi.extract_rpu(stream, rpu, mode=None)
    return next(line.strip() for line in dovi.info_summary(rpu).splitlines() if "Frames" in line)


def blocks(tmp_path: Path, clips: dict[str, Path], names: Sequence[str], start: int | None = 10) -> list[Path]:
    """A copy of each clip in a segment store, on one decode timeline from `start` seconds, each from where the one before
    it ends. With no `start`, each copy keeps the time of its clip."""
    store = tmp_path / "Video_segments"
    store.mkdir()
    copies, at = [], None
    for i, name in enumerate(names):
        data = clips[name].read_bytes()
        if start is not None:
            span = media_span(clips[name])
            assert span
            first, end, timescale, _ = span
            at = start * timescale if at is None else at
            data = retime(data, None, at - first, name)
            at += end - first
        copies.append(store / f"{i}{clips[name].suffix}")
        copies[-1].write_bytes(data)
    return copies


def cut(tmp_path: Path, clip: Path, groups: Sequence[Sequence[int]]) -> list[Path]:
    """A block in a segment store for each group of fragments of `clip`, each behind the init segment of the clip."""
    data = clip.read_bytes()
    init, fragments = b"", []
    for kind, body, end in children(data):
        if kind == b"moof":
            fragments.append(b"")
        if fragments:
            fragments[-1] += data[body - 8 : end]
        else:
            init += data[body - 8 : end]
    store = tmp_path / "Video_segments"
    store.mkdir()
    for i, group in enumerate(groups):
        (store / f"{i}.mp4").write_bytes(init + b"".join(fragments[n] for n in group))
    return sorted(store.iterdir())


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The arguments of each FFmpeg run from here on, which still runs, and after them the concat script it reads."""
    calls: list[list[str]] = []
    real = subprocess.run

    def run(args: list[Any], **kwargs: Any) -> subprocess.CompletedProcess:
        if str(args[0]) != str(binaries.FFMPEG):
            return real(args, **kwargs)
        calls.append(list(map(str, args)))
        if "concat" in calls[-1]:
            calls[-1] += Path(args[args.index("-i") + 1]).read_text(encoding="utf-8").splitlines()
        return real(args, **kwargs)

    monkeypatch.setattr("unshackle.core.manifests.hls.subprocess.run", run)
    return calls


SCALE = "scale=640:360"
CHANGES = {
    "resolution": ("a", "b"),
    "settings": ("a", "c"),
    "a b a": ("a", "b", "a"),
    "hdr10": ("hdr", "hdr-small"),
    "dolby vision": ("dv-a", "dv-b"),
}


@pytest.mark.parametrize("names", CHANGES.values(), ids=list(CHANGES))
def test_hevc_blocks_with_another_config_keep_every_frame(
    tmp_path: Path, clips: dict[str, Path], names: tuple[str, ...]
) -> None:
    save_path = tmp_path / "Video.mp4"

    HLS.merge_segments(blocks(tmp_path, clips, names), save_path)

    assert decoded(save_path, SCALE) == [frame for name in names for frame in decoded(clips[name], SCALE)]
    assert list(tmp_path.iterdir()) == [save_path]
    moov = read_top_level_box(save_path, b"moov")
    assert moov and (find_child_box(moov, b"dvcC") is not None) == names[0].startswith("dv")


TIMELINES = {
    "h264": ("avc-a", "avc-a", "avc-a"),
    "h265": ("a", "a", "a", "a"),
    "h265 a b a": ("a", "b", "a"),
    "aac": ("tone", "tone", "tone"),
}


@pytest.mark.parametrize("start", [0, 10])
@pytest.mark.parametrize("names", TIMELINES.values(), ids=list(TIMELINES))
def test_blocks_on_one_timeline_keep_every_timestamp(
    tmp_path: Path, clips: dict[str, Path], names: tuple[str, ...], start: int
) -> None:
    """The concat demuxer moves each next file by the duration of the one before it, which for a fragmented MP4 runs
    from 0, so a block that starts later left a gap of its start time."""
    keeps_timeline(tmp_path, blocks(tmp_path, clips, names, start), "a" if names[0] == "tone" else "v")


@pytest.mark.parametrize("groups", [((0,), (1,), (2, 3)), ((1,), (2,), (3,))], ids=["from 0", "from 1 s"])
@pytest.mark.parametrize("name", ["long-h265", "long-h264", "long-aac"])
def test_blocks_cut_from_one_clip_keep_every_timestamp(
    tmp_path: Path, clips: dict[str, Path], name: str, groups: tuple[tuple[int, ...], ...]
) -> None:
    """A block that starts at a later keyframe can start with another composition offset than the first block."""
    keeps_timeline(tmp_path, cut(tmp_path, clips[name], groups), "a" if name.endswith("aac") else "v")


def test_blocks_with_another_edit_list_keep_every_presentation_time(tmp_path: Path, clips: dict[str, Path]) -> None:
    """FFmpeg starts each file at its first presentation time, which the edit list moves. The decode times of these
    blocks overlap at a junction, so the join moves a dts there."""
    save_path = tmp_path / "Video.mp4"
    sources = blocks(tmp_path, clips, ("avc-edit", "avc-b0", "avc-edit"))
    source = [pts for block in sources for pts, _ in timeline(block, "v")]

    HLS.merge_segments(sources, save_path)

    joined = [pts for pts, _ in timeline(save_path, "v")]
    assert [pts + source[0] - joined[0] for pts in joined] == source


@pytest.mark.parametrize(
    ("name", "span"),
    [
        ("avc-b0", (0, 24576, 12288, 0)),
        ("avc-edit", (0, 24576, 12288, 0)),
        ("avc-a", (0, 24576, 12288, 1024)),
        ("ts", None),
    ],
)
def test_media_span(clips: dict[str, Path], name: str, span: tuple[int, int, int, int] | None) -> None:
    assert media_span(clips[name]) == span


@pytest.mark.parametrize(("names", "in_band"), [(("a", "c", "a"), True), (("a", "a"), False)], ids=["in band", "equal"])
def test_a_join_keeps_the_parameter_sets_of_its_hvcc_for_the_muxer(
    tmp_path: Path, clips: dict[str, Path], names: tuple[str, ...], in_band: bool
) -> None:
    """mkvmerge takes the hvcC as the CodecPrivate, which some hardware players read for the parameter sets."""
    save_path = tmp_path / "Video.mp4"

    assert HLS.merge_segments(blocks(tmp_path, clips, names), save_path) is in_band

    head = first_entry(save_path)
    hvcc = head and find_child_box(head[1], b"hvcC")
    assert hvcc and hvcc[30] >= 3 and head[1][:4] == (b"hev1" if in_band else b"hvc1")
    probe = subprocess.run(  # nosec B603
        [str(binaries.MKVToolNix), "-J", str(mkv(save_path))], capture_output=True, check=True, text=True,
        encoding="utf-8", errors="replace",
    )  # fmt: skip
    [track] = json.loads(probe.stdout)["tracks"]
    assert bytes.fromhex(track["properties"]["codec_private_data"]) == hvcc[8:]


@pytest.mark.parametrize(
    ("names", "record"),
    [(("dv-a", "dv-a", "dv-a"), "8.1"), (("dv5-a", "dv5-a", "dv5-a"), "5.0"), (("dv-a", "dv-c", "dv-a"), "8.1")],
    ids=["8.1", "5", "8.1 in band"],
)
def test_a_dolby_vision_join_keeps_its_configuration_record(
    tmp_path: Path, dovi_clips: dict[str, Path], names: tuple[str, ...], record: str
) -> None:
    save_path = tmp_path / "Video.mp4"

    HLS.merge_segments(blocks(tmp_path, dovi_clips, names), save_path)

    assert dv_records(save_path) == dv_records(mkv(save_path)) == [record]


@pytest.mark.parametrize("name", ["a", "ts", "avc-a"])
def test_drop_hvcc_arrays_leaves_a_file_with_no_hev1_entry_as_it_is(
    tmp_path: Path, clips: dict[str, Path], name: str
) -> None:
    copy = tmp_path / clips[name].name
    copy.write_bytes(clips[name].read_bytes())

    drop_hvcc_arrays(copy)

    assert copy.read_bytes() == clips[name].read_bytes()


def keeps_timeline(tmp_path: Path, sources: list[Path], stream: str) -> None:
    save_path = tmp_path / "Video.mp4"
    source = [time for block in sources for time in timeline(block, stream)]
    frames = [frame for block in sources for frame in decoded(block, SCALE)] if stream == "v" else None

    HLS.merge_segments(sources, save_path)

    joined = timeline(save_path, stream)
    shift = source[0][1] - joined[0][1]
    assert [(pts + shift, dts + shift) for pts, dts in joined] == source
    assert frames is None or decoded(save_path, SCALE) == frames


@pytest.fixture(scope="module")
def ts_clips(tmp_path_factory: pytest.TempPathFactory) -> dict[str, list[Path]]:
    """The 2 s MPEG-TS segments of clips with B-frames, each on its own clock: video with audio, an ad with and
    without audio, and video only."""
    if not (binaries.FFMPEG and binaries.FFProbe):
        pytest.skip("requires ffmpeg and ffprobe")
    tmp = tmp_path_factory.mktemp("ts-join")
    clips = {}
    for name, seconds, tone in (("av", 6, 440), ("ad", 4, 880), ("ad-video", 4, None), ("video", 6, None)):
        folder = tmp / name
        folder.mkdir()
        audio = ["-f", "lavfi", "-i", f"sine=frequency={tone}:sample_rate=48000:duration={seconds}"] if tone else []
        ffmpeg(
            "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=24:duration={seconds}", *audio, "-c:v", "libx264",
            "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-x264-params",
            "keyint=48:min-keyint=48:scenecut=0:bframes=3:b-adapt=0", *(["-c:a", "aac"] if tone else []),
            "-f", "segment", "-segment_time", "2", "-segment_format", "mpegts", folder / "%d.ts",
        )  # fmt: skip
        clips[name] = [folder / f"{i}.ts" for i in range(seconds // 2)]
    return clips


def ts_blocks(tmp_path: Path, clips: dict[str, list[Path]], groups: Sequence[tuple[str, Sequence[int]]]) -> list[Path]:
    """A block in a segment store for each group of segments of a clip."""
    store = tmp_path / "Video_segments"
    store.mkdir()
    for i, (name, indexes) in enumerate(groups):
        (store / f"{i}.ts").write_bytes(b"".join(clips[name][n].read_bytes() for n in indexes))
    return sorted(store.iterdir())


STEPS = {"v": 1 / 24, "a": 1024 / 48000}


def jumps(path: Path, stream: str) -> list[float]:
    """Each step between the presentation times of the first `stream` of `path`, in frames, that is not about one frame."""
    run = subprocess.run(  # nosec B603
        [str(binaries.FFProbe), "-v", "error", "-select_streams", stream, "-show_entries", "packet=pts_time"]
        + ["-of", "csv=p=0", str(path)],
        capture_output=True,
        check=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    times = sorted(float(time) for time in run.stdout.split())
    steps = [(after - before) / STEPS[stream] for before, after in zip(times, times[1:], strict=False)]
    return [round(step, 2) for step in steps if not 0.9 <= step <= 1.5]


TS_JOINS = {
    "continuous": [("av", (0,)), ("av", (1,)), ("av", (2,))],
    "video only": [("video", (0,)), ("video", (1,)), ("video", (2,))],
}


@pytest.mark.parametrize("groups", TS_JOINS.values(), ids=list(TS_JOINS))
def test_mpeg_ts_blocks_on_one_timeline_join_with_no_gap(
    tmp_path: Path, ts_clips: dict[str, list[Path]], groups: list[tuple[str, tuple[int, ...]]]
) -> None:
    """The concat demuxer moves each next file by the end of its last stream less the start of its first, so the
    audio that starts before the video at each cut counts twice."""
    save_path = tmp_path / "Video.mp4"

    HLS.merge_segments(ts_blocks(tmp_path, ts_clips, groups), save_path)

    assert jumps(save_path, "v") == []
    assert groups[0][0] == "video" or jumps(save_path, "a") == []


TS_CLOCKS = {
    "restart": ([("av", (0, 1)), ("av", (0, 1)), ("av", (0, 1))], 2),
    "ad": ([("av", (0,)), ("ad", (0, 1)), ("av", (1, 2))], 2),
    "ad with no audio": ([("av", (0,)), ("ad-video", (0, 1)), ("av", (1, 2))], 1),
    "clock back": ([("av", (2,)), ("av", (0,)), ("av", (1,))], 1),
}


@pytest.mark.parametrize(("groups", "most"), TS_CLOCKS.values(), ids=list(TS_CLOCKS))
def test_mpeg_ts_blocks_on_other_clocks_join_with_no_overlap(
    tmp_path: Path, ts_clips: dict[str, list[Path]], groups: list[tuple[str, tuple[int, ...]]], most: int
) -> None:
    """A gap stays only where the content of one stream ends first, so the other stream runs on with no jump."""
    save_path = tmp_path / "Video.mp4"
    sources = ts_blocks(tmp_path, ts_clips, groups)
    frames = [frame for source in sources for frame in decoded(source)]

    HLS.merge_segments(sources, save_path)

    found = [jump for stream in "va" for jump in jumps(save_path, stream)]
    assert all(jump > 1 for jump in found) and len(found) <= most
    assert decoded(save_path) == frames


@pytest.mark.parametrize("ffprobe", [None, Path("false")], ids=["absent", "fails"])
def test_mpeg_ts_blocks_that_ffprobe_cannot_read_join_as_before(
    tmp_path: Path,
    ts_clips: dict[str, list[Path]],
    runs: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    ffprobe: Path | None,
) -> None:
    monkeypatch.setattr(binaries, "FFProbe", ffprobe)
    sources = ts_blocks(tmp_path, ts_clips, TS_JOINS["continuous"])

    HLS.merge_segments(sources, tmp_path / "Video.mp4")

    [concat] = runs
    assert [line for line in concat if line.startswith("duration")] == []


STRICT = ["-strict", "unofficial"]


@pytest.mark.parametrize(
    ("names", "flag"),
    [
        (("a", "a"), STRICT),
        (("a", "a-rate"), STRICT),
        (("avc-a", "avc-b"), STRICT),
        (("ts", "ts", "ts"), []),
    ],
    ids=["equal", "sei", "h264", "ts"],
)
def test_blocks_ffmpeg_can_join_run_todays_command_only(
    tmp_path: Path, clips: dict[str, Path], runs: list[list[str]], names: tuple[str, ...], flag: list[str]
) -> None:
    """A video join gets the flag that keeps a Dolby Vision configuration box."""
    save_path = tmp_path / "Video.mp4"
    listing = save_path.parent / f"ffmpeg_concat_demuxer_{save_path.stem}.txt"

    sources = blocks(tmp_path, clips, names, start=None)

    HLS.merge_segments(sources, save_path)

    assert [[line for line in run if not line.startswith("duration ")] for run in runs] == [
        [str(binaries.FFMPEG), "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i",
         str(listing), "-map", "0", "-c", "copy", *flag, str(save_path), *(f"file '{source}'" for source in sources)],
    ]  # fmt: skip
    assert decoded(save_path, SCALE) == [frame for name in names for frame in decoded(clips[name], SCALE)]


def test_an_audio_join_runs_without_the_strict_flag(
    tmp_path: Path, clips: dict[str, Path], runs: list[list[str]]
) -> None:
    HLS.merge_segments(blocks(tmp_path, clips, ("tone", "tone-rate"), start=None), tmp_path / "Audio.mp4")

    assert len(runs) == 1 and "-strict" not in runs[0]


def stops(tmp_path: Path, sources: list[Path], caplog: pytest.LogCaptureFixture) -> str:
    """The join of `sources` raises one line, which this returns, with a download error code, and leaves no
    file outside the segment store."""
    with caplog.at_level(logging.DEBUG), pytest.raises(click.ClickException) as error:
        HLS.merge_segments(sources, tmp_path / "Video.mp4")

    assert "Video.mp4" in error.value.message and "\n" not in error.value.message
    assert categorize_exception(error.value).error_code is APIErrorCode.DOWNLOAD_ERROR
    assert "binary concatenation" not in caplog.text
    assert list(tmp_path.iterdir()) == [tmp_path / "Video_segments"]
    return error.value.message


@pytest.mark.parametrize("damage", [b"<html>" * 100, b""], ids=["html", "empty"])
@pytest.mark.parametrize("at", [1, 2])
@pytest.mark.parametrize("name", ["avc-a", "a", "tone", "ts"])
def test_a_block_ffmpeg_cannot_open_stops_the_track(
    tmp_path: Path, clips: dict[str, Path], caplog: pytest.LogCaptureFixture, name: str, at: int, damage: bytes
) -> None:
    """FFmpeg leaves out that block and each block after it, and exits 0."""
    sources = blocks(tmp_path, clips, [name] * 3, start=None)
    sources[at].write_bytes(damage)

    stops(tmp_path, sources, caplog)


def bad_nal(data: bytes) -> bytes:
    """`data` with a size past the end of the sample on the first NAL of its last mdat box."""
    nal = data.rindex(b"mdat") + 4
    return data[:nal] + b"\x7f\xff\xff\xff" + data[nal + 4 :]


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]


@pytest.mark.parametrize(
    ("damage", "packets"),
    [(lambda data: data[:-200], 144), (lambda data: data[: len(data) // 2], 120), (bad_nal, 144)],
    ids=["cut off", "half", "bad NAL"],
)
def test_a_damaged_block_takes_a_binary_join_that_keeps_each_other_block(
    tmp_path: Path, clips: dict[str, Path], caplog: pytest.LogCaptureFixture, damage: Any, packets: int
) -> None:
    """FFmpeg stops at the first damaged frame and exits 0."""
    sources = blocks(tmp_path, clips, ("long-h264", "avc-a"))
    sources[0].write_bytes(damage(sources[0].read_bytes()))
    save_path = tmp_path / "Video.mp4"

    assert HLS.merge_segments(sources, save_path) is False

    assert list(tmp_path.iterdir()) == [save_path]
    assert len(timeline(save_path, "v")) == packets
    assert decoded(save_path)[-48:] == decoded(clips["avc-a"])
    [warning] = warnings(caplog)
    assert "Video.mp4" in warning and "\n" not in warning


def test_a_damaged_block_among_other_h264_parameter_sets_stops_the_track(
    tmp_path: Path, clips: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    """A binary join decodes each block with the parameter sets of the first."""
    sources = blocks(tmp_path, clips, ("avc-a", "avc-b", "avc-a"))
    sources[2].write_bytes(sources[2].read_bytes()[:-200])

    stops(tmp_path, sources, caplog)


def test_an_in_band_join_warns_of_a_damaged_frame(
    tmp_path: Path, clips: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    """The remux drops that frame only, and exits 0."""
    sources = blocks(tmp_path, clips, ("a", "b"))
    sources[0].write_bytes(bad_nal(sources[0].read_bytes()))

    assert HLS.merge_segments(sources, tmp_path / "Video.mp4") is True

    assert len(timeline(tmp_path / "Video.mp4", "v")) == 95
    [warning] = warnings(caplog)
    assert "Video.mp4" in warning and "\n" not in warning


def test_a_first_block_ffmpeg_cannot_open_takes_the_binary_join(
    tmp_path: Path, clips: dict[str, Path], caplog: pytest.LogCaptureFixture
) -> None:
    """FFmpeg then exits with an error, as for a codec it cannot mux."""
    sources = blocks(tmp_path, clips, ("avc-a", "avc-a"))
    sources[0].write_bytes(b"<html>")
    joined = b"".join(source.read_bytes() for source in sources)

    HLS.merge_segments(sources, tmp_path / "Video.mp4")

    assert (tmp_path / "Video.mp4").read_bytes() == joined
    assert warnings(caplog) == []


def test_a_join_replaces_the_output_of_an_earlier_run(tmp_path: Path, clips: dict[str, Path]) -> None:
    """With no -y, FFmpeg keeps that file and exits 0."""
    save_path = tmp_path / "Video.mp4"
    save_path.write_bytes(clips["avc-a"].read_bytes())

    HLS.merge_segments(blocks(tmp_path, clips, ("avc-a", "avc-a")), save_path)

    assert len(decoded(save_path)) == 96


@pytest.mark.parametrize("text", ["Error demuxing input file 0: Invalid data", "Error during demuxing: Invalid data"])
def test_each_text_of_a_read_error_takes_the_binary_join(
    tmp_path: Path, segments: list[Path], monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """FFmpeg 6.0 words it otherwise than 6.1 and later."""
    monkeypatch.setattr("unshackle.core.manifests.hls.binaries.FFMPEG", Path("ffmpeg"))
    monkeypatch.setattr(
        "unshackle.core.manifests.hls.subprocess.run",
        lambda args, **_: subprocess.CompletedProcess(args, 0, "", text),
    )
    save_path = tmp_path / "Audio.mp4"

    HLS.merge_segments(segments, save_path)

    assert save_path.read_bytes() == b"segment-0segment-1segment-2"


@pytest.mark.parametrize("step", ["-bsf:v", "concat"])
@pytest.mark.parametrize("failure", ["exit 1", "timeout", "read error"])
def test_an_in_band_join_that_fails_stops_the_track(
    tmp_path: Path,
    clips: dict[str, Path],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    failure: str,
) -> None:
    """A byte copy decodes each block with the parameter sets of the first."""
    real = subprocess.run

    def run(args: list[Any], **kwargs: Any) -> subprocess.CompletedProcess:
        if step not in args:
            return real(args, **kwargs)
        Path(args[-1]).write_bytes(b"part")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        if failure == "exit 1":
            raise subprocess.CalledProcessError(1, args, "", "Conversion failed")
        return subprocess.CompletedProcess(args, 0, "", "Error during demuxing: Invalid data")

    monkeypatch.setattr("unshackle.core.manifests.hls.subprocess.run", run)
    monkeypatch.setattr("unshackle.core.manifests.hls.low_free_space", lambda e: ", 1 MB free on temp")

    assert stops(tmp_path, blocks(tmp_path, clips, ("a", "b")), caplog).endswith("Video.mp4, 1 MB free on temp")


def test_blocks_under_a_path_with_an_apostrophe_join(tmp_path: Path, clips: dict[str, Path]) -> None:
    folder = tmp_path / "o'example"
    folder.mkdir()
    save_path = folder / "Video.mp4"

    assert HLS.merge_segments(blocks(folder, clips, ("a", "b")), save_path) is True

    assert len(decoded(save_path, SCALE)) == 96


def test_the_run_after_a_stopped_join_downloads_each_segment_again(
    tmp_path: Path,
    ts_clips: dict[str, list[Path]],
    server: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "continue_downloads", True)
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    good = {f"/{i}.ts": clip.read_bytes() for i, clip in enumerate(ts_clips["video"])}
    entries = "#EXT-X-DISCONTINUITY\n".join(f"#EXTINF:2,\n{i}.ts\n" for i in range(len(good)))
    playlist = f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n{entries}#EXT-X-ENDLIST\n".encode()

    def download() -> Path | None:
        track = Video(
            url=f"http://127.0.0.1:{server.server_address[1]}/media.m3u8",
            language="en",
            descriptor=Track.Descriptor.HLS,
            codec=Video.Codec.AVC,
            id_="example",
        )
        track.download(requests.Session(), partial(lambda **_: None), progress=partial(lambda **_: None))
        return track.path

    server.routes = {**good, "/media.m3u8": playlist, "/1.ts": b"<html>" * 100}
    with pytest.raises(click.ClickException, match="merge blocks"):
        download()
    assert list(tmp_path.iterdir()) == []

    server.routes |= good
    server.requests.clear()
    path = download()

    assert path and len(decoded(path)) == 144
    assert good.keys() <= set(server.requests)


@pytest.mark.parametrize(
    ("names", "warnings"),
    [(("tone", "tone"), 0), (("tone", "tone-rate"), 0), (("tone", "rate", "tone"), 1), (("tone", "surround"), 1)],
    ids=["equal", "bitrate", "rate a b a", "channels"],
)
def test_an_audio_config_change_logs_one_warning(
    tmp_path: Path,
    clips: dict[str, Path],
    runs: list[list[str]],
    caplog: pytest.LogCaptureFixture,
    names: tuple[str, ...],
    warnings: int,
) -> None:
    with caplog.at_level(logging.WARNING):
        HLS.merge_segments(blocks(tmp_path, clips, names), tmp_path / "Audio.mp4")

    found = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(found) == warnings and all("\n" not in message and "Audio.mp4" in message for message in found)
    assert len(runs) == 1
