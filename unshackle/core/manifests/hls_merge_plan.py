"""The merge blocks of an HLS track: what each one holds, stated before the merge moves a segment file."""

from __future__ import annotations

from itertools import pairwise
from typing import Any, NamedTuple

import m3u8

from unshackle.core.drm.cenc import is_clear_init
from unshackle.core.drm.verify import header_shape
from unshackle.core.manifests.hls_keys import ReadInit

Keys = dict[int, m3u8.model.Key | None]
"""The EXT-X-KEY tag that unshackle uses from each wanted segment index on, None for METHOD=NONE (`HlsKeyPlan.keys`)."""


class Run(NamedTuple):
    """The wanted segments from `start` up to `end` of one merge block that decrypt alike.

    `init` is the init segment in force at the end of the run. `key` is the EXT-X-KEY tag that decrypts the run, and
    `key_init` is the init segment in force where the run meets that tag, which names its Key ID. A run with no `key`
    that is not `clear` has no tag: the DRM of the track decrypts it, when there is one.
    """

    start: int
    end: int
    init: m3u8.model.InitializationSection | None
    key: m3u8.model.Key | None = None
    clear: bool = False
    key_init: m3u8.model.InitializationSection | None = None


def tags_in_force(count: int, keys: Keys) -> list[m3u8.model.Key | None]:
    """The tag in force at each of `count` wanted segments; those before the first tag take the first that encrypts."""
    tags: list[m3u8.model.Key | None] = []
    tag = next((key for key in keys.values() if key), None)
    for i in range(count):
        tag = keys.get(i, tag)
        tags.append(tag)
    return tags


def block_starts(wanted_segments: list[Any], keys: Keys, read_init: ReadInit) -> list[int]:
    """The index of each wanted segment that starts a merge block: at an EXT-X-DISCONTINUITY, or where the EXT-X-MAP
    changes to an init segment that needs a header of its own, because one header reads every fragment of a block
    (`new_header`)."""
    tags = tags_in_force(len(wanted_segments), keys)
    return [
        i
        for i, (before, segment) in enumerate(pairwise(wanted_segments), 1)
        if segment.discontinuity
        or new_header(before.init_section, segment.init_section, read_init, rekeyed=tags[i] != tags[i - 1])
    ]


def new_header(
    before: m3u8.model.InitializationSection | None,
    after: m3u8.model.InitializationSection | None,
    read_init: ReadInit,
    rekeyed: bool,
) -> bool:
    """Whether the segments of init segment `after` cannot be read with the header of `before`.

    Inits compare by their bytes, so the same init at another URL needs none. Two that differ only in their
    encryption (`header_shape`) share a header, except where one is clear and the other encrypted: a decrypter
    would read the clear segments under the encrypted header. An encrypted init before a clear one shares it when
    the EXT-X-KEY tag changes there (`rekeyed`), because the merge decrypts the encrypted run alone. An init
    that cannot be read or parsed needs its own.
    """
    if before == after:
        return False
    first, later = (read_init(section) if section else None for section in (before, after))
    if first is None or later is None:
        return True
    if first == later:
        return False
    shape = header_shape(first)
    if shape is None or shape != header_shape(later):
        return True
    clear = is_clear_init(first)
    return clear != is_clear_init(later) and (clear or not rekeyed)


def merge_blocks(
    wanted_segments: list[Any], starts: list[int], keys: Keys, lead: bool = False, own: bool = False
) -> list[list[Run]]:
    """The runs of each merge block in order; `starts` are the `block_starts`.

    The segments before the first tag that encrypts are clear. With `lead` the decrypter of that tag reads them too:
    those with no tag, and those under METHOD=NONE in the same block, join its run. With `own` the DRM of the track
    also decrypts the segments under METHOD=NONE.
    """
    tags = tags_in_force(len(wanted_segments), keys)
    tagged = min(keys, default=len(wanted_segments))
    first = next((at for at, key in keys.items() if key), 0)
    joined = range(max(at for at in (0, *starts) if at <= first), first) if lead and not own else range(0)
    blocks: list[list[Run]] = []
    for i, segment in enumerate(wanted_segments):
        clear = first > 0 and not lead if i < tagged else tags[i] is None and not own
        key = None if clear else tags[i]
        if i in joined:
            key, clear = tags[first], False
        if i == 0 or i in starts:
            blocks.append([])
        runs = blocks[-1]
        if runs and (runs[-1].key, runs[-1].clear) == (key, clear):
            runs[-1] = runs[-1]._replace(end=i + 1, init=segment.init_section)
        else:
            runs.append(Run(i, i + 1, segment.init_section, key, clear, wanted_segments[max(i, first)].init_section))
    return blocks
