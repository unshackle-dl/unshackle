from __future__ import annotations

import base64
import dataclasses
import logging
import math
import mmap
import os
import re
import shutil
import struct
from bisect import bisect_right
from collections.abc import Callable, Collection, Iterator
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from functools import cache, partial
from itertools import pairwise
from pathlib import Path
from typing import Any, BinaryIO, cast
from urllib.parse import urljoin, urlparse
from uuid import UUID
from zlib import crc32

import click
import requests
from langcodes import Language, tag_is_valid
from lxml.etree import Element, ElementTree, XMLSyntaxError
from requests import Session

from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_ALL_DRM, DOWNLOAD_LICENCE_ONLY, AnyTrack
from unshackle.core.downloaders.ranges import answered_range
from unshackle.core.drm import DRM_T, ClearKeyCENC, CustomDRM, PlayReady, Widevine, own_kids, real_kids
from unshackle.core.drm.cenc import (
    COMMON_ID,
    PLACEHOLDER_KIDS,
    PLAYREADY_ID,
    WIDEVINE_ID,
    common_pssh_kids,
    init_pssh_kid,
)
from unshackle.core.drm.key_args import zero_kid_key
from unshackle.core.drm.segment_decrypt import SegmentPool, can_use, make_decrypter
from unshackle.core.drm.verify import (
    FIRST_MOOF_LIMIT,
    CipherKids,
    decrypt_track,
    has_encrypted_entry,
    has_encrypted_sample_entry,
    moves_whole,
    protection_boxes,
    read_top_level_box,
    walk,
)
from unshackle.core.events import events
from unshackle.core.manifests.ism_init import read_track_id
from unshackle.core.manifests.segment_pipeline import (
    Engine,
    adopt_first,
    append_segment,
    check_boxes,
    check_decrypted,
    check_merged,
    complete_track,
    engine_merges,
    fetch_segments,
    license_drm,
    merge_downloaded,
    prove_first,
    staging,
)
from unshackle.core.manifests.trim import trim_overlaps
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.session import WreqSession, unrecorded
from unshackle.core.tracks import Audio, DownloadContext, Subtitle, Tracks, Video
from unshackle.core.tracks.dv_fixup import signal_dv
from unshackle.core.tracks.segment_store import DownloadMode, SegmentStore, segment_index
from unshackle.core.tracks.track import (
    DRM_PREFERENCE_TYPES,
    SAMPLE_PROBE_LIMIT,
    Track,
    iter_top_level_boxes,
    parse_sidx,
)
from unshackle.core.utilities import is_close_match, log_event, try_ensure_utf8
from unshackle.core.utils import run_proxy
from unshackle.core.utils.bitrate import ranged_get
from unshackle.core.utils.redact import safe_display_url
from unshackle.core.utils.webvtt import cut_webvtt, shift_webvtt, webvtt_block_offsets
from unshackle.core.utils.xml import load_xml

WIDEVINE_URN = f"urn:uuid:{WIDEVINE_ID}"
PLAYREADY_URNS = (f"urn:uuid:{PLAYREADY_ID}", "urn:microsoft:playready")
LICENSABLE_URNS = {WIDEVINE_URN, *PLAYREADY_URNS, ClearKeyCENC.urn, f"urn:uuid:{COMMON_ID}"}
DOLBY_CHANNEL_SCHEMES = (
    "tag:dolby.com,2014:dash:audio_channel_configuration:2011",
    "urn:dolby:dash:audio_channel_configuration:2011",
)
COUNT_CHANNEL_SCHEMES = (
    "urn:mpeg:dash:23003:3:audio_channel_configuration:2011",
    "urn:dts:dash:audio_channel_configuration:2012",
)
CICP_CHANNEL_SCHEME = "urn:mpeg:mpegB:cicp:ChannelConfiguration"
CICP_CHANNEL_LAYOUTS: dict[int, float | str] = {
    1: 1.0,
    2: 2.0,
    3: 3.0,
    4: 4.0,
    5: 5.0,
    6: 5.1,
    7: 7.1,
    8: 7.1,
    9: 3.0,
    10: 4.0,
    11: 6.1,
    12: 7.1,
    14: "5.1.2",
    16: "5.1.4",
    17: "5.1.6",
    18: "7.1.6",
    19: "7.1.4",
    20: "9.1.4",
}


class MissingLanguageError(ValueError):
    """A manifest track has no language, and the fallback language is missing or invalid."""


def missing_language(where: str, fallback: Any) -> MissingLanguageError:
    """The MissingLanguageError for a track at ``where``, naming why the fallback did not apply."""
    if fallback is None:
        return MissingLanguageError(f"No language for {where}, and no fallback language was given")
    if not tag_is_valid(str(fallback).strip()) or str(fallback).startswith("und"):
        return MissingLanguageError(f"No language for {where}, and the fallback language {fallback} is invalid")
    return MissingLanguageError(f"No language for {where}")


def rebase_webvtt_files(groups: list[list[Path]], bounds_ms: list[int]) -> None:
    """Rewrite the WebVTT segment files of each period or discontinuity block, shifted by webvtt_block_offsets."""
    texts = [[try_ensure_utf8(path.read_bytes()).decode("utf8") for path in group] for group in groups]
    for group, parts, offset in zip(
        groups, texts, webvtt_block_offsets(["\n\n".join(t) for t in texts], bounds_ms), strict=False
    ):
        if not offset:
            continue
        for path, text in zip(group, parts, strict=True):
            path.write_bytes(shift_webvtt(text, offset).encode("utf8"))


def cut_webvtt_files(paths: list[Path], windows: list[tuple[int, int, int]]) -> None:
    """Rewrite each WebVTT file with only the cues of the windows of cut_webvtt."""
    for path in paths:
        path.write_bytes(cut_webvtt(try_ensure_utf8(path.read_bytes()).decode("utf8"), windows).encode("utf8"))


def shared_file_windows(
    windows: list[tuple[float | None, float | None, float | None, float]],
) -> list[tuple[int, int, int]] | None:
    """The (file start, duration, output start) in ms of each kept period over one file that every period shares.

    Each window is (output start, duration, Period start, presentationTimeOffset) in seconds. The file start is the
    presentationTimeOffset when a period sets one, else the Period start. None when a time is unknown.
    """
    use_pto = any(pto for *_, pto in windows)
    times = [(pto if use_pto else start, duration, out) for out, duration, start, pto in windows]
    if any(t is None for window in times for t in window):
        logging.getLogger("DASH").debug("Shared WebVTT file not cut: a period has no known start or duration")
        return None
    return [
        (round(cast(float, s) * 1000), round(cast(float, d) * 1000), round(cast(float, o) * 1000)) for s, d, o in times
    ]


def mdhd_timescale(init_data: bytes) -> int | None:
    """The media timescale of the first track in an init segment, or None when it has no mdhd."""
    for kind, body, box_end in walk(init_data):
        if kind == b"mdhd":
            at = body + (20 if body < box_end and init_data[body] == 1 else 12)
            return int.from_bytes(init_data[at : at + 4], "big") if at + 4 <= box_end else None
    return None


def tfdt_fields(data: bytes, start: int = 0, end: int | None = None) -> list[tuple[int, int, int]]:
    """(offset, width, value) of each tfdt baseMediaDecodeTime in ``data[start:end]``; one too short for its field is skipped."""
    fields = []
    for kind, body, box_end in walk(data, start, end):
        if kind != b"tfdt" or box_end - body < 8:
            continue
        width = 8 if data[body] == 1 else 4
        if body + 4 + width <= box_end:
            fields.append((body + 4, width, int.from_bytes(data[body + 4 : body + 4 + width], "big")))
    return fields


class PeriodRebase:
    """Appends segments and moves the tfdt of each period whose timeline restarts to its place in the output.

    A stitched manifest can package each content period on its own, so every period starts at tfdt 0
    again. A period whose first tfdt falls before the middle of the previous period restarted: its
    presentationTimeOffset moves to the period's output start, or to the previous period's end when
    that is later. Any other period keeps the shift before it, or drops it when its own timeline is
    nearer its output start, so a continuous timeline keeps its decode times and gaps. A track whose
    first period starts later in the output but whose timeline starts near 0 is placed at that start.
    Only tfdt moves; sidx, emsg and prft stay as they are. ``joins`` collects the output decode time of
    each period after the first.
    """

    def __init__(self, periods: dict[int, tuple[float, float, float]], timescale: int) -> None:
        self.periods = periods
        self.timescale = timescale
        self.offset = 0
        self.base: int | None = None
        self.previous: tuple[int, int, int] | None = None
        self.joins: set[int] = set()

    def append(self, dst: BinaryIO, segment_file: Path) -> None:
        period = self.periods.get(int(segment_file.stem))
        if period is None and not self.offset:
            append_segment(dst, segment_file, is_text_subtitle=False)
            return
        with open(segment_file, "rb") as src:
            fields: list[tuple[int, int, int]] = []
            if os.fstat(src.fileno()).st_size:
                with mmap.mmap(src.fileno(), 0, access=mmap.ACCESS_READ) as data:
                    fields = tfdt_fields(cast(bytes, data))
            if period and fields:
                self.start_period(fields[0][2], *period)
            start = dst.tell()
            shutil.copyfileobj(src, dst, 1024 * 1024)
        if self.offset and fields:
            end = dst.tell()
            for at, width, value in fields:
                dst.seek(start + at)
                dst.write(shifted_tfdt(value, self.offset, width, segment_file))
            dst.seek(end)

    def retime(self, path: Path, offsets: list[int]) -> None:
        """Move the tfdt of each segment in place in a merged file, as `append` does; `offsets` bound the segments.

        Each new value is known before the first write, so a tfdt that does not fit its field changes nothing.
        """
        run = PeriodRebase(self.periods, self.timescale)
        moved: list[tuple[int, bytes]] = []
        with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
            for i, (start, end) in enumerate(pairwise(offsets)):
                period = self.periods.get(i)
                if period is None and not run.offset:
                    continue
                fields = tfdt_fields(cast(bytes, data), start, end)
                if period and fields:
                    run.start_period(fields[0][2], *period)
                if run.offset:
                    moved += [(at, shifted_tfdt(value, run.offset, width, path)) for at, width, value in fields]
        with open(path, "r+b") as out:
            for at, value in moved:
                out.seek(at)
                out.write(value)
        self.joins = run.joins

    def start_period(self, first: int, out_start: float, duration: float, pto: float) -> None:
        """Set the shift for a period from its first tfdt and its manifest timing.

        A period's media start is its presentationTimeOffset, or its first tfdt when it declares none.
        """
        media_start = round(pto * self.timescale) if pto else first
        placed = round(out_start * self.timescale)
        length = round(duration * self.timescale)
        if self.base is None:
            if placed and media_start < placed // 2:
                self.base, self.offset = 0, placed - media_start
            else:
                self.base = media_start - placed
        elif self.previous:
            previous_first, previous_length, previous_end = self.previous
            target = self.base + placed
            if first + self.offset < previous_first + previous_length // 2:
                self.offset = max(target, previous_end) - media_start
            elif self.offset and abs(media_start - target) < abs(media_start + self.offset - target):
                self.offset = max(0, previous_end - media_start)
        if self.previous:
            self.joins.add(first + self.offset)
        self.previous = (first + self.offset, length, media_start + self.offset + length)


def rep_shape(adaptation_set: Element, rep: Element) -> tuple[str | None, ...]:
    """The attributes a Representation must keep to continue a track into another Period."""
    return tuple(DASH.get_attr(a, adaptation_set, rep) for a in ("codecs", "width", "height", "audioSamplingRate"))


def rep_bandwidth(rep: Element) -> float:
    try:
        return float(rep.get("bandwidth") or 0)
    except ValueError:
        return 0.0


def kind_and_lang(adaptation_set: Element) -> tuple[str | None, str]:
    """Content type and language subtag, without the region, of an AdaptationSet."""
    mime = DASH.get_attr("mimeType", adaptation_set, adaptation_set.find("Representation")) or ""
    kind = adaptation_set.get("contentType") or mime.split("/")[0] or None
    return kind, (adaptation_set.get("lang") or "").split("-")[0].lower()


LONGEST_SEGMENT = 30.0
"""Seconds. boltcutter would keep each encrypted segment in memory to decrypt it, up to a whole file per period."""

SPAN_MEDIA = (b"styp", b"moof", b"emsg", b"prft")
"""The top-level boxes that start the media of a decrypted span; the boxes before the first of them are its head."""


@dataclass
class PeriodSpan:
    """A run of next periods of a track whose init segments encrypt alike: the segments from `start` on, up to the next span.

    `shape` is the encryption of the init (`protection_boxes`), or the ContentProtection of a period without an init.
    `init`, `kid` and `drm` decrypt the span; `drms` is the DRM of the track while the span licenses and decrypts.
    """

    period: str
    start: int
    shape: Any
    protections: list[Element]
    init: bytes | None
    kid: UUID | None
    drm: DRM_T | None = None
    drms: list[DRM_T] = dataclasses.field(default_factory=list)


def shifted_tfdt(value: int, shift: int, width: int, where: object) -> bytes:
    """A tfdt baseMediaDecodeTime moved by `shift`, in its field width."""
    value += shift
    if not 0 <= value < 1 << (width * 8):
        raise ValueError(f"Shifted tfdt {value} does not fit its {width * 8}-bit field: {where}")
    return value.to_bytes(width, "big")


def first_moof(path: Path) -> tuple[int | None, int | None]:
    """The track_ID and the decode time of the first moof of a file; None for each it lacks."""
    moof = read_top_level_box(path, b"moof")
    if moof is None:
        return None, None
    fields = tfdt_fields(moof)
    return read_track_id(moof), fields[0][2] if fields else None


def retime(moof: bytes, track_id: int | None, shift: int, where: object) -> bytes:
    """A moof with the track_ID of each tfhd set to `track_id` and each tfdt moved by `shift`."""
    out = bytearray(moof)
    if track_id is not None:
        for kind, body, _ in walk(moof):
            if kind == b"tfhd":
                struct.pack_into(">I", out, body + 4, track_id)
    for at, width, value in tfdt_fields(moof) if shift else ():
        out[at : at + width] = shifted_tfdt(value, shift, width, where)
    return bytes(out)


def checked_boxes(path: Path) -> list[tuple[bytes, int, int]]:
    """The top-level boxes of a decrypted span file; ValueError when they do not reach its end."""
    boxes = list(iter_top_level_boxes(path))
    end = boxes[-1][1] + boxes[-1][2] if boxes else 0
    if end != path.stat().st_size:
        raise ValueError(f"Cannot read the boxes of {path.name} past byte {end}")
    return boxes


def adopt_head(path: Path) -> None:
    """Make a decrypted first span the start of the output: its sidx becomes a free box and a last mfra goes."""
    boxes = checked_boxes(path)
    with open(path, "r+b") as f:
        for kind, offset, _ in boxes:
            if kind == b"sidx":
                f.seek(offset + 4)
                f.write(b"free")
        if boxes and boxes[-1][0] == b"mfra":
            f.truncate(boxes[-1][1])


def append_span(dst: BinaryIO, path: Path, track_id: int | None, shift: int) -> None:
    """Append the media of a later decrypted span file, without its head, sidx and mfra.

    Each moof takes `track_id` and moves by `shift`, as a decrypter can renumber the track and move the timeline of its
    output.
    """
    media = False
    with open(path, "rb") as src:
        for kind, offset, size in checked_boxes(path):
            media = media or kind in SPAN_MEDIA
            if not media or kind in (b"sidx", b"mfra"):
                continue
            src.seek(offset)
            if kind == b"moof" and (track_id is not None or shift):
                dst.write(retime(src.read(size), track_id, shift, path.name))
                continue
            while size:
                chunk = src.read(min(size, 1024 * 1024))
                if not chunk:
                    break
                dst.write(chunk)
                size -= len(chunk)


def merge_spans(
    track: AnyTrack,
    ctx: DownloadContext,
    spans: list[PeriodSpan],
    store: SegmentStore,
    append: Callable[[BinaryIO, Path], None],
    trim: Callable[[Path, int | None], None],
) -> None:
    """Merge the segments of each content key span with its init, decrypt and check it on its own, and join the spans.

    The first span becomes the output. A span is trimmed and decrypted once the first segment of the next span is
    merged, as `append` places that segment in time. Each segment file goes once its span is in the output.
    """
    store.merging()
    files = sorted((index, path) for path in ctx.save_dir.iterdir() if (index := segment_index(path)) is not None)
    if not files:
        raise FileNotFoundError(f"No segment files found in output directory: {ctx.save_dir}")
    starts = [span.start for span in spans]
    groups: list[list[Path]] = [[] for _ in spans]
    for index, path in files:
        groups[bisect_right(starts, index) - 1].append(path)
    parts = [ctx.save_path.with_name(f"{ctx.save_path.name}.span{n}") for n in range(len(spans))]
    ctx.progress(downloaded="Merging", completed=0, total=len(files))
    head: tuple[int | None, int] = (None, 0)

    def finish(n: int, after: int | None) -> None:
        """Trim, decrypt and check span `n`, then join it to the output with the track_ID and timeline of the first."""
        nonlocal head
        span = spans[n]
        check_boxes(track, ctx, parts[n], span.drm)
        trim(parts[n], after)
        start = first_moof(parts[n])[1]
        if span.drm:
            decrypt_track(span.drm, parts[n], ctx.span_licence(track, span.drms), span.kid, track=track)
            check_decrypted(track, parts[n], span.drm)
            events.emit(events.Types.TRACK_DECRYPTED, track=track, drm=span.drm, segment=parts[n])
        track_id, decrypted = first_moof(parts[n])
        moved = (decrypted or 0) - (start or 0)
        if n == 0:
            head = track_id, moved
            adopt_head(parts[0])
            parts[0].replace(ctx.save_path)
        else:
            with open(ctx.save_path, "ab") as out:
                append_span(out, parts[n], None if track_id == head[0] else head[0], head[1] - moved)
            parts[n].unlink()
        for path in groups[n]:
            with suppress(OSError):
                path.unlink()

    try:
        pending = False
        for n, span in enumerate(spans):
            with open(parts[n], "wb") as f:
                f.write(span.init or b"")
                for path in groups[n]:
                    append(f, path)
                    ctx.progress(advance=1)
                    if pending:
                        f.flush()
                        finish(n - 1, first_moof(parts[n])[1])
                        pending = False
            if pending:
                finish(n - 1, None)
            pending = True
        finish(len(spans) - 1, None)
    finally:
        for part in parts:
            part.unlink(missing_ok=True)
    track.drm = None


class DASH:
    def __init__(self, manifest: Element, url: str) -> None:
        if manifest is None:
            raise ValueError("DASH manifest must be provided.")
        if manifest.tag != "MPD":
            raise TypeError(f"Expected 'MPD' document, but received a '{manifest.tag}' document instead.")

        if not url:
            raise requests.URLRequired("DASH manifest URL must be provided for relative path computations.")
        if not isinstance(url, str):
            raise TypeError(f"Expected url to be a {str}, not {url!r}")

        self.manifest = manifest
        self.url = url

    @classmethod
    def from_url(cls, url: str, session: Session | WreqSession | None = None, **args: Any) -> DASH:
        """Fetch and parse an MPD. The XML declaration gives the encoding, then the HTTP charset."""
        if not url:
            raise requests.URLRequired("DASH manifest URL must be provided for relative path computations.")
        if not isinstance(url, str):
            raise TypeError(f"Expected url to be a {str}, not {url!r}")

        if not session:
            session = run_proxy.fallback_session()
        elif not isinstance(session, (Session, WreqSession)):
            raise TypeError(f"Expected session to be a {Session} or {WreqSession}, not {session!r}")

        res = session.get(url, **args)
        if res.url != url:
            url = res.url

        if not res.ok:
            raise requests.ConnectionError("Failed to request the MPD document.", response=res)  # type: ignore[arg-type]

        log_event(
            "manifest_dash_fetch",
            level="DEBUG",
            message=f"Fetched DASH manifest ({len(res.content)} bytes)",
            context={"url": safe_display_url(url), "size": len(res.content)},
        )

        try:
            return cls(load_xml(res.content), url)
        except XMLSyntaxError:
            # no declaration and not UTF-8: only the HTTP charset can name the encoding
            return cls.from_text(res.text, url)

    @classmethod
    def from_text(cls, text: str, url: str) -> DASH:
        if not text:
            raise ValueError("DASH manifest Text must be provided.")
        if not isinstance(text, str):
            raise TypeError(f"Expected text to be a {str}, not {text!r}")

        if not url:
            raise requests.URLRequired("DASH manifest URL must be provided for relative path computations.")
        if not isinstance(url, str):
            raise TypeError(f"Expected url to be a {str}, not {url!r}")

        manifest = load_xml(text)

        return cls(manifest, url)

    def to_tracks(self, language: str | Language | None = None, period_filter: Callable | None = None) -> Tracks:
        """
        Convert an MPEG-DASH document to Video, Audio and Subtitle Track objects.

        Parameters:
            language: The Title's Original Recorded Language. unshackle also uses it as a
                fallback track language value when the manifest gives no language information.
            period_filter: Filter out period's within the manifest. A filtered period without an
                id, or with the id of a kept period, gets its own, so filtered_period_ids names
                every filtered period and no kept one.

        Only the first main-content period becomes tracks. Later periods do not add tracks of their
        own, but download_track stitches the segments of every content period into each returned
        track.

        All Track URLs will be a list of segment URLs.
        """
        tracks = Tracks()
        skipped = 0
        codec_types: dict[str, type[Video] | type[Audio] | type[Subtitle]] = {
            "video": Video,
            "audio": Audio,
            "text": Subtitle,
        }

        filtered_period_ids: list[str] = []

        periods = self.manifest.findall("Period")
        filtered = {
            p for p in periods if (callable(period_filter) and period_filter(p)) or not DASH.is_content_period(p, [])
        }
        kept_ids = {p.get("id") for p in periods if p not in filtered}
        for index, period in enumerate(periods):
            if period in filtered:
                if not period.get("id") or period.get("id") in kept_ids:
                    period.set("id", f"unshackle-period-{index}")
                filtered_period_ids.append(period.get("id"))

        for period in periods:
            if period in filtered:
                continue

            for adaptation_set in period.findall("AdaptationSet"):
                if self.is_trick_mode(adaptation_set):
                    # we don't want trick mode streams (they are only used for fast-forward/rewind)
                    continue

                for rep in adaptation_set.findall("Representation"):
                    get = partial(self.get_attr, adaptation_set=adaptation_set, representation=rep)
                    findall = partial(self.find_elements, adaptation_set=adaptation_set, representation=rep, both=True)
                    segment_base = rep.find("SegmentBase")

                    codecs = get("codecs")
                    content_type = get("contentType")
                    mime_type = get("mimeType")

                    if not content_type and mime_type:
                        content_type = mime_type.split("/")[0]
                    if not content_type and not mime_type:
                        raise ValueError("Unable to determine the format of a Representation, cannot continue...")

                    if content_type == "application" and mime_type and "/mp4" not in mime_type:
                        content_type = "text"

                    try:
                        if mime_type == "application/mp4" or content_type == "application":
                            # likely mp4-boxed subtitles
                            real_codec = Subtitle.Codec.from_mime(codecs or "")
                            content_type = "text"
                            mime_type = f"application/mp4; codecs='{real_codec.value.lower()}'"

                        if content_type == "text" and mime_type and "/mp4" not in mime_type:
                            # mimeType likely specifies the subtitle codec better than `codecs`
                            codecs = mime_type.split("/")[1]

                        codec_type = codec_types.get(content_type or "")
                        track_codec: Any = (
                            codec_type.Codec.from_codecs(codecs or ("vtt" if codec_type is Subtitle else ""))
                            if codec_type
                            else None
                        )
                    except ValueError:
                        logging.getLogger("DASH").warning(
                            f"Skipped DASH Representation '{rep.get('id')}': unsupported codec '{codecs or ''}'"
                        )
                        skipped += 1
                        continue

                    video_args: dict[str, Any] = {}
                    track_type: type[Video] | type[Audio] | type[Subtitle]
                    track_args: dict[str, Any]
                    if content_type == "video":
                        track_type = Video
                        track_fps = get("frameRate")
                        if not track_fps and segment_base is not None:
                            track_fps = segment_base.get("timescale")

                        scan_type = None
                        scan_type_str = get("scanType")
                        if scan_type_str and scan_type_str.lower() == "interlaced":
                            scan_type = Video.ScanType.INTERLACED

                        track_args = dict(
                            range_=self.get_video_range(
                                codecs or "", findall("SupplementalProperty"), findall("EssentialProperty")
                            ),
                            bitrate=get("bandwidth") or None,
                            width=get("width") or 0,
                            height=get("height") or 0,
                            fps=track_fps or None,
                            scan_type=scan_type,
                        )
                        video_args["dv_compatible_bitstream"] = Video.is_dv_composite(
                            track_codec, codecs, get("supplementalCodecs")
                        )
                        video_args["stereo"] = Video.is_stereo(codecs, get("supplementalCodecs"))
                    elif content_type == "audio":
                        track_type = Audio
                        track_args = dict(
                            bitrate=get("bandwidth") or None,
                            channels=self.get_audio_channels(adaptation_set, rep),
                            joc=self.get_ddp_complexity_index(adaptation_set, rep),
                            descriptive=self.is_descriptive(adaptation_set),
                            sample_rate=self.get_sample_rate(get("audioSamplingRate")),
                        )
                    elif content_type == "text":
                        track_type = Subtitle
                        track_args = dict(
                            cc=self.is_closed_caption(adaptation_set),
                            sdh=self.is_sdh(adaptation_set),
                            forced=self.is_forced(adaptation_set),
                        )
                    elif content_type == "image":
                        # we don't want what's likely thumbnails for the seekbar
                        continue
                    else:
                        raise ValueError(f"Unknown Track Type '{content_type}'")

                    track_lang = self.get_language(adaptation_set, rep, fallback=language)
                    if not track_lang:
                        raise missing_language("a DASH Representation", language)

                    # for some reason it's incredibly common for services to not provide
                    # a good and actually unique track ID, sometimes because of the lang
                    # dialect not being represented in the id, or the bitrate, or such.
                    # this combines all of them as one and hashes it to keep it small(ish).
                    track_id = hex(
                        crc32(
                            "{codec}-{lang}-{bitrate}-{base_url}-{ids}-{track_args}".format(
                                codec=codecs,
                                lang=track_lang,
                                bitrate=get("bitrate"),
                                base_url=(rep.findtext("BaseURL") or "").split("?")[0],
                                ids=[get("audioTrackId"), get("id"), period.get("id")],
                                track_args=track_args,
                            ).encode()
                        )
                    )[2:]

                    tracks.add(
                        track_type(
                            id_=track_id,
                            url=self.url,
                            codec=track_codec,
                            language=track_lang,
                            is_original_lang=bool(language and is_close_match(track_lang, [language])),
                            descriptor=Video.Descriptor.DASH,
                            data={
                                "dash": {
                                    "manifest": self.manifest,
                                    "period": period,
                                    "adaptation_set": adaptation_set,
                                    "representation": rep,
                                    "representation_id": rep.get("id"),
                                    "filtered_period_ids": filtered_period_ids,
                                }
                            },
                            **track_args,
                            **video_args,
                        )
                    )

            break

        if skipped and not tracks:
            raise ValueError(f"No DASH Representation has a supported codec: {skipped} skipped")

        tracks.manifest_url = self.url

        log_event(
            "manifest_dash_parse",
            level="INFO",
            message=(
                f"Parsed DASH manifest: {len(tracks.videos)} video, "
                f"{len(tracks.audio)} audio, {len(tracks.subtitles)} subtitle track(s)"
            ),
            context={
                "videos": len(tracks.videos),
                "audio": len(tracks.audio),
                "subtitles": len(tracks.subtitles),
                "ranges": sorted({str(v.range) for v in tracks.videos}),
                "vcodecs": sorted({str(v.codec) for v in tracks.videos}),
            },
        )
        return tracks

    @staticmethod
    def download_track(track: AnyTrack, ctx: DownloadContext) -> None:
        session = ctx.ensure_session()
        save_path = ctx.save_path
        save_dir = ctx.save_dir
        progress = ctx.progress
        cdm = ctx.cdm

        if ctx.proxy:
            session.proxies.update({"all": ctx.proxy})

        log = logging.getLogger("DASH")
        assert isinstance(track.url, str)

        manifest: ElementTree = track.data["dash"]["manifest"]
        adaptation_set: Element = track.data["dash"]["adaptation_set"]
        representation: Element = track.data["dash"]["representation"]
        rep_id: str | None = track.data["dash"].get("representation_id") or representation.get("id")
        filtered_period_ids = set(track.data["dash"].get("filtered_period_ids", []))

        existing_drm = track.drm
        pre_existing_keys: dict[UUID, str] = {}
        for drm_obj in existing_drm or []:
            if hasattr(drm_obj, "content_keys") and drm_obj.content_keys:
                pre_existing_keys.update(drm_obj.content_keys)

        def resolve_drm(protections: list[Element], init_data: bytes | None) -> DRM_T | None:
            """Set track.drm from the DRM the service set, `protections` and the init; the DRM that licenses with the CDM."""
            # Preserve existing DRM if it was set by the service, especially when service set Widevine
            # but manifest only contains PlayReady protection (common scenario for some services)
            manifest_drm = DASH.get_drm(protections)

            # Only override existing DRM if:
            # 1. No existing DRM was set, OR
            # 2. Existing DRM contains same type as manifest DRM, OR
            # 3. Existing DRM is not Widevine and the manifest has DRM to replace it with
            should_override_drm = (
                not existing_drm
                or (
                    existing_drm
                    and manifest_drm
                    and any(
                        isinstance(existing, type(manifest)) for existing in existing_drm for manifest in manifest_drm
                    )
                )
                or (existing_drm and manifest_drm and not any(isinstance(drm, Widevine) for drm in existing_drm))
            )

            if should_override_drm:
                track.drm = manifest_drm
            else:
                assert existing_drm is not None
                track.drm = existing_drm
                if DOWNLOAD_ALL_DRM.is_set():
                    track.drm = [
                        *existing_drm,
                        *(d for d in manifest_drm if not any(type(d) is type(e) for e in existing_drm)),
                    ]

            wanted = DRM_PREFERENCE_TYPES.get(track.drm_preference or "")
            if track.drm and wanted and not DOWNLOAD_ALL_DRM.is_set():
                preferred = [drm_obj for drm_obj in track.drm if isinstance(drm_obj, wanted)]
                if preferred:
                    track.drm = preferred
                else:
                    log.warning(
                        f"Track wants {track.drm_preference} DRM but this manifest does not offer it, "
                        "using the manifest's DRM instead"
                    )

            if pre_existing_keys and track.drm:
                for drm_obj in track.drm:
                    if hasattr(drm_obj, "content_keys"):
                        for kid, key in pre_existing_keys.items():
                            if kid not in drm_obj.content_keys:
                                drm_obj.content_keys[kid] = key

            if not track.drm and init_data and isinstance(track, (Video, Audio)) and not binaries.FFProbe:
                log.warning("FFprobe was not found, so the init segment was not probed for a PSSH.")
            elif DOWNLOAD_ALL_DRM.is_set() and init_data and binaries.FFProbe and isinstance(track, (Video, Audio)):
                track.add_init_drm(init_data, cdm)
            elif not track.drm and init_data and isinstance(track, (Video, Audio)):
                pssh_init = init_data
                track.drm_from_pssh(cdm, lambda system: system.from_init_data(pssh_init), log)
            if not track.drm and (clearkey := DASH.get_common_clearkey(protections)):
                track.drm = [clearkey]
            return track.get_drm_for_cdm(cdm)

        protections = representation.findall("ContentProtection") + adaptation_set.findall("ContentProtection")
        all_periods = manifest.findall("Period")
        segments: list[tuple[str, str | None]] = []
        seen_segments: set[tuple[str, str | None]] = set()
        segment_durations: list[int] = []
        segment_timescale: float = 0
        init_data: bytes | None = None
        track_kid: UUID | None = None
        period_starts: dict[int, tuple[float, float, float]] = {}
        timed = True
        splits = isinstance(track, (Video, Audio))
        spans: list[PeriodSpan] = []
        period_inits: dict[Any, tuple[bytes | None, UUID | None, Any]] = {}
        manifest_kids: tuple[UUID, ...] = ()
        long_segments = False

        content_periods = [p for p in all_periods if DASH.is_content_period(p, filtered_period_ids)]
        period_count = len(content_periods)
        durations = dict(zip(map(id, all_periods), DASH.period_durations(manifest), strict=True))
        starts = dict(zip(map(id, all_periods), DASH.period_starts(manifest), strict=True))
        windows: list[tuple[float | None, float | None, float | None, float]] = []
        content_timing: list[tuple[float | None, float | None]] = []
        elapsed: float | None = 0.0
        for content_period in content_periods:
            duration = durations[id(content_period)]
            content_timing.append((elapsed, duration))
            elapsed = elapsed + duration if elapsed is not None and duration is not None else None

        if period_count > 1:
            log.debug(f"Multi-period manifest detected with {period_count} content periods")

        stored_period: Element | None = track.data["dash"].get("period")

        for period_idx, content_period in enumerate(content_periods):
            if content_period is stored_period:
                matched_as, matched_rep = adaptation_set, representation
            else:
                matched_as, matched_rep = DASH.resolve_representation(content_period, rep_id, adaptation_set) or (
                    None,
                    None,
                )

            if matched_rep is None or matched_as is None:
                period_id = content_period.get("id", period_idx)
                log.debug(f"Representation '{rep_id}' not found in period '{period_id}', skipping")
                continue

            period_protections = matched_rep.findall("ContentProtection") + matched_as.findall("ContentProtection")
            named = DASH.protection_key(period_protections)
            own = tuple(kid for kid in named if isinstance(kid, UUID) and kid not in PLACEHOLDER_KIDS)
            if not own:
                with suppress(Exception):
                    own = tuple(sorted({kid for drm in DASH.get_drm(period_protections) for kid in real_kids(drm)}))
            manifest_kids = own or (() if period_protections else manifest_kids)
            # shortcut: a later period whose ContentProtection and KIDs are those of an earlier one takes its init
            # encryption unread, unless its init picks one of several KIDs; read its init too if a scheme or IV size
            # change under one KID ever shows up
            known = period_inits.get((named, own)) if period_idx and len(own) < 2 else None
            if known and not named and (known[2] or existing_drm):
                known = None  # no ContentProtection vouches only for a clear init of a track with no DRM
            p_init, p_segments, p_timescale, p_durations, p_kid = DASH.get_period_segments(
                period=content_period,
                adaptation_set=matched_as,
                representation=matched_rep,
                manifest=manifest,
                track=track,
                track_url=track.url,
                session=session,
                probe_kid=period_idx == 0 or (splits and bool(spans) and known is None),
                window=config.sample,
                duration=content_timing[period_idx][1],
            )

            if period_idx == 0:
                init_data = p_init
                track_kid = p_kid
                segment_timescale = p_timescale
            if known is None:
                kid = p_kid if p_kid not in PLACEHOLDER_KIDS else None
                pssh_kid = init_pssh_kid(p_init) if not kid and len(manifest_kids) > 1 and p_init else None
                if pssh_kid in manifest_kids:
                    manifest_kids = (pssh_kid,)
                single = manifest_kids[0] if len(manifest_kids) == 1 else None
                known = (p_init, kid or single, DASH.span_shape(p_init, named, manifest_kids))
                period_inits.setdefault((named, own), known)

            # the mean length: p_durations holds start times for a SegmentTimeline
            long_segments |= 0 < len(p_segments) * LONGEST_SEGMENT < (content_timing[period_idx][1] or 0)
            pto = DASH.presentation_time_offset(matched_as, matched_rep)
            if p_segments:
                windows.append((*content_timing[period_idx], starts[id(content_period)], pto))
            first_segment = len(segments)
            for seg in p_segments:
                if seg not in seen_segments:
                    seen_segments.add(seg)
                    segments.append(seg)
            if len(segments) > first_segment:
                out_start, duration = content_timing[period_idx]
                if out_start is None or duration is None:
                    timed = False
                else:
                    period_starts[first_segment] = (out_start, duration, pto)
                last = spans[-1] if spans else None
                if splits and last and last.shape and known[2][:-1] == last.shape and isinstance(known[2][-1], tuple):
                    last.shape, last.kid = (
                        known[2],
                        last.kid or known[1],
                    )  # the first manifest KIDs of a placeholder span
                elif splits and (not last or last.shape != known[2]):
                    period_id = str(content_period.get("id", period_idx))
                    spans.append(PeriodSpan(period_id, first_segment, known[2], period_protections, *known[:2]))
            segment_durations.extend(p_durations)
            if config.sample and segments:
                break

        # raise, never sys.exit: this runs in a download thread, where SystemExit escapes the failure handler
        if not segments:
            log.debug(track.url)
            raise click.ClickException("Could not find a way to get segments from this MPD manifest.")

        if config.sample and not segment_durations and not isinstance(track, Subtitle):
            raise click.ClickException("--sample cannot cut this track: the server sent no segment index for it.")

        track.data["dash"]["timescale"] = int(segment_timescale)
        track.data["dash"]["segment_durations"] = segment_durations

        multi = len(spans) > 1
        if multi:
            DASH.license_spans(track, ctx, spans, resolve_drm, segments, session)
            drm: DRM_T | None = None
            unlicensable = False
        else:
            drm = resolve_drm(protections, init_data)
            unlicensable = not drm
            if unlicensable and init_data and has_encrypted_entry(init_data):
                raise DASH.unsupported_systems(protections)
            license_drm(track, drm, ctx, track_kid, probe=lambda: track.get_key_id(url=segments[0][0], session=session))

        if DOWNLOAD_LICENCE_ONLY.is_set():
            progress(downloaded="[yellow]SKIPPED")
            return

        grouped = None
        if init_data and drm and splits and not multi and not config.sample:
            grouped = DASH.index_groups(track, ctx, session, drm, init_data, segments)
        if grouped:
            init_data, segment_timescale, groups = grouped
            segments = [(segments[0][0], f"{first_byte}-{last_byte}") for _, first_byte, last_byte in groups]
            segment_durations = [after - start for (start, _, _), (after, _, _) in pairwise(groups)]
            log.debug(f"Merging and decrypting the indexed file {save_path.name} in {len(groups)} ranges")
            # a host can cut each range, where the parts of the collapse resume and get smaller
            ctx = dataclasses.replace(ctx, again=True)

        progress(total=len(segments))

        # A parent resource that is itself a valid MP4 downloads in one pass to save_path,
        # replacing the per-segment files, init write and merge pass.
        collapse_span = (
            DASH.collapsible_single_url(isinstance(track, Subtitle), segments, len(init_data))
            if init_data is not None and not config.sample and not multi and not grouped
            else None
        )
        if collapse_span and init_data:
            if not DASH.single_url_prefix_matches(session, segments[0][0], collapse_span, init_data):
                collapse_span = None
        collapse_single_url = collapse_span is not None

        # subtitle segments are tiny, the post-download merge costs nothing there
        use_rolling_merge = (
            not collapse_single_url and config.merge_segments and not isinstance(track, Subtitle) and not multi
        )

        is_text_subtitle = (
            not drm and isinstance(track, Subtitle) and track.codec not in (Subtitle.Codec.fVTT, Subtitle.Codec.fTTML)
        )
        known_timing = timed and len(period_starts) > 1
        rebase_vtt = known_timing and is_text_subtitle and track.codec == Subtitle.Codec.WebVTT
        shared_vtt = (
            is_text_subtitle
            and track.codec == Subtitle.Codec.WebVTT
            and not config.sample
            and len(segments) == 1
            and DASH.merge_segment_templates(adaptation_set, representation) is None
            and any(
                (found := DASH.resolve_representation(period, rep_id, adaptation_set))
                and DASH.get_period_segments(period, *found, manifest, track, track.url, session, probe_kid=False)[1]
                == segments
                for period in all_periods
                if not DASH.is_content_period(period, filtered_period_ids)
            )
        )
        vtt_windows = shared_file_windows(windows) if shared_vtt else None

        def rebase_periods(segment_files: list[Path]) -> None:
            firsts = sorted(period_starts)
            groups: list[list[Path]] = [[] for _ in firsts]
            for segment_file in segment_files:
                groups[bisect_right(firsts, int(segment_file.stem)) - 1].append(segment_file)
            last_start, last_duration, _ = period_starts[firsts[-1]]
            bounds = [*(period_starts[i][0] for i in firsts), last_start + last_duration]
            rebase_webvtt_files(groups, [round(t * 1000) for t in bounds])

        prepare = (
            rebase_periods if rebase_vtt else partial(cut_webvtt_files, windows=vtt_windows) if vtt_windows else None
        )

        rebase: PeriodRebase | None = None
        timescale = mdhd_timescale(init_data) if known_timing and init_data and not is_text_subtitle else None
        if timescale:
            rebase = PeriodRebase(period_starts, timescale)
        append = rebase.append if rebase else partial(append_segment, is_text_subtitle=is_text_subtitle)

        def trim(path: Path, after: int | None = None, kids: CipherKids | None = None) -> None:
            """Drop the audio samples that overlap the next period in `path`, which the fragment at `after` follows."""
            if not (rebase and rebase.joins and isinstance(track, Audio)):
                return
            try:
                if dropped := trim_overlaps(path, rebase.joins, after, kids):
                    log.debug(f"Dropped {dropped} audio samples that overlap the next period: {path.name}")
            except Exception as e:
                log.warning(f"Could not trim the audio overlaps of {path.name}: {e}")

        merges = (
            use_rolling_merge
            and not isinstance(drm, CustomDRM)
            and not (rebase and drm and long_segments)
            and engine_merges(track)
        )
        use_segment_decrypt = (
            not collapse_single_url and bool(init_data) and can_use(drm, config.decryption, init_data, merges)
        )
        urls: list[dict[str, Any]]
        if collapse_single_url:
            # must carry no Range header, or the downloader would skip its ranged-parallel path
            urls, output_dir, filename = [{"url": segments[0][0]}], save_path.parent, save_path.name
        else:
            urls = [
                {"url": url, "headers": {"Range": f"bytes={bytes_range}"} if bytes_range else {}}
                for url, bytes_range in segments
            ]
            output_dir, filename = save_dir, f"{{i:0{len(str(len(segments)))}}}.mp4"
            for span in spans if multi else ():
                span.init = span.init and signal_dv(track, span.init, urls[span.start], session)
            if not multi:
                init_data = init_data and signal_dv(track, init_data, urls[0], session)

        first = staging(save_dir)
        if use_segment_decrypt:
            seconds = [duration / segment_timescale for duration in segment_durations] if segment_timescale else []
            prove_first(track, ctx, session, drm, init_data, urls, filename, first, seconds, track_kid)

        engine = Engine(init_data, retime=rebase.retime if rebase else None) if merges else None
        decrypter: SegmentPool | None = None
        if engine and use_segment_decrypt and str(config.decryption).lower() == "boltcutter":
            engine.drm = drm
        elif use_segment_decrypt and init_data:
            decrypter = make_decrypter(drm, init_data, save_dir.parent, ctx.max_workers)
            engine = None

        kids = engine.kids if engine and engine.drm else (decrypter.kids if decrypter else None)
        store = SegmentStore(track, save_dir, save_path)
        if not collapse_single_url:
            store.open(
                track.url,
                segments,
                [f"{span.start}:{crc32(repr(span.shape).encode()):08x}" for span in spans] if multi else (),
                mode=DownloadMode(
                    segment_keys=decrypter.track_keys if decrypter else engine.keys if engine else (),
                    kids=kids,
                    rolling_merge=use_rolling_merge,
                    stateful_merge=rebase is not None,
                    merge_rewrites=prepare is not None,
                ),
            )
            adopt_first(first, output_dir, store)
        else:
            # the downloader takes a file at save_path as finished, also the merge output that a failed run kept
            store.complete()
            store.cut_back()

        log_event(
            "manifest_dash_download_start",
            level="DEBUG",
            message="Starting DASH manifest download",
            context={
                "track_id": getattr(track, "id", None),
                "track_type": track.__class__.__name__,
                "total_segments": len(segments),
                "has_drm": bool(track.drm),
                "drm_types": [drm.__class__.__name__ for drm in (track.drm or [])],
                "save_path": str(save_path),
                "has_init_data": bool(init_data),
                "key_spans": len(spans),
            },
        )

        merger, init_data = fetch_segments(
            track,
            ctx,
            session,
            "DASH",
            urls,
            output_dir,
            filename,
            store,
            rolling=use_rolling_merge,
            init=init_data,
            append=append,
            decrypter=decrypter,
            engine=engine,
        )

        if multi:
            merge_spans(track, ctx, spans, store, append, trim)
            complete_track(track, ctx, None, store)
            return

        if collapse_span:
            size, expected = save_path.stat().st_size, collapse_span[1] + 1
            # the end of a SegmentBase file is the size that the server gave, that of a SegmentList is a manifest claim
            listed = DASH.find_segment_element("SegmentList", adaptation_set, representation) is not None
            least = int(str(segments[-1][1]).partition("-")[0]) + 1 if listed else expected
            if size < least:
                store.discard()
                raise coded(
                    click.ClickException(f"{save_path.name} is cut short: {size} of {expected} bytes"),
                    APIErrorCode.DOWNLOAD_ERROR,
                )
            if size > expected:
                os.truncate(save_path, expected)
        elif merger:
            store.merging()
            check_merged(merger, len(segments), track, "DASH", store)
        else:
            merge_downloaded(track, ctx, "DASH", store, init_data, append, prepare)

        check_boxes(track, ctx, save_path, None if decrypter else drm)

        trim(save_path, kids=kids)

        if unlicensable and not init_data and has_encrypted_sample_entry(save_path):
            store.discard()
            raise DASH.unsupported_systems(protections)

        complete_track(track, ctx, drm, store, decrypt=not decrypter and not (merger and merger.decrypted), kids=kids)

    @staticmethod
    def license_spans(
        track: AnyTrack,
        ctx: DownloadContext,
        spans: list[PeriodSpan],
        resolve_drm: Callable[[list[Element], bytes | None], DRM_T | None],
        segments: list[tuple[str, str | None]],
        session: Any,
    ) -> None:
        """Give each content key span its DRM and license each init encryption once, before the first media segment.

        Spans with the same init encryption share one DRM. A span stops the track with one line that names its period
        when it is encrypted and no DRM can license it, when it has no init segment to decrypt with, when its DRM is a
        plugin, when its init names the zero KID and the manifest names no one KID for it, or when its licence has no
        content key for its KID. A clear span gets no DRM.
        """
        resolved: dict[Any, tuple[DRM_T | None, list[DRM_T]]] = {}
        for span in spans:
            if span.shape not in resolved:
                drm = resolve_drm(span.protections, span.init) if span.shape else None
                resolved[span.shape] = drm, list(track.drm or []) if drm else []
            span.drm, span.drms = resolved[span.shape]
            where = f"period {span.period} of track {track.id}"
            if span.drm is None and span.init and has_encrypted_entry(span.init):
                raise coded(
                    click.ClickException(f"No DRM system that unshackle can license encrypts {where}"),
                    APIErrorCode.DRM_ERROR,
                )
            if span.drm is not None and not span.init:
                raise coded(click.ClickException(f"No init segment to decrypt {where}"), APIErrorCode.DRM_ERROR)
            if isinstance(span.drm, CustomDRM):
                raise coded(
                    click.ClickException(f"The {span.drm.label} DRM cannot decrypt a key change at {where}"),
                    APIErrorCode.DRM_ERROR,
                )
            if (
                span.drm is not None
                and not span.kid
                and not DOWNLOAD_LICENCE_ONLY.is_set()
                and DASH.placeholder_tenc(span.shape)
            ):
                raise coded(
                    click.ClickException(f"The manifest names no KID for the zero KID of {where}"),
                    APIErrorCode.DRM_ERROR,
                )
        licensed: set[int] = set()
        for span in spans:
            if span.drm is None:
                continue
            keys = getattr(span.drm, "content_keys", None)
            if id(span.drm) not in licensed or (span.kid and keys is not None and span.kid not in keys):
                licensed.add(id(span.drm))
                probe = partial(track.get_key_id, url=segments[span.start][0], session=session)
                license_drm(track, span.drm, ctx, span.kid, probe=probe, span_drms=span.drms)
                keys = getattr(span.drm, "content_keys", None)
            if not span.kid or keys is None or DOWNLOAD_LICENCE_ONLY.is_set():
                continue
            where = f"period {span.period} of track {track.id}"
            if span.kid not in keys:
                raise coded(
                    click.ClickException(f"No content key for KID {span.kid.hex} of {where}"), APIErrorCode.DRM_ERROR
                )
            own = zero_kid_key({span.kid: keys[span.kid]}, ())
            if (
                DASH.placeholder_tenc(protection_boxes(span.init or b""))
                and zero_kid_key(keys, own_kids(span.drm)) != own
            ):
                raise coded(
                    click.ClickException(f"No content key of its own for the zero KID of {where}"),
                    APIErrorCode.DRM_ERROR,
                )
        track.drm = list({id(drm): drm for span in spans for drm in span.drms}.values()) or None

    @staticmethod
    def unsupported_systems(protections: list[Element]) -> NotImplementedError:
        """The error for an encrypted track with no DRM system that unshackle can license."""
        systems = ", ".join(dict.fromkeys(filter(None, (p.get("schemeIdUri") for p in protections))))
        return coded(
            NotImplementedError(f"None of the key systems are supported: {systems or 'no ContentProtection'}"),
            APIErrorCode.DRM_ERROR,
        )

    @staticmethod
    def find_segment_element(name: str, adaptation_set: Element, representation: Element) -> Element | None:
        """Find a segment description element on the representation, or else on its adaptation set."""
        element = representation.find(name)
        return element if element is not None else adaptation_set.find(name)

    @staticmethod
    def has_segment_timing(track: Track) -> bool:
        """Return False when the manifest gives the track as one file with no index, so a sample cannot cut it."""
        dash = track.data.get("dash") or {}
        representation, adaptation_set = dash.get("representation"), dash.get("adaptation_set")
        if representation is None or adaptation_set is None:
            return True
        segment_base = DASH.find_segment_element("SegmentBase", adaptation_set, representation)
        return (
            DASH.merge_segment_templates(adaptation_set, representation) is not None
            or DASH.find_segment_element("SegmentList", adaptation_set, representation) is not None
            or (segment_base is not None and bool(segment_base.get("indexRange")))
        )

    @staticmethod
    def collapsible_single_url(
        is_subtitle: bool,
        segments: list[tuple[str, str | None]],
        init_len: int,
    ) -> tuple[int, int] | None:
        """
        Get the first and last byte of the segments when every segment is a byte range of one
        parent resource that follows an init of init_len bytes, so unshackle can download the
        whole resource in one pass.

        Returns None for subtitle tracks, mixed URLs, malformed ranges, and anything but one
        gapless run in document order. A gap between segments would pull bytes the segmented
        merge path excludes (a period the manifest filters out) into the collapsed file, so it
        fails closed. A gap before the first segment passes here, and single_url_prefix_matches
        must then prove that it is the index.
        """
        if is_subtitle or not segments:
            return None

        first_url = segments[0][0]
        ranges: list[tuple[int, int]] = []
        for url, bytes_range in segments:
            if url != first_url or not bytes_range:
                return None
            parts = bytes_range.split("-")
            if len(parts) != 2 or not parts[0] or not parts[1]:
                return None
            try:
                start, end = int(parts[0]), int(parts[1])
            except ValueError:
                return None
            if end < start:
                return None
            ranges.append((start, end))

        if ranges[0][0] < init_len:
            return None
        prev_end = ranges[0][0] - 1
        for start, end in ranges:
            if start != prev_end + 1:
                return None
            prev_end = end
        return ranges[0][0], prev_end

    @staticmethod
    def single_url_prefix_matches(
        session: Session | WreqSession,
        url: str,
        span: tuple[int, int],
        init_data: bytes,
    ) -> bool:
        """Whether single_url_index proves that the resource at url is init_data, an optional index and span."""
        return DASH.single_url_index(session, url, span, init_data) is not None

    @staticmethod
    def single_url_index(
        session: Session | WreqSession,
        url: str,
        span: tuple[int, int],
        init_data: bytes,
    ) -> tuple[bytes, int, list[tuple[int, int, int]]] | None:
        """
        The bytes of the resource at url before span, and the timescale and subsegments (see parse_sidx) of
        the sidx that follows init_data there, with no subsegments when span follows init_data.

        None unless the resource starts with init_data and the sidx indexes exactly span.
        """
        first_start, last_end = span
        head = ranged_get(url, session, f"bytes=0-{first_start - 1}")
        if not head or len(head) != first_start or not head.startswith(init_data):
            return None
        if first_start == len(init_data):
            return head, 0, []
        timescale, subsegments = parse_sidx(head[len(init_data) :], len(init_data))
        if not subsegments or subsegments[0][1] != first_start or subsegments[-1][2] != last_end:
            return None
        return head, timescale, subsegments

    @staticmethod
    def index_groups(
        track: AnyTrack,
        ctx: DownloadContext,
        session: Session | WreqSession,
        drm: DRM_T,
        init_data: bytes,
        segments: list[tuple[str, str | None]],
    ) -> tuple[bytes, int, list[tuple[int, int, int]]] | None:
        """
        The init with the sidx of an encrypted SegmentBase file, the timescale and the subsegments in groups of about
        one ranged part, so that boltcutter merges and decrypts the file while it downloads. The sidx stays because a
        fragment can hold offsets from the start of the file.

        None keeps the collapse: when boltcutter does not decrypt the track as it downloads, when the collapse uses
        one connection or more connections than there are groups, when single_url_index does not prove the index, when a
        subsegment is too large to decrypt in memory, and when boltcutter cannot place the samples of a fragment on its
        own. A track gets groups once, so that a run after DownloadAgain takes the collapse.
        """
        from unshackle.core.downloaders.requests import (
            INDEX_GROUPS_MIN_SIZE,
            MERGE_MEMORY,
            RANGE_PARALLEL_PART_SIZE,
            default_max_workers,
            speed_limiter,
        )

        adaptation_set, representation = track.data["dash"]["adaptation_set"], track.data["dash"]["representation"]
        base = DASH.find_segment_element("SegmentBase", adaptation_set, representation)
        index = re.fullmatch(r"\s*(\d+)-(\d+)\s*", base.get("indexRange") or "") if base is not None else None
        span = DASH.collapsible_single_url(False, segments, len(init_data)) if len(segments) == 1 else None
        workers = ctx.max_workers or default_max_workers()
        if (
            track.data["dash"].get("grouped")
            or not (index and int(index[2]) < SAMPLE_PROBE_LIMIT)
            or not (span and span[0] == len(init_data) and span[1] + 1 >= INDEX_GROUPS_MIN_SIZE)
            or workers < 2
            or speed_limiter is not None
            or isinstance(drm, CustomDRM)
            or str(config.decryption).lower() != "boltcutter"
            or not can_use(drm, config.decryption, init_data, engine_merges(track))
        ):
            return None

        indexed = DASH.single_url_index(session, segments[0][0], (int(index[2]) + 1, span[1]), init_data)
        groups: list[tuple[int, int, int]] = []
        for start, first, last in indexed[2] if indexed else ():
            if groups and last - groups[-1][1] < RANGE_PARALLEL_PART_SIZE:
                groups[-1] = (*groups[-1][:2], last)
            else:
                groups.append((start, first, last))
        moof = b""
        if len(groups) >= workers and all(0 <= last - first < MERGE_MEMORY for _, first, last in groups):
            first = groups[0][1]
            moof = ranged_get(segments[0][0], session, f"bytes={first}-{first + FIRST_MOOF_LIMIT - 1}") or b""
        if not indexed or not moves_whole(moof):
            logging.getLogger("DASH").debug(f"No usable ranges for {ctx.save_path.name}, downloading it in one pass")
            return None
        track.data["dash"]["grouped"] = True
        return *indexed[:2], groups

    @staticmethod
    def is_content_period(period: Element, filtered_period_ids: Collection[str]) -> bool:
        """Whether a period is a valid content period (not an ad, not filtered, not trick mode)."""
        period_id = period.get("id")
        if period_id and period_id in filtered_period_ids:
            return False
        if next(iter(period.xpath("SegmentType/@value")), "content") != "content":
            return False
        if "urn:amazon:primevideo:cachingBreadth" in [
            x.get("schemeIdUri") for x in period.findall("SupplementalProperty")
        ]:
            return False
        return True

    @staticmethod
    def period_starts(manifest: ElementTree) -> list[float | None]:
        """The start in seconds of every Period, None where the manifest does not give it.

        A Period without @start starts at 0 when it is the first, else where the previous Period
        ends (ISO/IEC 23009-1 5.3.2.1).
        """
        periods = manifest.findall("Period")
        starts: list[float | None] = []
        for i, period in enumerate(periods):
            previous = periods[i - 1] if i else None
            if period.get("start"):
                starts.append(DASH.pt_to_sec(period.get("start")))
            elif previous is None:
                starts.append(0.0)
            elif starts[-1] is not None and previous.get("duration"):
                starts.append(cast(float, starts[-1]) + DASH.pt_to_sec(previous.get("duration")))
            else:
                starts.append(None)
        return starts

    @staticmethod
    def period_durations(manifest: ElementTree) -> list[float | None]:
        """The duration in seconds of every Period, None where the manifest does not give it.

        A Period without @duration lasts to the next Period's start (DASH.period_starts), or to the end of the
        presentation. A duration that is not positive counts as unknown.
        """
        periods = manifest.findall("Period")
        starts = DASH.period_starts(manifest)
        total = manifest.get("mediaPresentationDuration")
        durations: list[float | None] = []
        for i, (period, start) in enumerate(zip(periods, starts, strict=True)):
            duration: float | None = None
            if period.get("duration"):
                duration = DASH.pt_to_sec(period.get("duration"))
            elif start is not None and i + 1 < len(periods):
                following = starts[i + 1]
                duration = following - start if following is not None else None
            elif start is not None and total:
                duration = DASH.pt_to_sec(total) - start
            durations.append(duration if duration is not None and duration > 0 else None)
        return durations

    @staticmethod
    def period_duration(manifest: ElementTree, period: Element) -> float | None:
        """The duration in seconds of one Period, by DASH.period_durations."""
        index = next((i for i, p in enumerate(manifest.findall("Period")) if p is period), None)
        if index is None:
            return DASH.pt_to_sec(period.get("duration")) if period.get("duration") else None
        return DASH.period_durations(manifest)[index]

    @staticmethod
    def presentation_time_offset(adaptation_set: Element, representation: Element) -> float:
        """The presentationTimeOffset of a Representation's segment element in seconds, 0 when it has none."""
        element = DASH.merge_segment_templates(adaptation_set, representation)
        for name in ("SegmentList", "SegmentBase"):
            if element is None:
                element = DASH.find_segment_element(name, adaptation_set, representation)
        if element is None:
            return 0.0
        return int(element.get("presentationTimeOffset") or 0) / (float(element.get("timescale") or 1) or 1.0)

    @staticmethod
    def merge_segment_templates(adaptation_set: Element, representation: Element) -> Element | None:
        """
        Assemble the effective SegmentTemplate for a Representation by cascading the
        AdaptationSet > Representation levels (ISO/IEC 23009-1 5.3.9.1).

        The Representation-level node, when present, is the base. It takes the attributes
        and the SegmentTimeline child that it does not declare from the AdaptationSet-level
        node. Returns None if no SegmentTemplate exists at either level.
        """
        levels = [node.find("SegmentTemplate") for node in (adaptation_set, representation)]
        present = [node for node in levels if node is not None]
        if not present:
            return None

        merged = deepcopy(present[-1])
        for ancestor in reversed(present[:-1]):
            for attr, value in ancestor.attrib.items():
                if merged.get(attr) is None:
                    merged.set(attr, value)
            if merged.find("SegmentTimeline") is None:
                timeline = ancestor.find("SegmentTimeline")
                if timeline is not None:
                    merged.append(deepcopy(timeline))
        return merged

    @staticmethod
    def get_period_segments(
        period: Element,
        adaptation_set: Element,
        representation: Element,
        manifest: ElementTree,
        track: Track,
        track_url: str,
        session: Session | WreqSession,
        probe_kid: bool = True,
        window: tuple[int, int] | None = None,
        duration: float | None = None,
    ) -> tuple[
        bytes | None,
        list[tuple[str, str | None]],
        float,
        list[int],
        UUID | None,
    ]:
        """
        Extract segments from a single period's representation.

        Parameters:
            probe_kid: Probe the initialization segment for the Key ID. Set it to False when
                the caller needs neither the init data nor the Key ID of this period. False
                drops the FFprobe call, and also the init request where the rest of the parse
                does not need those bytes.
            duration: The Period's duration in seconds, when the caller already has it.

        Returns:
            A tuple of (init_data, segments, segment_timescale, segment_durations, track_kid).
        """
        manifest_base_url = manifest.findtext("BaseURL")
        if not manifest_base_url:
            manifest_base_url = track_url
        elif not re.match("^https?://", manifest_base_url, re.IGNORECASE):
            manifest_base_url = urljoin(track_url, f"./{manifest_base_url}")
        period_base_url = urljoin(manifest_base_url, period.findtext("BaseURL") or "")
        adaptation_set_base_url = urljoin(period_base_url, adaptation_set.findtext("BaseURL") or "")
        rep_base_url = urljoin(adaptation_set_base_url, representation.findtext("BaseURL") or "")

        total = manifest.get("mediaPresentationDuration")
        period_duration = (
            duration or DASH.period_duration(manifest, period) or (DASH.pt_to_sec(total) if total else None)
        )
        init_data: bytes | None = None

        segment_template = DASH.merge_segment_templates(adaptation_set, representation)

        segment_list = DASH.find_segment_element("SegmentList", adaptation_set, representation)

        segment_base = DASH.find_segment_element("SegmentBase", adaptation_set, representation)

        segments: list[tuple[str, str | None]] = []
        segment_timescale: float = 0
        segment_durations: list[int] = []
        track_kid: UUID | None = None

        if segment_template is not None:
            start_number = int(segment_template.get("startNumber") or 1)
            end_number = int(segment_template.get("endNumber") or 0) or None
            segment_timeline = segment_template.find("SegmentTimeline")
            segment_timescale = float(segment_template.get("timescale") or 1)

            for item in ("initialization", "media"):
                value = segment_template.get(item)
                if not value:
                    continue
                if not re.match("^https?://", value, re.IGNORECASE):
                    if not rep_base_url:
                        raise ValueError("Resolved Segment URL is not absolute, and no Base URL is available.")
                    value = urljoin(rep_base_url, value)
                if not urlparse(value).query:
                    manifest_url_query = urlparse(track_url).query
                    if manifest_url_query:
                        value += f"?{manifest_url_query}"
                segment_template.set(item, value)

            init_url = segment_template.get("initialization")
            if init_url and probe_kid:
                res = unrecorded(
                    session,
                    "get",
                    DASH.replace_fields(
                        init_url, Bandwidth=representation.get("bandwidth"), RepresentationID=representation.get("id")
                    ),
                )
                res.raise_for_status()
                init_data = res.content
                track_kid = track.get_key_id(init_data)

            if segment_timeline is not None:
                # an S with @p takes its durations from a Pattern, cycling from index @pE
                patterns = {
                    pattern.get("id"): [
                        int(p.get("d")) for p in pattern.findall("P") for _ in range(1 + int(p.get("r") or 0))
                    ]
                    for pattern in segment_timeline.findall("Pattern")
                }
                timeline = segment_timeline.findall("S")
                current_time = 0
                timeline_start = int(timeline[0].get("t") or 0) if timeline else 0
                for index, s in enumerate(timeline):
                    if s.get("t"):
                        current_time = int(s.get("t"))
                    durations = patterns[s.get("p")] if s.get("p") else [int(s.get("d"))]
                    offset = int(s.get("pE") or 0)
                    count = 1 + int(s.get("r") or 0)
                    if count <= 0:
                        # a negative @r repeats up to the next S@t, or to the end of the Period
                        next_time = timeline[index + 1].get("t") if index + 1 < len(timeline) else None
                        end_time: float
                        if next_time:
                            end_time = int(next_time)
                        elif period_duration:
                            end_time = timeline_start + period_duration * segment_timescale
                        else:
                            raise ValueError("Duration of the Period was unable to be determined.")
                        # round off float noise from the duration so it cannot add a segment
                        count = math.ceil(round((end_time - current_time) / (sum(durations) / len(durations)), 6))
                    for i in range(count):
                        segment_durations.append(current_time)
                        current_time += durations[(offset + i) % len(durations)]

                keep = track.sample_slice(segment_durations, segment_timescale, window) if window else slice(None)
                start_number += keep.start or 0
                segment_durations = segment_durations[keep]

                if not end_number:
                    end_number = start_number + len(segment_durations) - 1

                for t, n in zip(segment_durations, range(start_number, end_number + 1), strict=False):
                    segments.append(
                        (
                            DASH.replace_fields(
                                segment_template.get("media"),
                                Bandwidth=representation.get("bandwidth"),
                                Number=n,
                                RepresentationID=representation.get("id"),
                                Time=t,
                            ),
                            None,
                        )
                    )
            else:
                if not period_duration:
                    raise ValueError("Duration of the Period was unable to be determined.")
                segment_duration = float(segment_template.get("duration")) or 1

                if not end_number:
                    segment_count = math.ceil(period_duration / (segment_duration / segment_timescale))
                    end_number = start_number + segment_count - 1

                numbers = range(start_number, end_number + 1)
                if window:
                    starts = [n * segment_duration for n in range(len(numbers))]
                    numbers = numbers[track.sample_slice(starts, segment_timescale, window)]
                for s in numbers:
                    segments.append(
                        (
                            DASH.replace_fields(
                                segment_template.get("media"),
                                Bandwidth=representation.get("bandwidth"),
                                Number=s,
                                RepresentationID=representation.get("id"),
                                Time=s,
                            ),
                            None,
                        )
                    )
                    segment_durations.append(int(segment_duration))
        elif segment_list is not None:
            segment_timescale = float(segment_list.get("timescale") or 1)

            init_data = None
            initialization = segment_list.find("Initialization")
            if initialization is not None and probe_kid:
                source_url = initialization.get("sourceURL")
                if not source_url:
                    source_url = rep_base_url
                elif not re.match("^https?://", source_url, re.IGNORECASE):
                    source_url = urljoin(rep_base_url, f"./{source_url}")

                if initialization.get("range"):
                    init_range_header = {"Range": f"bytes={initialization.get('range')}"}
                else:
                    init_range_header = None

                res = unrecorded(session, "get", source_url, headers=init_range_header)
                res.raise_for_status()
                init_data = res.content
                track_kid = track.get_key_id(init_data)

            segment_urls = segment_list.findall("SegmentURL")
            list_duration = float(segment_list.get("duration") or 0)
            if window and list_duration:
                starts = [n * list_duration for n in range(len(segment_urls))]
                segment_urls = segment_urls[track.sample_slice(starts, segment_timescale, window)]
            for segment_url in segment_urls:
                media_url = segment_url.get("media")
                if not media_url:
                    media_url = rep_base_url
                elif not re.match("^https?://", media_url, re.IGNORECASE):
                    media_url = urljoin(rep_base_url, f"./{media_url}")

                segments.append((media_url, segment_url.get("mediaRange")))
                segment_durations.append(int(segment_url.get("duration") or 1))
        elif segment_base is not None:
            media_range = None
            init_data = None
            initialization = segment_base.find("Initialization")
            init_attrs = initialization.attrib if initialization is not None else {}
            init_range = (init_attrs.get("range") or "").strip()
            init_url = urljoin(rep_base_url, init_attrs.get("sourceURL") or "")
            same_file = init_url == rep_base_url
            init_range_header = {"Range": f"bytes={init_range}"} if init_range else None
            if (same_file and init_range) or (not same_file and probe_kid):
                res = unrecorded(session, "get", init_url, headers=init_range_header, stream=True)
                res.raise_for_status()
                content_range = None
                if init_range_header:
                    content_range = answered_range(
                        init_range_header["Range"], res.status_code, res.headers.get("Content-Range")
                    )
                    if content_range is None:
                        res.close()
                        raise click.ClickException(
                            f"Init range {init_range} of {safe_display_url(init_url)} got {res.status_code} "
                            f"with Content-Range {res.headers.get('Content-Range')!r}"
                        )
                init_data = res.content
                if probe_kid:
                    track_kid = track.get_key_id(init_data)
                if content_range and same_file:
                    _, init_end, total = content_range
                    media_range = f"{init_end + 1}-{'' if total is None else total - 1}"

            subsegments: list[tuple[int, int, int]] = []
            index_range = segment_base.get("indexRange")
            if window and index_range and not isinstance(track, Subtitle):
                res = unrecorded(session, "get", rep_base_url, headers={"Range": f"bytes={index_range}"})
                res.raise_for_status()
                segment_timescale, subsegments = parse_sidx(res.content, int(index_range.split("-")[0]))

            if subsegments:
                segment_durations = [time for time, _, _ in subsegments]
                keep = track.sample_slice(segment_durations, segment_timescale, window)
                segment_durations = segment_durations[keep]
                segments.extend((rep_base_url, f"{first}-{last}") for _, first, last in subsegments[keep])
            else:
                segments.append((rep_base_url, media_range))
        elif rep_base_url:
            segments.append((rep_base_url, None))

        return init_data, segments, segment_timescale, segment_durations, track_kid

    @staticmethod
    def get_attr(item: str, adaptation_set: Element, representation: Element | None = None) -> Any | None:
        """Helper to get a requested item from the Representation, otherwise from the AdaptationSet."""
        adaptation_set_item = adaptation_set.get(item)
        if representation is None:
            return adaptation_set_item

        representation_item = representation.get(item)
        if representation_item is not None:
            return representation_item

        return adaptation_set_item

    @staticmethod
    def find_elements(
        item: str, adaptation_set: Element, representation: Element | None = None, both: bool = False
    ) -> list[Any]:
        """
        Helper to get all requested items from the Representation, otherwise from the AdaptationSet.
        Optionally, you may pass both=True to keep both values (where available).
        """
        adaptation_set_items = adaptation_set.findall(item)
        if representation is None:
            return adaptation_set_items

        representation_items = representation.findall(item)

        if both:
            return representation_items + adaptation_set_items

        if representation_items:
            return representation_items

        return adaptation_set_items

    @staticmethod
    def get_language(
        adaptation_set: Element,
        representation: Element | None = None,
        fallback: str | Language | None = None,
    ) -> Language | None:
        """
        Get Language (if any) from the AdaptationSet or Representation.

        The caller can give a fallback language for when the manifest holds no
        language information.
        """
        options = []

        if representation is not None:
            options.append(representation.get("lang"))
            # derive language from somewhat common id string format
            # the format is typically "{rep_id}_{lang}={bitrate}" or similar
            rep_id = representation.get("id")
            if rep_id:
                m = re.match(r"\w+_(\w+)=\d+", rep_id)
                if m:
                    options.append(m.group(1))

        options.append(adaptation_set.get("lang"))

        if fallback:
            options.append(fallback)

        for option in options:
            option = (str(option) or "").strip()
            if not tag_is_valid(option) or option.startswith("und"):
                continue
            return Language.get(option)
        return None

    @staticmethod
    def get_video_range(
        codecs: str, all_supplemental_props: list[Element], all_essential_props: list[Element]
    ) -> Video.Range:
        if Video.has_dv_codec(codecs):
            return Video.Range.DV

        return Video.Range.from_cicp(
            primaries=next(
                (
                    int(x.get("value"))
                    for x in all_supplemental_props + all_essential_props
                    if x.get("schemeIdUri") == "urn:mpeg:mpegB:cicp:ColourPrimaries"
                ),
                0,
            ),
            transfer=next(
                (
                    int(x.get("value"))
                    for x in all_supplemental_props + all_essential_props
                    if x.get("schemeIdUri") == "urn:mpeg:mpegB:cicp:TransferCharacteristics"
                ),
                0,
            ),
            matrix=next(
                (
                    int(x.get("value"))
                    for x in all_supplemental_props + all_essential_props
                    if x.get("schemeIdUri") == "urn:mpeg:mpegB:cicp:MatrixCoefficients"
                ),
                0,
            ),
        )

    @staticmethod
    def is_trick_mode(adaptation_set: Element) -> bool:
        """Whether the Adaptation Set carries Trick-Mode tracks."""
        essential_props = adaptation_set.findall("EssentialProperty")
        supplemental_props = adaptation_set.findall("SupplementalProperty")

        return any(
            prop.get("schemeIdUri") == "http://dashif.org/guidelines/trickmode"
            for prop in essential_props + supplemental_props
        )

    @staticmethod
    def adaptation_set_key(adaptation_set: Element) -> tuple[str | None, ...]:
        """Identity of an AdaptationSet, used to re-find its counterpart in another Period."""
        return tuple(
            adaptation_set.get(attr)
            for attr in ("contentType", "mimeType", "lang", "audioTrackId", "audioTrackSubtype", "id")
        )

    @staticmethod
    def resolve_representation(
        period: Element, rep_id: str | None, adaptation_set: Element
    ) -> tuple[Element, Element] | None:
        """
        Find the (AdaptationSet, Representation) in another Period that continues rep_id.

        Ids are not trusted alone, because some packagers renumber them per Period. A match never
        crosses codec, size or language; within the set, bandwidth rank decides.
        """
        source = next((r for r in adaptation_set.findall("Representation") if r.get("id") == rep_id), None)
        if source is None:
            return None
        want = rep_shape(adaptation_set, source)

        def same_shape(as_: Element) -> list[Element]:
            return sorted((r for r in as_.findall("Representation") if rep_shape(as_, r) == want), key=rep_bandwidth)

        def sets(within: Element | None, key: Callable[[Element], Any]) -> list[Element]:
            found = within.findall("AdaptationSet") if within is not None else []
            target = key(adaptation_set)
            return [a for a in found if key(a) == target and not DASH.is_trick_mode(a) and same_shape(a)]

        keys: tuple[Callable[[Element], Any], ...] = (
            DASH.adaptation_set_key,
            lambda as_: DASH.adaptation_set_key(as_)[:-1],
            kind_and_lang,
        )
        for key in keys:
            if matches := sets(period, key):
                break
        else:
            return None
        with_id = [a for a in matches if any(r.get("id") == rep_id for r in same_shape(a))]
        if len(with_id) == 1:
            matched_as = with_id[0]
        else:
            siblings = sets(adaptation_set.getparent(), key)
            ordinal = siblings.index(adaptation_set) if adaptation_set in siblings else 0
            matched_as = matches[min(ordinal, len(matches) - 1)]

        group, source_group = same_shape(matched_as), same_shape(adaptation_set)
        if len(group) == len(source_group):
            return matched_as, group[source_group.index(source)]
        return matched_as, min(
            group, key=lambda r: (abs(rep_bandwidth(r) - rep_bandwidth(source)), r.get("id") != rep_id)
        )

    @staticmethod
    def is_descriptive(adaptation_set: Element) -> bool:
        """Whether the Adaptation Set is Descriptive."""
        return any(
            (x.get("schemeIdUri"), x.get("value"))
            in (
                ("urn:mpeg:dash:role:2011", "description"),
                ("urn:mpeg:dash:role:2011", "descriptive"),
                ("urn:tva:metadata:cs:AudioPurposeCS:2007", "1"),
            )
            for x in (*adaptation_set.findall("Accessibility"), *adaptation_set.findall("Role"))
        )

    @staticmethod
    def is_forced(adaptation_set: Element) -> bool:
        """Whether the Adaptation Set is a Forced Subtitle."""
        return any(
            x.get("schemeIdUri") == "urn:mpeg:dash:role:2011"
            and x.get("value") in ("forced-subtitle", "forced_subtitle")
            for x in adaptation_set.findall("Role")
        )

    @staticmethod
    def is_sdh(adaptation_set: Element) -> bool:
        """Whether the Adaptation Set is SDH."""
        return any(
            (x.get("schemeIdUri"), x.get("value")) == ("urn:tva:metadata:cs:AudioPurposeCS:2007", "2")
            for x in adaptation_set.findall("Accessibility")
        )

    @staticmethod
    def is_closed_caption(adaptation_set: Element) -> bool:
        """Whether the Adaptation Set is a Closed Caption Subtitle. A caption that is also marked SDH counts as SDH."""
        return not DASH.is_sdh(adaptation_set) and any(
            (x.get("schemeIdUri"), x.get("value")) == ("urn:mpeg:dash:role:2011", "caption")
            for x in adaptation_set.findall("Role")
        )

    @staticmethod
    def get_sample_rate(value: str | None) -> int | None:
        """The audioSamplingRate in Hz; of a "min max" pair (ISO/IEC 23009-1) the max."""
        rate = (value or "").split()
        return int(rate[-1]) if rate and rate[-1].isdecimal() else None

    @staticmethod
    def get_audio_channels(adaptation_set: Element, representation: Element | None) -> float | str | None:
        """
        Channel layout from the first AudioChannelConfiguration whose scheme is known, decoded by that scheme.

        The 23003:3 value is a 23003-3 index by the DASH-IF registry, but packagers write the number of channels
        and players read it so; both readings agree up to 6 channels.
        """
        for descriptor in DASH.find_elements("AudioChannelConfiguration", adaptation_set, representation):
            scheme, value = descriptor.get("schemeIdUri"), (descriptor.get("value") or "").strip()
            try:
                if scheme in DOLBY_CHANNEL_SCHEMES:
                    return Audio.dolby_channel_layout(int(value, 16))
                if scheme == CICP_CHANNEL_SCHEME and (layout := CICP_CHANNEL_LAYOUTS.get(int(value))):
                    return layout
                if scheme in COUNT_CHANNEL_SCHEMES and value.isdigit():
                    return Audio.channels_from_count(value)
            except ValueError:
                continue
        return None

    @staticmethod
    def get_ddp_complexity_index(adaptation_set: Element, representation: Element | None) -> int | None:
        """
        Get the DD+ Complexity Index (if any) from the AdaptationSet or Representation.

        An MPD has no Atmos signal for AC-4: ETSI TS 103 190-2 E.13 and G.3.1 give no Atmos meaning to the codecs
        string or virtualized_content, and the Dolby AC-4 DASH spec (Online Delivery Kit 1.5) allows immersive
        stereo for any audio.
        """
        return next(
            (
                int(x.get("value"))
                for x in DASH.find_elements("SupplementalProperty", adaptation_set, representation, both=True)
                if x.get("schemeIdUri") == "tag:dolby.com,2018:dash:EC3_ExtensionComplexityIndex:2018"
            ),
            None,
        )

    @staticmethod
    def get_drm(protections: list[Element]) -> list[DRM_T]:
        drm: list[DRM_T] = []

        for protection in protections:
            urn = (protection.get("schemeIdUri") or "").lower()

            if urn == WIDEVINE_URN:
                pssh_text = protection.findtext("pssh") or protection.findtext("{urn:mpeg:cenc:2013}pssh")
                if not pssh_text:
                    continue
                from pywidevine import PSSH

                pssh = PSSH(pssh_text)
                kid_attr = protection.get("kid") or protection.get("{urn:mpeg:cenc:2013}kid")
                kid = UUID(bytes=base64.b64decode(kid_attr)) if kid_attr else None

                if not kid:
                    default_kid_attr = protection.get("default_KID") or protection.get(
                        "{urn:mpeg:cenc:2013}default_KID"
                    )
                    kid = UUID(default_kid_attr) if default_kid_attr else None

                if not kid:
                    kid = next(
                        (
                            UUID(p.get("default_KID") or p.get("{urn:mpeg:cenc:2013}default_KID"))
                            for p in protections
                            if p.get("default_KID") or p.get("{urn:mpeg:cenc:2013}default_KID")
                        ),
                        None,
                    )

                if kid and pssh.key_ids and all(k.int == 0 or k in PLACEHOLDER_KIDS for k in pssh.key_ids):
                    pssh.set_key_ids([kid])

                drm.append(Widevine(pssh=pssh, kid=kid))

            elif urn in PLAYREADY_URNS:
                pr_pssh_b64 = (
                    protection.findtext("pssh")
                    or protection.findtext("{urn:mpeg:cenc:2013}pssh")
                    or protection.findtext("pro")
                    or protection.findtext("{urn:microsoft:playready}pro")
                )
                if not pr_pssh_b64:
                    continue
                kid_b64 = protection.findtext("kid")
                kid = None
                if kid_b64:
                    try:
                        kid = UUID(bytes=base64.b64decode(kid_b64))
                    except ValueError:
                        kid = None

                try:
                    drm.append(PlayReady.from_pssh_b64(pr_pssh_b64, kid=kid))
                except ImportError:
                    raise
                except Exception as e:
                    logging.getLogger("DASH").warning(f"Skipping unparseable PlayReady ContentProtection: {e!r}")

            elif urn == ClearKeyCENC.urn:
                # W3C EME ClearKey (org.w3.clearkey): match the scheme UUID alone,
                # value="ClearKey1.0" is spec'd (DASH-IF CCP) but not required in the wild
                clearkey = DASH.get_clearkey(protection, protections)
                if clearkey:
                    drm.append(clearkey)

        return drm

    @staticmethod
    def only_unsupported_systems(protections: list[Element]) -> bool:
        """Whether `protections` name a DRM system, and none that unshackle can license.

        A PSSH in the init segment can still give a Widevine or PlayReady DRM.
        """
        systems = {(p.get("schemeIdUri") or "").lower() for p in protections}
        systems = {urn for urn in systems if urn.startswith("urn:uuid:") or urn in LICENSABLE_URNS}
        return bool(systems) and not systems & LICENSABLE_URNS

    @staticmethod
    def default_kid(protection: Element) -> UUID | None:
        """The default_KID of a ContentProtection, given as a UUID or base64, or None when it has none or it is no KID."""
        kid_attr = protection.get("default_KID") or protection.get("{urn:mpeg:cenc:2013}default_KID")
        if not kid_attr:
            return None
        try:
            return UUID(kid_attr)
        except ValueError:
            try:
                return UUID(bytes=base64.b64decode(kid_attr))
            except ValueError:
                return None

    @staticmethod
    def period_protections(track: Any) -> list[list[Element]]:
        """The ContentProtection elements of the track in each content period."""
        dash = (getattr(track, "data", None) or {}).get("dash") or {}
        manifest, adaptation_set, representation = (
            dash.get(k) for k in ("manifest", "adaptation_set", "representation")
        )
        if manifest is None or adaptation_set is None or representation is None:
            return []
        rep_id = dash.get("representation_id") or representation.get("id")
        filtered = set(dash.get("filtered_period_ids", []))
        found: list[list[Element]] = []
        for period in manifest.findall("Period"):
            matched = DASH.is_content_period(period, filtered) and DASH.resolve_representation(
                period, rep_id, adaptation_set
            )
            if matched:
                found.append(DASH.find_elements("ContentProtection", *matched, both=True))
        return found

    @staticmethod
    def period_drm(track: Any) -> Iterator[DRM_T]:
        """The DRM of the track in each content period, in period order; a period whose PSSH it cannot parse gives none."""
        for protections in DASH.period_protections(track):
            with suppress(Exception):
                yield from DASH.get_drm(protections)

    @staticmethod
    def period_kids(track: Any) -> set[UUID]:
        """The KIDs that the ContentProtection of the track names in each content period, as each can have its own licence.

        A PSSH it cannot parse adds no KID, so one bad period does not refuse the KIDs of the others.
        """
        kids: set[UUID] = set()
        for protections in DASH.period_protections(track):
            kids |= set(filter(None, map(DASH.default_kid, protections)))
            with suppress(Exception):
                kids |= {kid for drm in DASH.get_drm(protections) for kid in real_kids(drm)}
        return kids - PLACEHOLDER_KIDS

    @staticmethod
    def span_shape(init: bytes | None, named: tuple, kids: tuple[UUID, ...]) -> tuple:
        """The init encryption of a period; an init whose tenc names a placeholder KID adds the manifest `kids`."""
        if not init:
            return ("manifest", named)
        boxes = protection_boxes(init)
        return boxes + (kids,) if DASH.placeholder_tenc(boxes) and kids else boxes

    @staticmethod
    def placeholder_tenc(boxes: tuple[bytes, ...]) -> bool:
        """True when a tenc of `protection_boxes` names a placeholder KID, so the decrypter needs the content key under it."""
        return any(box[:4] == b"tenc" and UUID(bytes=box[12:28]) in PLACEHOLDER_KIDS for box in boxes)

    @staticmethod
    def protection_key(protections: list[Element]) -> tuple:
        """What the ContentProtection of a period says of its content key: its default KIDs, else its key system data.

        Sorted, so its text is the same in every process and can go in the resume fingerprint.
        """
        kids = sorted(set(filter(None, map(DASH.default_kid, protections))))
        return tuple(kids) or tuple(
            sorted(
                {
                    (p.get("schemeIdUri") or "", p.get("value") or "", "".join("".join(p.itertext()).split()))
                    for p in protections
                }
            )
        )

    @staticmethod
    def get_common_clearkey(protections: list[Element]) -> ClearKeyCENC | None:
        """The ClearKeyCENC of the first W3C common PSSH ContentProtection that names a real KID, or None.

        A common PSSH names KIDs for any DRM system, so the caller asks for it only after the manifest and the init
        segment gave no other DRM system.
        """
        common = (p for p in protections if (p.get("schemeIdUri") or "").lower() == f"urn:uuid:{COMMON_ID}")
        return next(filter(None, (DASH.get_clearkey(p, protections) for p in common)), None)

    @staticmethod
    def get_clearkey(protection: Element, protections: list[Element]) -> ClearKeyCENC | None:
        """The ClearKeyCENC of a ClearKey or W3C common PSSH ContentProtection, or None when it names no real KID.

        The KID is the default_KID of the element, else of a sibling (DASH-IF puts it on mp4protection), else each KID
        of its common PSSH box.
        """
        kid = next(filter(None, map(DASH.default_kid, [protection, *protections])), None)
        kids = (
            [kid]
            if kid and kid not in PLACEHOLDER_KIDS
            else common_pssh_kids(protection.findtext("{urn:mpeg:cenc:2013}pssh") or protection.findtext("pssh"))
        )
        if not kids:
            return None

        # license URL appears under several namespaces/casings in the wild
        laurl = next(
            (
                text.strip()
                for name in (
                    "{https://dashif.org/CPS}Laurl",
                    "{https://dashif.org/CPS}laurl",
                    "{http://dashif.org/guidelines/clearKey}Laurl",
                    "{http://dashif.org/guidelines/clearKey}laurl",
                    "Laurl",
                    "laurl",
                )
                for text in [protection.findtext(name)]
                if text and text.strip()
            ),
            None,
        )

        return ClearKeyCENC(kids=kids, laurl=laurl)

    @staticmethod
    def pt_to_sec(d: str | float) -> float:
        if isinstance(d, float):
            return d
        has_ymd = d[0:8] == "P0Y0M0DT"
        if d[0:2] != "PT" and not has_ymd:
            raise ValueError("Input data is not a valid time string.")
        if has_ymd:
            d = d[6:].upper()
        else:
            d = d[2:].upper()
        m = re.findall(r"([\d.]+.)", d)
        return sum(float(x[0:-1]) * {"H": 60 * 60, "M": 60, "S": 1}[x[-1].upper()] for x in m)

    @staticmethod
    @cache
    def field_format_pattern(field: str) -> re.Pattern:
        # printf-style `$Field%fmt$` matcher, compiled once per field name
        return re.compile(rf"\${re.escape(field)}%([a-z0-9]+)\$", flags=re.I)

    @staticmethod
    def replace_fields(url: str, **kwargs: Any) -> str:
        if "$" not in url:
            return url
        # printf-style `$Field%fmt$` padding always contains a literal '%'; skip the
        # per-field regex entirely for the common case (plain `$Field$` templates)
        has_fmt = "%" in url
        for field, value in kwargs.items():
            url = url.replace(f"${field}$", str(value))
            if has_fmt:
                m = DASH.field_format_pattern(field).search(url)
                if m:
                    url = url.replace(m.group(), f"{value:{m.group(1)}}")
        return url


__all__ = ("DASH",)
