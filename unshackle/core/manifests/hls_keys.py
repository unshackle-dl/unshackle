"""Which EXT-X-KEY tags and which EXT-X-MAP apply to each wanted segment of an HLS media playlist."""

from __future__ import annotations

from itertools import takewhile
from typing import Any, NamedTuple

import m3u8
from m3u8 import M3U8


class KeySpan(NamedTuple):
    """A run of wanted segments under the same EXT-X-KEY tags and the same init segment.

    `start` is the index of its first segment in the wanted segments. `keys` is empty when no tag is in force.
    """

    start: int
    keys: list[m3u8.model.Key]
    init_section: m3u8.model.InitializationSection | None


def key_spans(manifest: M3U8, wanted_segments: list[Any]) -> list[KeySpan]:
    """The spans of `wanted_segments`, which are segments of `manifest` in playlist order.

    The EXT-X-KEY tags before a segment govern it and each later segment up to the next such tags, whatever their
    KEYFORMAT, also when the segment is not wanted. python-m3u8 puts them on that segment only, and on no segment when
    EXT-X-DISCONTINUITY-SEQUENCE follows. RFC 8216 4.3.3.3 allows that tag only before the first segment, so a lost
    EXT-X-KEY heads `manifest.keys`.
    """
    wanted = {id(segment) for segment in wanted_segments}
    spans: list[KeySpan] = []
    keys: list[Any] = list(takewhile(bool, manifest.keys or []))
    start = 0
    for segment in manifest.segments:
        keys = segment.keys or keys
        if id(segment) not in wanted:
            continue
        if not spans or keys != spans[-1].keys or segment.init_section != spans[-1].init_section:
            spans.append(KeySpan(start, keys, segment.init_section))
        start += 1
    return spans
