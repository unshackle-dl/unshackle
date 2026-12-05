"""Music post-scripts, which no live service was available to test against.

A Song runs through the same title loop as an Episode, so its post-scripts come from the same
two functions: ``build_context`` for a file and ``season_context`` for the release folder.
These check what those two feed a script: that a Song builds a usable context, that an
album groups the way a season does, and that the album post-script describes the album rather
than whichever track landed last.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from unshackle.core.utils.post_scripts import build_context, season_context


class FakeSong(SimpleNamespace):
    """A Song as the post-script sees it: name/artist/album, no season or episode."""

    def build_template_context(self, media_info, show_service=True):
        return {
            "title": self.name,
            "artist": self.artist,
            "album": self.album,
            "track_number": f"{self.track:02}",
            "year": self.year,
            "audio": "FLAC",
            "video": "",
        }


def song(**kwargs):
    defaults = dict(
        name="Example Track",
        artist="Example Artist",
        album="Example Album, Live & Remastered",
        track=4,
        year=1983,
        id="s1",
    )
    return FakeSong(**{**defaults, "id": "s1", **kwargs})


class FakeEpisode(SimpleNamespace):
    """An Episode as the post-script sees it: a show title, a season, and a number."""

    def build_template_context(self, media_info, show_service=True):
        return {"title": self.title, "season": f"{self.season:02}", "audio": "EAC3", "video": "H.265"}


def episode(**kwargs):
    defaults = dict(title="Some Show", season=1, number=5, name="Pilot", year=2024, id="e1")
    return FakeEpisode(**{**defaults, **kwargs})


def test_song_context_has_music_fields_and_blank_episode_fields():
    context = build_context(
        song(),
        media_info=object(),
        filepath=Path("/dl/Example Artist/04. Example Track.flac"),
        service="EXAMPLE",
    )
    assert context["title"] == "Example Track"
    assert context["artist"] == "Example Artist"
    assert context["album"] == "Example Album, Live & Remastered"
    assert context["track_number"] == "04"
    assert context["service"] == "EXAMPLE"
    assert context["filename"] == "04. Example Track.flac"
    assert context["ext"] == ".flac"
    assert context["folder"] == str(Path("/dl/Example Artist"))
    assert context["season"] == ""
    assert context["episode"] == ""


def test_album_grouping_matches_the_season_grouping_rule():
    """post_script_group's music branch: albums group by (album artist, album)."""
    from unshackle.commands.dl import post_script_group
    from unshackle.core.titles.music import Song

    def real_song(**kwargs):
        defaults = dict(
            id_="track-0001",
            service=type("DummyService", (), {}),
            name="Example Track",
            artist="Example Artist",
            album="Example Album, Live & Remastered",
            track=4,
        )
        return Song(**{**defaults, **kwargs})

    a = real_song(track=1, id_="track-0002")
    b = real_song(track=2, id_="track-0003")
    c = real_song(album="Technique", id_="track-0004")
    assert post_script_group(a) == post_script_group(b)
    assert post_script_group(a) != post_script_group(c)
    assert post_script_group(a)[0] == "album"


def test_season_context_identifies_the_album_not_the_last_track():
    """A Song's ``{title}`` is the song, so blanking only the file fields is not enough.

    Guards a regression where an album post-script was handed whichever track landed last:
    ``{title}`` was a song name and ``{track_number}``/``{isrc}`` were that track's.
    """
    folder = Path("/dl/Example Artist - Example Album (1983)")
    context = build_context(
        song(track=11),
        media_info=object(),
        filepath=folder / "11. Example Track.flac",
        service="EXAMPLE",
    )
    context["isrc"] = "ZZABC2400001"
    context["disc"] = "02"

    album = season_context(context, folder)

    assert album["title"] == "Example Album, Live & Remastered"
    assert album["title_raw"] == "Example Album, Live & Remastered"
    assert album["track_number"] == ""
    assert album["disc"] == ""
    assert album["isrc"] == ""
    assert album["artist"] == "Example Artist"  # album-level, kept
    assert album["year"] == "1983"  # album-level, kept


def test_a_failed_track_gets_a_track_scoped_failure_context():
    """Failure is per-track, like every other title type, and does not describe the album.

    The real dispatch passes no MediaInfo and no filepath, so the context is whatever the
    Song itself carries, and it is never run through ``season_context``.
    """
    context = build_context(song(track=11), None, service="EXAMPLE", error="HTTPError: 403")

    assert context["title"] == "Example Track"
    assert context["title_raw"] == "Example Track"
    assert context["error"] == "HTTPError: 403"
    assert context["filepath"] == ""
    assert context["season"] == ""


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
