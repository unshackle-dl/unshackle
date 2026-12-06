from __future__ import annotations

import json
import logging
import subprocess
import time
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Hashable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urljoin

from requests import Session

from unshackle.core.binaries import FFProbe
from unshackle.core.constants import TrackT
from unshackle.core.session import RnetSession, unrecorded
from unshackle.core.utils.subprocess import log_tool_run

if TYPE_CHECKING:
    from unshackle.core.tracks import Track

# Default ISM timescale (ticks per second) per the Smooth Streaming spec.
ISM_DEFAULT_TIMESCALE = 10_000_000

# Bytes fetched to locate an mp4 moov box when probing duration via ffprobe.
MOOV_PROBE_BYTES = 4 * 1024 * 1024

# Network timeout (seconds) for probe requests.
PROBE_TIMEOUT = 15


@dataclass
class Segment:
    """One probe target: a media URL, optional byte range, its size, and duration."""

    url: str
    # The absolute byte range (e.g. "0-1023"), preserved as the segment's
    # identity so distinct ranges of one file are never confused with each other.
    byte_range: str | None
    # Size in bytes when derivable without a request (from a byte range); else None.
    known_size: int | None
    duration: float


def measure_real_bitrate(
    track: Track,
    session: Session | RnetSession,
    *,
    samples: int = 40,
    log: logging.Logger,
) -> int | None:
    """
    Probe a track's actual media size to compute its real average bitrate.

    Manifests often declare an inaccurate bandwidth (DASH ``@bandwidth`` is a
    leaky-bucket ceiling, not an average). This measures the true bitrate
    (bits/sec) from real media byte sizes and durations using ``bytes * 8 / sec``.

    This function measures a single-file track exactly. For a segmented track it
    probes a maximum of ``samples`` segments spread across the track and
    extrapolates. A byte-range segment needs no request. Returns bits/sec, or
    ``None`` when unshackle cannot measure the bitrate. Never raises. A probe
    failure must not abort a download.
    """
    from unshackle.core.tracks.track import Track

    try:
        if track.descriptor == Track.Descriptor.DASH:
            segments = extract_dash(track, session)
        elif track.descriptor == Track.Descriptor.HLS:
            segments = extract_hls(track, session)
        elif track.descriptor == Track.Descriptor.ISM:
            segments = extract_ism(track, session)
        else:
            # Descriptor.URL: a single file. Some services parse a DASH
            # manifest then collapse each representation to its single BaseURL and
            # flip the descriptor to URL, leaving the manifest (and its duration) in
            # track.data: recover the duration from there, else probe the file.
            segments = extract_url(track, session, log=log)
            if not segments:
                log.debug(f"{track.id}: cannot measure real bitrate (no known duration)")
                return None
    except Exception as e:
        log.warning(f"{track.id}: failed to derive segments for real bitrate ({e})")
        return None

    if not segments:
        return None

    items = dedupe(segments)
    chosen = pick_samples(items, samples)

    total_bytes = 0
    total_seconds = 0.0
    for segment in chosen:
        if segment.duration <= 0:
            continue
        size = segment.known_size if segment.known_size is not None else probe_size(segment, session)
        if not size:
            continue
        total_bytes += size
        total_seconds += segment.duration

    log.debug(
        f"{track.id}: real-bitrate probe desc={track.descriptor.name} "
        f"n_seg={len(segments)} n_unique={len(items)} n_chosen={len(chosen)} "
        f"sampled_bytes={total_bytes} sampled_seconds={round(total_seconds, 4)}"
    )

    if total_seconds <= 0 or total_bytes <= 0:
        log.warning(f"{track.id}: real bitrate probe returned no usable data")
        return None

    return round(total_bytes * 8 / total_seconds)


def apply_real_bitrates(
    tracks: list[TrackT],
    session: Session | RnetSession,
    *,
    log: logging.Logger,
    group_key: Callable[[TrackT], Hashable],
    per_group: int = 5,
    workers: int = 8,
) -> None:
    """
    Probe real bitrates and overwrite ``track.bitrate`` for the tracks worth probing.

    Probing every rendition is slow when a service exposes dozens. This function
    groups tracks by ``group_key`` (a quality tier) and probes only the
    ``per_group`` highest declared-bitrate tracks of each group, in parallel. It
    then extends each group downward: while the lowest probed bitrate in a group
    sits below the next unprobed track's declared bitrate (so that track could
    outrank a probed one), it probes the next track too, until the probed set is
    safely above the rest. Unprobed tracks keep their manifest-declared bitrate.
    """
    groups: defaultdict[Hashable, list[TrackT]] = defaultdict(list)
    for track in tracks:
        groups[group_key(track)].append(track)
    for group in groups.values():
        group.sort(key=lambda t: getattr(t, "bitrate", None) or 0, reverse=True)

    initial = [track for group in groups.values() for track in group[:per_group]]
    probe_batch(initial, session, log=log, workers=workers)

    for group in groups.values():
        probed = min(per_group, len(group))
        while probed < len(group):
            lowest_probed = min((getattr(t, "bitrate", None) or 0) for t in group[:probed])
            next_declared = getattr(group[probed], "bitrate", None) or 0
            if next_declared <= lowest_probed:
                break
            probe_batch([group[probed]], session, log=log, workers=workers)
            probed += 1


def probe_batch(
    tracks: Sequence[Track],
    session: Session | RnetSession,
    *,
    log: logging.Logger,
    workers: int,
) -> None:
    """Probe each track concurrently and overwrite its bitrate with the measured value."""
    if not tracks:
        return

    def probe_one(track: Track) -> tuple[Track, int | None]:
        return track, measure_real_bitrate(track, track.session or session, log=log)

    with ThreadPoolExecutor(max_workers=min(workers, len(tracks))) as executor:
        for track, measured in executor.map(probe_one, tracks):
            if not measured:
                continue
            declared = getattr(track, "bitrate", None)
            if declared and declared != measured:
                log.debug(f"{track.id}: bitrate {declared // 1000} → {measured // 1000} kb/s (real)")
            track.bitrate = measured  # type: ignore[attr-defined]


def dedupe(segments: list[Segment]) -> list[Segment]:
    """
    Collapse segments that address the same bytes, to measure each object one time only.

    Manifests sometimes wrap a single file in several segment entries sharing one
    URL, with no byte range (a ``SegmentTemplate`` whose media pattern has no
    ``$Number$``) or with the same range. Each resolves to the whole file, so
    counting them all would multiply the size by the segment count. This function
    merges the segments that share the same ``(url, byte_range)`` into one entry
    whose duration is the sum they cover. Distinct byte ranges of one file (different offsets) are
    kept individual so their sizes still add up to the full track.
    """
    merged: OrderedDict[tuple[str, str | None], Segment] = OrderedDict()
    for segment in segments:
        key = (segment.url, segment.byte_range)
        existing = merged.get(key)
        if existing is None:
            merged[key] = Segment(segment.url, segment.byte_range, segment.known_size, segment.duration)
        else:
            existing.duration += segment.duration
    return list(merged.values())


def pick_samples(segments: list[Segment], samples: int) -> list[Segment]:
    """Pick up to ``samples`` segments spread evenly across the track."""
    count = len(segments)
    if count <= samples:
        return segments
    step = count / samples
    indices = sorted({int(i * step) for i in range(samples)})
    return [segments[i] for i in indices]


def probe_size(segment: Segment, session: Session | RnetSession) -> int | None:
    """Return a segment's byte size with a HEAD request, falling back to a ranged GET. Validates status."""
    try:
        res = unrecorded(session, "head", segment.url, allow_redirects=True, timeout=PROBE_TIMEOUT)
        if getattr(res, "status_code", 0) in (200, 206):
            content_length = res.headers.get("Content-Length")
            if content_length:
                return int(content_length)
    except Exception:
        pass

    # Some hosts block or mishandle HEAD; ask for a single byte and read the total.
    # Require a 206 so a server that ignores Range (returning the whole 200 body)
    # is not mistaken for a valid size or downloaded wholesale.
    try:
        with unrecorded(
            session, "get", segment.url, headers={"Range": "bytes=0-0"}, timeout=PROBE_TIMEOUT, stream=True
        ) as res:
            if getattr(res, "status_code", 0) == 206:
                content_range = res.headers.get("Content-Range")
                if content_range and "/" in content_range:
                    total = content_range.rsplit("/", 1)[-1].strip()
                    if total.isdigit():
                        return int(total)
    except Exception:
        pass

    return None


def range_size(byte_range: str | None) -> int | None:
    """Size in bytes of a ``start-end`` media range, inclusive."""
    if not byte_range or "-" not in byte_range:
        return None
    start_s, _, end_s = byte_range.partition("-")
    try:
        start = int(start_s) if start_s else 0
        if not end_s:
            return None
        return int(end_s) - start + 1
    except ValueError:
        return None


def uniform_segments(
    raw_segments: list[tuple[str, str | None]],
    total_duration: float | None,
) -> list[Segment]:
    """
    Assemble Segments giving each an equal share of the total duration.

    Used for DASH: ``DASH.get_period_segments`` returns timeline *start times*
    rather than per-segment durations, so unshackle cannot trust them. Segment lengths
    are near-uniform in practice, so the track duration (from
    ``mediaPresentationDuration``) split evenly is both correct and timeline-safe.
    """
    count = len(raw_segments)
    if not count or not total_duration or total_duration <= 0:
        return []
    per_segment = total_duration / count
    return [Segment(url, byte_range, range_size(byte_range), per_segment) for url, byte_range in raw_segments]


def manifest_seconds(track: Track) -> float | None:
    """The playing time of a DASH or ISM track from the manifest it holds, else None; it sends no request.

    A DASH track counts the content periods that carry its Representation, else the whole presentation.
    """
    from unshackle.core.manifests import DASH

    if (dash := track.data.get("dash")) and (manifest := dash.get("manifest")) is not None:
        filtered = dash.get("filtered_period_ids", [])
        rep_id = dash.get("representation_id") or dash["representation"].get("id")
        durations = [
            duration
            for period, duration in zip(manifest.findall("Period"), DASH.period_durations(manifest), strict=True)
            if DASH.is_content_period(period, filtered)
            and (period is dash.get("period") or DASH.resolve_representation(period, rep_id, dash["adaptation_set"]))
        ]
        if durations and None not in durations:
            return sum(cast(list[float], durations))
        total = manifest.get("mediaPresentationDuration")
        return DASH.pt_to_sec(total) if total else None
    if (ism := track.data.get("ism")) and (manifest := ism.get("manifest")) is not None:
        ticks = int(manifest.get("Duration") or 0)
        timescale = int(manifest.get("TimeScale") or ISM_DEFAULT_TIMESCALE)
        return ticks / timescale if ticks and timescale else None
    return None


def playlist_size(bitrate: int | None, segments: list[Any]) -> float:
    """The bytes of HLS media segments from their playlist; it sends no request.

    It is the sum of the EXT-X-BYTERANGE lengths when each segment has one, else the bitrate times the EXTINF time.
    """
    parsed = hls_segments(segments)
    if parsed and all(segment.known_size is not None for segment in parsed):
        return float(sum(segment.known_size or 0 for segment in parsed))
    return (bitrate or 0) * sum(segment.duration for segment in parsed) / 8


def extract_dash(track: Track, session: Session | RnetSession) -> list[Segment]:
    from unshackle.core.manifests import DASH

    data = track.data["dash"]
    manifest = data["manifest"]
    adaptation_set = data["adaptation_set"]
    representation = data["representation"]
    rep_id = data.get("representation_id") or representation.get("id")
    filtered_period_ids = data.get("filtered_period_ids", [])
    stored_period = data.get("period")
    track_url = track.url if isinstance(track.url, str) else track.url[0]

    periods = manifest.findall("Period")
    durations = dict(zip(map(id, periods), DASH.period_durations(manifest), strict=True))
    content_periods = [p for p in periods if DASH.is_content_period(p, filtered_period_ids)]

    raw_segments: list[tuple[str, str | None]] = []
    for period in content_periods:
        # rep ids are only unique within an AdaptationSet, so resolve like DASH.download_track
        if period is stored_period:
            matched_as, matched_rep = adaptation_set, representation
        else:
            matched_as, matched_rep = DASH.resolve_representation(period, rep_id, adaptation_set) or (None, None)
        if matched_rep is None or matched_as is None:
            continue

        _, period_segments, _, _, _ = DASH.get_period_segments(
            period=period,
            adaptation_set=matched_as,
            representation=matched_rep,
            manifest=manifest,
            track=track,
            track_url=track_url,
            session=session,
            duration=durations[id(period)],
        )
        raw_segments.extend(period_segments)

    return uniform_segments(raw_segments, manifest_seconds(track))


def extract_hls(track: Track, session: Session | RnetSession) -> list[Segment]:
    import m3u8

    playlist_url = track.url if isinstance(track.url, str) else track.url[0]
    playlist = m3u8.loads(track.playlist_text(session, timeout=PROBE_TIMEOUT), uri=playlist_url)
    return hls_segments(playlist.segments)


def hls_segments(segments: list[Any]) -> list[Segment]:
    """Parsed HLS media segments as Segments, each with its absolute EXT-X-BYTERANGE ``start-end`` and length.

    A byte range with no offset starts after the previous segment of the same URL (RFC 8216 4.3.2.2).
    """
    from unshackle.core.manifests import HLS

    next_offset: dict[str, int] = {}
    out: list[Segment] = []
    for segment in segments:
        url = urljoin(segment.base_uri or "", segment.uri)
        byte_range: str | None = None
        if segment.byterange:
            byte_range = HLS.calculate_byte_range(segment.byterange, next_offset.get(url, 0))
            next_offset[url] = int(byte_range.split("-")[1]) + 1
        # EXTINF durations are reliable, so they are used directly (unlike DASH).
        out.append(Segment(url, byte_range, range_size(byte_range), float(segment.duration or 0)))
    return out


def extract_ism(track: Track, session: Session | RnetSession) -> list[Segment]:
    segments: list[str] = track.data["ism"].get("segments") or []
    return uniform_segments([(url, None) for url in segments], manifest_seconds(track))


def extract_url(track: Track, session: Session | RnetSession, *, log: logging.Logger) -> list[Segment]:
    """Single-file track: one whole-file URL with the duration from leftover manifest data."""
    url = track.url if isinstance(track.url, str) else (track.url[0] if track.url else None)
    if not url:
        return []

    duration: float | None = None
    dash_data = track.data.get("dash")
    if dash_data and dash_data.get("manifest") is not None:
        from unshackle.core.manifests import DASH

        mpd_duration = dash_data["manifest"].get("mediaPresentationDuration")
        if mpd_duration:
            duration = DASH.pt_to_sec(mpd_duration)
    else:
        duration = manifest_seconds(track)

    if not duration or duration <= 0:
        # Some services clear the manifest data after collapsing to a single
        # file; fall back to reading the duration straight from the remote file.
        duration = ffprobe_duration(url, session, log=log)

    if not duration or duration <= 0:
        return []
    return [Segment(url, None, None, duration)]


def ffprobe_duration(url: str, session: Session | RnetSession, *, log: logging.Logger) -> float | None:
    """
    Read a single-file track's duration (seconds) without a manifest.

    The bundled FFprobe segfaults on network input, so unshackle fetches the
    file's ``moov`` box over HTTP with the HTTP session (keeping the service's
    proxy/headers) and pipes it to FFprobe as local bytes. This function tries the
    head of the file first (VOD is usually faststart), then the tail as a fallback
    for moov-at-end files.
    """
    head = ranged_get(url, session, f"bytes=0-{MOOV_PROBE_BYTES - 1}")
    duration = probe_bytes_duration(head, log)
    if duration:
        return duration

    size = probe_size(Segment(url, None, None, 0.0), session)
    if size and size > MOOV_PROBE_BYTES:
        tail = ranged_get(url, session, f"bytes={size - MOOV_PROBE_BYTES}-{size - 1}")
        duration = probe_bytes_duration(tail, log)
    return duration


def ranged_get(url: str, session: Session | RnetSession, byte_range: str, accept_200: bool = False) -> bytes | None:
    """Fetch a byte range, only accepting a real 206 partial response.

    With ``accept_200``, a 200 answer to a range from byte 0 gives the start of its body up to the range end. Each
    read streams the response and closes it at the end.
    """
    try:
        with unrecorded(session, "get", url, headers={"Range": byte_range}, timeout=PROBE_TIMEOUT, stream=True) as res:
            status = getattr(res, "status_code", 0)
            if accept_200 and status == 200 and byte_range.startswith("bytes=0-"):
                size = int(byte_range.partition("-")[2]) + 1
                body = bytearray()
                for chunk in res.iter_content(size):
                    body += chunk
                    if len(body) >= size:
                        break
                return bytes(body[:size]) or None
            if status != 206:
                return None
            content = getattr(res, "content", None)
            return content if content else None
    except Exception:
        return None


def probe_bytes_duration(data: bytes | None, log: logging.Logger) -> float | None:
    """Pipe media bytes to FFprobe and return the container or track duration in seconds."""
    if not data:
        return None
    ffprobe_bin = str(FFProbe) if FFProbe else "ffprobe"
    try:
        probe_start = time.monotonic()
        result = subprocess.run(
            [ffprobe_bin, "-v", "error", "-show_entries", "format=duration:stream=duration", "-of", "json", "pipe:"],
            input=data,
            capture_output=True,
            timeout=60,
        )
        log_tool_run(
            "ffprobe duration probe",
            "ffprobe",
            result.returncode,
            duration_ms=round((time.monotonic() - probe_start) * 1000, 1),
        )
        info = json.loads(result.stdout or b"{}")
        candidates = [info.get("format", {}).get("duration")]
        candidates += [s.get("duration") for s in info.get("streams", [])]
        for value in candidates:
            if value:
                return float(value)
        log.debug(f"ffprobe found no duration (rc={result.returncode}): {result.stderr.decode(errors='replace')[:160]}")
        return None
    except (subprocess.SubprocessError, ValueError, json.JSONDecodeError) as e:
        log.debug(f"ffprobe duration error: {e}")
        return None
