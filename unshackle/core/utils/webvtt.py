import re
from itertools import pairwise

TIMESTAMP = r"(?:\d+:)?\d{2}:\d{2}\.\d{3}"
# Timing line: optional hours, verbatim settings tail.
TIMING = re.compile(rf"^({TIMESTAMP})[ \t]+-->[ \t]+({TIMESTAMP})(.*)$")
CUE_TIMES = re.compile(rf"(?m)^([ \t]*)({TIMESTAMP})([ \t]+-->[ \t]+)({TIMESTAMP})")
TIMESTAMP_MAP_LOCAL = re.compile(rf"X-TIMESTAMP-MAP=[^\n]*LOCAL:({TIMESTAMP})", re.IGNORECASE)


def timestamp_ms(ts: str) -> int:
    hms, ms = ts.rsplit(".", 1)
    parts = [int(p) for p in hms.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    hours, minutes, seconds = parts
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + int(ms)


def merge_segmented_webvtt(vtt_raw: str, segment_durations: list[int] | None = None, timescale: int = 1) -> str:
    """
    Merge concatenated Segmented WebVTT documents into a single document.

    Strips the per-segment WEBVTT and X-TIMESTAMP-MAP headers and splices cues
    repeated across a segment boundary (identical payload, <=1ms gap or overlap).
    Timing lines, cue settings and payload are kept verbatim, so inline formatting
    (span tags, entities, ASS-style overrides) survives untouched.

    This function applies no timestamp offset: the segments must already carry absolute
    cue times. This is the same guard as shaka-player and N_m3u8DL-RE, because
    re-offsetting double-shifts such documents. This function accepts
    segment_durations/timescale for call-site compatibility. They only matter if
    someone reintroduces offsetting.

    This function keeps unique STYLE/REGION blocks (players that cannot read them ignore
    them). It drops cue identifiers and NOTE blocks. It skips a cue with a malformed
    timing line (downstream sanitizers catch worse).
    """
    # each kept cue: [start, end, settings, payload, normalized payload for dedupe]
    cues: list[list[str]] = []
    headers: list[str] = []  # unique STYLE/REGION blocks, first-seen order
    prev: list[str] | None = None
    prev_end_ms = 0

    for block in re.split(r"\n[ \t]*\n", vtt_raw.replace("\r\n", "\n").replace("\r", "\n")):
        lines = [
            line
            for line in block.split("\n")
            if not (line.startswith("WEBVTT") or line.lstrip().startswith("X-TIMESTAMP-MAP"))
        ]
        timing_i = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if timing_i is None:  # NOTE or other metadata block
            first = next((line.strip() for line in lines if line.strip()), "")
            if first.startswith(("STYLE", "REGION")):
                header = "\n".join(lines).strip("\n")
                if header not in headers:  # segments repeat the same block
                    headers.append(header)
            continue
        timing = TIMING.match(lines[timing_i].strip())
        if not timing:
            continue
        start, end, settings = timing.groups()
        payload = [line for line in lines[timing_i + 1 :] if line.strip()]
        if not payload:
            continue

        normalized = "\n".join(line.strip() for line in payload)
        if prev is not None and timestamp_ms(start) - prev_end_ms <= 1 and normalized == prev[4]:
            end_ms = timestamp_ms(end)
            if end_ms > prev_end_ms:  # splice: extend only, never shorten the kept cue
                prev[1] = end
                prev_end_ms = end_ms
            continue

        prev = [start, end, settings, "\n".join(payload), normalized]
        prev_end_ms = timestamp_ms(end)
        cues.append(prev)

    blocks = headers + [f"{c[0]} --> {c[1]}{c[2]}\n{c[3]}" for c in cues]
    return "WEBVTT\n\n" + "\n\n".join(blocks) + "\n"


def rebase_webvtt(text: str, offset_ms: int, segment_ms: int = 0) -> str:
    """
    Subtract offset_ms from every cue time when the cues sit on the media timeline of a DASH
    period whose presentationTimeOffset is offset_ms, as a live replay's do. Cues that start
    more than one segment below the offset are already presentation times, so the text stays
    as it is. A cue carried into the first segment can start up to one segment early.
    The guard only tells the two timelines apart when the offset is much larger than a segment,
    as a live clock is. It always subtracts an offset smaller than a segment.
    """
    first = CUE_TIMES.search(text)
    if offset_ms <= 0 or not first or timestamp_ms(first[2]) < offset_ms - segment_ms:
        return text
    return shift_webvtt(text, -offset_ms)


def timestamp(ms: int) -> str:
    return f"{ms // 3_600_000:02}:{ms // 60_000 % 60:02}:{ms // 1000 % 60:02}.{ms % 1000:03}"


def shift_webvtt(text: str, delta_ms: int) -> str:
    """Add delta_ms to every cue time, clamped at 0."""

    def shift(ts: str) -> str:
        return timestamp(max(timestamp_ms(ts) + delta_ms, 0))

    return CUE_TIMES.sub(lambda m: f"{m[1]}{shift(m[2])}{m[3]}{shift(m[4])}", text)


def trim_webvtt(text: str, low_ms: int, high_ms: int) -> str:
    """Keep the cues that overlap low_ms to high_ms, cut to that window and moved to start at zero.

    Cue settings and the other blocks (header, STYLE, REGION, NOTE) stay as they are.
    """

    def cut(m: re.Match[str]) -> str:
        start, end = (timestamp(min(max(timestamp_ms(t), low_ms), high_ms) - low_ms) for t in (m[2], m[4]))
        return f"{m[1]}{start}{m[3]}{end}"

    blocks = [
        CUE_TIMES.sub(cut, block)
        for block in re.split(r"\n[ \t]*\n", text.replace("\r\n", "\n").replace("\r", "\n").strip("\n"))
        if not (cue := CUE_TIMES.search(block)) or (timestamp_ms(cue[4]) > low_ms and timestamp_ms(cue[2]) < high_ms)
    ]
    return "\n\n".join(blocks) + "\n"


def cut_webvtt(text: str, windows: list[tuple[int, int, int]]) -> str:
    """Join the cues of each (file start, duration, output start) window in ms, in order, moved to its output start.

    A cue that two adjacent windows cut becomes one cue again; merge_segmented_webvtt drops cue ids and NOTE blocks.
    """
    return merge_segmented_webvtt(
        "\n\n".join(shift_webvtt(trim_webvtt(text, start, start + length), at) for start, length, at in windows)
    )


def webvtt_block_offsets(texts: list[str], bounds_ms: list[int]) -> list[int]:
    """The cue shift in ms of each WebVTT discontinuity block or period, so cues that restart land in its window.

    bounds_ms holds each block's playlist start and, last, the end of the final block. A block takes
    whichever shift puts more of its cues inside its window: the shift of the block before it, or the
    one that puts its X-TIMESTAMP-MAP LOCAL time on the block start; a tie keeps the shift before it.
    This assumes each block's MPEGTS is the first video PTS of the same block.
    """
    offsets, offset = [], 0
    for text, (start, end) in zip(texts, pairwise(bounds_ms), strict=False):
        cues = [(timestamp_ms(m[2]), timestamp_ms(m[4])) for m in CUE_TIMES.finditer(text)]
        local = TIMESTAMP_MAP_LOCAL.search(text)
        restart = start - (timestamp_ms(local[1]) if local else 0)

        at_restart, at_offset = (
            sum(cue_start + shift < end and cue_end + shift > start for cue_start, cue_end in cues)
            for shift in (restart, offset)
        )
        if at_restart > at_offset:
            offset = restart
        offsets.append(offset)
    return offsets
