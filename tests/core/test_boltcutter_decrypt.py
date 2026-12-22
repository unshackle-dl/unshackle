"""The boltcutter decrypter: its request, the swap of its output, its fallback on a refusal and its errors."""

from __future__ import annotations

import json
import logging
import os
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from Cryptodome.Cipher import AES

from tests.core.test_kid_windows import A, box, full
from tests.core.test_mp4decrypt_track_key import KEY, two_sinf, write_movie
from tests.core.test_zero_kid_fallback import _widevine
from unshackle.core.config import config
from unshackle.core.downloaders import helper
from unshackle.core.drm.key_args import ZERO_KID
from unshackle.core.drm.verify import has_encrypted_sample_entry
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.utils.subprocess import ToolFailed

POSIX_STUBS = pytest.mark.skipif(sys.platform == "win32", reason="the boltcutter stub is a shell script")


@pytest.fixture
def stub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A boltcutter that records its argv and request, writes C bytes as its output and prints the given event."""
    log = tmp_path / "request.json"

    def install(event: dict[str, Any] | None, code: int = 0, size: int = 0, cut: bool = False) -> Path:
        script = tmp_path / "boltcutter"
        script.write_text(
            "#!/usr/bin/env python3\nimport json, os, signal, sys\n"
            "request = json.loads(sys.stdin.readline())\n"
            f"open({str(log)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'request': request}}))\n"
            f"event = {event!r}\n"
            "if event and event['ev'] == 'done':\n"
            f"    open(request['output'], 'wb').write(b'C' * (os.path.getsize(request['input']) + {size}))\n"
            f"if event:\n    print(json.dumps(event)[: -5 if {cut} else None], end='' if {cut} else '\\n')\n"
            "else:\n    sys.stderr.write('unknown argument decrypt')\n"
            f"if {code} < 0:\n    os.kill(os.getpid(), {-code})\n"
            f"sys.exit({code})\n"
        )
        script.chmod(0o755)
        monkeypatch.setattr(helper, "locate", lambda: script)
        monkeypatch.setattr(config, "decryption", "boltcutter", raising=False)
        return log

    return install


def widevine() -> Any:
    drm = _widevine(A)
    drm.content_keys[A] = KEY
    return drm


@POSIX_STUBS
def test_the_output_replaces_the_track_and_the_keys_go_on_stdin(tmp_path: Path, stub: Any) -> None:
    log = stub({"ev": "done", "fragments": 1, "samples": 1})
    path = write_movie(tmp_path / "track.mp4", two_sinf(A, piff_first=True))
    original = path.read_bytes()
    backup = tmp_path / "track.mp4.enc"
    os.link(path, backup)

    widevine().decrypt(path)

    sent = json.loads(log.read_text())
    assert sent["argv"] == ["decrypt"]
    # every content key, the zero-KID fallback and the key of a PIFF-first track by its ID, as mp4decrypt gets them
    assert sent["request"]["keys"] == {A.hex: KEY, ZERO_KID: KEY}
    assert sent["request"]["track_keys"] == {"1": KEY}
    assert path.read_bytes() == b"C" * len(original)
    assert backup.read_bytes() == original
    assert not Path(sent["request"]["output"]).exists()


@POSIX_STUBS
@pytest.mark.parametrize(
    ("event", "code", "size", "warned"),
    [
        pytest.param({"ev": "refused", "reason": "scheme", "message": "scheme abcd"}, 3, 0, False, id="refused"),
        pytest.param(None, 2, 0, False, id="no-decrypt-command"),
        pytest.param(None, 134, 0, True, id="crash"),
        pytest.param({"ev": "done"}, 0, 1, True, id="wrong-size"),
    ],
)
def test_a_refusal_falls_back_to_the_tool_decrypter_for_picks(
    tmp_path: Path,
    stub: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    event: Any,
    code: int,
    size: int,
    warned: bool,
) -> None:
    stub(event, code, size)
    path = write_movie(tmp_path / "track.mp4", two_sinf(A, piff_first=True))
    drm = widevine()
    shaka: list[Path] = []
    monkeypatch.setattr(type(drm), "decrypt_with_shaka_packager", lambda self, p: shaka.append(p))

    with caplog.at_level(logging.DEBUG, logger="unshackle.core.drm.decrypters"):
        drm.decrypt(path)

    assert shaka == [path]
    assert "boltcutter cannot decrypt track.mp4" in caplog.text
    assert ("boltcutter failed on track.mp4" in caplog.text) == warned


@POSIX_STUBS
def test_an_event_line_cut_by_a_crash_falls_back_to_the_tool_decrypter(
    tmp_path: Path, stub: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stub({"ev": "error", "kind": "disk", "message": "No space left on device"}, 134, cut=True)
    path = write_movie(tmp_path / "track.mp4", two_sinf(A, piff_first=True))
    drm = widevine()
    shaka: list[Path] = []
    monkeypatch.setattr(type(drm), "decrypt_with_shaka_packager", lambda self, p: shaka.append(p))

    with caplog.at_level(logging.DEBUG, logger="unshackle.core.drm.decrypters"):
        drm.decrypt(path)

    assert shaka == [path]
    assert "boltcutter failed on track.mp4 (exit 134" in caplog.text


@POSIX_STUBS
def test_an_interrupt_of_boltcutter_stops_the_run(tmp_path: Path, stub: Any) -> None:
    stub(None, -2)
    path = write_movie(tmp_path / "track.mp4", two_sinf(A, piff_first=True))

    with pytest.raises(KeyboardInterrupt):
        widevine().decrypt(path)


@POSIX_STUBS
def test_an_error_stops_the_track_with_one_coded_line(tmp_path: Path, stub: Any) -> None:
    stub({"ev": "error", "kind": "disk", "errno": 28, "message": "No space left on device (os error 28): 'out'"}, 1)
    path = write_movie(tmp_path / "track.mp4", two_sinf(A, piff_first=True))
    original = path.read_bytes()

    with pytest.raises(ToolFailed) as raised:
        widevine().decrypt(path)

    assert raised.value.error_code == APIErrorCode.DRM_ERROR  # type: ignore[attr-defined]
    assert "\n" not in str(raised.value) and "No space left on device" in str(raised.value)
    assert path.read_bytes() == original
    assert list(tmp_path.glob("*_decrypted*")) == []


def cenc_track(clear: bytes, iv: bytes) -> bytes:
    """An init and one cenc fragment of one sample, encrypted with KEY under KID A."""
    tenc = full(b"tenc", b"\x00\x00\x01\x08" + A.bytes, version=1)
    sinf = box(b"sinf", box(b"frma", b"avc1"), full(b"schm", b"cenc" + struct.pack(">I", 0x10000)), box(b"schi", tenc))
    stsd = full(b"stsd", struct.pack(">I", 1) + box(b"encv", bytes(78), sinf))
    trak = box(b"trak", full(b"tkhd", bytes(8) + struct.pack(">I", 1)), box(b"mdia", box(b"minf", box(b"stbl", stsd))))
    moov = box(b"moov", trak, box(b"mvex", full(b"trex", struct.pack(">IIIII", 1, 1, 0, 0, 0))))
    sealed = AES.new(bytes.fromhex(KEY), AES.MODE_CTR, nonce=iv, initial_value=0).encrypt(clear)

    def fragment(offset: int) -> bytes:
        traf = box(
            b"traf",
            full(b"tfhd", struct.pack(">I", 1), flags=0x20000),
            full(b"trun", struct.pack(">IiI", 1, offset, len(clear)), flags=0x201),
            full(b"senc", struct.pack(">I", 1) + iv),
        )
        return box(b"moof", full(b"mfhd", struct.pack(">I", 1)), traf)

    moof = fragment(0)
    return box(b"ftyp", b"iso6") + moov + fragment(len(moof) + 8) + box(b"mdat", sealed)


def test_the_binary_decrypts_a_cenc_track(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = helper.locate()
    probe = binary and subprocess.run(
        [str(binary), "decrypt"], input="{}\n", capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if not probe or '"fatal"' not in probe.stdout:
        pytest.skip("the boltcutter binary has no decrypt command")
    monkeypatch.setattr(config, "decryption", "boltcutter")
    clear = bytes(range(256)) * 3
    path = tmp_path / "track.mp4"
    path.write_bytes(cenc_track(clear, b"\x01" * 8))
    size = path.stat().st_size

    widevine().decrypt(path)

    assert path.read_bytes().endswith(clear)
    assert path.stat().st_size == size
    assert not has_encrypted_sample_entry(path)
