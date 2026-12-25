"""``decrypter_for`` sends a track whose sample offsets are not relative to the moof to mp4decrypt."""

from __future__ import annotations

import struct
from pathlib import Path
from uuid import UUID

import pytest

from tests.core.test_kid_windows import box, full
from unshackle.core.config import config
from unshackle.core.drm.verify import decrypter_for, moves_whole, offsets_not_moof_relative

KID = UUID("11223344556677889900aabbccddeeff")
KEY = "00112233445566778899aabbccddeeff"
GPAC_DRM = f"""<?xml version="1.0" encoding="UTF-8"?>
<GPACDRM type="CENC AES-CTR">
<CrypTrack trackID="1" IsEncrypted="1" IV_size="8" first_IV="0x0123456789abcdef" saiSavedBox="senc">
<key KID="0x{KID.hex}" value="0x{KEY}"/>
</CrypTrack>
</GPACDRM>
"""


def trun(flags: int) -> bytes:
    return full(b"trun", struct.pack(">I", 0) + (struct.pack(">i", 100) if flags & 1 else b""), flags=flags)


ABSOLUTE = full(b"tfhd", struct.pack(">IQ", 1, 2322), flags=0x000001)
MOOF_BASE = full(b"tfhd", struct.pack(">I", 1), flags=0x020000)


def fragment(*truns: bytes, tfhd: bytes = MOOF_BASE) -> bytes:
    return box(b"moof", full(b"mfhd", struct.pack(">I", 1)), box(b"traf", tfhd, *truns)) + box(b"mdat", bytes(16))


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        pytest.param(box(b"moov") + fragment(trun(0xA04)), True, id="no-offset"),
        pytest.param(box(b"moov") + fragment(trun(0xA05)), False, id="offset"),
        pytest.param(box(b"moov") + fragment(trun(0xA04), tfhd=ABSOLUTE), True, id="gpac"),
        pytest.param(box(b"moov") + fragment(trun(0xA05), tfhd=ABSOLUTE), True, id="base-and-offset"),
        pytest.param(box(b"moov") + fragment(trun(0xA04), trun(0xA05)), True, id="first-of-two"),
        pytest.param(box(b"moov") + fragment(trun(0xA05)) + fragment(trun(0xA04)), False, id="second-moof"),
        pytest.param(box(b"moov") + box(b"mdat", bytes(16)), False, id="progressive"),
        pytest.param(box(b"moov") + fragment(trun(0xA04))[:30], False, id="truncated"),
        pytest.param(box(b"moov") + box(b"moof", box(b"traf", box(b"trun"))), False, id="empty-trun"),
        pytest.param(box(b"moov") + box(b"moof", b"\x00\x00\x00\x01traf\x00"), False, id="cut-largesize"),
        pytest.param(b"\xff" * 64, False, id="garbage"),
        pytest.param(box(b"moov") + b"\x00\x00\x00\x01moof" + (2**62).to_bytes(8, "big"), False, id="huge-moof"),
        pytest.param(box(b"moov") + b"\x00\x00\x00\x01free" + (2**64 - 1).to_bytes(8, "big"), False, id="huge-box"),
    ],
)
def test_offsets_not_moof_relative(tmp_path: Path, data: bytes, expected: bool) -> None:
    (path := tmp_path / "track.mp4").write_bytes(data)
    assert offsets_not_moof_relative(path) is expected


WHOLE = fragment(trun(0xA05))
LARGE = b"\x00\x00\x00\x01moof" + (len(ABSOLUTE) + 24).to_bytes(8, "big") + box(b"traf", ABSOLUTE)


@pytest.mark.parametrize(
    ("segment", "expected"),
    [
        pytest.param(WHOLE, True, id="offset"),
        pytest.param(box(b"styp") + WHOLE + fragment(trun(0xA04)), True, id="first-moof"),
        pytest.param(fragment(trun(0xA04)), False, id="no-offset"),
        pytest.param(fragment(trun(0xA05), tfhd=ABSOLUTE), False, id="base-and-offset"),
        pytest.param(LARGE, False, id="base-in-a-64-bit-moof"),
        pytest.param(WHOLE[:30], False, id="cut-moof"),
        pytest.param(box(b"moof", b"\x00\x00\x00\x01traf\x00"), False, id="cut-largesize"),
        pytest.param(b"\x00\x00\x00\x01moof", False, id="cut-header"),
        pytest.param(box(b"mdat", bytes(16)), False, id="no-moof"),
        pytest.param(b"", False, id="empty"),
    ],
)
def test_only_a_whole_moof_that_places_its_samples_itself_moves(segment: bytes, expected: bool) -> None:
    assert moves_whole(segment) is expected


def test_decrypter_for_routes_only_the_shaka_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (flagged := tmp_path / "gpac.mp4").write_bytes(box(b"moov") + fragment(trun(0xA04), tfhd=ABSOLUTE))
    (normal := tmp_path / "dash.mp4").write_bytes(box(b"moov") + fragment(trun(0xA05)))
    monkeypatch.setattr(config, "decryption", "shaka")
    assert decrypter_for(flagged) == "mp4decrypt"
    assert decrypter_for(normal) == "shaka"
