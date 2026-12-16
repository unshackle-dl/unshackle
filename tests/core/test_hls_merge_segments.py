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

from tests.core.test_hls_keys import decoded
from unshackle.core import binaries
from unshackle.core.drm.verify import children, find_child_box, read_top_level_box, walk
from unshackle.core.manifests.dash import mdhd_timescale, shifted_tfdt, tfdt_fields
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
    for name, size in (("avc-a", "640x360"), ("avc-b", "320x180")):
        ffmpeg("-f", "lavfi", "-i", f"testsrc2=size={size}:rate=24:duration=2", "-c:v", "libx264", *FRAGMENTED, tmp / f"{name}.mp4")  # fmt: skip
    for name, (rate, channels, bitrate) in TONES.items():
        ffmpeg(
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={rate}:duration=2", "-ac", channels, "-c:a", "aac",
            "-b:a", bitrate, "-aac_pns", "0", *FRAGMENTED, tmp / f"{name}.mp4",
        )  # fmt: skip
    return {path.stem: path for path in tmp.iterdir()}


def blocks(tmp_path: Path, clips: dict[str, Path], names: Sequence[str]) -> list[Path]:
    """A copy of each clip in a segment store, each on from the time the one before it ends, the first from 10 s."""
    store = tmp_path / "Video_segments"
    store.mkdir()
    copies = []
    for i, name in enumerate(names):
        data = bytearray(clips[name].read_bytes())
        shift = (10 + 2 * i) * (mdhd_timescale(bytes(data)) or 1)
        for at, width, value in tfdt_fields(bytes(data)):
            data[at : at + width] = shifted_tfdt(value, shift, width, name)
        copies.append(store / f"{i}.mp4")
        copies[-1].write_bytes(data)
    return copies


def timeline(path: Path) -> list[str]:
    """The decode and presentation time of each packet of `path`."""
    return subprocess.run(  # nosec B603
        [str(binaries.FFProbe), "-v", "error", "-show_entries", "packet=pts_time,dts_time", "-of", "csv", str(path)],
        capture_output=True,
        check=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    ).stdout.split()


def join(sources: list[Path], out: Path) -> Path:
    """`sources` joined with the command that merge_segments runs when it converts nothing."""
    listing = out.with_suffix(".txt")
    listing.write_text("".join(f"file '{source}'\n" for source in sources), encoding="utf-8")
    ffmpeg("-f", "concat", "-safe", "0", "-i", listing, "-map", "0", "-c", "copy", out)
    return out


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The arguments of each subprocess run from here on, which still runs."""
    calls: list[list[str]] = []
    real = subprocess.run

    def run(args: list[Any], **kwargs: Any) -> subprocess.CompletedProcess:
        calls.append(list(map(str, args)))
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
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, clips: dict[str, Path], names: tuple[str, ...]
) -> None:
    save_path = tmp_path / "Video.mp4"
    sources = blocks(tmp_path, clips, names)
    today = timeline(join(sources, tmp_path_factory.mktemp("today") / "Video.mp4"))

    HLS.merge_segments(sources, save_path)

    assert decoded(save_path, SCALE) == [frame for name in names for frame in decoded(clips[name], SCALE)]
    assert timeline(save_path) == today
    assert list(tmp_path.iterdir()) == [save_path]
    moov = read_top_level_box(save_path, b"moov")
    assert moov and (find_child_box(moov, b"dvcC") is not None) == names[0].startswith("dv")


@pytest.mark.parametrize("names", [("a", "a"), ("a", "a-rate"), ("avc-a", "avc-b")], ids=["equal", "sei", "h264"])
def test_blocks_ffmpeg_can_join_run_todays_command_only(
    tmp_path: Path, clips: dict[str, Path], runs: list[list[str]], names: tuple[str, str]
) -> None:
    save_path = tmp_path / "Video.mp4"
    listing = save_path.parent / f"ffmpeg_concat_demuxer_{save_path.stem}.txt"

    HLS.merge_segments(blocks(tmp_path, clips, names), save_path)

    assert runs == [
        [str(binaries.FFMPEG), "-nostdin", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i",
         str(listing), "-map", "0", "-c", "copy", str(save_path)],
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
