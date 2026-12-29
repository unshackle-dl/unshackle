import re
from abc import ABC
from collections.abc import Collection, Iterable, Sequence
from typing import Any

from langcodes import Language
from pymediainfo import MediaInfo
from rich.console import RenderableType
from sortedcontainers import SortedKeyList

from unshackle.core.config import config
from unshackle.core.titles.title import Title, wanted_selects
from unshackle.core.utilities import sanitize_filename
from unshackle.core.utils.template_formatter import TemplateFormatter, detect_spacer

SONG_FIELDS = (
    "artist",
    "album",
    "track",
    "disc",
    "album_artist",
    "release_type",
    "total_tracks",
    "total_discs",
    "genre",
    "explicit",
    "isrc",
    "upc",
    "copyright",
    "label",
    "lyrics",
    "synced_lyrics",
    "lyrics_suffix",
    "artwork_url",
    "position",
)
"""The `Song` attributes a remote session sends, beyond the fields every title has."""

LYRICS_SUFFIXES = (".lrc", ".srt", ".ttml")
"""The suffixes, compared without case, that `Song.lyrics_suffix` can give the lyrics file beside the audio."""

MUSIC_DATA_KEYS = (
    "release_date",
    "composer",
    "performer",
    "comment",
    "source",
    "service",
    "track_id",
    "album_id",
    "track_url",
    "album_url",
    "artists",
    "replaygain_track_gain",
    "replaygain_track_peak",
    "replaygain_album_gain",
    "replaygain_album_peak",
    "quality",
    "quality_label",
    "lossless",
    "hires",
    "bit_depth",
    "sample_rate",
    "atmos",
    "duration",
    "released_at",
    "year",
    "barcode",
    "parental_warning",
    "unavailable_reason",
    "skip_reason",
)
"""The `Song.data` keys the music tagger and renderer read, which a remote session sends as `music_data`."""

MUSIC_FIELDS = (
    "kind",
    "title",
    "artist",
    "year",
    "total_tracks",
    "total_discs",
    "artwork_url",
    "total_duration",
    "owner",
    "description",
)
"""The `Music` attributes a remote session sends as `collection`; each is also a constructor argument."""


def song_metadata(song: Any) -> dict[str, Any]:
    """``Song.data`` with its nested ``metadata`` dict merged over it, as the renderer also reads both."""
    data = getattr(song, "data", None)
    if not isinstance(data, dict):
        return {}
    nested = data.get("metadata")
    return {**data, **nested} if isinstance(nested, dict) else data


class Song(Title):
    position: int | None = None

    def __init__(
        self,
        id_: Any,
        service: type,
        name: str,
        artist: str,
        album: str,
        track: int,
        disc: int = 1,
        year: int | None = None,
        language: str | Language | None = None,
        data: Any | None = None,
        album_artist: str | None = None,
        release_type: str = "album",
        total_tracks: int | None = None,
        total_discs: int | None = None,
        genre: str | None = None,
        explicit: bool | None = None,
        isrc: str | None = None,
        upc: str | None = None,
        copyright: str | None = None,
        label: str | None = None,
        lyrics: str | None = None,
        artwork_url: str | None = None,
        synced_lyrics: str | None = None,
        lyrics_suffix: str | None = None,
        position: int | None = None,
    ) -> None:
        """`lyrics` is the plain text the tagger embeds.

        `position` is the number in a playlist: it replaces `track` in the listing and in `-w`, not in tags or names.

        `synced_lyrics` (timed LRC, SRT or TTML) is saved beside the audio file with `lyrics_suffix` (".lrc", ".srt", ".ttml").
        """
        super().__init__(id_, service, language, data)

        if not name:
            raise ValueError("Song name must be provided")
        if not isinstance(name, str):
            raise TypeError(f"Expected name to be a str, not {name!r}")

        if not artist:
            raise ValueError("Song artist must be provided")
        if not isinstance(artist, str):
            raise TypeError(f"Expected artist to be a str, not {artist!r}")

        if not album:
            raise ValueError("Song album must be provided")
        if not isinstance(album, str):
            raise TypeError(f"Expected album to be a str, not {album!r}")

        if not track:
            raise ValueError("Song track must be provided")
        if not isinstance(track, int):
            raise TypeError(f"Expected track to be an int, not {track!r}")

        if not isinstance(disc, int):
            raise TypeError(f"Expected disc to be an int, not {disc!r}")

        if year is not None and not isinstance(year, int):
            raise TypeError(f"Expected year to be an int, not {year!r}")
        if album_artist is not None and not isinstance(album_artist, str):
            raise TypeError(f"Expected album_artist to be a str, not {album_artist!r}")
        if not isinstance(release_type, str):
            raise TypeError(f"Expected release_type to be a str, not {release_type!r}")
        if total_tracks is not None and not isinstance(total_tracks, int):
            raise TypeError(f"Expected total_tracks to be an int, not {total_tracks!r}")
        if total_discs is not None and not isinstance(total_discs, int):
            raise TypeError(f"Expected total_discs to be an int, not {total_discs!r}")
        if genre is not None and not isinstance(genre, str):
            raise TypeError(f"Expected genre to be a str, not {genre!r}")
        if explicit is not None and not isinstance(explicit, bool):
            raise TypeError(f"Expected explicit to be a bool, not {explicit!r}")
        if isrc is not None and not isinstance(isrc, str):
            raise TypeError(f"Expected isrc to be a str, not {isrc!r}")
        if upc is not None and not isinstance(upc, str):
            raise TypeError(f"Expected upc to be a str, not {upc!r}")
        if copyright is not None and not isinstance(copyright, str):
            raise TypeError(f"Expected copyright to be a str, not {copyright!r}")
        if label is not None and not isinstance(label, str):
            raise TypeError(f"Expected label to be a str, not {label!r}")
        if lyrics is not None and not isinstance(lyrics, str):
            raise TypeError(f"Expected lyrics to be a str, not {lyrics!r}")
        if artwork_url is not None and not isinstance(artwork_url, str):
            raise TypeError(f"Expected artwork_url to be a str, not {artwork_url!r}")
        if synced_lyrics is not None and not isinstance(synced_lyrics, str):
            raise TypeError(f"Expected synced_lyrics to be a str, not {synced_lyrics!r}")
        if lyrics_suffix is not None and str(lyrics_suffix).lower() not in LYRICS_SUFFIXES:
            raise TypeError(f"Expected lyrics_suffix to be one of {', '.join(LYRICS_SUFFIXES)}, not {lyrics_suffix!r}")

        if position is not None and (isinstance(position, bool) or not isinstance(position, int)):
            raise TypeError(f"Expected position to be an int, not {position!r}")

        name = name.strip()
        artist = artist.strip()
        album = album.strip()
        album_artist = album_artist.strip() if album_artist else None
        release_type = release_type.strip().lower()
        genre = genre.strip() if genre else None
        isrc = isrc.strip() if isrc else None
        upc = upc.strip() if upc else None
        copyright = copyright.strip() if copyright else None
        label = label.strip() if label else None
        lyrics = lyrics.strip() if lyrics else None
        artwork_url = artwork_url.strip() if artwork_url else None

        if track <= 0:
            raise ValueError(f"Song track cannot be {track}")
        if disc <= 0:
            raise ValueError(f"Song disc cannot be {disc}")
        if year is not None and year <= 0:
            raise ValueError(f"Song year cannot be {year}")
        if not release_type:
            raise ValueError("Song release_type must be provided")
        if total_tracks is not None and total_tracks <= 0:
            raise ValueError(f"Song total_tracks cannot be {total_tracks}")
        if total_discs is not None and total_discs <= 0:
            raise ValueError(f"Song total_discs cannot be {total_discs}")
        if position is not None and position <= 0:
            raise ValueError(f"Song position cannot be {position}")

        self.name = name
        self.artist = artist
        self.album = album
        self.track = track
        self.disc = disc
        self.year = year
        self.album_artist = album_artist
        self.release_type = release_type
        self.total_tracks = total_tracks
        self.total_discs = total_discs
        self.genre = genre
        self.explicit = explicit
        self.isrc = isrc
        self.upc = upc
        self.copyright = copyright
        self.label = label
        self.lyrics = lyrics
        self.artwork_url = artwork_url
        self.synced_lyrics = synced_lyrics.strip() if synced_lyrics else None
        self.lyrics_suffix = lyrics_suffix
        self.position = position

    @property
    def listing_number(self) -> tuple[int, int]:
        """The disc and track that the listing shows and ``-w`` selects; a position is always on disc 1."""
        return (1, self.position) if self.position else (self.disc, self.track)

    def __str__(self) -> str:
        return "{artist} - {album} ({year}) / {track:02}. {name}".format(
            artist=self.artist, album=self.album, year=self.year or "?", track=self.track, name=self.name
        ).strip()

    def matches_wanted(self, wanted: Collection[str]) -> bool:
        """Whether a parsed ``-w`` key set selects this song.

        A song shares the episode key space, its disc reading as the season and its track
        as the episode, so ``-w 1-5`` takes tracks 1 to 5 and ``-w 2x3`` takes disc 2
        track 3. A song with a position answers to that number instead of its disc and track.
        """
        return wanted_selects(wanted, *self.listing_number)

    def build_template_context(self, media_info: MediaInfo, show_service: bool = True) -> dict:
        """Build template context dictionary from MediaInfo."""
        context = self.build_base_template_context(media_info, show_service)
        context["title"] = self.name.replace("$", "S")
        context["year"] = self.year or ""
        context["track_number"] = f"{self.track:02}"
        context["artist"] = self.artist.replace("$", "S")
        context["album_artist"] = (self.album_artist or self.artist).replace("$", "S")
        context["album"] = self.album.replace("$", "S")
        context["disc"] = f"{self.disc:02}" if self.disc > 1 else ""
        context["track_total"] = f"{self.total_tracks:02}" if self.total_tracks else ""
        context["disc_total"] = f"{self.total_discs:02}" if self.total_discs else ""
        context["release_type"] = self.release_type
        context["genre"] = self.genre or ""
        context["explicit"] = "Explicit" if self.explicit else ""
        context["isrc"] = self.isrc or ""
        context["upc"] = self.upc or ""
        context["label"] = self.label or ""
        return context

    def get_filename(self, media_info: MediaInfo, folder: bool = False, show_service: bool = True) -> str:
        if folder:
            template = config.get_folder_template("albums") or config.get_folder_template("songs")
            if template:
                context = self.build_template_context(media_info, show_service)
                spacer = detect_spacer(template)
                segments = [
                    TemplateFormatter(seg, spacer).format(context)
                    for seg in re.split(r"[\\/]", template)
                    if seg.strip()
                ]
                return "/".join(s for s in segments if s)
            name = f"{self.artist} - {self.album}"
            if self.year:
                name += f" ({self.year})"
            return sanitize_filename(name, " ")

        template = config.output_template.get("songs") or "{track_number}. {title}"
        formatter = TemplateFormatter(template)
        context = self.build_template_context(media_info, show_service)
        return formatter.format(context)


def release_song(songs: Sequence[Song]) -> Song | None:
    """The first song when all have the same album and album artist, so its release facts are those of all songs."""
    releases = {(song.album, getattr(song, "album_artist", None)) for song in songs}
    return songs[0] if len(releases) == 1 else None


class Music(SortedKeyList, ABC):
    """A grouped music release, such as an album, EP, single, compilation, or playlist."""

    def __new__(cls, *args: Any, **kwargs: Any) -> "Music":
        return super().__new__(cls)

    def __init__(
        self,
        iterable: Iterable | None = None,
        kind: str = "album",
        title: str | None = None,
        artist: str | None = None,
        year: int | None = None,
        total_tracks: int | None = None,
        total_discs: int | None = None,
        artwork_url: str | None = None,
        total_duration: int | None = None,
        owner: str | None = None,
        description: str | None = None,
    ) -> None:
        if not isinstance(kind, str):
            raise TypeError(f"Expected kind to be a str, not {kind!r}")
        if title is not None and not isinstance(title, str):
            raise TypeError(f"Expected title to be a str, not {title!r}")
        if artist is not None and not isinstance(artist, str):
            raise TypeError(f"Expected artist to be a str, not {artist!r}")
        for name, number in (
            ("year", year),
            ("total_tracks", total_tracks),
            ("total_discs", total_discs),
            ("total_duration", total_duration),
        ):
            if number is not None and (isinstance(number, bool) or not isinstance(number, int)):
                raise TypeError(f"Expected {name} to be an int, not {number!r}")
        if artwork_url is not None and not isinstance(artwork_url, str):
            raise TypeError(f"Expected artwork_url to be a str, not {artwork_url!r}")
        if owner is not None and not isinstance(owner, str):
            raise TypeError(f"Expected owner to be a str, not {owner!r}")
        if description is not None and not isinstance(description, str):
            raise TypeError(f"Expected description to be a str, not {description!r}")

        super().__init__(iterable, key=lambda x: (x.position or 0, x.album, x.disc, x.track, x.year or 0))

        kind = kind.strip().lower()
        if not kind:
            raise ValueError("Music kind must be provided")
        if year is not None and year <= 0:
            raise ValueError(f"Music year cannot be {year}")
        if total_tracks is not None and total_tracks <= 0:
            raise ValueError(f"Music total_tracks cannot be {total_tracks}")
        if total_discs is not None and total_discs <= 0:
            raise ValueError(f"Music total_discs cannot be {total_discs}")
        if total_duration is not None and total_duration < 0:
            raise ValueError(f"Music total_duration cannot be {total_duration}")

        self.kind = kind
        self.title = title.strip() if title else None
        self.artist = artist.strip() if artist else None
        self.year = year
        self.total_tracks = total_tracks
        self.total_discs = total_discs
        self.artwork_url = artwork_url.strip() if artwork_url else None
        self.total_duration = total_duration
        self.owner = owner.strip() if owner else None
        self.description = description.strip() if description else None

    def __str__(self) -> str:
        if not self:
            return super().__str__()
        if song := release_song(self):
            artist = self.artist or getattr(song, "album_artist", None) or song.artist
            title = self.title or song.album
            year = self.year or song.year or "?"
            return f"{artist} - {title} ({year})"
        name = " - ".join(str(fact) for fact in (self.artist, self.title) if fact)
        line = f"{name} ({self.year})".strip() if self.year else name
        return line or f"{len(self)} songs"

    def tree(self, verbose: bool = False) -> RenderableType:
        # verbose is the Titles_T contract; a release always renders its full tracklist
        from unshackle.core.music.renderer import MusicRenderer

        return MusicRenderer().render(self)


class Album(Music):
    """Backward-compatible collection name for album-style music releases."""


__all__ = ("Song", "Music", "Album", "release_song")
