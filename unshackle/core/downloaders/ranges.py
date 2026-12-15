"""Range helpers for byte-range items and the DASH SegmentBase init."""

from __future__ import annotations

import re
from typing import Any

ContentRange = tuple[int, int, int | None]


def has_range_header(item: dict[str, Any]) -> bool:
    """True when a URL item's per-request headers already carry a Range.

    Such an item is itself a byte-range slice of a larger resource (DASH SegmentBase,
    HLS EXT-X-BYTERANGE). Probing or part-mode would clobber that Range and fetch the
    wrong bytes, so ranged-parallel strategies must skip these items entirely.
    """
    return any(str(k).lower() == "range" for k in item.get("headers") or {})


def answered_range(requested: str, status: int, content_range: str | bytes | None) -> ContentRange | None:
    """The Content-Range of a 206 that answers the Range value requested, else None.

    RFC 9110 clamps a range end past the resource to its last byte, so that answer also counts.
    """
    if status != 206:
        return None
    asked = re.match(r"bytes=(\d+)-(\d+)?", requested.strip())
    if isinstance(content_range, bytes):
        content_range = content_range.decode("latin1", "replace")
    got = re.fullmatch(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", (content_range or "").strip(), re.IGNORECASE)
    if not asked or not got or int(got[1]) != int(asked[1]):
        return None
    start, last = int(got[1]), int(got[2])
    total = None if got[3] == "*" else int(got[3])
    end = int(asked[2]) if asked[2] else None
    if end is None or last == end or (total is not None and last == total - 1 and end >= total):
        return start, last, total
    return None
