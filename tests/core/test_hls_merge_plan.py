"""The merge blocks of an HLS track as a list, with no download and no decrypter."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import UUID

import m3u8
import pytest

from tests.core.test_kid_windows import box, encv, movie
from unshackle.core.drm.verify import clear_header, only_encrypted_entries
from unshackle.core.manifests.hls_merge_plan import Keys, block_starts, merge_blocks

A, B = (m3u8.model.Key("AES-128", "", name) for name in "ab")
KID = UUID(int=0xA)
AVC1 = box(b"avc1", bytes(78))
INITS = {
    "enc": movie(encv(KID)),
    "enc2": movie(encv(UUID(int=0xB))),
    "clear": movie(AVC1),
    "other": movie(box(b"hvc1", bytes(78))),
}


def segments(inits: list[str | None], discontinuities: tuple[int, ...] = ()) -> list[Any]:
    """One wanted segment per init segment name of `inits`."""
    sections = {name: m3u8.model.InitializationSection("", name) for name in inits if name}
    return [
        SimpleNamespace(init_section=sections[name] if name else None, discontinuity=i in discontinuities)
        for i, name in enumerate(inits)
    ]


def stated(wanted: list[Any], keys: Keys, **how: bool) -> list[list[tuple[int, int, str]]]:
    """Each block as its runs: the first segment, the end, and the tag URI, "clear", or "own" for the DRM of the track."""
    starts = block_starts(wanted, keys, lambda section: INITS.get(section.uri))
    return [
        [(run.start, run.end, run.key.uri if run.key else "clear" if run.clear else "own") for run in block]
        for block in merge_blocks(wanted, starts, keys, **how)
    ]


@pytest.mark.parametrize(
    "discontinuities, keys, how, blocks",
    [
        pytest.param((), {}, {}, [[(0, 6, "own")]], id="no-tag"),
        pytest.param((), {0: A}, {}, [[(0, 6, "a")]], id="one-key"),
        pytest.param((), {0: A, 3: B}, {}, [[(0, 3, "a"), (3, 6, "b")]], id="two-keys"),
        pytest.param((), {0: A, 3: A}, {}, [[(0, 6, "a")]], id="the-same-tag-again"),
        pytest.param((), {0: None}, {}, [[(0, 6, "clear")]], id="all-under-none"),
        pytest.param((), {0: A, 4: None}, {}, [[(0, 4, "a"), (4, 6, "clear")]], id="clear-tail"),
        pytest.param((3,), {0: A}, {}, [[(0, 3, "a")], [(3, 6, "a")]], id="a-block-keeps-the-tag-of-the-one-before"),
        pytest.param(
            (3,),
            {0: A, 3: None, 5: A},
            {},
            [[(0, 3, "a")], [(3, 5, "clear"), (5, 6, "a")]],
            id="a-later-block-starts-clear",
        ),
        pytest.param(
            (2, 4), {0: A, 2: None, 4: A}, {}, [[(0, 2, "a")], [(2, 4, "clear")], [(4, 6, "a")]], id="a-clear-block"
        ),
        pytest.param((), {3: A}, {}, [[(0, 3, "clear"), (3, 6, "a")]], id="untagged-lead"),
        pytest.param((), {3: A}, {"lead": True}, [[(0, 6, "a")]], id="untagged-lead-decrypted"),
        pytest.param((), {0: None, 3: A}, {}, [[(0, 3, "clear"), (3, 6, "a")]], id="lead-under-none"),
        pytest.param((), {0: None, 3: A}, {"lead": True}, [[(0, 6, "a")]], id="lead-under-none-decrypted"),
        pytest.param((3,), {3: A}, {"lead": True}, [[(0, 3, "a")], [(3, 6, "a")]], id="untagged-lead-block-decrypted"),
        pytest.param(
            (2,),
            {0: None, 3: A},
            {"lead": True},
            [[(0, 2, "clear")], [(2, 6, "a")]],
            id="only-the-lead-in-the-block-of-the-key",
        ),
        pytest.param((), {0: A, 3: None}, {"own": True}, [[(0, 3, "a"), (3, 6, "own")]], id="none-under-the-track-drm"),
        pytest.param(
            (),
            {0: None, 3: A},
            {"own": True, "lead": True},
            [[(0, 3, "own"), (3, 6, "a")]],
            id="lead-under-the-track-drm",
        ),
    ],
)
def test_the_runs_of_each_block(
    discontinuities: tuple[int, ...], keys: Keys, how: dict[str, bool], blocks: list[list[tuple[int, int, str]]]
) -> None:
    assert stated(segments(["enc"] * 6, discontinuities), keys, **how) == blocks


@pytest.mark.parametrize(
    "inits, keys, starts",
    [
        pytest.param(["enc", "enc", "enc2"], {0: A, 2: B}, [], id="another-key-id"),
        pytest.param(["enc", "clear"], {0: A, 1: None}, [], id="encrypted-then-clear-under-another-tag"),
        pytest.param(["enc", "clear"], {0: A}, [1], id="encrypted-then-clear-under-one-tag"),
        pytest.param(["clear", "enc"], {1: A}, [1], id="clear-then-encrypted"),
        pytest.param(["clear", "other", "other"], {}, [1], id="another-codec"),
        pytest.param(["clear", "lost"], {}, [1], id="an-init-with-no-answer"),
        pytest.param([None, "clear"], {}, [1], id="no-init-then-one"),
    ],
)
def test_an_init_segment_that_needs_its_own_header_starts_a_block(
    inits: list[str | None], keys: Keys, starts: list[int]
) -> None:
    assert block_starts(segments(inits), keys, lambda section: INITS.get(section.uri)) == starts


def test_each_run_names_the_last_init_segment_under_its_key() -> None:
    [runs] = merge_blocks(segments(["enc", "enc2", "enc", "enc2"]), [], {0: A, 2: B})
    assert [run.init.uri for run in runs if run.init] == ["enc2", "enc2"]


def test_a_run_that_takes_a_lead_names_the_init_segment_of_its_key() -> None:
    [[run]] = merge_blocks(segments(["enc", "enc", "enc2"]), [], {2: B}, lead=True)
    assert run.key_init and run.key_init.uri == "enc2"


def test_a_clear_header_reads_clear_samples_and_moves_no_box() -> None:
    init = movie(encv(KID), AVC1)
    assert clear_header(init) == init.replace(b"encv", b"avc1").replace(b"sinf", b"free") != init


@pytest.mark.parametrize("init", [INITS["clear"], b"", b"not an init segment"], ids=["clear", "empty", "junk"])
def test_a_header_with_no_encrypted_entry_stays_as_it_is(init: bytes) -> None:
    assert clear_header(init) == init


@pytest.mark.parametrize(
    "init, only",
    [
        pytest.param(INITS["enc"], True, id="encrypted"),
        pytest.param(movie(encv(KID), AVC1), False, id="one-of-each"),
        pytest.param(INITS["clear"], False, id="clear"),
        pytest.param(b"junk", False, id="junk"),
    ],
)
def test_only_encrypted_entries(init: bytes, only: bool) -> None:
    assert only_encrypted_entries(init) is only
