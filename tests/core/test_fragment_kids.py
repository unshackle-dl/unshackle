"""A DASH or HLS track whose fragments name a KID of their own, by a seig sample group, as key rotation does.

The media is CENC from Shaka Packager with two KIDs, and each test compares the decrypted samples with those of the clip
that nothing encrypted.
"""

from __future__ import annotations

import struct
from pathlib import Path
from typing import Any
from uuid import UUID

import click
import pytest

from tests.core.key_resolver import MemoryVault
from tests.core.test_early_key_check import (
    BUILD,
    KEY2,
    KID2,
    Cdm,
    Media,
    Run,
    package,
    rotate,
    samples,
    segment_hits,
    server,
    widevine,
)
from tests.core.test_engine_merge import KEY, KID, SEGMENTS, engine, make_ctx, smooth_fragment, splice
from tests.core.test_hls_keys import decoded
from tests.core.test_ism_fragment_kid import override
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.downloaders import helper
from unshackle.core.drm import ClearKeyCENC, decrypters, verify
from unshackle.core.drm.verify import walk

__all__ = ["engine", "server"]

BOTH = {KID: KEY, KID2: KEY2}

pytestmark = pytest.mark.skipif(
    not (binaries.FFMPEG and binaries.ShakaPackager and binaries.Mp4decrypt and helper.locate()),
    reason="requires ffmpeg, the packagers and boltcutter",
)

MODES = {
    "whole-boltcutter": ("boltcutter", False, False),
    "whole-mp4decrypt": ("mp4decrypt", False, False),
    "whole-shaka": ("shaka", False, False),
    "pool": ("mp4decrypt", True, False),
    "pool-rolling": ("mp4decrypt", True, True),
}


def join(first: bytes, second: bytes) -> bytes:
    """The fragment `first`, with the sample data of its last half from the same samples of `second`."""
    trun = next(body for kind, body, _ in walk(first) if kind == b"trun")
    flags, count = int.from_bytes(first[trun + 1 : trun + 4], "big"), struct.unpack_from(">I", first, trun + 4)[0]
    at = trun + 8 + 4 * bin(flags & 0x5).count("1") + (4 if flags & 0x100 else 0)
    stride = 4 * bin(flags & 0xF00).count("1")
    half = sum(struct.unpack_from(">I", first, at + i * stride)[0] for i in range(count // 2))
    data = samples(first)[:half] + samples(second)[half:]
    return first[: first.index(b"mdat") + 4] + data


def drop_aux(fragment: bytes) -> bytes:
    """The fragment with no saiz or saio box."""
    for box in (b"saiz", b"saio"):
        start, end = next((body - 8, end) for kind, body, end in walk(fragment) if kind == box)
        fragment = splice(fragment, start, end, b"")
    return fragment


def drop_ivs(fragment: bytes) -> bytes:
    """The fragment with no IV and no subsamples for the last half of its samples in the senc box, and no saiz or saio."""
    fragment = drop_aux(fragment)
    senc, end = next((body, end) for kind, body, end in walk(fragment) if kind == b"senc")
    count, at = struct.unpack_from(">I", fragment, senc + 4)[0], senc + 8
    for _ in range(count // 2):
        at += 10 + 6 * struct.unpack_from(">H", fragment, at + 8)[0]
    return splice(fragment, at, end, bytes(2 * (count // 2)))


def zero_kid(init: bytes) -> bytes:
    """The init segment with an all-zero default KID."""
    tenc = init.index(b"tenc") + 4
    return init[: tenc + 8] + bytes(16) + init[tenc + 24 :]


@pytest.fixture(scope="module")
def clips(tmp_path_factory) -> dict[str, Any]:
    """The clear samples, and the clip with KID2 for the last three segments, for the last half of each segment, with
    that half clear, and with an all-zero default KID over one KID and over two."""
    tmp = tmp_path_factory.mktemp("own-kid")
    (init, first), (_, second) = package(tmp, KID, KEY), package(tmp, KID2, KEY2)
    _, clear = package(tmp, KID, KEY, lead=12)
    rotated = [rotate(segment, KID2) for segment in second[3:]]
    named = [rotate(segment, KID) for segment in first]
    halves = [join(a, b) for a, b in zip(first, second, strict=True)]
    lead = [join(a, b) for a, b in zip(first, clear, strict=True)]
    return {
        "clear": b"".join(samples(segment) for segment in clear),
        "plain": (init, first),
        "rotated": (init, first[:3] + rotated),
        "mixed": (init, [rotate(segment, KID2, 24) for segment in halves]),
        "half-clear": (init, [drop_ivs(rotate(segment, None, 24)) for segment in lead]),
        "zero-one": (zero_kid(init), named),
        "zero-two": (zero_kid(init), named[:3] + rotated),
        **cbcs_clips(tmp),
    }


def cbcs_clips(tmp: Path) -> dict[str, Media]:
    """The rotated clip as CBCS, where the seig entry holds the pattern and the constant IV of the tenc box, and the
    clip of KID2 with an all-zero KID and constant IV in that box, as Shaka Packager writes key rotation."""
    (init, first), (other, second) = package(tmp, KID, KEY, "cbcs"), package(tmp, KID2, KEY2, "cbcs")
    tenc = other[other.index(b"tenc") + 4 :]
    entry = tenc[4:8] + tenc[8 : 25 + tenc[24]]

    rotated = [drop_aux(rotate(segment, KID2, entry=entry)) for segment in second]
    at = other.index(b"tenc") + 12
    zeroed = other[:at] + bytes(16) + tenc[24:25] + bytes(tenc[24]) + other[at + 17 + tenc[24] :]
    return {"cbcs": (init, first[:3] + rotated[3:]), "cbcs-zero": (zeroed, rotated)}


def set_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    decryption, segments, rolling = MODES[mode]
    monkeypatch.setattr(config, "decryption", decryption)
    monkeypatch.setattr(config, "decrypt_segments", segments)
    monkeypatch.setattr(config, "merge_segments", rolling)


def download(kind: str, server: Any, media: Media, tmp_path: Path, keys: dict[UUID, str], drm: Any = None) -> Path:
    """Download the track with a licence that gives `keys`."""
    parser, build = BUILD[kind]
    track = build(server, media, "own")
    track.drm = [drm or widevine(KID)]
    ctx = make_ctx(tmp_path, "track.mp4")
    ctx.license_widevine = lambda drm, **kw: drm.content_keys.update(keys)
    parser.download_track(track, ctx)
    return ctx.save_path


@pytest.mark.parametrize("clip", ["rotated", "mixed", "half-clear", "zero-one", "zero-two"])
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", ["dash", "hls"])
def test_each_sample_decrypts_with_the_content_key_of_its_own_kid(
    server, clips, tmp_path, monkeypatch, kind, mode, clip
):
    set_mode(monkeypatch, mode)
    path = download(kind, server, clips[clip], tmp_path, {KID: KEY} if clip == "zero-one" else BOTH)
    assert samples(path.read_bytes()) == clips["clear"]
    assert not verify.has_encrypted_sample_entry(path)
    assert len(decoded(path)) == 48 * SEGMENTS


@pytest.mark.parametrize("mode", ["pool", "pool-rolling"])
def test_an_all_zero_default_kid_that_no_content_key_stands_in_for_leaves_a_clear_header(
    server, clips, tmp_path, monkeypatch, mode
):
    set_mode(monkeypatch, mode)
    path = download("dash", server, clips["zero-two"], tmp_path, BOTH, widevine(KID, KID2))
    assert samples(path.read_bytes()) == clips["clear"]
    assert not verify.has_encrypted_sample_entry(path)


@pytest.mark.parametrize("mode", ["whole-boltcutter", "whole-mp4decrypt", "whole-shaka"])
@pytest.mark.parametrize("clip", ["cbcs", "cbcs-zero"])
def test_a_cbcs_fragment_decrypts_with_the_content_key_and_iv_of_its_own_group(
    server, clips, tmp_path, monkeypatch, mode, clip
):
    set_mode(monkeypatch, mode)
    path = download("dash", server, clips[clip], tmp_path, BOTH if clip == "cbcs" else {KID2: KEY2})
    assert samples(path.read_bytes()) == clips["clear"]


def test_a_clearkey_track_decrypts_with_the_content_key_of_its_own_kid(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "pool")
    path = download("dash", server, clips["rotated"], tmp_path, BOTH, ClearKeyCENC([KID]))
    assert samples(path.read_bytes()) == clips["clear"]


@pytest.mark.parametrize("mode", ["whole-boltcutter", "whole-mp4decrypt", "pool", "pool-rolling"])
@pytest.mark.parametrize("kind", ["dash", "hls"])
def test_a_kid_that_only_a_fragment_names_is_licensed(server, clips, tmp_path, monkeypatch, kind, mode):
    set_mode(monkeypatch, mode)
    asked: list[UUID] = []

    def licence(drm: Any, **kwargs: Any) -> None:
        wanted = [kid for kid in {*drm.kids, *drm.fragment_kids} if kid not in drm.content_keys]
        asked.extend(wanted)
        drm.content_keys.update({kid: BOTH[kid] for kid in wanted})

    run = Run(monkeypatch, MemoryVault({KID: KEY}))
    monkeypatch.setattr(run, "cdm", licence)
    path = run.download(kind, server, clips["rotated"], tmp_path, "own")
    assert samples(path.read_bytes()) == clips["clear"]
    assert asked == [KID2] and set(segment_hits(server, "own")) == {1}


@pytest.mark.parametrize("mode", ["whole-boltcutter", "whole-mp4decrypt", "whole-shaka", "pool", "pool-rolling"])
def test_right_vault_keys_pass_the_decode_check(server, clips, tmp_path, monkeypatch, mode):
    """KID2 comes from the vault too, also when only the fragments name it."""
    set_mode(monkeypatch, mode)
    vault = MemoryVault(BOTH)
    run = Run(monkeypatch, vault)
    path = run.download("dash", server, clips["rotated"], tmp_path, "own")
    assert samples(path.read_bytes()) == clips["clear"]
    assert not vault.told and not run.cdm.calls
    assert not any(run.vaults.proved_wrong(kid, key) for kid, key in BOTH.items())


@pytest.mark.parametrize("mode", ["whole-boltcutter", "whole-mp4decrypt", "whole-shaka", "pool", "pool-rolling"])
def test_a_fragment_kid_with_no_content_key_stops_the_track_with_one_line(server, clips, tmp_path, monkeypatch, mode):
    set_mode(monkeypatch, mode)
    with pytest.raises(click.ClickException) as raised:
        download("dash", server, clips["rotated"], tmp_path, {KID: KEY})
    assert str(raised.value).startswith(f"No content key for KID {KID2.hex} of ")
    assert "\n" not in str(raised.value)


@pytest.mark.parametrize("line", [None, "HTTP 503"])
def test_the_pool_asks_one_licence_for_a_kid_that_the_licence_lacks(server, clips, tmp_path, monkeypatch, line):
    set_mode(monkeypatch, "pool")
    asked: list[Any] = []
    parser, build = BUILD["dash"]
    track = build(server, clips["mixed"], "own")
    track.drm = [widevine(KID)]
    ctx = make_ctx(tmp_path, "track.mp4")

    def licence(drm: Any, track_kid: Any = None, **_: Any) -> None:
        asked.append(track_kid)
        drm.content_keys.setdefault(KID, KEY)
        if line and track_kid == KID2:
            raise click.ClickException(line)

    ctx.license_widevine = licence
    with pytest.raises(click.ClickException, match=line or KID2.hex):
        parser.download_track(track, ctx)
    assert asked.count(KID2) == 1


@pytest.mark.parametrize("decryption", ["boltcutter", "mp4decrypt", "shaka"])
def test_a_piff_override_goes_to_boltcutter_also_when_its_content_key_is_that_of_the_track(
    clips, tmp_path, monkeypatch, decryption
):
    """shaka-packager cannot parse the box."""
    monkeypatch.setattr(config, "decryption", decryption)
    init, segments = clips["plain"]
    path = tmp_path / "track.mp4"
    path.write_bytes(init + b"".join(override(smooth_fragment(segment), KID2) for segment in segments))
    drm = widevine(KID)
    drm.content_keys.update({KID: KEY, KID2: KEY})
    drm.decrypt(path)
    assert samples(path.read_bytes()) == clips["clear"]


def test_a_licence_with_no_content_key_for_a_fragment_kid_ends_the_track(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "whole-mp4decrypt")
    run = Run(monkeypatch, MemoryVault({KID: KEY}), cdm=Cdm())
    with pytest.raises(click.ClickException, match=KID2.hex):
        run.download("dash", server, clips["rotated"], tmp_path, "own")


@pytest.mark.parametrize("mode, clip", [("whole-mp4decrypt", "rotated"), ("whole-shaka", "mixed"), ("pool", "rotated")])
def test_no_boltcutter_stops_the_track_with_one_line(server, clips, tmp_path, monkeypatch, mode, clip):
    set_mode(monkeypatch, mode)
    monkeypatch.setattr(decrypters, "boltcutter", lambda *_: "no boltcutter binary")
    with pytest.raises(click.ClickException) as raised:
        download("dash", server, clips[clip], tmp_path, BOTH)
    line = str(raised.value)
    assert line.startswith(f"Only boltcutter decrypts the fragments of KID {KID2.hex} in ")
    assert line.endswith(": no boltcutter binary") and "\n" not in line


@pytest.mark.parametrize("clip", ["plain", "zero-one"])
@pytest.mark.parametrize("mode", ["whole-mp4decrypt", "whole-shaka", "pool"])
def test_a_track_that_one_content_key_decrypts_needs_no_boltcutter(server, clips, tmp_path, monkeypatch, mode, clip):
    set_mode(monkeypatch, mode)
    monkeypatch.setattr(decrypters, "boltcutter", lambda *_: pytest.fail("called boltcutter"))
    path = download("dash", server, clips[clip], tmp_path, {KID: KEY})
    assert samples(path.read_bytes()) == clips["clear"]


def test_a_file_that_boltcutter_decrypts_is_not_scanned(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "whole-boltcutter")
    monkeypatch.setattr(decrypters, "overriding_kids", lambda *_: pytest.fail("scanned the file"))
    path = download("dash", server, clips["rotated"], tmp_path, BOTH)
    assert samples(path.read_bytes()) == clips["clear"]


def test_the_kid_map_of_the_decode_check_saves_the_scan(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "whole-mp4decrypt")
    monkeypatch.setattr(decrypters, "overriding_kids", lambda *_: pytest.fail("scanned the file twice"))
    run = Run(monkeypatch, MemoryVault(BOTH))
    path = run.download("dash", server, clips["rotated"], tmp_path, "own", KID, KID2)
    assert samples(path.read_bytes()) == clips["clear"]
