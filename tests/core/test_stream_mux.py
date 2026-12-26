"""muxing.during_download: FFmpeg muxes the growing track files, and anything it cannot prove takes mkvmerge."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

from unshackle.core import binaries
from unshackle.core import stream_mux as stream_mux_module
from unshackle.core.config import config
from unshackle.core.early_subtitles import EarlySubtitles
from unshackle.core.stream_mux import StreamMux, parse_command, streamable
from unshackle.core.tracks import Audio, Subtitle, Track, Tracks, Video

pytestmark = pytest.mark.skipif(
    not (binaries.FFMPEG and binaries.MKVToolNix and binaries.Mkvpropedit), reason="requires FFmpeg and MKVToolNix"
)
FRAGMENTED = ["-movflags", "frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "1000000"]


@pytest.fixture(scope="module")
def clips(tmp_path_factory) -> dict[str, bytes]:
    """A fragmented H.264 and a fragmented AAC clip of 4 s, as the engine merge writes them, and both in one file."""
    tmp = tmp_path_factory.mktemp("clips")
    ffmpeg = [str(binaries.FFMPEG), "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i"]
    subprocess.run(
        [*ffmpeg, "testsrc2=size=320x180:rate=24:duration=4", "-c:v", "libx264", "-g", "24", *FRAGMENTED]
        + [str(tmp / "v.mp4")],
        check=True,
    )
    subprocess.run([*ffmpeg, "sine=f=440:r=48000:d=4", "-c:a", "aac", *FRAGMENTED, str(tmp / "a.mp4")], check=True)
    subprocess.run(
        [*ffmpeg[:-3], "-i", str(tmp / "v.mp4"), "-i", str(tmp / "a.mp4"), "-map", "0", "-map", "1", "-c", "copy"]
        + [*FRAGMENTED, str(tmp / "va.mp4")],
        check=True,
    )
    return {name: (tmp / f"{name}.mp4").read_bytes() for name in ("v", "a", "va")}


@pytest.fixture
def title(tmp_path, monkeypatch) -> Tracks:
    """A video, an audio and an SDH subtitle track of the title, with the subtitle file downloaded."""
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    video = Video(id_="v", url="https://x.example/v", language="en", codec=Video.Codec.AVC)
    audio = Audio(id_="a", url="https://x.example/a", language="de", codec=Audio.Codec.AAC, is_original_lang=True)
    subtitle = Subtitle(id_="s", url="https://x.example/s", language="en", codec=Subtitle.Codec.SubRip, sdh=True)
    subtitle.path = tmp_path / "s.srt"
    subtitle.path.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n", encoding="utf-8")
    tracks = Tracks()
    tracks.add([video, audio, subtitle])
    for track in (video, audio):
        track.path = tmp_path / f"{track.id}.mp4"
    return tracks


@pytest.fixture(autouse=True)
def merge_settings(monkeypatch) -> None:
    """The settings the feature needs, whatever their defaults are."""
    monkeypatch.setattr(config, "merge_segments", True)
    monkeypatch.setattr(config, "decrypt_segments", True)
    monkeypatch.setattr(config, "decryption", "boltcutter")
    monkeypatch.setattr(config, "decryption_map", {})


def start(tracks: Tracks) -> StreamMux:
    """The stream mux of the title, with FFmpeg started by the subtitle download."""
    mux = StreamMux([*tracks.videos, *tracks.audio], tracks.subtitles, lambda: [s.path for s in tracks.subtitles])
    for track in (*tracks.videos, *tracks.audio):
        mux.on_merge(track, track.path, None)
    mux.downloaded(tracks.subtitles[0])
    assert mux.process
    return mux


def grow(mux: StreamMux, track: Track, data: bytes, *, downloaded: bool = True) -> None:
    """Append the clip to the track file in parts while the feeder follows it, then end its merge."""
    with open(track.path, "wb") as f:
        for i in range(0, len(data), 4096):
            f.write(data[i : i + 4096])
            f.flush()
    mux.on_merge(track, track.path, True)
    if downloaded:
        mux.downloaded(track)


def grow_all(mux: StreamMux, tracks: Tracks, clips: dict[str, bytes]) -> None:
    """Grow both track files, and wait until FFmpeg has read them."""
    grow(mux, tracks.videos[0], clips["v"])
    grow(mux, tracks.audio[0], clips["a"])
    for feeder in mux.feeders.values():
        feeder.thread.join()


def mux(tracks: Tracks, stream_mux: StreamMux | None, name: str, title: str = "T") -> Path:
    output_path = tracks.videos[0].path.parent / name
    output, code, _ = tracks.mux(title, delete=False, stream_mux=stream_mux, output_path=output_path)
    assert code == 0
    return output


def info(path: Path) -> dict:
    return json.loads(subprocess.run([str(binaries.MKVToolNix), "-J", str(path)], capture_output=True).stdout)


def packets(path: Path) -> str:
    """The MD5 of the packet data of each stream."""
    return subprocess.run(
        [str(binaries.FFMPEG), "-v", "error", "-i", str(path), "-map", "0", "-c", "copy", "-f", "streamhash", "-"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    ).stdout


def muxed_by(path: Path) -> str:
    return info(path)["container"]["properties"]["writing_application"]


def properties(path: Path) -> list[dict]:
    keys = ("language", "track_name", "default_track", "forced_track", "flag_hearing_impaired", "flag_original")
    return [
        {"type": t["type"], "codec": t["codec"], **{k: t["properties"].get(k) for k in keys}}
        for t in info(path)["tracks"]
    ]


def leftovers(tracks: Tracks) -> list[str]:
    return [p.name for p in tracks.videos[0].path.parent.glob("*.stream.mkv")]


def test_the_streamed_mux_has_the_packets_and_track_properties_of_mkvmerge(title, clips):
    for track in (*title.videos, *title.audio):
        track.path.write_bytes(clips[track.id])
    reference = mux(title, None, "reference.mkv")
    stream_mux = start(title)
    grow_all(stream_mux, title, clips)
    streamed = mux(title, stream_mux, "streamed.mkv")
    assert muxed_by(streamed) == "Lavf"
    assert packets(streamed) == packets(reference)
    assert properties(streamed) == properties(reference)
    assert info(streamed)["container"]["properties"]["title"] == info(reference)["container"]["properties"]["title"]
    assert not leftovers(title)


def test_without_set_title_the_streamed_mux_has_no_title(title, clips, monkeypatch):
    monkeypatch.setattr(config, "muxing", {"set_title": False})
    stream_mux = start(title)
    grow_all(stream_mux, title, clips)
    streamed = mux(title, stream_mux, "streamed.mkv")
    assert muxed_by(streamed) == "Lavf"
    assert "title" not in info(streamed)["container"]["properties"]


def test_a_killed_ffmpeg_leaves_the_mux_to_mkvmerge(title, clips):
    stream_mux = start(title)
    stream_mux.process.kill()
    grow(stream_mux, title.videos[0], clips["v"])
    grow(stream_mux, title.audio[0], clips["a"])
    assert muxed_by(mux(title, stream_mux, "out.mkv")).startswith("mkvmerge")
    assert not leftovers(title)


def test_a_track_file_that_changed_after_its_merge_takes_mkvmerge(title, clips):
    stream_mux = start(title)
    grow_all(stream_mux, title, clips)
    stream_mux.feeders["v"].thread.join()
    rewritten = title.videos[0].path.with_suffix(".new")
    shutil.copy(title.videos[0].path, rewritten)
    os.replace(rewritten, title.videos[0].path)
    assert muxed_by(mux(title, stream_mux, "out.mkv")).startswith("mkvmerge")
    assert not leftovers(title)


def test_a_track_file_with_a_second_track_takes_mkvmerge(title, clips):
    stream_mux = start(title)
    grow_all(stream_mux, title, {**clips, "v": clips["va"]})
    assert muxed_by(mux(title, stream_mux, "out.mkv")).startswith("mkvmerge")
    assert not leftovers(title)


def test_a_track_list_too_long_for_its_reserved_space_takes_mkvmerge(title, clips):
    title.audio[0].name = "x" * 4000
    stream_mux = start(title)
    grow_all(stream_mux, title, clips)
    assert muxed_by(mux(title, stream_mux, "out.mkv")).startswith("mkvmerge")
    assert not leftovers(title)


def test_a_title_too_long_for_its_reserved_space_takes_mkvmerge(title, clips):
    stream_mux = start(title)
    grow_all(stream_mux, title, clips)
    assert muxed_by(mux(title, stream_mux, "out.mkv", "x" * 4000)).startswith("mkvmerge")
    assert not leftovers(title)


def test_a_dolby_vision_configuration_that_ffmpeg_left_out_takes_mkvmerge(title, clips, monkeypatch):
    monkeypatch.setattr(stream_mux_module, "dolby_vision", lambda path: path.suffix == ".mp4")
    stream_mux = start(title)
    grow_all(stream_mux, title, clips)
    assert muxed_by(mux(title, stream_mux, "out.mkv")).startswith("mkvmerge")
    assert not leftovers(title)


def test_a_track_whose_key_check_failed_after_its_merge_takes_mkvmerge(title, clips):
    stream_mux = start(title)
    grow(stream_mux, title.videos[0], clips["v"], downloaded=False)
    grow(stream_mux, title.audio[0], clips["a"])
    for feeder in stream_mux.feeders.values():
        feeder.thread.join()
    assert muxed_by(mux(title, stream_mux, "out.mkv")).startswith("mkvmerge")
    assert not leftovers(title)


def test_a_subtitle_that_changed_after_ffmpeg_read_it_takes_mkvmerge(title, clips):
    stream_mux = start(title)
    grow_all(stream_mux, title, clips)
    title.subtitles[0].path.write_text("1\n00:00:01,000 --> 00:00:02,000\nChanged text\n", encoding="utf-8")
    assert muxed_by(mux(title, stream_mux, "out.mkv")).startswith("mkvmerge")
    assert not leftovers(title)


def test_an_error_in_the_stream_mux_takes_mkvmerge(title, clips, monkeypatch):
    def fail(*args):
        raise ValueError("bad colour")

    monkeypatch.setattr(stream_mux_module, "reconcile", fail)
    stream_mux = start(title)
    grow_all(stream_mux, title, clips)
    assert muxed_by(mux(title, stream_mux, "out.mkv")).startswith("mkvmerge")
    assert not leftovers(title)


def test_the_stream_mux_takes_the_files_of_the_one_early_preparation(title, clips):
    subtitle, calls = title.subtitles[0], []
    early = EarlySubtitles(title.subtitles, lambda: calls.append(1) or [subtitle.path])
    stream_mux = StreamMux([*title.videos, *title.audio], title.subtitles, early.files)
    for track in (*title.videos, *title.audio):
        stream_mux.on_merge(track, track.path, None)
    early.downloaded(subtitle)
    stream_mux.downloaded(subtitle)
    grow_all(stream_mux, title, clips)
    early.finish()
    assert muxed_by(mux(title, stream_mux, "out.mkv")) == "Lavf"
    assert calls == [1]


def test_a_cancel_kills_ffmpeg_and_leaves_no_file(title, clips):
    stream_mux = start(title)
    title.videos[0].path.write_bytes(clips["v"][: len(clips["v"]) // 2])
    stream_mux.cancel("the download was cancelled")
    assert stream_mux.process.returncode == (-signal.SIGKILL if os.name == "posix" else 1)
    assert not any(f.thread.is_alive() for f in stream_mux.feeders.values())
    assert not stream_mux.output.exists()
    assert not stream_mux.finish(["mkvmerge"], title.videos[0].path.parent / "out.mkv", None)


def test_mkvpropedit_applies_every_option_of_the_mkvmerge_command_of_a_title(title, mux_args):
    for track in (*title.videos, *title.audio):
        track.path.write_bytes(b"")
    parsed = parse_command(mux_args(title, ids={"video": 0, "audio": 0}))
    assert not isinstance(parsed, str), parsed
    assert [Path(path) for path, _ in parsed[1]] == [t.path for t in title]


def test_an_option_that_mkvpropedit_cannot_apply_takes_mkvmerge():
    assert (
        parse_command(["mkvmerge", "--split", "size:1G", "(", "v.mp4", ")"])
        == "mkvpropedit cannot apply --split size:1G"
    )
    info_edits, inputs, extra = parse_command(
        ["mkvmerge", "--title", "T", "--chapters", "c.xml", "--attachment-name", "f.ttf", "--attach-file", "f.ttf"]
        + ["--language", "0:en", "--default-track", "0:True", "--track-name", "0:", "(", "v.mp4", ")"]
    )
    assert info_edits == ["--edit", "info", "--set", "title=T"]
    assert inputs == [("v.mp4", [("language", "en"), ("flag-default", "1")])]
    assert extra == ["--chapters", "c.xml", "--attachment-name", "f.ttf", "--add-attachment", "f.ttf"]


@pytest.mark.parametrize(
    ("during_download", "downloads", "sample", "expected"),
    [(False, 2, None, False), (True, 2, None, True), (True, 1, None, False), (True, 2, (0, 20), False)],
)
def test_streamable(title, monkeypatch, during_download, downloads, sample, expected):
    monkeypatch.setattr(config, "muxing", {"during_download": during_download})
    monkeypatch.setattr(config, "sample", sample, raising=False)
    for track in (*title.videos, *title.audio):
        track.descriptor = Track.Descriptor.DASH
    assert streamable(title, downloads=downloads, split_audio=None, merge_video=None, hybrid=False) is expected
