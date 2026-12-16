"""HLS.merge_segments must keep the ffmpeg child off the terminal.

merge_segments runs while the download progress tree is live. A child that inherits the
terminal moves the cursor out from under rich, which leaves an orphaned copy of the tree
on screen. Real trigger: ffmpeg refuses DTS-UHD audio with "Cannot map stream #0:0".
"""

import logging
import os
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.core.test_hls_keys import decoded, timeline
from unshackle.core import binaries
from unshackle.core.drm.verify import children, find_child_box, media_span, read_top_level_box, walk
from unshackle.core.manifests.dash import retime
from unshackle.core.manifests.hls import HLS
from unshackle.core.manifests.ism_init import build_dvcc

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
    size = HLS.merge_segments(segments=segments, save_path=save_path)

    assert size == len(b"merged")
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
    """The arguments of each subprocess run from here on, which still runs, and after them the concat script it reads."""
    calls: list[list[str]] = []
    real = subprocess.run

    def run(args: list[Any], **kwargs: Any) -> subprocess.CompletedProcess:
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


def keeps_timeline(tmp_path: Path, sources: list[Path], stream: str) -> None:
    save_path = tmp_path / "Video.mp4"
    source = [time for block in sources for time in timeline(block, stream)]
    frames = [frame for block in sources for frame in decoded(block, SCALE)] if stream == "v" else None

    HLS.merge_segments(sources, save_path)

    joined = timeline(save_path, stream)
    shift = source[0][1] - joined[0][1]
    assert [(pts + shift, dts + shift) for pts, dts in joined] == source
    assert frames is None or decoded(save_path, SCALE) == frames


@pytest.mark.parametrize(
    "names", [("a", "a"), ("a", "a-rate"), ("avc-a", "avc-b"), ("ts", "ts", "ts")], ids=["equal", "sei", "h264", "ts"]
)
def test_blocks_ffmpeg_can_join_run_todays_command_only(
    tmp_path: Path, clips: dict[str, Path], runs: list[list[str]], names: tuple[str, ...]
) -> None:
    save_path = tmp_path / "Video.mp4"
    listing = save_path.parent / f"ffmpeg_concat_demuxer_{save_path.stem}.txt"

    sources = blocks(tmp_path, clips, names, start=None)

    HLS.merge_segments(sources, save_path)

    assert runs == [
        [str(binaries.FFMPEG), "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i",
         str(listing), "-map", "0", "-c", "copy", str(save_path), *(f"file '{source}'" for source in sources)],
    ]  # fmt: skip
    assert decoded(save_path, SCALE) == [frame for name in names for frame in decoded(clips[name], SCALE)]


def test_a_failed_conversion_takes_the_binary_join_and_leaves_no_file(
    tmp_path: Path, clips: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = subprocess.run

    def run(args: list[Any], **kwargs: Any) -> subprocess.CompletedProcess:
        if "-bsf:v" in args:
            Path(args[-1]).write_bytes(b"part")
            raise subprocess.CalledProcessError(1, args, "", "Conversion failed")
        return real(args, **kwargs)

    monkeypatch.setattr("unshackle.core.manifests.hls.subprocess.run", run)
    sources = blocks(tmp_path, clips, ("a", "b"))
    joined = b"".join(source.read_bytes() for source in sources)
    save_path = tmp_path / "Video.mp4"

    HLS.merge_segments(sources, save_path)

    assert save_path.read_bytes() == joined
    assert list(tmp_path.iterdir()) == [save_path]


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
