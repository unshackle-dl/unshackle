"""Tests for the HLS AES-128 ClearKey DRM system (``unshackle.core.drm.clearkey``).

Covers the correctness guards on the whole-segment AES-128-CBC path:
- ``ClearKey.decrypt`` passing mislabeled-clear / non-block-aligned segments through
  untouched instead of crashing or corrupting (WS1 / F1+F3)
- ``ClearKey.from_m3u_key`` ``data:`` URI parsing and 16-byte key validation (WS5 / F4)
- ``ClearKey.decrypt`` warning once when the PKCS7 unpad fails, and keeping the output
- ``ClearKey.from_m3u_key`` rejecting a key URI body that is not exactly 16 bytes
- the RFC 8216 §5.2 sequence-number IV deriving from a segment's absolute media
  sequence number rather than the post-filter download index (WS2 / F2)
"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
import requests
from Cryptodome.Cipher import AES
from Cryptodome.Util.Padding import pad
from m3u8.model import Key

from unshackle.core.drm.clearkey import SYNC_BYTE, TS_PACKET_SIZE, ClearKey

KEY = bytes.fromhex("00112233445566778899aabbccddeeff")
IV = bytes.fromhex("0f0e0d0c0b0a09080706050403020100")


def encrypt(plaintext: bytes, key: bytes = KEY, iv: bytes = IV) -> bytes:
    return AES.new(key, AES.MODE_CBC, iv).encrypt(pad(plaintext, AES.block_size))


def clear_ts(packets: int = 4) -> bytes:
    # Plaintext MPEG-TS: sync byte 0x47 at every 188-byte packet boundary. Default 4 packets so
    # the fixture satisfies the hardened 4-boundary sniff (and 752 B is 16-aligned, so it must be
    # caught by the clear-TS guard, not the len%16 guard).
    return b"".join(bytes([SYNC_BYTE]) + b"\x00" * (TS_PACKET_SIZE - 1) for _ in range(packets))


def test_valid_encrypted_segment_decrypts(tmp_path) -> None:
    plaintext = b"the quick brown fox jumps over" * 4
    seg = tmp_path / "0.ts"
    seg.write_bytes(encrypt(plaintext))

    ClearKey(key=KEY, iv=IV).decrypt(seg)

    assert seg.read_bytes() == plaintext


def test_a_failed_swap_keeps_the_input(tmp_path, monkeypatch) -> None:
    def refuse(self, target):
        raise PermissionError(target)

    seg = tmp_path / "0.ts"
    seg.write_bytes(encrypt(b"the quick brown fox jumps over" * 4))
    original = seg.read_bytes()
    monkeypatch.setattr(Path, "replace", refuse)

    with pytest.raises(PermissionError):
        ClearKey(key=KEY, iv=IV).decrypt(seg)

    assert seg.read_bytes() == original
    assert list(tmp_path.iterdir()) == [seg]


def test_clear_ts_passes_through(tmp_path) -> None:
    data = clear_ts()
    seg = tmp_path / "0.ts"
    seg.write_bytes(data)

    ClearKey(key=KEY, iv=IV).decrypt(seg)

    assert seg.read_bytes() == data


def test_non_block_aligned_passes_through(tmp_path) -> None:
    data = b"\x01" * 17  # not TS, and not a 16-byte multiple -> not valid CBC ciphertext
    assert len(data) % AES.block_size != 0
    seg = tmp_path / "0.ts"
    seg.write_bytes(data)

    ClearKey(key=KEY, iv=IV).decrypt(seg)

    assert seg.read_bytes() == data


def test_empty_segment_does_not_crash(tmp_path, caplog) -> None:
    seg = tmp_path / "0.ts"
    seg.write_bytes(b"")

    with caplog.at_level("WARNING"):
        ClearKey(key=KEY, iv=IV).decrypt(seg)

    assert not caplog.records

    assert seg.exists()
    assert seg.read_bytes() == b""


def test_warns_once_per_instance(tmp_path, caplog) -> None:
    drm = ClearKey(key=KEY, iv=IV)
    for name in ("0.ts", "1.ts"):
        seg = tmp_path / name
        seg.write_bytes(clear_ts())
        with caplog.at_level("WARNING"):
            drm.decrypt(seg)

    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1


def test_unpad_failure_warns_once_and_keeps_output(tmp_path, caplog) -> None:
    plaintext = b"\x00" * 32
    drm = ClearKey(key=KEY, iv=IV)
    for name in ("0.ts", "1.ts"):
        seg = tmp_path / name
        seg.write_bytes(AES.new(KEY, AES.MODE_CBC, IV).encrypt(plaintext))
        with caplog.at_level("WARNING"):
            drm.decrypt(seg)
        assert seg.read_bytes() == plaintext

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "PKCS7" in warnings[0] and "0.ts" in warnings[0]


def uri_key(monkeypatch, body: bytes) -> tuple[Key, requests.Session]:
    response = requests.Response()
    response.status_code = 200
    response._content = body
    session = requests.Session()
    monkeypatch.setattr(session, "get", lambda url: response)
    key = Key(
        method="AES-128",
        uri="key.bin",
        base_uri="https://example.com/",
        keyformat=None,
        keyformatversions=None,
        iv=None,
    )
    return key, session


def test_uri_key_of_16_bytes_loads(monkeypatch) -> None:
    key, session = uri_key(monkeypatch, KEY)
    assert ClearKey.from_m3u_key(key, session).key == KEY


@pytest.mark.parametrize("length", [0, 15, 17, 32])
def test_uri_key_wrong_length_rejected(monkeypatch, length) -> None:
    key, session = uri_key(monkeypatch, b"\x01" * length)
    with pytest.raises(EOFError, match=f"Unexpected Length of Key \\({length} bytes\\)"):
        ClearKey.from_m3u_key(key, session)


def data_key(raw: bytes, base64_encoded: bool = True) -> Key:
    if base64_encoded:
        uri = "data:text/plain;base64," + base64.b64encode(raw).decode("ascii")
    else:
        uri = "data:text/plain," + raw.decode("latin-1")
    return Key(method="AES-128", uri=uri, base_uri="", keyformat=None, keyformatversions=None, iv=None)


def test_data_uri_key_decodes_and_validates_length() -> None:
    drm = ClearKey.from_m3u_key(data_key(KEY))
    assert drm.key == KEY


def test_data_uri_key_wrong_length_rejected() -> None:
    with pytest.raises(ValueError, match="Unexpected Length"):
        ClearKey.from_m3u_key(data_key(b"\x00" * 8))


def test_raw_data_uri_key_materialises_and_validates() -> None:
    # A raw (non-base64) data: payload must be taken as literal key bytes, not hex-parsed.
    drm = ClearKey.from_m3u_key(data_key(KEY, base64_encoded=False))
    assert drm.key == KEY


SEQ_PLAYLIST = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:100
#EXT-X-KEY:METHOD=AES-128,URI="skd://key"
#EXTINF:6.0,
seg0.ts
#EXTINF:6.0,
seg1.ts
#EXTINF:6.0,
seg2.ts
#EXTINF:6.0,
seg3.ts
#EXT-X-ENDLIST
"""
