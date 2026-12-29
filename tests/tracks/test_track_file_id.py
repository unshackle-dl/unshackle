"""Track.file_id, the form of a track id that goes into file names, at each place that builds one."""

from __future__ import annotations

import logging
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from unshackle.commands.dl import dl, prepare_subtitles
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.manifests import DASH
from unshackle.core.stream_mux import StreamMux
from unshackle.core.tracks import Audio, Subtitle, Track, Tracks, Video
from unshackle.core.tracks import tracks as tracks_module


@pytest.fixture(autouse=True)
def temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "base" / "temp"
    folder.mkdir(parents=True)
    monkeypatch.setattr(config.directories, "temp", folder)
    DOWNLOAD_CANCELLED.clear()
    return folder


def video(id_: str, **kwargs: Any) -> Video:
    return Video(url="https://x.example/v.mpd", language="en", codec=Video.Codec.HEVC, id_=id_, **kwargs)


def subtitle(id_: str, path: Path) -> Subtitle:
    track = Subtitle(url="https://x.example/s", language="en", codec=Subtitle.Codec.WebVTT, id_=id_)
    track.path = path
    path.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nhello\n", "utf8")
    return track


@pytest.mark.parametrize("id_", ["v", "1a2b3c4d", "video_1080p-5.1", "-x", "x" * 128])
def test_a_safe_id_is_its_own_file_id(id_: str) -> None:
    assert video(id_).file_id == id_


@pytest.mark.parametrize(
    "id_",
    [
        "a/../../../outside",
        "a\\..\\..\\outside",
        "/etc/x",
        "..",
        ".hidden",
        "end.",
        "a,b'c",
        "C:x",
        "nul\0",
        "\ud800",
        "a\n",
        "é",
        "x" * 129,
    ],
    ids=ascii,
)
def test_another_id_gives_a_short_hash_and_stays_as_it_is(id_: str) -> None:
    track = video(id_)
    assert track.id == id_
    assert len(track.file_id) == 32 and track.file_id.isalnum()
    assert track.file_id == video(id_).file_id != video(f"{id_}2").file_id


def test_a_download_stays_in_temp(temp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    def parser(track: Track, ctx: Any) -> None:
        seen.append(ctx)
        ctx.save_path.write_bytes(b"media")
        track.path = ctx.save_path

    monkeypatch.setattr(DASH, "download_track", staticmethod(parser))
    track = video("a/../../../outside", descriptor=Video.Descriptor.DASH)
    track.download(  # type: ignore[arg-type]
        session=SimpleNamespace(proxies={}), prepare_drm=partial(lambda: None), progress=partial(lambda **kw: None)
    )

    assert [(ctx.save_path.parent, ctx.save_dir.parent) for ctx in seen] == [(temp, temp)]


def test_sidecar_conversion_stays_in_temp(temp: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(binaries, "SubtitleEdit", None)
    out = tmp_path / "out"
    out.mkdir()
    (temp / "sidecar_a").mkdir()
    converted: list[Path | None] = []
    monkeypatch.setattr(Subtitle, "convert", lambda self, codec, forced: converted.append(self.path))

    dl.__new__(dl).output_subtitle_sidecars([subtitle("a/../../../outside", temp / "s.vtt")], "Movie.2020", out, "srt")

    assert [path.parent for path in converted if path] == [temp]


def test_the_mp4_mux_prepares_a_track_in_temp(temp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Stop(Exception):
        pass

    candidates: list[Path] = []

    def prepare(source: Path, candidate: Path, track_id: str) -> Path:
        candidates.append(candidate)
        raise Stop

    monkeypatch.setattr(binaries, "MP4Box", Path("MP4Box"))
    monkeypatch.setattr(tracks_module, "prepare_for_mp4box", prepare)
    monkeypatch.setattr(tracks_module, "has_mp4_only_audio_entry", lambda path: True)
    audio = Audio(url="https://x.example/a", language="en", codec=Audio.Codec.DTSX, id_="a/../../../outside")
    audio.path = temp / "a.mp4"
    audio.path.write_bytes(b"audio")

    with pytest.raises(Stop):
        Tracks([audio]).mux("Title", delete=False, output_path=temp / "o.mkv")

    assert [c.parent for c in candidates] == [temp]


def test_extracted_captions_stay_in_temp(temp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    track = video("a/../../../outside")
    track.path = temp / "v.mp4"
    track.path.write_bytes(b"\0\0\0\x08c608")
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr("unshackle.core.tracks.video.get_boxes", lambda data, kind: [b"c608"])
    monkeypatch.setattr(track, "ccextractor", lambda **kwargs: calls.append(kwargs))

    track.extract_c608()

    assert [(c["out_path"].parent, c["track_id"]) for c in calls] == [(temp, "ccextractor-a/../../../outside")]


def test_the_original_of_a_sidecar_stays_in_temp(temp: Path) -> None:
    sub = subtitle("a/../../../outside", temp / "s.vtt")
    originals: dict[str, Path] = {}

    prepare_subtitles(
        Tracks([sub]),
        sub_format=None,
        sample=None,
        to_strip=[],
        ass_style=None,
        originals=originals,
        log=logging.getLogger("test"),
    )

    assert [path.parent for path in originals.values()] == [temp]


def test_the_stream_mux_writes_in_temp(temp: Path) -> None:
    mux = StreamMux([video("a/../../../outside")], [subtitle("s", temp / "s.vtt")], list)
    try:
        assert mux.output.parent == temp
    finally:
        mux.cancel("test")
