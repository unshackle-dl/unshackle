"""Which EXT-X-KEY tags and which EXT-X-MAP apply to each wanted segment of an HLS media playlist."""

from __future__ import annotations

from collections.abc import Callable
from itertools import takewhile
from typing import Any, NamedTuple

import m3u8
from m3u8 import M3U8

ReadInit = Callable[[m3u8.model.InitializationSection], bytes | None]
"""Reads the bytes of an init segment (EXT-X-MAP), or None when the request for it fails."""

InitAt = tuple[str | None, str | None, str | None]


def init_at(init_section: m3u8.model.InitializationSection) -> InitAt:
    """The base URI, URI and byte range of an init segment, by which a reader holds its bytes."""
    return init_section.base_uri, init_section.uri, init_section.byterange


class KeySpan(NamedTuple):
    """A run of wanted segments under the same EXT-X-KEY tags and the same init segment.

    `start` is the index of its first segment in the wanted segments. `keys` is empty when no tag is in force.
    """

    start: int
    keys: list[m3u8.model.Key]
    init_section: m3u8.model.InitializationSection | None


def keyformat(key: m3u8.model.Key) -> str:
    """The KEYFORMAT of an EXT-X-KEY in lower case, identity when it has none."""
    return (key.keyformat or "identity").lower()


def identity_sample_aes(key: m3u8.model.Key) -> bool:
    """Whether `key` is SAMPLE-AES whose URI serves the content key itself (KEYFORMAT identity)."""
    return key.method == "SAMPLE-AES" and keyformat(key) == "identity"


def uri_key(key: m3u8.model.Key) -> bool:
    """Whether the URI of `key` serves the content key itself: AES-128, or identity SAMPLE-AES."""
    return key.method == "AES-128" or identity_sample_aes(key)


def by_keyformat(keys: list[m3u8.model.Key]) -> dict[str, list[m3u8.model.Key]]:
    """`keys` grouped by `keyformat`, in the order of the first tag of each group."""
    groups: dict[str, list[m3u8.model.Key]] = {}
    for key in keys:
        groups.setdefault(keyformat(key), []).append(key)
    return groups


def key_spans(manifest: M3U8, wanted_segments: list[Any]) -> list[KeySpan]:
    """The spans of `wanted_segments`, which are segments of `manifest` in playlist order.

    An EXT-X-KEY tag governs its segment and each later segment up to the next tag with the same `keyformat` and
    takes its place, also when the segment is not wanted (RFC 8216 4.3.2.4). A new tag ends each tag in force of
    another METHOD, METHOD=NONE included, because the tags of one segment give one content key. python-m3u8 puts the
    tags on that segment only, and on no segment when EXT-X-DISCONTINUITY-SEQUENCE follows. RFC 8216 4.3.3.3 allows
    that tag only before the first segment, so a lost EXT-X-KEY heads `manifest.keys`, before the tags of the first
    segment.
    """
    wanted = {id(segment) for segment in wanted_segments}
    spans: list[KeySpan] = []
    first = manifest.segments[0].keys if manifest.segments else []
    keys: list[Any] = list(takewhile(lambda key: key and key not in first, manifest.keys or []))
    start = 0
    for segment in manifest.segments:
        if segment.keys:
            methods = {key.method for key in segment.keys}
            kept = by_keyformat([key for key in keys if key.method in methods])
            keys = [key for group in (kept | by_keyformat(segment.keys)).values() for key in group]
        if id(segment) not in wanted:
            continue
        if not spans or keys != spans[-1].keys or segment.init_section != spans[-1].init_section:
            spans.append(KeySpan(start, keys, segment.init_section))
        start += 1
    return spans
