"""The timed lyrics of a song: the file beside the audio, and the suffixes a song takes."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from unshackle.commands.dl import save_lyrics
from unshackle.core.titles import Song

LOG = logging.getLogger("test_save_lyrics")


def song(**kwargs: Any) -> Song:
    service = type("EXAMPLE", (), {})
    return Song("12345678", service, "Name", "Artist", "Album", 1, synced_lyrics="[00:01.00]Line", **kwargs)


@pytest.fixture
def audio(tmp_path: Path) -> Path:
    path = tmp_path / "01. Name.flac"
    path.write_bytes(b"audio")
    return path


@pytest.mark.parametrize("suffix", [".lrc", ".srt", ".ttml", ".LRC"])
def test_a_lyrics_suffix_names_the_file_beside_the_audio(audio: Path, suffix: str) -> None:
    saved = save_lyrics(song(lyrics_suffix=suffix), audio, LOG)

    assert saved == audio.with_suffix(suffix)
    assert saved.read_text("utf8") == "[00:01.00]Line\n"


@pytest.mark.parametrize("suffix", [".bat", ".flac", ".", ".lrc/../x", "lrc", 5, [".lrc"]])
def test_another_suffix_set_on_the_song_warns_and_writes_nothing(
    audio: Path, caplog: pytest.LogCaptureFixture, suffix: Any
) -> None:
    title = song()
    title.name = "Na\nme"
    title.lyrics_suffix = suffix

    assert save_lyrics(title, audio, LOG) is None
    assert [p.name for p in audio.parent.iterdir()] == [audio.name] and audio.read_bytes() == b"audio"
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    assert "\n" not in caplog.messages[0]


def test_a_song_without_timed_lyrics_writes_nothing(audio: Path, caplog: pytest.LogCaptureFixture) -> None:
    assert save_lyrics(song(), audio, LOG) is None
    assert caplog.records == []


@pytest.mark.parametrize("suffix", [".bat", ".flac", "lrc", "", 5])
def test_the_song_refuses_another_suffix(suffix: Any) -> None:
    with pytest.raises(TypeError, match="Expected lyrics_suffix to be one of"):
        song(lyrics_suffix=suffix)
