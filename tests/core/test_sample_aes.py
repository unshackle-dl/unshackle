"""The SAMPLE-AES decrypter of MPEG-TS segments and packed ADTS audio, and the choice of key tag, Key ID and IV."""

from __future__ import annotations

import dataclasses
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest

from tests.core.key_resolver import MemoryVault, key_table, resolver, vaults_of
from tests.core.test_claimed_key_tag import CLAIMED, CLAIMED_KEY, INITS, carried, plan_of
from tests.core.test_rolling_merge_hls_ism import make_ctx
from tests.core.test_sample_aes_download import (
    KEY,
    TAG_IV,
    WRONG,
    adts,
    clear,
    encrypt_adts,
    encrypt_ts,
    id3,
    needs_ffmpeg,
    needs_ssadecrypt,
    pcm,
    segments,
    serve,
    server,
    tagged,
)
from unshackle.core import binaries, plugins
from unshackle.core.drm import CustomDRM, cenc
from unshackle.core.drm.sample_aes import SampleAES, decrypt_packed_audio
from unshackle.core.manifests import HLS
from unshackle.core.manifests.hls_key_plan import HlsKeyPlan, uri_kid
from unshackle.core.tracks import Audio
from unshackle.core.tracks.track import Track

pytestmark = pytest.mark.unit

__all__ = ("clear", "server")

LICENCE_IV = bytes(range(16, 32))


def test_packed_audio_keeps_each_header_leader_tail_and_id3_tag_clear() -> None:
    frames = [adts(bytes([n % 256]) * n, crc=n % 2 == 1) for n in (10, 31, 32, 33, 47, 48, 100, 1000)]
    clear = id3() + b"".join(frames[:4]) + id3(b"other\0") + b"".join(frames[4:])
    encrypted = encrypt_adts(clear, KEY, TAG_IV)

    assert decrypt_packed_audio(encrypted, KEY, TAG_IV) == clear
    unencrypted = len(id3()) + len(frames[0]) + len(frames[1])
    assert encrypted[:unencrypted] == clear[:unencrypted] and encrypted[unencrypted:] != clear[unencrypted:]


def test_packed_audio_that_is_not_adts_is_refused() -> None:
    with pytest.raises(ValueError, match="^No ADTS frame at byte 0 of the packed audio$"):
        decrypt_packed_audio(b"\x0b\x77" + bytes(100), KEY, TAG_IV)


@needs_ffmpeg
@pytest.mark.parametrize("fmt", ["adts", pytest.param("mpegts", marks=needs_ssadecrypt)])
def test_a_segment_decrypts_in_place_and_a_wrong_key_keeps_the_ciphertext(
    clear: dict[str, bytes], tmp_path: Path, fmt: str
) -> None:
    source = id3() + clear["adts"] if fmt == "adts" else clear["mpegts"]
    encrypted = (encrypt_adts if fmt == "adts" else encrypt_ts)(source, KEY, TAG_IV)
    (tmp_path / "clear").write_bytes(source)
    segment = tmp_path / "0.seg"
    segment.write_bytes(encrypted)

    with pytest.raises(click.ClickException, match="^The SAMPLE-AES key does not decrypt 0.seg$"):
        SampleAES(WRONG, TAG_IV).decrypt(segment)
    assert segment.read_bytes() == encrypted and sorted(tmp_path.iterdir()) == [tmp_path / "0.seg", tmp_path / "clear"]

    SampleAES(KEY, TAG_IV).decrypt(segment)
    assert pcm(segment) == pcm(tmp_path / "clear")


def test_an_mpeg_ts_segment_with_a_broken_packet_stops_before_ssadecrypt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(binaries, "Ssadecrypt", Path("/nonexistent/ssadecrypt"))
    segment = tmp_path / "0.ts"
    segment.write_bytes(b"\x47" + bytes(187) + b"\x00" + bytes(187))

    with pytest.raises(click.ClickException, match="^0.ts is not whole MPEG-TS packets$"):
        SampleAES(KEY, TAG_IV).decrypt(segment)


def test_without_ssadecrypt_an_mpeg_ts_segment_stops_with_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(binaries, "Ssadecrypt", None)
    segment = tmp_path / "0.ts"
    segment.write_bytes(b"\x47" + bytes(187))

    with pytest.raises(click.ClickException, match="^ssadecrypt executable not found but is required.$"):
        SampleAES(KEY, TAG_IV).decrypt(segment)
    assert segment.read_bytes() == b"\x47" + bytes(187)


def audio_plan(text: str) -> HlsKeyPlan:
    return plan_of(
        text, Audio(id_="aud", url="https://example.test/a.m3u8", language="en", descriptor=Track.Descriptor.HLS)
    )


@pytest.mark.parametrize("keyformat", ["", ',KEYFORMAT="identity"'], ids=["none", "identity"])
def test_an_identity_tag_is_usable_on_mpeg_ts_and_packed_audio_only(keyformat: str) -> None:
    tag = f'#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key.bin"{keyformat}'

    assert audio_plan(tagged(tag)).first.uri == "key.bin"
    with pytest.raises(NotImplementedError, match="^None of the key systems are supported: SAMPLE-AES"):
        audio_plan(tagged(tag, init=True))


def test_a_claimed_tag_without_an_init_segment_is_keyed_by_its_key_uri_and_skips_the_vaults_and_run_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {CLAIMED.id: CLAIMED})
    plan = audio_plan(tagged(CLAIMED_KEY))
    key = plan.first
    vault = MemoryVault({uri_kid(key): WRONG.hex()})
    keys = resolver(vaults_of(vault))
    keys.service.get_claimed_license = lambda **kw: KEY
    drm, _ = plan.key_drm(key, plan.kid(key, None))
    plan.track.drm = [drm]
    keys.licence_for(plan.track, SimpleNamespace(tracks=SimpleNamespace(videos=[], audio=[plan.track])), key_table())(
        drm, track_kid=drm.kid
    )
    keys.wait_vault_writes()

    assert isinstance(drm, CustomDRM) and not drm.vaulted and drm.kids == [uri_kid(key)]
    assert drm.content_keys == {uri_kid(key): KEY.hex()} and vault.asked == [] and vault.added == {}
    cipher = plan.cipher(drm, key)
    assert isinstance(cipher, SampleAES) and cipher.key == KEY

    again = CustomDRM(CLAIMED.id, kids=[uri_kid(key)], data={"uri": key.uri})
    again.vaulted = False
    keys.service.get_claimed_license = lambda **kw: WRONG
    keys.licence_for(plan.track, SimpleNamespace(tracks=SimpleNamespace(videos=[], audio=[plan.track])), key_table())(
        again, track_kid=again.kid
    )
    assert again.content_keys == {uri_kid(key): WRONG.hex()}


def test_a_claimed_tag_over_mpeg_ts_with_an_init_segment_stops_on_the_init_segment_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Current behaviour: an EXT-X-MAP sends MPEG-TS segments down the fMP4 branch of `HlsKeyPlan.kid`, not to `uri_kid`.

    The MPEG-TS init segment names no Key ID, so `kid` gives None and `key_drm` stops with "names no Key ID".
    """
    monkeypatch.setattr(plugins, "PLUGINS", {CLAIMED.id: CLAIMED})
    monkeypatch.setitem(INITS, "init.ts", (b"\x47\x40\x00\x10" + bytes(184)) * 2)
    monkeypatch.setattr(cenc, "ffprobe", lambda data: {})
    plan = audio_plan(
        f'#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MAP:URI="init.ts"\n{CLAIMED_KEY}\n'
        "#EXTINF:2.0,\n0.ts\n#EXTINF:2.0,\n1.ts\n#EXT-X-ENDLIST\n"
    )
    key, init = plan.first, plan.spans[0].init_section

    assert init is not None and plan.kid(key, init) is None
    with pytest.raises(
        click.ClickException, match="^The init segment of track aud names no Key ID for its CLAIMED key tag$"
    ):
        plan.key_drm(key, plan.kid(key, init))


def test_a_claimed_tag_takes_its_own_iv_else_the_iv_of_the_licence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {CLAIMED.id: CLAIMED})
    for tag, want, licence_iv in (
        (CLAIMED_KEY, LICENCE_IV, True),
        (f"{CLAIMED_KEY},IV=0x{TAG_IV.hex()}", TAG_IV, False),
    ):
        plan = audio_plan(tagged(tag))
        drm = CustomDRM(CLAIMED.id, kids=[uri_kid(plan.first)], data={"uri": plan.first.uri, "iv": LICENCE_IV.hex()})
        drm.vaulted = False
        drm.content_keys[drm.kids[0]] = KEY.hex()

        cipher = plan.cipher(drm, plan.first)

        assert isinstance(cipher, SampleAES) and cipher.iv == want and cipher.licence_iv is licence_iv


@needs_ffmpeg
def test_a_claimed_playlist_with_no_tag_iv_decrypts_with_the_iv_of_the_licence_not_the_media_sequence(
    server: ThreadingHTTPServer, clear: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The licence IV (a FairPlay CKC carries one) is kept; the media-sequence IV is the AES-128 rule."""

    def licence(drm: CustomDRM, carry: Any) -> None:
        carried(drm, carry)
        drm.data["iv"] = LICENCE_IV.hex()

    plugin = dataclasses.replace(CLAIMED, mode="segment", licence=licence)
    monkeypatch.setattr(plugins, "PLUGINS", {CLAIMED.id: plugin})
    parts = segments(clear["adts"])
    track = serve(server, CLAIMED_KEY, parts, LICENCE_IV)
    (tmp_path / "clear.aac").write_bytes(b"".join(parts))
    keys = resolver(vaults_of(MemoryVault()))
    keys.service.get_claimed_license = lambda **kw: KEY
    ctx = make_ctx(tmp_path, "a.aac")
    ctx.license_widevine = keys.licence_for(
        track, SimpleNamespace(tracks=SimpleNamespace(videos=[], audio=[track])), key_table()
    )

    HLS.download_track(track, ctx)

    assert pcm(track.path) == pcm(tmp_path / "clear.aac")
