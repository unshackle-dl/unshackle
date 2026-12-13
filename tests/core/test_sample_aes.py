"""The SAMPLE-AES decrypter of MPEG-TS segments and packed ADTS, AC-3 and E-AC-3 audio, and the choice of key tag,
Key ID and IV."""

from __future__ import annotations

import dataclasses
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest
from Cryptodome.Cipher import AES

from tests.core.key_resolver import MemoryVault, key_table, resolver, vaults_of
from tests.core.test_claimed_key_tag import CLAIMED, CLAIMED_KEY, INITS, carried, plan_of
from tests.core.test_rolling_merge_hls_ism import make_ctx
from tests.core.test_sample_aes_download import (
    KEY,
    TAG_IV,
    WRONG,
    ac3,
    adts,
    clear,
    eac3,
    encrypt_frame,
    encrypt_packed,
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


def test_packed_audio_keeps_each_header_leader_tail_and_id3_tag_clear_and_decrypts_to_the_frames_alone() -> None:
    frames = [adts(bytes([n % 256]) * n, crc=n % 2 == 1) for n in (10, 31, 32, 33, 47, 48, 100, 1000)]
    clear = id3() + b"".join(frames[:4]) + id3(b"other\0") + b"".join(frames[4:])
    encrypted = encrypt_packed(clear, KEY, TAG_IV)

    assert decrypt_packed_audio(encrypted, KEY, TAG_IV) == b"".join(frames)
    unencrypted = len(id3()) + len(frames[0]) + len(frames[1])
    assert encrypted[:unencrypted] == clear[:unencrypted] and encrypted[unencrypted:] != clear[unencrypted:]


@pytest.mark.parametrize(
    "frames",
    [
        pytest.param([eac3(size) for size in (6, 16, 18, 32, 34, 48, 1024, 4096)], id="eac3"),
        pytest.param(
            [
                ac3(fscod, frmsizecod, size)
                for fscod, frmsizecod, size in (
                    (0, 0, 128),
                    (0, 37, 2560),
                    (1, 0, 138),
                    (1, 1, 140),
                    (1, 37, 2788),
                    (2, 0, 192),
                    (2, 37, 3840),
                )
            ],
            id="ac3",
        ),
    ],
)
def test_packed_dolby_audio_keeps_each_16_byte_leader_and_tail_clear(frames: list[bytes]) -> None:
    encrypted_frames = [encrypt_frame(frame, KEY, TAG_IV) for frame in frames]

    assert decrypt_packed_audio(id3() + b"".join(encrypted_frames), KEY, TAG_IV) == b"".join(frames)
    for frame, encrypted in zip(frames, encrypted_frames, strict=True):
        tail = 16 + (len(frame) - 16) // 16 * 16
        assert encrypted[:16] == frame[:16] and encrypted[tail:] == frame[tail:]
        assert (encrypted[16:tail] != frame[16:tail]) is (tail > 16)


@pytest.mark.parametrize(
    "data",
    [
        bytes(100),
        b"\x0b\x77\0\0\xc0\x40" + bytes(100),
        b"\x0b\x77\0\0\x26\x40" + bytes(100),
        b"\x0b\x77\0\0\0\x88" + bytes(100),
    ],
    ids=["no-syncword", "ac3-reserved-rate", "ac3-reserved-size", "bsid-17"],
)
def test_packed_audio_that_is_not_adts_ac3_or_eac3_is_refused(data: bytes) -> None:
    with pytest.raises(ValueError, match="^No ADTS, AC-3 or E-AC-3 frame at byte 0 of the packed audio$"):
        decrypt_packed_audio(data, KEY, TAG_IV)


def test_the_syncframes_of_one_eac3_audio_frame_share_one_cbc_chain() -> None:
    """Independent substream 0 starts an audio frame; a dependent substream or substream 1 goes on in its chain."""
    frames = [[eac3(100), eac3(68, strmtyp=1), eac3(52, substreamid=1)], [eac3(100), eac3(84, strmtyp=1)]]
    encrypted = b""
    for audio_frame in frames:
        cipher = AES.new(KEY, AES.MODE_CBC, TAG_IV)
        encrypted += b"".join(encrypt_frame(syncframe, KEY, TAG_IV, cipher) for syncframe in audio_frame)

    assert decrypt_packed_audio(id3() + encrypted, KEY, TAG_IV) == b"".join(b"".join(f) for f in frames)


@needs_ffmpeg
@pytest.mark.parametrize("fmt", ["adts", "ac3", "eac3", pytest.param("mpegts", marks=needs_ssadecrypt)])
def test_a_segment_decrypts_in_place_and_a_wrong_key_keeps_the_ciphertext(
    clear: dict[str, bytes], tmp_path: Path, fmt: str
) -> None:
    source = clear[fmt] if fmt == "mpegts" else id3() + clear[fmt]
    encrypted = (encrypt_ts if fmt == "mpegts" else encrypt_packed)(source, KEY, TAG_IV)
    (tmp_path / "clear").write_bytes(clear[fmt])
    segment = tmp_path / "0.seg"
    segment.write_bytes(encrypted)

    with pytest.raises(click.ClickException, match="^The SAMPLE-AES key does not decrypt 0.seg$"):
        SampleAES(WRONG, TAG_IV).decrypt(segment)
    assert segment.read_bytes() == encrypted and sorted(tmp_path.iterdir()) == [tmp_path / "0.seg", tmp_path / "clear"]

    SampleAES(KEY, TAG_IV).decrypt(segment)
    if fmt == "mpegts":
        assert pcm(segment) == pcm(tmp_path / "clear")
    else:
        assert segment.read_bytes() == clear[fmt]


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
