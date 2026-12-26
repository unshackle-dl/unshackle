"""Timed lyrics: LRC stamps, LRC text to cues, and cues to LRC or SRT. A cue is (start_ms, end_ms, text)."""

import re

LRC_LINE = re.compile(r"^\[(?P<min>\d+):(?P<sec>\d+(?:\.\d+)?)\]\s*(?P<text>.*)$")


def lrc_stamp(ms: int) -> str:
    """An LRC ``mm:ss.xx`` time from milliseconds, rounded to centiseconds before the split (59996 is 01:00.00)."""
    cs = round(max(ms, 0) / 10)
    return f"{cs // 6000:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def cues_to_lrc(cues: list[tuple[int, int, str]]) -> str:
    """LRC text with one stamped line per cue; the end times are not used."""
    return "\n".join(f"[{lrc_stamp(start)}]{text}" for start, _, text in cues)


def lrc_to_cues(lrc_text: str) -> list[tuple[int, int, str]]:
    """Cues from LRC lines, sorted by start: a cue ends at the next later start, at most 3.5 s on.

    The last cue, and a cue that shares its start with the next line, get 3 s. A blank LRC line gives no cue.
    """
    timed = []
    for line in lrc_text.splitlines():
        m = LRC_LINE.match(line.strip())
        if m:
            start_ms = round((int(m.group("min")) * 60 + float(m.group("sec"))) * 1000)
            timed.append((start_ms, m.group("text")))
    timed.sort(key=lambda cue: cue[0])
    cues = []
    for i, (start, text) in enumerate(timed):
        next_start = timed[i + 1][0] if i + 1 < len(timed) else start
        end = min(start + 3500, next_start) if next_start > start else start + 3000
        if text:
            cues.append((start, end, text))
    return cues


def cues_to_srt(cues: list[tuple[int, int, str]]) -> str:
    """SRT text with one subtitle per cue."""
    import pysubs2

    subs = pysubs2.SSAFile()
    subs.events = [pysubs2.SSAEvent(start=start, end=end, text=text) for start, end, text in cues]
    return subs.to_string("srt")
