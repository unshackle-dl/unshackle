from threading import Event
from typing import TYPE_CHECKING, TypeVar, Union

if TYPE_CHECKING:
    from unshackle.core.tracks import Audio, Subtitle, Track, Video

DOWNLOAD_CANCELLED = Event()
DOWNLOAD_LICENCE_ONLY = Event()
SUBTITLES_CANCELLED = Event()
"""Stops the subtitle conversion of a run whose download ended without a file (``EarlySubtitles.cancel``)."""

DEFAULT_SAMPLE = (120, 180)
MAX_INFLATE_BYTES = 64 * 1024 * 1024
"""Cap on the inflated size of a compressed blob from a peer or a CDN, so a tiny payload cannot expand without bound."""
HTTP_LOGGERS = ("urllib3", "urllib3.connectionpool", "requests", "rnet", "httpx", "httpcore", "hpack", "h2")
DOWNLOAD_ALL_DRM = Event()


class RunCancel:
    """The user's Ctrl+C in a download pool. A failed track never sets it, and each run starts with it clear.

    Not an Event: a second Ctrl+C in its ``set`` can leave its lock held, and each thread that waits on it then hangs.
    """

    pressed = False


class DownloadCancelled(Exception):
    """A track stopped because ``DOWNLOAD_CANCELLED`` was set, not because it itself failed.

    The downloader raises this instead of returning short. A short return sends the track on
    to its merge or decrypt step, which then fails on the segments the cancel left behind.
    That fault hides the sibling failure that is the real error.
    """


DRM_SORT_MAP = ["ClearKey", "Widevine"]
LANGUAGE_MAX_DISTANCE = 5  # this is max to be considered "same", e.g., en, en-US, en-AU
LANGUAGE_EXACT_DISTANCE = 0  # exact match only, no variants
VIDEO_CODEC_MAP = {"AVC": "H.264", "HEVC": "H.265", "VVC": "H.266"}
DYNAMIC_RANGE_MAP = {
    "HDR10": "HDR",
    "HDR10+": "HDR10P",
    "Dolby Vision": "DV",
    "HDR10 / HDR10+": "HDR10P",
    "HDR10 / HDR10": "HDR",
    "HDR Vivid": "HDRVivid",
}
AUDIO_CODEC_MAP = {
    "E-AC-3": "DDP",
    "DD+": "DDP",  # Audio.Codec.EC3's value, which the REST API names a track by
    "AC-3": "DD",
    "AC-4": "AC4",
    "DTS-UHD": "DTS-X",
    "DTS LBR": "DTS-LBR",
    "MPEG-H 3D Audio": "MPEG-H",
    "MPEG Audio Layer 3": "MP3",
}

SPACED_AUDIO_CODECS = {"DTS-X"}

HELP_OPTIONS = ("-?", "-h", "--help")

context_settings = dict(
    help_option_names=list(HELP_OPTIONS),  # default only has --help
    max_content_width=116,  # max PEP8 line-width, -4 to adjust for initial indent
)

# For use in signatures of functions which take one specific type of track at a time
# (it can't be a list that contains e.g. both Video and Audio objects)
TrackT = TypeVar("TrackT", bound="Track")

# For general use in lists that can contain mixed types of tracks.
# list[Track] won't work because list is invariant.
# TODO: Add Chapter?
AnyTrack = Union["Video", "Audio", "Subtitle"]
