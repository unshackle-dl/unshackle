from __future__ import annotations

import base64
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from fractions import Fraction
from functools import partial
from itertools import accumulate, chain, pairwise
from pathlib import Path
from typing import Any, BinaryIO, cast
from urllib.parse import urljoin, urlparse
from uuid import UUID
from zlib import crc32

import click
import m3u8
import requests
from langcodes import Language, tag_is_valid
from m3u8 import M3U8
from requests import Session

from unshackle.core import binaries, plugins
from unshackle.core.cdm.detect import cdm_type_stub, is_playready_cdm, is_widevine_cdm
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_LICENCE_ONLY, AnyTrack
from unshackle.core.drm import DRM_T, ClearKey, CustomDRM, PlayReady, Widevine, drm_type_name
from unshackle.core.drm.cenc import (
    PLACEHOLDER_KIDS,
    PLAYREADY_ID,
    WIDEVINE_ID,
    cenc_key,
    drm_stub,
    hls_key_drm,
    init_pssh_kid,
    is_clear_init,
    key_data,
    key_system,
)
from unshackle.core.drm.sample_aes import SampleAES, id3_size
from unshackle.core.drm.segment_decrypt import (
    AES128Decrypter,
    SampleAESDecrypter,
    SegmentPool,
    can_use,
    make_decrypter,
)
from unshackle.core.drm.verify import (
    CipherKids,
    audio_entry_config,
    clear_header,
    decrypt_track,
    find_child_box,
    first_entry,
    hevc_config,
    media_span,
    only_encrypted_entries,
    read_top_boxes,
    read_top_level_box,
)
from unshackle.core.events import events
from unshackle.core.manifests.dash import (
    LONGEST_SEGMENT,
    PeriodRebase,
    append_span,
    first_moof,
    mdhd_timescale,
    missing_language,
    rebase_webvtt_files,
)
from unshackle.core.manifests.hls_block_times import join_or_cut
from unshackle.core.manifests.hls_keys import (
    InitAt,
    KeySpan,
    ReadInit,
    identity_sample_aes,
    init_at,
    key_spans,
    keyformat,
)
from unshackle.core.manifests.hls_merge_plan import Keys, Run, block_starts, merge_blocks
from unshackle.core.manifests.segment_pipeline import (
    Engine,
    adopt_first,
    append_segment,
    check_boxes,
    check_decrypted,
    check_merged,
    check_segments,
    complete_track,
    engine_merges,
    fetch_segments,
    prove_first,
    staging,
)
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.session import RnetResponse, RnetSession, unrecorded, utf8_text
from unshackle.core.temp import low_free_space
from unshackle.core.tracks import Audio, DownloadContext, Subtitle, Tracks, Video
from unshackle.core.tracks.dv_fixup import signal_dv
from unshackle.core.tracks.segment_store import DownloadMode, SegmentStore, segment_index
from unshackle.core.tracks.track import DRM_PREFERENCE_TYPES, Track, moof_still_encrypted
from unshackle.core.utilities import get_extension, is_close_match, log_event
from unshackle.core.utils import run_proxy
from unshackle.core.utils.redact import safe_display_url
from unshackle.core.utils.subprocess import ToolFailed, log_tool_run

Append = Callable[[BinaryIO, Path], None]
"""Appends one file to an output."""


def leading_id3(path: Path) -> int:
    """The length of the ID3 tags at the start of ``path``; a tag that claims more bytes than the file holds stays."""
    with open(path, "rb") as src:
        size, at = os.fstat(src.fileno()).st_size, 0
        while (tag := id3_size(src.read(10), 0)) and at + tag <= size:
            at += tag
            src.seek(at)
    return at


def decrypts_spans(drm: DRM_T | None) -> bool:
    """Whether `drm` decrypts a whole run of segments as one file behind its init segment, not segment by segment."""
    return isinstance(drm, (Widevine, PlayReady)) or (isinstance(drm, CustomDRM) and drm.plugin.mode == "track")


def append_from(dst: BinaryIO, path: Path, start: int) -> None:
    """Append the bytes of `path` from `start` on."""
    with open(path, "rb") as src:
        src.seek(start)
        shutil.copyfileobj(src, dst, 1024 * 1024)


def append_packed_audio(dst: BinaryIO, segment_file: Path) -> None:
    """Append one packed-audio segment without its leading ID3 tags, so that the output is one elementary stream.

    mkvmerge and the FFmpeg AC-3 and E-AC-3 demuxers read an ID3 tag between frames as bad data.
    """
    append_from(dst, segment_file, leading_id3(segment_file))


def ts_spans(path: Path) -> tuple[Fraction, dict[str, tuple[Fraction, Fraction]]] | None:
    """The start time of an MPEG-TS file, and the first presentation time and the end of its video and audio, in
    seconds; None for another format or a file that FFprobe cannot read.

    The duration in the header ends up to 0.15 s early, as the last PES can hold several AAC frames, so the end comes
    from the packets. It reads them all: with `-read_intervals`, FFprobe on Windows sometimes leaves the last ones out.
    A long block has more than 100,000 packets, so each row is dropped once it is read.
    """
    entries = "format=format_name,start_time:stream=codec_type,start_time,duration"
    ends: dict[str, Fraction] = {}
    streams: list[dict[str, str]] = []
    container: dict[str, str] = {}
    try:
        timeout = 60 + path.stat().st_size // (5 * 1024 * 1024)
        with subprocess.Popen(  # nosec B603
            [
                str(binaries.FFProbe),
                "-v",
                "error",
                "-show_entries",
                f"{entries}:packet=codec_type,pts_time,duration_time",
            ]
            + ["-of", "compact", str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        ) as run:
            assert run.stdout is not None
            timer = threading.Timer(timeout, run.kill)
            timer.start()
            try:
                for line in run.stdout:
                    # FFprobe before 5.1 prints no separator before the side_data section of a packet
                    section, *fields = line.rstrip("\n").replace("side_data", "").split("|")
                    row = {name: value for name, _, value in (f.partition("=") for f in fields) if value != "N/A"}
                    if section == "packet" and "pts_time" in row:
                        kind, end = row["codec_type"], Fraction(row["pts_time"]) + Fraction(row.get("duration_time", 0))
                        ends[kind] = max(end, ends.get(kind, end))
                    elif section == "stream":
                        streams.append(row)
                    elif section == "format":
                        container = row
                run.wait()
            finally:
                timer.cancel()
                run.kill()
        if run.returncode or container["format_name"] != "mpegts":
            return None
        spans: dict[str, tuple[Fraction, Fraction]] = {}
        for stream in streams:
            kind = stream.get("codec_type", "")
            if kind in ("video", "audio"):
                start = Fraction(stream["start_time"])
                end = max(start + Fraction(stream["duration"]), ends.get(kind, start))
                known = spans.get(kind, (start, end))
                spans[kind] = min(start, known[0]), max(end, known[1])
        return Fraction(container["start_time"]), spans
    except (OSError, KeyError, ValueError):
        return None


def ts_lengths(blocks: list[Path]) -> list[Fraction | None]:
    """The concat duration of each MPEG-TS block but the last, in seconds, or None for each when a block is unreadable.

    The concat demuxer starts each next file at the latest end of the file, so the audio that starts before the video
    at each cut would count twice. The duration is the latest end, of the video and the audio that both blocks hold,
    in this block less its start in the next, each from the start time of its block. The blocks are probed in parallel,
    and an unreadable one drops the probes that still wait.
    """
    if not binaries.FFProbe:
        return [None] * len(blocks)
    probes = []
    with ThreadPoolExecutor(min(len(blocks), os.cpu_count() or 4)) as pool:
        for found in pool.map(ts_spans, blocks):
            if not found:
                return [None] * len(blocks)
            probes.append(found)
    lengths: list[Fraction | None] = []
    for (first, this), (then, after) in pairwise(probes):
        common = [this[kind][1] - first - (after[kind][0] - then) for kind in this if kind in after]
        lengths.append(max(common) if common else None)
    return [*lengths, None]


UNOPENED = "Impossible to open"
GAVE_UP = (UNOPENED, "Error during demuxing", "Error demuxing input file")
"""What FFmpeg prints when it leaves out the rest of its input and exits 0; 6.0 has the last text, 6.1 the one before."""


def run_join(args: list[str], timeout: int) -> str:
    """Run FFmpeg and return its stderr. An exit 0 that left out the rest of the input raises ToolFailed.

    With no `-y`, FFmpeg 6.1 and later keep an old output file and exit 0.
    """
    run = subprocess.run(  # nosec B603
        [str(binaries.FFMPEG), "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *args],
        check=True,
        timeout=timeout,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if any(text in run.stderr for text in GAVE_UP):
        raise ToolFailed("FFmpeg", run.returncode, run.args, run.stdout, run.stderr)
    return run.stderr


def end_cut_mdat(path: Path) -> None:
    """Set the size of an mdat box that the end of `path` cuts off to the bytes it has.

    Without it, a reader of the binary join takes the header of the next block as media data and loses that block.
    """
    size, at = path.stat().st_size, 0
    with suppress(ValueError, OverflowError), open(path, "r+b") as f:
        for kind, _ in read_top_boxes(f):
            if kind == b"mdat" and f.tell() > size:
                f.seek(at)
                f.write((size - at).to_bytes(4, "big"))
                return
            at = f.tell()


class HLS:
    SUPP_CODECS_RE = re.compile(r'SUPPLEMENTAL-CODECS="([^"]+)"', re.IGNORECASE)

    def __init__(
        self,
        manifest: M3U8,
        session: Session | RnetSession | None = None,
        url: str | None = None,
        raw_text: str | None = None,
    ) -> None:
        if not manifest:
            raise ValueError("HLS manifest must be provided.")
        if not isinstance(manifest, M3U8):
            raise TypeError(f"Expected manifest to be a {M3U8}, not {manifest!r}")
        if not manifest.is_variant:
            raise ValueError("Expected the M3U(8) manifest to be a Variant Playlist.")

        self.manifest = manifest
        self.session = session or run_proxy.fallback_session()
        self.url = url
        self.raw_text = raw_text

    @classmethod
    def from_url(cls, url: str, session: Session | RnetSession | None = None, **args: Any) -> HLS:
        if not url:
            raise requests.URLRequired("HLS manifest URL must be provided.")
        if not isinstance(url, str):
            raise TypeError(f"Expected url to be a {str}, not {url!r}")

        if not session:
            session = run_proxy.fallback_session()
        elif not isinstance(session, (Session, RnetSession)):
            raise TypeError(f"Expected session to be a {Session} or {RnetSession}, not {session!r}")

        res = session.get(url, **args)

        if not isinstance(res, (requests.Response, RnetResponse)):
            raise TypeError(f"Expected response to be a requests.Response or rnet.Response, not {type(res)}")
        if not res.ok:
            raise requests.ConnectionError("Failed to request the M3U(8) document.", response=res)  # type: ignore[arg-type]
        content = utf8_text(res)

        master = m3u8.loads(content, uri=url)

        log_event(
            "manifest_hls_fetch",
            level="DEBUG",
            message=f"Fetched HLS manifest ({len(content)} bytes)",
            context={"url": safe_display_url(url), "size": len(content)},
        )

        return cls(master, session, url=url, raw_text=content)

    @classmethod
    def from_text(cls, text: str, url: str) -> HLS:
        if not text:
            raise ValueError("HLS manifest Text must be provided.")
        if not isinstance(text, str):
            raise TypeError(f"Expected text to be a {str}, not {text!r}")

        if not url:
            raise requests.URLRequired("HLS manifest URL must be provided for relative path computations.")
        if not isinstance(url, str):
            raise TypeError(f"Expected url to be a {str}, not {url!r}")

        master = m3u8.loads(text, uri=url)

        return cls(master, raw_text=text)

    def supplemental_codecs_by_uri(self) -> dict[str, str]:
        """Map each variant URI to its SUPPLEMENTAL-CODECS value.

        python-m3u8 drops this attribute, so we re-parse the raw text to recover it for
        Dolby Vision composite detection (dvh1.08.x advertised only in SUPPLEMENTAL-CODECS
        while primary CODECS stays plain hvc1).
        """
        if not self.raw_text:
            return {}
        out: dict[str, str] = {}
        lines = self.raw_text.splitlines()
        for i, line in enumerate(lines):
            if not line.startswith("#EXT-X-STREAM-INF"):
                continue
            supp_match = self.SUPP_CODECS_RE.search(line)
            if not supp_match:
                continue
            for j in range(i + 1, len(lines)):
                uri = lines[j].strip()
                if uri and not uri.startswith("#"):
                    out[uri] = supp_match.group(1)
                    break
        return out

    @staticmethod
    def select_audio_codec(candidates: list[tuple[str, Audio.Codec]] | None, uri: str | None) -> Audio.Codec | None:
        """
        Choose the Audio Codec of one rendition from the codecs its variant declares.

        EXT-X-STREAM-INF lists every codec of the variant, so a GROUP-ID holding
        renditions of more than one codec gives no per-rendition answer. Packagers that do
        this name the codec in the rendition URI, so match on that first.

        The codec must sit between delimiters: a plain substring test reads "ec-3" out of
        a hex UUID, and "ac-3" out of the "eac-3" that names an E-AC-3 rendition. Longer
        codecs match first so one cannot take the place of another it contains, and the
        match reads the path only, so a query string cannot decide a codec.

        A rendition that names no codec falls back to the first codec its group declares.
        The caller collects those highest-bandwidth variant first, so the fallback is the
        top rung's codec, which keeps a premium rendition reachable rather than hiding it
        behind a lossy label.
        """
        if not candidates:
            return None
        if len(candidates) > 1:
            path = urlparse(uri or "").path.lower()
            for mime, codec in sorted(candidates, key=lambda c: len(c[0]), reverse=True):
                if re.search(rf"(?<![a-z0-9]){re.escape(mime)}(?![a-z0-9])", path):
                    return codec
            log_event(
                "manifest_hls_audio_codec_guess",
                level="DEBUG",
                message=f"No codec named in the rendition path, assuming {candidates[0][1].value}",
                context={"declared": [mime for mime, _ in candidates], "uri": safe_display_url(uri or "")},
            )
        return candidates[0][1]

    def renditions(self) -> list[list[m3u8.Media]]:
        """The media entries of each rendition, in the order of the master, that of the lowest audio group first.

        Groups of one TYPE must have the same members (RFC 8216 4.3.4.1.1), so a master can list one file in several
        groups, and it does not say for which one the file was encoded. The lowest group is the one with the lowest
        variant BANDWIDTH, whose GROUP-ID is the least likely to overstate the file. The name of the group settles a
        tie, so the track id does not follow the order of the entries.
        """
        highest_first = sorted(self.manifest.playlists, key=lambda p: p.stream_info.bandwidth, reverse=True)
        bandwidths = {p.stream_info.audio: p.stream_info.bandwidth for p in highest_first}

        shared: dict[tuple[str, ...], list[m3u8.Media]] = {}
        for media in self.manifest.media:
            if media.uri:
                key = tuple(
                    getattr(media, attribute) or ""
                    for attribute in ("type", "uri", "language", "name", "channels", "characteristics", "forced")
                )
                shared.setdefault(key, []).append(media)
        return [
            sorted(copies, key=lambda m: (bandwidths.get(m.group_id, math.inf), m.group_id or ""))
            for copies in shared.values()
        ]

    def variants(self) -> list[tuple[m3u8.Playlist, str | None]]:
        """The variant of each playlist URI, in the order of the master, with the REQ-VIDEO-LAYOUT of any copy.

        A master can list one playlist once for each audio group, with other AUDIO, BANDWIDTH and audio CODECS. The
        line with the lowest BANDWIDTH is the nearest to the video alone, at the position of the first copy; the first
        in the order of the master settles a tie.
        """
        video_layouts = [
            (raw.get("stream_info") or {}).get("req_video_layout")
            for raw in (getattr(self.manifest, "data", None) or {}).get("playlists", [])
        ]
        shared: dict[str, list[tuple[m3u8.Playlist, str | None]]] = {}
        for playlist, video_layout in zip(self.manifest.playlists, video_layouts, strict=False):
            shared.setdefault(urljoin(playlist.base_uri, playlist.uri), []).append((playlist, video_layout))
        return [
            (
                min(copies, key=lambda c: c[0].stream_info.bandwidth or 0)[0],
                next((layout for _, layout in copies if layout), None),
            )
            for copies in shared.values()
        ]

    def to_tracks(self, language: str | Language | None) -> Tracks:
        """
        Convert a Variant Playlist M3U(8) document to Video, Audio and Subtitle Track objects.

        Parameters:
            language: Language you expect the Primary Track to be in.

        All Track objects' URL will be to another M3U(8) document. However, these documents
        will be Invariant Playlists and contain the list of segments URIs among other metadata.
        A variant or a media entry that the master lists twice with the same attributes gets one track, and so do a
        playlist that several variants share (see variants) and a rendition that several groups share (see renditions).
        A CHANNELS coding identifier ATMOS marks Atmos (Dolby AC-4 HLS spec, Online Delivery Kit 1.5: "2/IMSA,ATMOS").
        """
        session_keys = list(self.manifest.session_keys or [])
        if not session_keys:
            session_keys = HLS.parse_session_data_keys(self.manifest, self.session)

        session_drm = HLS.get_all_drm(session_keys)

        audio_codecs_by_group_id: dict[str, list[tuple[str, Audio.Codec]]] = {}
        for playlist in sorted(self.manifest.playlists, key=lambda p: p.stream_info.bandwidth or 0, reverse=True):
            audio_group = playlist.stream_info.audio
            if not (audio_group and playlist.stream_info.codecs):
                continue
            known = audio_codecs_by_group_id.setdefault(audio_group, [])
            seen = {mime for mime, _ in known}
            for token in playlist.stream_info.codecs.split(","):
                mime = token.strip().split(".")[0].lower()
                if mime in seen:
                    continue
                try:
                    known.append((mime, Audio.Codec.from_mime(mime)))
                except ValueError:
                    continue
                seen.add(mime)

        cc_by_group_id: dict[str, list[dict[str, Any]]] = {}
        cc_entries: set[str] = set()
        for media in self.manifest.media:
            if media.type == "CLOSED-CAPTIONS" and str(media) not in cc_entries:
                cc_entries.add(str(media))
                cc_by_group_id.setdefault(media.group_id, []).append(
                    {
                        "language": media.language,
                        "name": media.name,
                        "instream_id": media.instream_id,
                        "characteristics": media.characteristics,
                    }
                )
        tracks = Tracks()
        skipped = 0

        supplemental_codecs = self.supplemental_codecs_by_uri()

        for playlist, video_layout in self.variants():
            variant = str(playlist)
            video_codec: Video.Codec | None = None
            audio_codec: Audio.Codec | None = None
            primary_track_type: type[Audio] | type[Video]
            try:
                # TODO: Any better way to figure out the primary track type?
                if playlist.stream_info.codecs:
                    video_codec = Video.Codec.from_codecs(playlist.stream_info.codecs)
            except ValueError:
                with suppress(ValueError):
                    audio_codec = Audio.Codec.from_codecs(playlist.stream_info.codecs)
                if audio_codec is None or playlist.stream_info.resolution:
                    logging.getLogger("HLS").warning(
                        f"Skipped HLS variant '{safe_display_url(playlist.uri)}': "
                        f"unsupported codec '{playlist.stream_info.codecs}'"
                    )
                    skipped += 1
                    continue
                primary_track_type = Audio
            else:
                primary_track_type = Video

            primary_has_dv = Video.has_dv_codec(playlist.stream_info.codecs)

            video_range = (
                Video.Range.DV if primary_has_dv else Video.Range.from_m3u_range_tag(playlist.stream_info.video_range)
            )
            # DV-composite track: primary codec is plain HEVC but SUPPLEMENTAL-CODECS advertises
            # a DV codec. Range stays whatever VIDEO-RANGE signaled (HDR10/HLG/SDR); DVFixup will
            # restore DV signaling post-download. HDR10+ SEI in an HDR10 track is found later by the
            # core HDR10+ probe.
            dv_compatible_bitstream = primary_track_type is Video and Video.is_dv_composite(
                video_codec, playlist.stream_info.codecs, supplemental_codecs.get(playlist.uri)
            )

            tracks.add(
                primary_track_type(
                    id_=hex(crc32(variant.encode()))[2:],
                    url=urljoin(playlist.base_uri, playlist.uri),
                    codec=cast(Any, video_codec or audio_codec),
                    language=language,  # HLS manifests do not seem to have language info
                    is_original_lang=True,  # TODO: All we can do is assume Yes
                    bitrate=playlist.stream_info.average_bandwidth or playlist.stream_info.bandwidth,
                    descriptor=Video.Descriptor.HLS,
                    drm=session_drm,
                    data={"hls": {"playlist": playlist}},
                    **(
                        dict(
                            range_=video_range,
                            width=playlist.stream_info.resolution[0] if playlist.stream_info.resolution else None,
                            height=playlist.stream_info.resolution[1] if playlist.stream_info.resolution else None,
                            fps=playlist.stream_info.frame_rate,
                            closed_captions=cc_by_group_id.get(
                                (playlist.stream_info.closed_captions or "").strip('"'), []
                            ),
                            dv_compatible_bitstream=dv_compatible_bitstream,
                            stereo=Video.is_stereo(
                                playlist.stream_info.codecs, supplemental_codecs.get(playlist.uri), video_layout
                            ),
                        )
                        if primary_track_type is Video
                        else {}
                    ),
                )
            )

        for copies in self.renditions():
            media = copies[0]
            entry = str(media)
            joc = 0
            atmos = False
            track_type: type[Audio] | type[Subtitle]
            if media.type == "AUDIO":
                track_type = Audio
                # BIT-DEPTH and SAMPLE-RATE (RFC 8216bis), which the m3u8 library keeps in extras
                resolution = {
                    k: int(v) for k in ("bit_depth", "sample_rate") if str(v := media.extras.get(k, "")).isdecimal()
                }
                declared = next((c for m in copies if (c := audio_codecs_by_group_id.get(m.group_id))), None)
                codec: Any = HLS.select_audio_codec(declared, media.uri)
                if media.channels:
                    # the channel count, then /-separated coding (JOC) and usage identifiers (RFC 8216bis)
                    count, *identifiers = media.channels.split("/")
                    coding = identifiers[0].split(",") if identifiers else []
                    atmos = "ATMOS" in coding
                    if "JOC" in coding:
                        joc = int(count)
                        media.channels = "5.1"
                    else:
                        media.channels = Audio.channels_from_count(count)
                    for copy in copies:
                        copy.channels = media.channels
            else:
                track_type = Subtitle
                codec = Subtitle.Codec.WebVTT  # assuming WebVTT, codec info isn't shown

            track_lang = next(
                (
                    Language.get(option)
                    for x in (media.language, language)
                    for option in [(str(x) or "").strip()]
                    if tag_is_valid(option) and not option.startswith("und")
                ),
                None,
            )
            if not track_lang:
                raise missing_language("an HLS media", language)

            tracks.add(
                track_type(
                    id_=hex(crc32(entry.encode()))[2:],
                    url=urljoin(media.base_uri, media.uri),
                    codec=codec,
                    language=track_lang,  # HLS media may not have language info, fallback if needed
                    is_original_lang=bool(language and is_close_match(track_lang, [language])),
                    descriptor=Audio.Descriptor.HLS,
                    drm=session_drm if media.type == "AUDIO" else None,
                    data={"hls": {"media": media}},
                    **(
                        dict(
                            bitrate=0,  # TODO: M3U doesn't seem to state bitrate?
                            channels=media.channels,
                            joc=joc,
                            extra={"atmos": True} if atmos else None,
                            descriptive="public.accessibility.describes-video" in (media.characteristics or ""),
                            **resolution,
                        )
                        if track_type is Audio
                        else dict(
                            forced=media.forced == "YES",
                            sdh="public.accessibility.describes-music-and-sound" in (media.characteristics or ""),
                        )
                        if track_type is Subtitle
                        else {}
                    ),
                )
            )

        for video in tracks.videos:
            has_resolution = video.width and video.height
            has_codec = video.codec is not None
            if has_resolution and has_codec:
                continue
            assert isinstance(video.url, str)
            try:
                probe = HLS.probe_ts_info(video.url, self.session)
                if probe:
                    width, height, probed_codec = probe
                    if not has_resolution:
                        video.width, video.height = width, height
                    if not has_codec:
                        video.codec = probed_codec
            # best-effort probe over network + ffprobe; the track stays usable without it
            except Exception as e:
                logging.getLogger("HLS").debug(f"TS probe failed for {video.url}: {e!r}")

        if skipped and not tracks:
            raise ValueError(f"No HLS variant has a supported codec: {skipped} skipped")

        if self.url:
            tracks.manifest_url = self.url

        log_event(
            "manifest_hls_parse",
            level="INFO",
            message=(
                f"Parsed HLS manifest: {len(tracks.videos)} video, "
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
    def probe_ts_info(
        variant_url: str, session: Session | RnetSession | None = None
    ) -> tuple[int, int, Video.Codec] | None:
        """Probe the first TS segment of a variant playlist to extract resolution and codec."""
        if not session:
            session = run_proxy.fallback_session()

        res = session.get(variant_url)
        variant = m3u8.loads(utf8_text(res), uri=variant_url)
        if not variant.segments:
            return None

        seg_uri = urljoin(variant_url, variant.segments[0].uri)

        # Download only the first 8KB: SPS is always near the start of the first TS packet
        res = unrecorded(session, "get", seg_uri, headers={"Range": "bytes=0-8191"})
        data = res.content

        return HLS.parse_ts_video_info(data)

    @staticmethod
    def parse_ts_video_info(data: bytes) -> tuple[int, int, Video.Codec] | None:
        """Parse H.264/H.265 NAL units from TS segment data to extract resolution and codec."""

        class _BitReader:
            def __init__(self, buf: bytes) -> None:
                self.data = buf
                self.pos = 0

            def bits(self, n: int) -> int:
                val = 0
                for _ in range(n):
                    val = (val << 1) | ((self.data[self.pos >> 3] >> (7 - (self.pos & 7))) & 1)
                    self.pos += 1
                return val

            def ue(self) -> int:
                zeros = 0
                while self.bits(1) == 0:
                    zeros += 1
                return (1 << zeros) - 1 + self.bits(zeros) if zeros else 0

            def se(self) -> int:
                val = self.ue()
                return (val + 1) // 2 if val & 1 else -(val // 2)

        # H.264: NAL type 7 (SPS), identified by byte & 0x1F == 7
        # H.265: NAL type 33 (SPS), identified by (byte >> 1) & 0x3F == 33
        # Find SPS NAL unit via start code
        for i in range(len(data) - 4):
            start3 = data[i : i + 3] == b"\x00\x00\x01"
            start4 = data[i : i + 4] == b"\x00\x00\x00\x01"
            if not start3 and not start4:
                continue
            offset = i + (4 if start4 else 3)
            if offset >= len(data):
                continue

            nal_byte = data[offset]
            h264_type = nal_byte & 0x1F
            h265_type = (nal_byte >> 1) & 0x3F

            # H.264 SPS (NAL type 7)
            if h264_type == 7:
                sps = data[offset : offset + 64]
                if len(sps) < 5:
                    continue
                try:
                    r = _BitReader(sps[1:])  # skip NAL header byte
                    profile = r.bits(8)
                    r.bits(8)  # constraint flags
                    r.bits(8)  # level
                    r.ue()  # sps_id

                    if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134):
                        chroma = r.ue()
                        if chroma == 3:
                            r.bits(1)
                        r.ue()  # bit_depth_luma
                        r.ue()  # bit_depth_chroma
                        r.bits(1)  # qpprime_y_zero_transform_bypass
                        if r.bits(1):  # scaling_matrix_present
                            for j in range(6 if chroma != 3 else 12):
                                if r.bits(1):
                                    last = 8
                                    for _ in range(16 if j < 6 else 64):
                                        if last != 0:
                                            last = (last + r.se()) & 0xFF

                    r.ue()  # log2_max_frame_num
                    poc_type = r.ue()
                    if poc_type == 0:
                        r.ue()
                    elif poc_type == 1:
                        r.bits(1)
                        r.se()
                        r.se()
                        for _ in range(r.ue()):
                            r.se()

                    r.ue()  # max_num_ref_frames
                    r.bits(1)  # gaps_in_frame_num

                    w_mbs = r.ue() + 1
                    h_map = r.ue() + 1
                    frame_mbs_only = r.bits(1)
                    if not frame_mbs_only:
                        r.bits(1)
                    r.bits(1)  # direct_8x8_inference

                    cl = cr = ct = cb = 0
                    if r.bits(1):  # crop
                        cl, cr, ct, cb = r.ue(), r.ue(), r.ue(), r.ue()

                    width = w_mbs * 16 - (cl + cr) * 2
                    height = (2 - frame_mbs_only) * h_map * 16 - (ct + cb) * 2
                    return (width, height, Video.Codec.AVC)
                except (IndexError, ValueError):
                    continue

            # H.265 SPS (NAL type 33)
            elif h265_type == 33:
                sps = data[offset : offset + 128]
                if len(sps) < 10:
                    continue
                try:
                    r = _BitReader(sps[2:])  # skip 2-byte NAL header
                    r.bits(4)  # sps_video_parameter_set_id
                    max_sub_layers = r.bits(3)
                    r.bits(1)  # sps_temporal_id_nesting

                    # profile_tier_level
                    r.bits(2)  # general_profile_space
                    r.bits(1)  # general_tier
                    r.bits(5)  # general_profile_idc
                    r.bits(32)  # general_profile_compatibility_flags
                    r.bits(48)  # general_constraint_indicator_flags
                    r.bits(8)  # general_level_idc
                    sub_layer_flags = []
                    for _ in range(max_sub_layers - 1):
                        sub_layer_flags.append((r.bits(1), r.bits(1)))
                    if max_sub_layers - 1 > 0:
                        for _ in range(8 - (max_sub_layers - 1)):
                            r.bits(2)
                    for profile_present, level_present in sub_layer_flags:
                        if profile_present:
                            r.bits(2 + 1 + 5 + 32 + 48 + 8)
                        if level_present:
                            r.bits(8)

                    r.ue()  # sps_seq_parameter_set_id
                    chroma = r.ue()
                    if chroma == 3:
                        r.bits(1)

                    width = r.ue()
                    height = r.ue()

                    if r.bits(1):  # conformance_window
                        cl = r.ue()
                        cr = r.ue()
                        ct = r.ue()
                        cb = r.ue()
                        sub_w = 2 if chroma in (1, 2) else 1
                        sub_h = 2 if chroma == 1 else 1
                        width -= (cl + cr) * sub_w
                        height -= (ct + cb) * sub_h

                    return (width, height, Video.Codec.HEVC)
                except (IndexError, ValueError):
                    continue

        return None

    @staticmethod
    def fetch_init_section(
        session: Session | RnetSession,
        init_section: m3u8.model.InitializationSection,
    ) -> bytes:
        """Download an EXT-X-MAP init segment; a BYTERANGE with no offset starts at byte 0."""
        if init_section.byterange:
            init_range_header = {"Range": f"bytes={HLS.calculate_byte_range(init_section.byterange)}"}
        else:
            init_range_header = {}

        res = unrecorded(session, "get", urljoin(init_section.base_uri, init_section.uri), headers=init_range_header)

        if not isinstance(res, (requests.Response, RnetResponse)):
            raise TypeError(f"Expected response to be requests.Response or rnet.Response, not {type(res)}")
        res.raise_for_status()
        return res.content

    @staticmethod
    def download_track(track: AnyTrack, ctx: DownloadContext) -> None:
        session = ctx.ensure_session()
        save_path = ctx.save_path
        save_dir = ctx.save_dir
        progress = ctx.progress
        cdm = ctx.cdm

        if ctx.proxy:
            if isinstance(session, Session):
                session.proxies.update({"all": ctx.proxy})

        log = logging.getLogger("HLS")
        assert isinstance(track.url, str)

        text = track.held_playlist()
        if text is None:
            text = track.take_playlist(session)
        if text is not None:
            master = m3u8.loads(text, uri=track.url)
        else:
            response = session.get(track.url)
            if not isinstance(response, (requests.Response, RnetResponse)):
                raise TypeError(f"Expected response to be a requests.Response or rnet.Response, not {type(response)}")
            if not response.ok:
                raise click.ClickException(f"Failed to request the invariant M3U8 playlist: {response.status_code}")

            master = m3u8.loads(utf8_text(response), uri=track.url)

        if not master.segments:
            raise click.ClickException("Track's HLS playlist has no segments, expecting an invariant M3U8 playlist.")

        unwanted_segments = [
            segment for segment in master.segments if callable(track.OnSegmentFilter) and track.OnSegmentFilter(segment)
        ]
        hls_data = track.data.setdefault("hls", {})
        if hls_data.get("unwanted_segments") and not unwanted_segments:
            log.warning(
                f"None of the {len(hls_data['unwanted_segments'])} segments the export drops is in the "
                f"playlist of {track.id}; the download keeps every segment"
            )
        hls_data["unwanted_segments"] = [s.absolute_uri for s in unwanted_segments]

        if config.sample:
            content = [segment for segment in master.segments if segment not in unwanted_segments]
            starts = list(accumulate((segment.duration or 0 for segment in content[:-1]), initial=0.0))
            del content[track.sample_slice(starts, window=config.sample)]
            unwanted_segments += content

        wanted_segments = [seg for seg in master.segments if seg not in unwanted_segments]
        packed = isinstance(track, Audio) and not any(segment.init_section for segment in wanted_segments)
        if ctx.on_segments:
            ctx.on_segments(track, wanted_segments)

        from unshackle.core.manifests.hls_key_plan import HlsKeyPlan  # a module-level import would be circular

        inits: dict[InitAt, bytes | None] = {}
        read_init = HLS.init_reader(master, session, inits)
        signalled: dict[InitAt, bytes] = {}

        def init_bytes(section: m3u8.model.InitializationSection) -> bytes:
            """The bytes of an init segment, which raises when its request fails; each init segment is read once.

            ``block_starts`` compares the bytes of the server, so ``inits`` holds them with no dvvC box.
            """
            at = init_at(section)
            if at not in signalled:
                data = inits[at] = inits.get(at) or HLS.fetch_init_section(session, section)
                first = next((u for u, s in zip(urls, wanted_segments, strict=True) if s.init_section == section), None)
                signalled[at] = signal_dv(track, data, first, session) if first else data
            return signalled[at]

        plan = HlsKeyPlan.build(master, wanted_segments, track, cdm, bool(ctx.fairplay_bridge), read_init, session)
        plan.license(ctx)
        session_drm = plan.drm

        if DOWNLOAD_LICENCE_ONLY.is_set():
            plan.license_later(ctx)
            progress(downloaded="[yellow]SKIPPED")
            return

        plan.check_keys(ctx)

        single_init = plan.single_init(wanted_segments)
        splits = block_starts(wanted_segments, plan.keys, read_init)
        cenc = isinstance(session_drm, (Widevine, PlayReady))
        short = all((segment.duration or 0) <= LONGEST_SEGMENT for segment in wanted_segments)
        joins = (
            bool(splits)
            and isinstance(track, Video)
            and not config.continue_downloads
            and plan.single_init(wanted_segments, blocks=True)
            and (session_drm is None or (cenc and short and str(config.decryption).lower() == "boltcutter"))
            and engine_merges(track)
            and len(CipherKids(read_init(wanted_segments[0].init_section) or b"").moov.timescales) == 1
        )
        merges = engine_merges(track) and not isinstance(track, Subtitle) and not packed and (joins or not splits)
        cenc_engine = merges and (single_init or joins) and (session_drm is None or cenc)
        use_segment_decrypt = (
            isinstance(session_drm, (Widevine, PlayReady, CustomDRM, SampleAES))
            and can_use(session_drm, config.decryption, engine=cenc_engine)
            and (single_init or joins)
        )
        use_rolling_merge = (
            config.merge_segments
            and single_init
            and not isinstance(track, Subtitle)
            and (session_drm is None or isinstance(session_drm, (Widevine, PlayReady)) or use_segment_decrypt)
        )
        aes_engine = (
            merges
            and config.decrypt_segments
            and str(config.decryption).lower() == "boltcutter"
            and 0 in plan.keys
            and all(key is not None and key.method == "AES-128" for key in plan.keys.values())
            and all(segment.init_section == wanted_segments[0].init_section for segment in wanted_segments)
            and (wanted_segments[0].init_section is None or len(plan.keys) == 1)
        )

        total_segments = len(master.segments) - len(unwanted_segments)
        progress(total=total_segments)

        urls: list[dict[str, Any]] = []
        segment_durations: list[int] = []

        range_offset = 0
        for segment in master.segments:
            if segment.byterange:
                byte_range = HLS.calculate_byte_range(segment.byterange, range_offset)
                range_offset = int(byte_range.split("-")[1]) + 1
            else:
                byte_range = None

            if segment in unwanted_segments:
                continue

            segment_durations.append(int(segment.duration))

            urls.append(
                {
                    "url": urljoin(segment.base_uri, segment.uri),
                    "headers": {"Range": f"bytes={byte_range}"} if byte_range else {},
                }
            )

        track.data["hls"]["segment_durations"] = segment_durations

        segment_save_dir = save_dir / "segments"

        map_data: tuple[m3u8.model.InitializationSection, bytes] | None = None
        init_section = (
            wanted_segments[0].init_section if use_segment_decrypt or use_rolling_merge or aes_engine or joins else None
        )
        if init_section:
            init_content = init_bytes(init_section)
            map_data = (init_section, init_content)
            use_segment_decrypt = use_segment_decrypt and can_use(
                session_drm, config.decryption, init_content, cenc_engine
            )

        media_sequence_start = getattr(master, "media_sequence", None) or 0

        def segment_iv(drm: ClearKey, key: m3u8.Key | None, index: int) -> bytes:
            """The IV of wanted segment ``index``: of the tag or the licence, else its media sequence number (RFC 8216 §5.2)."""
            if (isinstance(drm, SampleAES) and drm.licence_iv) or (key and key.iv):
                return drm.iv
            seq = getattr(wanted_segments[index], "media_sequence", None)
            return int(media_sequence_start + index if seq is None else seq).to_bytes(16, "big")

        filename = f"{{i:0{len(str(len(urls)))}}}{{ext}}"
        first = staging(save_dir)
        if use_segment_decrypt and map_data:
            durations = [segment.duration or 0.0 for segment in wanted_segments]
            prove_first(track, ctx, session, session_drm, map_data[1], urls, filename, first, durations)

        retime = partial(join_or_cut, starts=splits, folder=segment_save_dir) if joins else None
        engine = Engine(map_data[1] if map_data else None, retime=retime) if cenc_engine else None
        if engine and use_segment_decrypt:
            if str(config.decryption).lower() == "boltcutter":
                engine.drm = session_drm
                use_segment_decrypt = False
            else:
                engine = None
        elif aes_engine and (pairs := HLS.aes_pairs(plan, ctx, wanted_segments, splits, segment_iv)):
            engine = Engine(map_data[1] if map_data else None, aes=[pair for pair in pairs if pair])

        segment_decrypter: SegmentPool | None = None
        if use_segment_decrypt:
            init = map_data[1] if map_data else b""
            ivs = (
                [segment_iv(session_drm, plan.first, i) for i in range(len(wanted_segments))]
                if isinstance(session_drm, SampleAES)
                else []
            )
            segment_decrypter = make_decrypter(session_drm, init, save_dir.parent, ctx.max_workers, ivs)
        elif (
            engine is None
            and config.decrypt_segments
            and not packed
            and not isinstance(track, Subtitle)
            and any(plan.keys.values())
            and all(key is None or key.method == "AES-128" for key in plan.keys.values())
            and (pairs := HLS.aes_pairs(plan, ctx, wanted_segments, splits, segment_iv))
        ):
            segment_decrypter = AES128Decrypter(pairs, ctx.max_workers)

        kids = engine.kids if engine and engine.drm else (segment_decrypter.kids if segment_decrypter else None)
        store = SegmentStore(track, save_dir, save_path)
        store.open(
            track.url,
            [(url["url"], url["headers"].get("Range")) for url in urls],
            # media_sequence feeds AES IVs; total_segments pins the OnSegmentFilter verdict (shifts every index)
            extra=[str(getattr(master, "media_sequence", None) or 0), str(total_segments)],
            mode=DownloadMode(
                segment_keys=segment_decrypter.track_keys if segment_decrypter else engine.keys if engine else (),
                kids=kids,
                rolling_merge=use_rolling_merge or bool(engine),
                drm=session_drm,
                aes128=any(key and key.method == "AES-128" for key in (master.keys or [])),
            ),
        )
        segment_save_dir.mkdir(exist_ok=True)
        adopt_first(first, segment_save_dir, store)

        log_event(
            "manifest_hls_download_start",
            level="DEBUG",
            message="Starting HLS manifest download",
            context={
                "track_id": getattr(track, "id", None),
                "track_type": track.__class__.__name__,
                "total_segments": total_segments,
                "has_drm": bool(session_drm),
                "drm_type": drm_type_name(session_drm) if session_drm else None,
                "save_path": str(save_path),
            },
        )

        merger, decrypted_init = fetch_segments(
            track,
            ctx,
            session,
            "HLS",
            urls,
            segment_save_dir,
            filename,
            store,
            rolling=use_rolling_merge,
            init=map_data[1] if map_data else None,
            append=append_packed_audio if packed else None,
            decrypter=segment_decrypter,
            engine=engine,
        )

        store.merging()

        if merger:
            check_merged(merger, total_segments, track, "HLS", store)
            check_boxes(track, ctx, save_path)
            store.complete()
            log_event(
                "manifest_hls_download_complete",
                level="DEBUG",
                message="HLS download complete, segments appended during the download",
                context={
                    "track_id": getattr(track, "id", None),
                    "track_type": track.__class__.__name__,
                    "save_dir": str(save_dir),
                    "segments_found": merger.merged,
                    "rolling_merge": True,
                    "downloader": "requests",
                },
            )
            if engine and engine.aes:
                for drm in {id(drm): drm for drm, _ in engine.aes}.values():
                    events.emit(events.Types.TRACK_DECRYPTED, track=track, drm=drm, segment=None)
                track.drm = None
                complete_track(track, ctx, None, store)
            else:
                complete_track(
                    track, ctx, session_drm, store, decrypt=not segment_decrypter and not merger.decrypted, kids=kids
                )
            return

        progress(total=total_segments, completed=0, downloaded="Merging")

        name_len = len(str(total_segments))
        files = {index: path for path in segment_save_dir.iterdir() if (index := segment_index(path)) is not None}
        if engine and engine.cut:
            files = {index: segment_save_dir / f"{index}.mp4" for index in range(total_segments)}

        keep: Append = partial(append_segment, is_text_subtitle=False)
        plain: Append = append_packed_audio if packed else keep
        if isinstance(track, Subtitle) and track.codec not in (Subtitle.Codec.fVTT, Subtitle.Codec.fTTML):
            plain = partial(append_segment, is_text_subtitle=True)
        sample_pool: SampleAESDecrypter | None = None
        cleared = segment_decrypter or (engine if engine and engine.cut and engine.decrypts else None)

        def merge(to: Path, parts: list[tuple[Path, Append]], head: bytes = b"") -> None:
            """Write `head` and then each part with its append to `to`, and remove the parts."""
            store.rewriting()
            path, append = parts[0]
            if (
                len(parts) == 1
                and not head
                and (append is keep or (append is append_packed_audio and not leading_id3(path)))
            ):
                try:
                    os.replace(path, to)
                    return
                except OSError:
                    pass
            with open(to, "wb") as x:
                x.write(head)
                for path, append in parts:
                    append(x, path)
                    x.flush()
                    path.unlink()

        def decrypt(run: Run, drm: DRM_T, paths: list[Path], init: bytes) -> Path:
            """Decrypt the segment files `paths` of a run into one file behind `init`, and return that file.

            A whole-span decrypter reads the merged ciphertext, so packed audio keeps its ID3 tags there and the caller
            appends the file with `plain`. Any other cipher decrypts each segment before the merge, because each one
            can carry its own padding and IV, and the merge appends each one with `plain`.
            """
            nonlocal sample_pool
            name = f"{str(run.start).zfill(name_len)}-{str(run.end - 1).zfill(name_len)}"
            merged = segment_save_dir / f"{name}{get_extension(wanted_segments[run.end - 1].uri) or ''}"
            if decrypts_spans(drm):
                licence = ctx.span_licence(track, plan.span_drms(drm))
                merge(merged, [(path, keep) for path in paths], init)
                check_boxes(track, ctx, merged, drm)
                kids = cleared.kids if cleared else None
                cipher_map = kids.kid_map(merged, range(run.start, run.end)) if kids else None
                decrypt_track(
                    drm,
                    merged,
                    licence,
                    decrypt=not cleared,
                    track=track,
                    cipher_map=cipher_map,
                )
                check_decrypted(track, merged, drm)
            else:
                if not segment_decrypter:
                    store.rewriting()
                    if isinstance(drm, SampleAES):
                        sample_pool = sample_pool or SampleAESDecrypter(ctx.max_workers)
                        ivs = [segment_iv(drm, run.key, i) for i in range(run.start, run.end)]
                        sample_pool.decrypt_span(drm, paths, ivs)
                    else:
                        for i, path in enumerate(paths, run.start):
                            if isinstance(drm, ClearKey):
                                drm.iv = segment_iv(drm, run.key, i)
                            drm.decrypt(path)
                merge(merged, [(path, plain) for path in paths], init)
            events.emit(events.Types.TRACK_DECRYPTED, track=track, drm=drm, segment=merged)
            return merged

        blocks = merge_blocks(
            wanted_segments,
            splits,
            plan.keys,
            lead=HLS.decrypts_lead(session_drm, plan.keys, wanted_segments, files, init_bytes),
            own=isinstance(session_drm, CustomDRM) and (plan.first is None or decrypts_spans(session_drm)),
        )
        merged_blocks: list[Path] = []
        tag, in_force = plan.first, session_drm
        try:
            for number, block in enumerate(blocks):
                head = b""
                parts: list[tuple[Path, Append]] = []
                for run in block:
                    init = init_bytes(run.init) if run.init else b""
                    paths = [files[i] for i in range(run.start, run.end) if i in files]
                    if missing := run.end - run.start - len(paths):
                        raise ValueError(f"Missing {missing} of the segment files {run.start}-{run.end - 1}")
                    if run.clear:
                        in_force = None
                    elif run.key is None:
                        in_force = session_drm
                    elif run.key != tag:
                        map_data = (run.key_init, init_bytes(run.key_init)) if run.key_init else None
                        in_force = plan.switch(ctx, run.key, in_force, map_data)
                    tag = run.key
                    joined = plain if decrypts_spans(in_force) else keep
                    if in_force is None:
                        head = head or (clear_header(init) if run.clear else init)
                        parts += [(path, plain) for path in paths]
                    elif len(block) == 1:
                        parts.append((decrypt(run, in_force, paths, decrypted_init or init), joined))
                    else:
                        source = first_moof(paths[0])
                        merged = decrypt(run, in_force, paths, init)
                        append = HLS.append_run(merged, in_force, init, source)
                        if append:
                            head = head or clear_header(init)
                        parts.append((merged, append or joined))
                    progress(advance=run.end - run.start)
                merged_blocks.append(save_dir / f"{str(number).zfill(name_len)}{parts[-1][0].suffix}")
                merge(merged_blocks[-1], parts, head)
                check_boxes(track, ctx, merged_blocks[-1])
        finally:
            if sample_pool:
                sample_pool.close()

        log_event(
            "manifest_hls_download_complete",
            level="DEBUG",
            message="HLS download complete, preparing to merge",
            context={
                "track_id": getattr(track, "id", None),
                "track_type": track.__class__.__name__,
                "save_dir": str(save_dir),
                "save_dir_exists": save_dir.exists(),
                "segments_found": len(merged_blocks),
                "segment_files": [f.name for f in merged_blocks[:10]],
                "downloader": "requests",
            },
        )

        if not merged_blocks:
            error_msg = f"No segment files found in output directory: {save_dir}"
            all_contents = list(save_dir.iterdir()) if save_dir.exists() else []
            log_event(
                "manifest_hls_download_no_segments",
                level="ERROR",
                message=error_msg,
                context={
                    "track_id": getattr(track, "id", None),
                    "track_type": track.__class__.__name__,
                    "save_dir": str(save_dir),
                    "save_dir_exists": save_dir.exists(),
                    "directory_contents": [str(p) for p in all_contents],
                    "downloader": "requests",
                },
            )
            raise FileNotFoundError(error_msg)

        if len(merged_blocks) == 1:
            shutil.move(merged_blocks[0], save_path)
        else:
            progress(downloaded="Merging", completed=0, total=len(merged_blocks))
            if isinstance(track, (Video, Audio)):
                in_band = HLS.merge_segments(segments=merged_blocks, save_path=save_path, progress=progress)
                if isinstance(track, Video):
                    track.in_band_join = in_band
            else:
                append = HLS.discontinuity_append(track, wanted_segments, merged_blocks, splits)
                with open(save_path, "wb") as f:
                    for discontinuity_file in merged_blocks:
                        append(f, discontinuity_file)
                        f.flush()
                        os.fsync(f.fileno())
                        with suppress(OSError):
                            discontinuity_file.unlink()

        store.complete()

        if isinstance(session_drm, CustomDRM) and session_drm.plugin.mode == "segment":
            check_segments(track, save_path, session_drm)
        if session_drm:
            track.drm = None
        complete_track(track, ctx, None, store)

    @staticmethod
    def decrypts_lead(
        drm: DRM_T | None,
        keys: Keys,
        wanted_segments: list[Any],
        files: dict[int, Path],
        init_bytes: Callable[[m3u8.model.InitializationSection], bytes],
    ) -> bool:
        """Whether the decrypter of the first EXT-X-KEY tag also reads the segments before that tag.

        A segment cipher does not. A whole-span decrypter passes clear samples on, but shaka-packager refuses a clear
        fragment under an init segment with no clear sample entry. The last segment before the tag shows its kind.
        """
        if not decrypts_spans(drm):
            return False
        last = next((at for at, key in keys.items() if key), 0) - 1
        section = wanted_segments[last].init_section if last in files else None
        if section is None or not only_encrypted_entries(init_bytes(section)):
            return True
        return moof_still_encrypted(read_top_level_box(files[last], b"moof") or b"")

    @staticmethod
    def append_run(path: Path, drm: DRM_T, init: bytes, source: tuple[int | None, int | None]) -> Append | None:
        """The append that puts the decrypted run `path` behind the head of its block, without the init segment of the run.

        `source` is the `first_moof` of the run before its decryption: shaka-packager can renumber the track and move
        its timeline, and the clear segments of the block keep both. None for a file with no init segment to leave out.
        """
        if not decrypts_spans(drm):
            return partial(append_from, start=len(init)) if init else None
        track_id, start = first_moof(path)
        if track_id is None or not init:
            return None
        return partial(
            append_span,
            track_id=None if track_id == source[0] else source[0],
            shift=(source[1] or 0) - (start or 0),
        )

    @staticmethod
    def aes_pairs(
        plan: Any,
        ctx: DownloadContext,
        wanted_segments: list[Any],
        splits: list[int],
        segment_iv: Callable[[ClearKey, m3u8.Key | None, int], bytes],
    ) -> list[tuple[ClearKey, bytes] | None] | None:
        """The content key and the IV of each wanted segment, None for a clear one; this fetches the content keys now.

        None when a content key is no 16-byte AES-128 ClearKey: the segments then go to the decrypt after the download.
        """
        plan.fetch_keys(ctx)
        pairs: list[tuple[ClearKey, bytes] | None] = []
        for run in chain.from_iterable(merge_blocks(wanted_segments, splits, plan.keys)):
            drm = plan.switch(ctx, run.key, None, None) if run.key else None
            if drm and (type(drm) is not ClearKey or len(drm.key) != 16):
                return None
            pairs += [(drm, segment_iv(drm, run.key, i)) if drm else None for i in range(run.start, run.end)]
        return None if any(pair and len(pair[1]) != 16 for pair in pairs) else pairs

    @staticmethod
    def discontinuity_starts(wanted_segments: list[Any], starts: list[int]) -> list[float]:
        """Start in seconds of each block that download_track merges (`block_starts`), then the end."""
        ends = list(accumulate((segment.duration or 0 for segment in wanted_segments), initial=0.0))
        return [0.0, *(ends[i] for i in starts), ends[-1]]

    @staticmethod
    def discontinuity_append(
        track: AnyTrack, wanted_segments: list[Any], blocks: list[Path], starts: list[int]
    ) -> Append:
        """The append for merging subtitle blocks, each discontinuity placed at its playlist start when it restarts.

        A block that starts at an init change continues the timeline of the block before it, so it keeps that shift.
        rebase_webvtt_files rewrites WebVTT blocks before the merge; fVTT blocks merge through a PeriodRebase.
        """
        plain = partial(append_segment, is_text_subtitle=False)
        bounds = HLS.discontinuity_starts(wanted_segments, starts)
        if not isinstance(track, Subtitle) or len(bounds) != len(blocks) + 1:
            return plain
        edges = [0, *(block for block, i in enumerate(starts, 1) if wanted_segments[i].discontinuity), len(blocks)]
        if len(edges) < 3:
            return plain
        if track.codec == Subtitle.Codec.WebVTT:
            rebase_webvtt_files([blocks[a:b] for a, b in pairwise(edges)], [round(bounds[a] * 1000) for a in edges])
        elif track.codec == Subtitle.Codec.fVTT and (timescale := mdhd_timescale(blocks[0].read_bytes())):
            periods = {a: (bounds[a], bounds[b] - bounds[a], 0.0) for a, b in pairwise(edges)}
            return PeriodRebase(periods, timescale).append
        return plain

    @staticmethod
    def merge_segments(segments: list[Path], save_path: Path, progress: Any | None = None) -> bool:
        """
        Concatenate Segments using FFmpeg concat with binary fallback.

        FFmpeg concat reports nothing per segment, so progress only advances on the binary
        fallback, which copies one segment at a time. The concat demuxer keeps the hvcC of the first
        block only, so H.265 blocks with other parameter sets are first remuxed with them in band. The remux keeps
        the timestamps and fragments of each block, so the join gives the timeline that the audio blocks get.
        The MP4 muxer keeps a dvcC or dvvC box only with `-strict unofficial`.
        The concat demuxer starts each next file at the duration of the one before it, which FFmpeg counts from 0
        for a fragmented MP4. So when a block starts later, the script gives each block its length from its first
        to the next block's first presentation time.
        FFmpeg exits 0 when it stops at a block. A block that it cannot open loses its frames in any join, and a binary
        copy of blocks with other H.264 or H.265 parameter sets decodes wrong, so both raise ClickException. A block
        that it cannot read to the end takes the binary fallback.

        Returns True when the join took H.265 blocks with their parameter sets in band.
        """
        segment_dirs = set()
        for segment in segments:
            current_dir = segment.parent
            while current_dir.name:
                if current_dir.name.endswith("_segments"):
                    segment_dirs.add(current_dir)
                    break
                current_dir = current_dir.parent

        def cleanup_segments_and_dirs() -> None:
            """Clean up segments and directories after successful merge."""
            for segment in segments:
                with suppress(OSError):
                    segment.unlink(missing_ok=True)
            for segment_dir in segment_dirs:
                if segment_dir.exists():
                    try:
                        shutil.rmtree(segment_dir)
                    except OSError:
                        pass  # Directory cleanup failed, but merge succeeded

        if binaries.FFMPEG:
            demuxer_file = save_path.parent / f"ffmpeg_concat_demuxer_{save_path.stem}.txt"
            in_band: list[Path] = []
            try:
                sizes = [segment.stat().st_size for segment in segments]
                concat_timeout = 300 + sum(sizes) // (5 * 1024 * 1024)
                heads = [first_entry(segment) for segment in segments]
                kinds = {head[0] for head in heads if head}
                if b"soun" in kinds and len({head and audio_entry_config(head[1]) for head in heads}) > 1:
                    logging.getLogger("HLS").warning(
                        f"Audio codec config changes between the merge blocks of {save_path.name}: the join keeps the first"
                    )
                configs = [head and hevc_config(head[1]) for head in heads]
                if None not in configs and len(set(configs)) > 1:
                    in_band = [save_path.parent / f"ffmpeg_in_band_{save_path.stem}_{i}.mp4" for i in range(len(sizes))]
                    damaged = False
                    for segment, converted, size in zip(segments, in_band, sizes, strict=True):
                        damaged |= "applying bitstream filters" in run_join(
                            ["-i", str(segment)]
                            + "-map 0 -c copy -bsf:v hevc_mp4toannexb -tag:v hev1 -strict unofficial".split()
                            + "-copyts -avoid_negative_ts disabled -use_editlist 0 -movflags".split()
                            + ["frag_keyframe+empty_moov+default_base_moof+frag_discont+delay_moov", str(converted)],
                            timeout=300 + size // (5 * 1024 * 1024),
                        )
                    if damaged:
                        logging.getLogger("HLS").warning(f"FFmpeg dropped a damaged frame of {save_path.name}")
                listed = in_band or segments
                spans = [media_span(segment) for segment in listed]
                lengths: list[Fraction | None] = [None] * len(listed)
                if any(span and span[0] for span in spans):
                    lengths = [
                        Fraction(span[1] - span[0] - span[3], span[2]) + (Fraction(after[3], after[2]) if after else 0)
                        if span
                        else None
                        for span, after in zip(spans, [*spans[1:], None], strict=True)
                    ]
                elif not any(spans):
                    lengths = ts_lengths(listed)
                lines, at = [], Fraction(0)
                for segment, length in zip(listed, lengths, strict=True):
                    quoted = str(segment.absolute()).replace("'", r"'\''")
                    lines.append(f"file '{quoted}'")
                    if length is not None:
                        lines.append(f"duration {round((at + length) * 1_000_000) - round(at * 1_000_000)}us")
                        at += length
                demuxer_file.write_text(
                    "\n".join(lines),
                    encoding="utf-8",
                    newline="",
                )

                concat_start = time.monotonic()
                run_join(
                    ["-f", "concat", "-safe", "0", "-i", str(demuxer_file), "-map", "0", "-c", "copy"]
                    + (["-strict", "unofficial"] if b"vide" in kinds else [])
                    + [str(save_path)],
                    timeout=concat_timeout,
                )
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
                stderr = getattr(e, "stderr", None) or ""
                if isinstance(stderr, bytes):
                    stderr = stderr.decode("utf-8", "replace")
                logging.getLogger("HLS").debug(
                    f"FFmpeg concat failed ({e})" + (f": {stderr.strip()}" if stderr.strip() else "")
                )
                free = low_free_space(e)
                with suppress(OSError):
                    save_path.unlink(missing_ok=True)
                gave_up = isinstance(e, ToolFailed)
                avccs = {head and find_child_box(head[1], b"avcC") for head in heads} if gave_up else set()
                if in_band or (gave_up and UNOPENED in stderr) or len(avccs) > 1:
                    raise coded(
                        click.ClickException(
                            f"FFmpeg could not join the {len(segments)} merge blocks of {save_path.name}{free}"
                        ),
                        APIErrorCode.DOWNLOAD_ERROR,
                    ) from e
                if gave_up:
                    logging.getLogger("HLS").warning(f"FFmpeg stopped at a damaged merge block of {save_path.name}")
                    for segment in segments:
                        end_cut_mdat(segment)
            else:
                if progress:
                    progress(completed=len(segments))
                cleanup_segments_and_dirs()
                log_tool_run(
                    "ffmpeg concat segments",
                    "ffmpeg",
                    0,
                    duration_ms=round((time.monotonic() - concat_start) * 1000, 1),
                    segments=len(segments),
                    in_band=bool(in_band),
                    output_size=save_path.stat().st_size if save_path.exists() else 0,
                )
                return bool(in_band)
            finally:
                for temp in (demuxer_file, *in_band):
                    with suppress(OSError):
                        temp.unlink(missing_ok=True)

        logging.getLogger("HLS").debug(f"Using binary concatenation for {len(segments)} segments")
        with open(save_path, "wb") as output_file:
            for segment in segments:
                with open(segment, "rb") as segment_file:
                    shutil.copyfileobj(segment_file, output_file, 1024 * 1024)
                if progress:
                    progress(advance=1)

        cleanup_segments_and_dirs()
        return False

    @staticmethod
    def parse_session_data_keys(manifest: M3U8, session: Session | RnetSession | None = None) -> list[m3u8.model.Key]:
        """Parse the `com.apple.hls.keys` `EXT-X-SESSION-DATA` entry into `Key` objects."""
        keys: list[m3u8.model.Key] = []

        for data in getattr(manifest, "session_data", []) or []:
            if getattr(data, "data_id", None) != "com.apple.hls.keys":
                continue

            value = getattr(data, "value", None)
            if not value and data.uri:
                if not session:
                    session = run_proxy.fallback_session()
                value = utf8_text(session.get(urljoin(manifest.base_uri or "", data.uri)))

            if not value:
                continue

            try:
                decoded = base64.b64decode(value).decode()
            except ValueError:
                decoded = value

            try:
                items = json.loads(decoded)
            except ValueError:
                continue

            for item in items if isinstance(items, list) else []:
                if not isinstance(item, dict):
                    continue
                key = m3u8.model.Key(
                    method=item.get("method"),
                    base_uri=manifest.base_uri or "",
                    uri=item.get("uri"),
                    keyformat=item.get("keyformat"),
                    keyformatversions=",".join(item.get("keyformatversion") or item.get("keyformatversions") or []),
                )
                if key.method == "AES-128" or cenc_key(key):
                    keys.append(key)

        return keys

    @staticmethod
    def filter_keys_for_cdm(
        keys: list[m3u8.model.SessionKey | m3u8.model.Key],
        cdm: object,
        drm_preference: str | None = None,
    ) -> list[m3u8.model.SessionKey | m3u8.model.Key]:
        """
        Filter EXT-X-KEY entries to only include those matching the CDM type.

        This makes sure that we select the correct DRM system (Widevine or PlayReady)
        for the CDM in the configuration, so the challenge does not fail.

        A track's drm_preference wins over the CDM. If the playlist has no EXT-X-KEY entry
        for it, the CDM decides as usual.
        """
        if wanted := DRM_PREFERENCE_TYPES.get(drm_preference or ""):
            if wanted is PlayReady:
                preferred = [k for k in keys if key_system(k) == PLAYREADY_ID]
            else:
                preferred = [k for k in keys if key_system(k) == WIDEVINE_ID]
            if preferred:
                return preferred
            logging.getLogger("HLS").warning(
                f"Track wants {drm_preference} DRM but this playlist has no EXT-X-KEY entry for it, "
                "using the CDM's DRM instead"
            )
        if is_widevine_cdm(cdm):
            return [k for k in keys if key_system(k) == WIDEVINE_ID]
        elif is_playready_cdm(cdm):
            return [k for k in keys if key_system(k) == PLAYREADY_ID]
        return keys

    @staticmethod
    def alternate_drm(
        keys: list[m3u8.model.SessionKey | m3u8.model.Key],
        chosen: DRM_T,
        session: Session | RnetSession | None = None,
        kid: UUID | None = None,
    ) -> list[DRM_T]:
        """Build the Widevine or PlayReady DRM that the EXT-X-KEY entries offer next to ``chosen``.

        Only an entry with the KEYFORMAT of the other DRM system counts, so unshackle requests no URI.
        """
        system = "widevine" if isinstance(chosen, PlayReady) else "playready"
        other_keys = [k for k in HLS.filter_keys_for_cdm(keys, cdm_type_stub(system)) if k.method != "NONE"]
        if not other_keys:
            return []
        try:
            return [HLS.get_drm(other_keys[0], session, **({"kid": kid} if kid else {}))]
        except ImportError:
            raise
        except Exception as e:
            logging.getLogger("HLS").warning(f"Could not read the {system} EXT-X-KEY entry: {e}")
            return []

    @staticmethod
    def get_track_kid_from_init(
        track: Track, read_init: ReadInit, init_section: m3u8.model.InitializationSection, pssh: bool = False
    ) -> UUID | None:
        """
        The track's Key ID from the init segment (EXT-X-MAP) that `read_init` reads.

        With `pssh`, an init segment with an all-zero tenc Key ID gives the one Key ID that its pssh boxes name.
        Returns None if the init segment cannot be read or KID extraction fails.
        The caller should fall back to drm.kid from the PSSH if this returns None.
        """
        init_data = read_init(init_section)
        if init_data is None:
            return None
        try:
            kid = track.get_key_id(init_data)
            if pssh and (kid is None or kid.int == 0):
                return init_pssh_kid(init_data)
            return kid
        except ImportError:
            raise
        except Exception as e:
            logging.getLogger("HLS").debug(f"Init map key-id probe failed for {init_section.uri}: {e!r}")
        return None

    @staticmethod
    def init_reader(
        master: M3U8, session: Session | RnetSession, read: dict[InitAt, bytes | None] | None = None
    ) -> ReadInit:
        """A reader of the init segments (EXT-X-MAP) of `master` that requests each one once.

        It gives None when the request fails: the caller falls back without the init segment. `read` holds the bytes
        it read by `init_at`, for a caller that reuses them.
        """
        read = {} if read is None else read

        def read_init(init_section: m3u8.model.InitializationSection) -> bytes | None:
            at = init_at(init_section)
            if at not in read:
                read[at] = HLS.probe_init_section(master, session, init_section)
            return read[at]

        return read_init

    @staticmethod
    def probe_init_section(
        master: M3U8, session: Session | RnetSession, init_section: m3u8.model.InitializationSection
    ) -> bytes | None:
        """The bytes of an init segment (EXT-X-MAP), or None when the request for it fails."""
        try:
            map_uri = urljoin(init_section.base_uri or master.base_uri or "", init_section.uri)
            if init_section.byterange:
                byte_range = HLS.calculate_byte_range(init_section.byterange, 0)
                headers = {"Range": f"bytes={byte_range}"}
            else:
                headers = {}
            map_res = unrecorded(session, "get", map_uri, headers=headers)
            if map_res.ok:
                return bytes(map_res.content)
            logging.getLogger("HLS").warning(
                f"Could not read the init segment {safe_display_url(map_uri)}: HTTP {map_res.status_code}"
            )
        # best-effort request; caller falls back without it
        except Exception as e:
            logging.getLogger("HLS").debug(f"Init segment request failed for {init_section.uri}: {e!r}")
        return None

    @staticmethod
    def get_supported_key(keys: list[m3u8.model.SessionKey | m3u8.model.Key], fmp4: bool = False) -> m3u8.Key | None:
        """
        Get the first DRM system unshackle can use from the given `EXT-X-KEY` entries.

        Note that unshackle chooses the DRM systems in an opinionated order. A tag whose KEYFORMAT a loaded DRM plugin
        names comes only when unshackle can use no other tag. An identity SAMPLE-AES tag is usable only on segments with
        no init segment (`fmp4` false): MPEG-TS and packed audio.

        Returns None if one of the DRM systems is method=NONE. Then every segment from
        that point on is plain text, until another DRM system that is not method=NONE
        comes in the playlist.

        Raises NotImplementedError when unshackle can use none of the DRM systems.
        """
        if any(key.method == "NONE" for key in keys):
            return None

        unsupported_systems = []
        claimed = None
        for key in keys:
            if not key:
                continue
            # TODO: Add a way to specify which supported key system to use
            # TODO: Add support for 'AES-CTR', 'AES-CBC', 'ClearKey'
            elif key.method == "AES-128":
                return key
            elif cenc_key(key):
                return key
            elif identity_sample_aes(key) and not fmp4:
                return key
            elif plugins.claiming(key.keyformat):
                claimed = claimed or key
            else:
                unsupported_systems.append(key.method + (f" ({key.keyformat})" if key.keyformat else ""))
        if claimed:
            return claimed
        raise NotImplementedError(f"None of the key systems are supported: {', '.join(unsupported_systems)}")

    @staticmethod
    def get_bridge_kids(manifest: M3U8, segments: list[Any], track: Track, read_init: ReadInit) -> list[UUID]:
        """The real Key IDs of the init segments of the `segments` entries with an EXT-X-KEY unshackle cannot license.

        A real first Key ID adds each other real tenc Key ID once, in playlist order. Empty when `only_unsupported_keys`
        is false of `manifest`, or when the init segment changes with no EXT-X-DISCONTINUITY, a shape the bridge leaves
        out.
        """
        keyed = [span for span in key_spans(manifest, segments) if span.init_section and HLS.encrypts(span.keys)]
        if not keyed or not HLS.only_unsupported_keys(manifest):
            return []
        one_key = len({key.uri for key in manifest.keys if key and key.method != "NONE"}) == 1
        if any(b.init_section != a.init_section and not b.discontinuity for a, b in pairwise(segments)):
            return []
        init_sections: list[m3u8.model.InitializationSection] = []
        for span in keyed:
            if span.init_section not in init_sections:
                init_sections.append(span.init_section)
        kids = HLS.tag_kids(init_sections, track, read_init, one_key)
        return [] if not kids or kids[0] in PLACEHOLDER_KIDS else list(dict.fromkeys(kids))

    @staticmethod
    def tag_kids(
        init_sections: list[m3u8.model.InitializationSection], track: Track, read_init: ReadInit, one_key: bool
    ) -> list[UUID]:
        """The Key IDs of `init_sections`: that of the first, then of each other in playlist order.

        The first gives its real tenc Key ID, else, only with `one_key`, the one Key ID that its pssh boxes name: an
        all-zero tenc takes any content key, so the pssh boxes of an init segment name the key of a track only in a
        playlist with one key URI. With `one_key` and several init segments, `get_stitched_kids` reads them. Empty
        when the first names none.
        """
        if one_key and len(init_sections) > 1:
            return HLS.get_stitched_kids(init_sections, track, read_init)
        kid = HLS.get_track_kid_from_init(track, read_init, init_sections[0], pssh=one_key)
        if kid is None or kid in PLACEHOLDER_KIDS:
            return []
        return [kid, *HLS.get_later_kids(init_sections[1:], track, read_init)]

    @staticmethod
    def get_stitched_kids(
        init_sections: list[m3u8.model.InitializationSection], track: Track, read_init: ReadInit
    ) -> list[UUID]:
        """The real tenc Key ID of the first encrypted init segment and `get_later_kids` of the rest, else one Key ID of all.

        For the one Key ID, each gives its tenc Key ID, or else that of its pssh boxes. One that is clear does not
        count, and one that unshackle cannot read makes it empty.
        """
        found: UUID | None = None
        for i, init_section in enumerate(init_sections):
            init_data = read_init(init_section)
            if not init_data:
                return []
            try:
                if is_clear_init(init_data):
                    continue
                kid = track.get_key_id(init_data)
                if not (kid and kid.int):
                    kid = init_pssh_kid(init_data)
                elif found is None:
                    return [kid, *HLS.get_later_kids(init_sections[i + 1 :], track, read_init)]
            except ImportError:
                raise
            except Exception as e:
                logging.getLogger("HLS").debug(f"Init map key-id probe failed for {init_section.uri}: {e!r}")
                return []
            if kid is None or found not in (None, kid):
                logging.getLogger("HLS").debug(f"{track.id}: init segment {init_section.uri} gives key ID {kid}")
                return []
            found = kid
        return [found] if found else []

    @staticmethod
    def get_later_kids(
        init_sections: list[m3u8.model.InitializationSection], track: Track, read_init: ReadInit
    ) -> list[UUID]:
        """The real tenc Key IDs of the init segments of a playlist that changes its key, without one that gives none."""
        kids = (HLS.get_track_kid_from_init(track, read_init, init_section) for init_section in init_sections)
        return [kid for kid in kids if kid and kid not in PLACEHOLDER_KIDS]

    @staticmethod
    def bridge_stub(system: str, kids: list[UUID]) -> Widevine | PlayReady:
        """The `drm_stub` of `system` for `kids`, marked bridged: one Widevine header for all, or a PlayReady header each.

        A PlayReady stub header holds one KID, so one that named several would license only the first content key.
        """
        if system != "playready":
            drm = drm_stub(system, [kid.hex for kid in kids])
        else:
            drm, *others = (cast(PlayReady, drm_stub(system, [kid.hex])) for kid in kids)
            drm.absorb(*others)
        drm.bridged = True
        return drm

    @staticmethod
    def only_unsupported_keys(manifest: M3U8) -> bool:
        """Whether each EXT-X-KEY of `manifest`, at least one, is sample encryption of a DRM system unshackle cannot license.

        A METHOD=NONE tag also counts, unless a segment under it shares its init segment with an encrypted segment: a
        decrypter that reads the encrypted init segment treats the clear samples as encrypted. Any other METHOD, such as
        AES-128 or AES-256-GCM, makes it false. An identity KEYFORMAT, or none, names no DRM system, so each encrypted
        segment also needs a tag with another KEYFORMAT.
        """
        keys = [key for key in (manifest.keys or []) if key is not None and key.method != "NONE"]
        if not keys or not all(key.method in ("SAMPLE-AES", "SAMPLE-AES-CTR") and not cenc_key(key) for key in keys):
            return False
        spans = key_spans(manifest, manifest.segments)
        return not HLS.clear_shares_init(spans) and all(
            any(keyformat(key) != "identity" for key in span.keys if key) for span in spans if HLS.encrypts(span.keys)
        )

    @staticmethod
    def clear_shares_init(spans: list[KeySpan]) -> bool:
        """Whether a METHOD=NONE span shares its init segment with an encrypted span.

        A decrypter that reads the encrypted init segment treats the clear samples as encrypted.
        """
        clear_inits = [span.init_section for span in spans if any(key.method == "NONE" for key in span.keys if key)]
        return any(span.init_section in clear_inits for span in spans if HLS.encrypts(span.keys))

    @staticmethod
    def encrypts(keys: list[m3u8.model.Key]) -> bool:
        """Whether `keys` hold an EXT-X-KEY with a METHOD other than NONE."""
        return any(key.method != "NONE" for key in keys if key)

    @staticmethod
    def drop_unsupported_keys(manifest: M3U8) -> bool:
        """Remove every EXT-X-KEY of `manifest` when `only_unsupported_keys` is true of it.

        Returns whether it did. The download then reads the playlist as one without an EXT-X-KEY and decrypts with the
        one Widevine or PlayReady DRM of the track.
        """
        if not HLS.only_unsupported_keys(manifest):
            return False
        manifest.keys = []
        for segment in manifest.segments:
            segment.keys = []
        return True

    @staticmethod
    def get_drm(
        key: m3u8.model.SessionKey | m3u8.model.Key,
        session: Session | RnetSession | None = None,
        kid: UUID | None = None,
    ) -> DRM_T:
        """
        Convert HLS EXT-X-KEY data to an initialized DRM object.

        Parameters:
            key: The m3u8 `EXT-X-KEY` object.
            session: Optional HTTP session used to request AES-128 URIs.
                Useful to set headers, proxies, cookies, and so forth.
            kid: The Key ID from the init segment. Widevine uses it only when the tag
                and the PSSH both carry no real Key ID.

        Raises a NotImplementedError when unshackle cannot use the DRM system.
        """
        if not isinstance(session, (Session, RnetSession, type(None))):
            raise TypeError(f"Expected session to be a {Session} or {RnetSession}, not {type(session)}")
        if not session:
            session = run_proxy.fallback_session()

        drm: DRM_T
        # TODO: Add support for 'AES-CTR', 'AES-CBC', 'ClearKey'
        if key.method == "AES-128":
            drm = ClearKey.from_m3u_key(key, session)
        elif key.method == "ISO-23001-7":
            from pywidevine import PSSH

            drm = Widevine(pssh=PSSH.new(key_ids=[key_data(key)], system_id=PSSH.SystemId.Widevine))
        elif cenc_drm := hls_key_drm(key, kid):
            drm = cenc_drm
        else:
            raise NotImplementedError(f"The key system is not supported: {key}")

        return drm

    @staticmethod
    def get_drm_or_probe(
        key: m3u8.model.SessionKey | m3u8.model.Key,
        master: M3U8,
        track: Track,
        session: Session | RnetSession | None = None,
        init_section: m3u8.model.InitializationSection | None = None,
        probe_session: Any = None,
    ) -> DRM_T:
        """
        Convert HLS EXT-X-KEY data to a DRM object, with the Key ID of the init segment when the key carries none.

        The init segment request uses `probe_session` when the caller has no HTTP session that `get_drm` accepts.
        """
        try:
            return HLS.get_drm(key, session)
        except Widevine.Exceptions.KIDNotFound:
            init_section = init_section or next((s.init_section for s in master.segments if s.init_section), None)
            read_init = HLS.init_reader(master, probe_session or session or run_proxy.fallback_session())
            kid = init_section and HLS.get_track_kid_from_init(track, read_init, init_section)
            if not kid:
                raise
            return HLS.get_drm(key, session, kid=kid)

    @staticmethod
    def get_all_drm(keys: list[m3u8.model.SessionKey | m3u8.model.Key], proxy: str | None = None) -> list[DRM_T]:
        """
        Convert HLS EXT-X-KEY data to initialized DRM objects.

        Parameters:
            keys: The m3u8 `EXT-X-KEY` objects.
            proxy: Optional proxy string used for requesting AES-128 URIs.

        Raises a NotImplementedError when unshackle can use none of the DRM systems.
        """
        unsupported_keys: list[m3u8.Key] = []
        drm_objects: list[DRM_T] = []

        if any(key.method == "NONE" for key in keys):
            return []

        session = run_proxy.fallback_session()
        if proxy:
            session.proxies.update({"all": proxy})
            run_proxy.pin(session)

        for key in keys:
            try:
                drm = HLS.get_drm(key, session)
                drm_objects.append(drm)
            except NotImplementedError:
                unsupported_keys.append(key)
            except Widevine.Exceptions.KIDNotFound:
                logging.getLogger("HLS").warning("Skipped an EXT-X-SESSION-KEY entry with no Key ID")

        if not drm_objects and unsupported_keys:
            logging.debug(
                "Ignoring unsupported key systems: %s",
                ", ".join([str(k.keyformat or k.method) for k in unsupported_keys]),
            )
            return []

        return drm_objects

    @staticmethod
    def calculate_byte_range(m3u_range: str, fallback_offset: int = 0) -> str:
        """
        Convert a HLS EXT-X-BYTERANGE value to a more traditional range value.
        E.g., '1433@0' -> '0-1432', '357392@1433' -> '1433-358824'.
        """
        parts = [int(x) for x in m3u_range.split("@")]
        if len(parts) != 2:
            parts.append(fallback_offset)
        length, offset = parts
        return f"{offset}-{offset + length - 1}"


__all__ = ("HLS",)
