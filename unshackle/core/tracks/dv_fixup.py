"""
DV exposure for HLS and DASH composite HEVC streams.

Some services deliver DV Profile 8.1 in a track whose primary codec is plain
hvc1, with DV advertised only in HLS SUPPLEMENTAL-CODECS or DASH @supplementalCodecs. The fMP4 carries valid DV RPU NALs
but the container does not signal DV, so muxing the MP4 directly produces an MKV that
MediaInfo and DV-capable TVs see as plain HDR10/HDR10+.

The RPU is already valid. Only the container's DV signalling is lost. signal_dv puts a dvvC box in the init segment
before the download writes it, so mkvmerge takes the DV record and the timestamps from the MP4. A track with no box, or
with no RPU in its first sample, gets a demux to an elementary HEVC file (ffmpeg -c:v copy), which exposes the RPU inside
it to mkvmerge. unshackle does not need a dovi_tool extract/inject round-trip.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.padding import Padding
from rich.rule import Rule

from unshackle.core.binaries import FFMPEG
from unshackle.core.console import console
from unshackle.core.drm.verify import FIRST_MOOF_LIMIT, drop_hvcc_arrays, moves_whole
from unshackle.core.tracks.dv_signal import UNREADABLE, add_dvvc, free_dvvc, read_dv
from unshackle.core.tracks.video import HDR10_RANGES, Video
from unshackle.core.utilities import log_event
from unshackle.core.utils.bitrate import ranged_get
from unshackle.core.utils.subprocess import run_step

if TYPE_CHECKING:
    from unshackle.core.constants import AnyTrack

log = logging.getLogger("dv-fixup")


def signal_dv(track: AnyTrack, init: bytes, segment: dict[str, Any], session: Any) -> bytes:
    """The init segment with a dvvC box when `track` is DV-composite on an HDR10 or HDR10+ base, else `init` as it is.

    `segment` is the download request of the first segment behind `init`. One request reads its head, because the box
    moves the media and breaks a track with file offsets in its tfhd boxes. Such a track, one whose head cannot be read
    and a header that `add_dvvc` refuses keep `init`, and the track gets the demux.
    """
    if not isinstance(track, Video) or not track.dv_compatible_bitstream or track.stereo:
        return init
    if track.range not in HDR10_RANGES:
        return init
    try:
        signalled = add_dvvc(init, track.fps)
        start = int(segment["headers"].get("Range", "bytes=0-")[6:].partition("-")[0])
        head = ranged_get(segment["url"], session, f"bytes={start}-{start + FIRST_MOOF_LIMIT - 1}", accept_200=True)
        if not moves_whole(head or b""):
            raise ValueError("the first segment has file offsets or no moof that can be read")
        return signalled
    except UNREADABLE as e:
        log.debug(f"Left the init segment of {track.id} with no dvvC box: {e}")
        return init


def settle_dv_box(path: Path) -> bool:
    """Rename a dvvC box to free when the first sample has no RPU, so that no reader takes the file for DV.

    True when the box stays: the file signals its DV.
    """
    try:
        box, rpu = read_dv(path)
        if box and not rpu:
            free_dvvc(path)
        return box and rpu
    except (OSError, *UNREADABLE) as e:
        log.debug(f"Could not read the DV signalling of {path.name}: {e}")
        return False


class DVFixup:
    """Demux a DV-composite HEVC track to an elementary HEVC file so mkvmerge exposes DV."""

    def __init__(self, video: Video) -> None:
        self.log = logging.getLogger("dv-fixup")
        self.video = video

        if not FFMPEG:
            raise OSError("ffmpeg is required for DV-composite fixup but was not found.")
        if not video.path or not Path(video.path).exists():
            raise ValueError(f"Video track {video.id} was not downloaded before DV fixup.")

    def run(self) -> Path:
        """Demux the elementary HEVC so mkvmerge exposes its DV RPU. Returns the
        elementary-stream path, or the original source on any failure so muxing can
        proceed with the as-downloaded file."""
        assert FFMPEG and self.video.path, "checked in __init__"
        source = Path(self.video.path)
        height = self.video.height or 0
        console.print(Padding(Rule(f"[rule.text]DV Composite Fixup ({height}p)"), (1, 2)))

        fixed_hevc = source.with_name(f"{self.video.id}.dv.hevc")
        if fixed_hevc.exists() and fixed_hevc.stat().st_size > 0:
            self.log.info("✓ DV signaling already exposed (reusing existing demux)")
            return fixed_hevc

        try:
            run_step(
                [FFMPEG, "-nostdin", "-y", "-i", source, "-c:v", "copy", "-f", "hevc", fixed_hevc],
                status="Demuxing HEVC bitstream to expose DV...",
                output=fixed_hevc,
                label="ffmpeg demux",
            )
        except Exception as e:
            self.log.warning(f"DV fixup failed ({e}); muxing source as-is.")
            log_event(
                "dv_fixup",
                level="WARNING",
                message="DV fixup failed; falling back to source",
                context={"error": str(e), "source": str(source)},
            )
            fixed_hevc.unlink(missing_ok=True)
            return source

        self.log.info("✓ DV signaling exposed")
        log_event(
            "dv_fixup",
            level="INFO",
            message="DV fixup complete",
            context={"source": str(source), "output": str(fixed_hevc)},
            success=True,
        )
        return fixed_hevc


def apply_dv_fixup(video: Video, keep_source: bool = False) -> Path | None:
    """Do the DV fixup on `video` if flagged as DV-composite and set `video.path` to the result.

    Deletes the source file. With `keep_source`, returns its path for the caller to delete. A file that signals its DV
    (`settle_dv_box`) stays as it is. Before the demux, a join with its parameter sets in band loses those of its hvcC,
    because the raw stream puts them before the in-band ones at each IRAP.
    """
    if not getattr(video, "dv_compatible_bitstream", False):
        return None
    if not video.path or not Path(video.path).exists():
        return None
    original = Path(video.path)
    if settle_dv_box(original):
        log_event("dv_fixup", level="DEBUG", message="The container signals DV", context={"source": str(original)})
        return None
    if video.in_band_join:
        drop_hvcc_arrays(original)
    fixed = DVFixup(video).run()
    if fixed == original:
        return None
    video.path = fixed
    if keep_source:
        return original
    original.unlink(missing_ok=True)
    return None


__all__ = ("DVFixup", "apply_dv_fixup", "settle_dv_box", "signal_dv")
