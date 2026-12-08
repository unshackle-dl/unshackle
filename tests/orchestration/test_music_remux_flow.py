"""A Song must end as a playable, correctly named, correctly tagged music file.

``remux_music_tracks`` (``unshackle/commands/dl.py``) is the hook the download loop runs
on every title after repack and before naming. These tests drive the real hook, then the
real naming, move, and tagging seams in the order ``dl.result()`` composes them. Only the
surrounding Click command does not run, because it needs a service, a CDM, and a network.
Every music-specific decision it makes lives in the seams driven here.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Any

import mutagen
import pytest
from mutagen.flac import FLAC
from mutagen.mp4 import MP4
from pymediainfo import MediaInfo

from tests.core.test_music_container import chapters_in, fragmented_mp4, header_length
from tests.core.test_music_tagger_roundtrip import make_song
from tests.lang_selection.test_track_selection import selection
from unshackle.commands.dl import mux_skipped, remux_music_tracks
from unshackle.core.config import config
from unshackle.core.placement import no_mux_extension
from unshackle.core.titles.movie import Movie
from unshackle.core.tracks import Audio, Chapter, Chapters, Tracks, Video
from unshackle.core.utils import tags

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="requires ffmpeg")

log = logging.getLogger("test_music_remux_flow")


@pytest.fixture
def default_templates():
    """Pin the naming templates, because the suite shares the live global config."""
    saved = (config.output_template, config.folder_templates, config.folder_template, config.tag_imdb_tmdb)
    config.output_template = {"songs": "{track_number}. {title}"}
    config.folder_templates = {}
    config.folder_template = ""
    config.tag_imdb_tmdb = False  # keep provider lookups out of the test
    yield
    config.output_template, config.folder_templates, config.folder_template, config.tag_imdb_tmdb = saved


def make_audio(path: Path, codec: Audio.Codec, track_id: str) -> Audio:
    track = Audio(id_=track_id, url=f"https://example.test/{track_id}.mp4", language="en", codec=codec)
    track.path = path
    return track


def test_a_fragmented_flac_song_ends_playable_named_and_tagged(tmp_path: Path, default_templates: None) -> None:
    """The full post-download flow: hook, MediaInfo naming, final move, music tagging."""
    song = make_song()
    source = fragmented_mp4(tmp_path / "Audio_track-0001.mp4", "flac")  # the downloader's naming scheme
    track = make_audio(source, Audio.Codec.FLAC, "track-0001")
    song.tracks = Tracks([track])
    assert header_length(source) == 0.0, "the fixture must reproduce the fault the remux corrects"

    remux_music_tracks(song, log)

    # the naming and move seams, with the arguments dl.result() hands them
    media_info = MediaInfo.parse(track.path)
    final_dir = tmp_path / "downloads" / song.get_filename(media_info, show_service=False, folder=True)
    final_dir.mkdir(parents=True)
    final_path = final_dir / f"{song.get_filename(media_info, show_service=False)}{track.path.suffix}"
    shutil.move(track.path, final_path)

    tags.tag_file(final_path, song)

    assert final_path == final_dir / "04.Example.Track.flac"
    assert not source.exists(), "the fragmented source must be gone"
    assert mutagen.File(final_path).info.length == pytest.approx(6.0, abs=0.5)
    audio = FLAC(final_path)
    assert audio["TITLE"] == ["Example Track"]
    assert audio["ARTIST"] == ["Example Artist"]


def test_the_hook_cuts_a_song_to_the_sample_window(tmp_path: Path) -> None:
    song = make_song()
    track = make_audio(fragmented_mp4(tmp_path / "Audio_a1.mp4", "flac"), Audio.Codec.FLAC, "a1")
    track.sample_start = 10.0
    song.tracks = Tracks([track])

    remux_music_tracks(song, log, sample=(11, 13))

    assert header_length(track.path) == pytest.approx(2.0, abs=0.3)


def test_an_mp3_song_is_named_mp3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """MediaInfo calls MP3 'MPEG Audio', which named a file …MPEG.Audio2.0.mp3."""
    monkeypatch.setattr(config, "output_template", {"songs": "{track_number}.{title}.{audio}"})
    song = make_song()
    track = make_audio(fragmented_mp4(tmp_path / "Audio_a1.mp4", "libmp3lame"), Audio.Codec.MP3, "a1")
    song.tracks = Tracks([track])

    remux_music_tracks(song, log)

    assert song.get_filename(MediaInfo.parse(track.path), show_service=False).endswith(".MP3")


def test_no_mux_never_skips_the_song_path() -> None:
    """A --no-mux Song must still be renamed, tagged and get its .lrc, like any other Song."""
    movie = Movie(id_="movie-0001", service=type("EXAMPLE", (), {}), name="Some Movie", year=2024)

    assert mux_skipped(True, make_song()) is False
    assert mux_skipped(True, movie) is True
    assert mux_skipped(False, movie) is False


def test_a_no_mux_audio_track_in_mpeg_4_is_saved_as_m4a(tmp_path: Path) -> None:
    path = fragmented_mp4(tmp_path / "Audio_a1.mp4", "aac")
    media_info = MediaInfo.parse(path)
    video = Video(id_="v1", url="https://example.test/v1.mp4", language="en", codec=Video.Codec.AVC)

    assert no_mux_extension(make_audio(path, Audio.Codec.AAC, "a1"), path, media_info) == ".m4a"
    assert no_mux_extension(video, path, media_info) == ".mp4"


def chaptered_song(tmp_path: Path, *chapters: Chapter) -> tuple[Any, Audio]:
    song = make_song()
    track = make_audio(fragmented_mp4(tmp_path / "Audio_a1.mp4", "aac"), Audio.Codec.AAC, "a1")
    song.tracks = Tracks([track])
    song.tracks.chapters = Chapters(chapters)
    return song, track


def test_a_song_keeps_its_chapters_through_the_remux_and_the_tagger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "chapter_fallback_name", "Chapter {i:02}")
    song, track = chaptered_song(tmp_path, Chapter(0, "Opening"), Chapter(2.0, "Part = Two"), Chapter(4.0))

    remux_music_tracks(song, log)
    tags.tag_file(track.path, song)

    assert track.path.suffix == ".m4a"
    assert chapters_in(track.path) == [
        (0.0, 2.0, "Opening"),
        (2.0, 4.0, "Part = Two"),
        (4.0, pytest.approx(6.0, abs=0.1), "Chapter 03"),
    ]
    assert MP4(track.path)["\xa9nam"] == ["Example Track"]


def test_a_sample_shifts_the_chapters_and_drops_those_outside_the_window(tmp_path: Path) -> None:
    song, track = chaptered_song(
        tmp_path, Chapter(0, "Zero"), Chapter(10.0, "Ten"), Chapter(12.0, "Twelve"), Chapter(20.0, "Twenty")
    )
    track.sample_start = 10.0

    remux_music_tracks(song, log, sample=(11, 14))

    assert chapters_in(track.path) == [(0.0, 1.0, "Ten"), (1.0, 3.0, "Twelve")]


def test_no_chapters_gives_a_song_no_chapters(tmp_path: Path) -> None:
    song, track = chaptered_song(tmp_path, Chapter(0, "Opening"), Chapter(2.0, "Two"))

    selection(no_chapters=True).select(song, False)
    remux_music_tracks(song, log)

    assert chapters_in(track.path) == []
