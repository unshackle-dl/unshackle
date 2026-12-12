"""An HLS playlist under SAMPLE-AES with MPEG-TS segments or packed ADTS audio downloads and decrypts.

The helpers build the streams: FFmpeg makes clear AAC, and an encrypter written from the "MPEG-2 Stream
Encryption Format for HTTP Live Streaming" encrypts it.
"""

from __future__ import annotations

import dataclasses
import hashlib
import subprocess  # nosec B404
import threading
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from Cryptodome.Cipher import AES

from tests.core.key_resolver import MemoryVault, key_table, resolver, vaults_of
from tests.core.test_claimed_key_tag import CLAIMED, CLAIMED_KEY
from tests.core.test_rolling_merge_hls_ism import _Handler, base, make_ctx
from unshackle.core import binaries, plugins
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.drm import discovery
from unshackle.core.import_service import hls_playlist_kids
from unshackle.core.manifests import HLS
from unshackle.core.tracks import Audio
from unshackle.core.tracks.track import Track

pytestmark = pytest.mark.unit

KEY, WRONG = bytes(range(16)), bytes(range(1, 17))
TAG_IV = (7).to_bytes(16, "big")
needs_ffmpeg = pytest.mark.skipif(not binaries.FFMPEG, reason="no FFmpeg")
needs_ssadecrypt = pytest.mark.skipif(not binaries.Ssadecrypt, reason="no ssadecrypt")


def id3(payload: bytes = b"com.example.timestamp\0" + bytes(8)) -> bytes:
    """An ID3v2.4 tag with one PRIV frame, as a packager puts before the frames of each packed-audio segment."""
    frame = b"PRIV" + len(payload).to_bytes(4, "big") + b"\0\0" + payload
    return b"ID3\4\0\0" + bytes((len(frame) >> shift) & 0x7F for shift in (21, 14, 7, 0)) + frame


def adts(data: bytes, crc: bool = False) -> bytes:
    """One ADTS frame around ``data``; with ``crc`` its header is 9 bytes."""
    length = len(data) + (9 if crc else 7)
    header = bytes(
        [0xFF, 0xF0 if crc else 0xF1, 0x50, 0x80 | length >> 11, length >> 3 & 0xFF, (length & 7) << 5 | 0x1F, 0xFC]
    )
    return header + (b"\0\0" if crc else b"") + data


def encrypt_adts(data: bytes, key: bytes, iv: bytes) -> bytes:
    """SAMPLE-AES of ADTS frames: header and a 16-byte leader clear, whole blocks under CBC from ``iv``."""
    out, at = bytearray(), 0
    while at < len(data):
        if data[at : at + 3] == b"ID3":
            tag = 10 + sum(byte << shift for byte, shift in zip(data[at + 6 : at + 10], (21, 14, 7, 0), strict=True))
            out += data[at : at + tag]
            at += tag
            continue
        length = (data[at + 3] & 3) << 11 | data[at + 4] << 3 | data[at + 5] >> 5
        header = 7 if data[at + 1] & 1 else 9
        body = data[at + header : at + length]
        blocks = max(len(body) - 16, 0) // 16 * 16
        out += data[at : at + header] + body[:16] + AES.new(key, AES.MODE_CBC, iv).encrypt(body[16 : 16 + blocks])
        out += body[16 + blocks :]
        at += length
    return bytes(out)


def mpeg_crc(data: bytes | bytearray) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = (crc << 1 ^ 0x04C11DB7 if crc & 0x80000000 else crc << 1) & 0xFFFFFFFF
    return crc


def encrypt_ts(ts: bytes, key: bytes, iv: bytes) -> bytes:
    """SAMPLE-AES of the ADTS audio of an MPEG-TS file in place: the PMT names stream type 0xCF, each PES is encrypted."""
    out, runs = bytearray(ts), []
    for at in range(0, len(out), 188):
        start = at + 4 + (out[at + 4] + 1 if out[at + 3] & 0x20 else 0)
        if (out[at + 1] & 0x1F, out[at + 2]) == (0, 0) or not out[at + 3] & 0x10:
            continue
        if out[at + 1] & 0x40 and out[start + 1] == 0x02:
            section = start + 1 + out[start]
            end = section + 3 + ((out[section + 1] & 0x0F) << 8 | out[section + 2]) - 4
            i = section + 12 + ((out[section + 10] & 0x0F) << 8 | out[section + 11])
            while i < end:
                out[i] = 0xCF if out[i] == 0x0F else out[i]
                i += 5 + ((out[i + 3] & 0x0F) << 8 | out[i + 4])
            out[end : end + 4] = mpeg_crc(out[section:end]).to_bytes(4, "big")
        elif out[at + 1] & 0x40:
            runs.append(list(range(start, at + 188)))
        elif runs:
            runs[-1] += range(start, at + 188)
    for run in runs:
        body = run[9 + out[run[8]] :]
        for i, byte in zip(body, encrypt_adts(bytes(out[i] for i in body), key, iv), strict=True):
            out[i] = byte
    return bytes(out)


@pytest.fixture(scope="module")
def clear(tmp_path_factory: pytest.TempPathFactory) -> dict[str, bytes]:
    """Two seconds of AAC as ADTS and as MPEG-TS, made by FFmpeg."""
    if not binaries.FFMPEG:
        pytest.skip("no FFmpeg")
    folder = tmp_path_factory.mktemp("clear")
    made = {}
    for fmt in ("adts", "mpegts"):
        path = folder / fmt
        subprocess.run(  # nosec B603
            [str(binaries.FFMPEG), "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2"]
            + ["-c:a", "aac", "-b:a", "64k", "-f", fmt, str(path)],
            check=True,
        )
        made[fmt] = path.read_bytes()
    return made


def pcm(path: Path) -> str:
    """The MD5 of the decoded audio of ``path``."""
    run = subprocess.run(  # nosec B603
        [str(binaries.FFMPEG), "-v", "error", "-i", str(path), "-f", "s16le", "-"], capture_output=True, check=True
    )
    return hashlib.md5(run.stdout, usedforsecurity=False).hexdigest()


def tagged(tag: str, init: bool = False) -> str:
    """A media playlist of two segments under ``tag``, with an init segment when ``init``."""
    head = '#EXT-X-MAP:URI="init.mp4"\n' if init else ""
    return f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n{head}{tag}\n#EXTINF:2.0,\n0.aac\n#EXTINF:2.0,\n1.aac\n#EXT-X-ENDLIST\n"


def segments(source: bytes, count: int = 2) -> list[bytes]:
    """``source`` cut at ADTS frame bounds into ``count`` packed-audio segments, each with its own ID3 tag."""
    at, bounds = 0, [0]
    while at < len(source):
        at += (source[at + 3] & 3) << 11 | source[at + 4] << 3 | source[at + 5] >> 5
        bounds.append(at)
    cut = [bounds[len(bounds) * i // count] for i in range(count)] + [len(source)]
    return [id3() + source[a:b] for a, b in zip(cut, cut[1:], strict=False)]


@pytest.fixture
def server() -> Iterator[ThreadingHTTPServer]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.routes = {"/key.bin": KEY}  # type: ignore[attr-defined]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    thread.join(timeout=5)
    DOWNLOAD_CANCELLED.clear()


def serve(
    srv: ThreadingHTTPServer, tag: str, parts: list[bytes], iv: bytes | None, sequence: int = 5, ext: str = ".aac"
) -> Audio:
    """Serve ``parts`` encrypted under ``tag``; with no ``iv`` each segment's IV is its media sequence number."""
    lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:2", f"#EXT-X-MEDIA-SEQUENCE:{sequence}", tag]
    encrypt = encrypt_ts if ext == ".ts" else encrypt_adts
    for i, part in enumerate(parts):
        segment_iv = iv or (sequence + i).to_bytes(16, "big")
        srv.routes[f"/{i}{ext}"] = encrypt(part, KEY, segment_iv)  # type: ignore[attr-defined]
        lines += ["#EXTINF:1.0,", f"{i}{ext}"]
    srv.routes["/a.m3u8"] = "\n".join([*lines, "#EXT-X-ENDLIST"]).encode()  # type: ignore[attr-defined]
    return Audio(
        id_="aud", url=f"{base(srv)}a.m3u8", language="en", descriptor=Track.Descriptor.HLS, codec=Audio.Codec.AAC
    )


@needs_ffmpeg
@pytest.mark.parametrize("iv", [TAG_IV, None], ids=["tag-iv", "sequence-iv"])
def test_an_identity_packed_audio_playlist_downloads_and_decrypts(
    server: ThreadingHTTPServer, clear: dict[str, bytes], tmp_path: Path, iv: bytes | None
) -> None:
    parts = segments(clear["adts"])
    tag = '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key.bin"' + (f",IV=0x{iv.hex()}" if iv else "")
    track = serve(server, tag, parts, iv)
    (tmp_path / "clear.aac").write_bytes(b"".join(parts))

    HLS.download_track(track, make_ctx(tmp_path, "a.aac"))

    assert pcm(track.path) == pcm(tmp_path / "clear.aac")


@needs_ffmpeg
def test_a_clear_segment_under_method_none_between_keyed_segments_stays_clear(
    server: ThreadingHTTPServer, clear: dict[str, bytes], tmp_path: Path
) -> None:
    parts = segments(clear["adts"], 3)
    tag = f'#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key.bin",IV=0x{TAG_IV.hex()}'
    lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:2", tag, "#EXTINF:1.0,", "0.aac", "#EXT-X-KEY:METHOD=NONE"]
    lines += ["#EXTINF:1.0,", "1.aac", tag, "#EXTINF:1.0,", "2.aac", "#EXT-X-ENDLIST"]
    server.routes.update(  # type: ignore[attr-defined]
        {
            "/0.aac": encrypt_adts(parts[0], KEY, TAG_IV),
            "/1.aac": parts[1],
            "/2.aac": encrypt_adts(parts[2], KEY, TAG_IV),
            "/a.m3u8": "\n".join(lines).encode(),
        }
    )
    track = Audio(id_="aud", url=f"{base(server)}a.m3u8", language="en", descriptor=Track.Descriptor.HLS)
    (tmp_path / "clear.aac").write_bytes(b"".join(parts))

    HLS.download_track(track, make_ctx(tmp_path, "a.aac"))

    assert pcm(track.path) == pcm(tmp_path / "clear.aac")


@needs_ssadecrypt
def test_an_identity_mpeg_ts_playlist_decrypts_with_ssadecrypt(
    server: ThreadingHTTPServer, clear: dict[str, bytes], tmp_path: Path
) -> None:
    track = serve(server, '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key.bin"', [clear["mpegts"]], None, ext=".ts")
    (tmp_path / "clear.ts").write_bytes(clear["mpegts"])

    HLS.download_track(track, make_ctx(tmp_path, "a.ts"))

    assert pcm(track.path) == pcm(tmp_path / "clear.ts")


@needs_ffmpeg
def test_a_claimed_packed_audio_playlist_licenses_through_the_service_and_decrypts(
    server: ThreadingHTTPServer, clear: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {CLAIMED.id: dataclasses.replace(CLAIMED, mode="segment")})
    parts = segments(clear["adts"])
    track = serve(server, f"{CLAIMED_KEY},IV=0x{TAG_IV.hex()}", parts, TAG_IV)
    (tmp_path / "clear.aac").write_bytes(b"".join(parts))
    vault = MemoryVault()
    keys = resolver(vaults_of(vault))
    calls: list = []
    keys.service.get_claimed_license = lambda **kw: calls.append(kw["challenge"]) or KEY
    ctx = make_ctx(tmp_path, "a.aac")
    title = SimpleNamespace(tracks=SimpleNamespace(videos=[], audio=[track]))
    ctx.license_widevine = keys.licence_for(track, title, key_table())

    HLS.download_track(track, ctx)
    keys.wait_vault_writes()

    assert pcm(track.path) == pcm(tmp_path / "clear.aac")
    assert calls == [b"challenge claimed://asset-1"] and vault.asked == [] and vault.added == {}


@pytest.mark.parametrize(
    ("tag", "claims", "served", "expected"),
    [
        ('#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key.bin"\n' + CLAIMED_KEY, (), (), False),
        (CLAIMED_KEY, CLAIMED.keyformats, (), False),
        (CLAIMED_KEY, (), CLAIMED.keyformats, False),
        (CLAIMED_KEY.replace("SAMPLE-AES,", "SAMPLE-AES-CTR,"), (), CLAIMED.keyformats, True),
        (CLAIMED_KEY, (), (), True),
    ],
    ids=["identity", "claimed", "served", "served-sample-aes-ctr", "unclaimed"],
)
def test_the_selection_gate_keeps_a_usable_mpeg_ts_tag(
    tag: str, claims: tuple[str, ...], served: tuple[str, ...], expected: bool
) -> None:
    """A tag that the server licenses over --remote is usable as SAMPLE-AES only: the licence gives its IV."""
    track = Audio(id_="aud", url="https://example.test/a.m3u8", language="en", descriptor=Track.Descriptor.HLS)
    track.data["hls"] = {"playlist_text": tagged(tag)}

    assert discovery.fairplay_only(track, None, claims, served) is expected


def test_an_import_takes_no_exported_key_for_an_identity_tag() -> None:
    track = Audio(id_="aud", url="https://example.test/a.m3u8", language="en", descriptor=Track.Descriptor.HLS)
    track.data["hls"] = {"playlist_text": tagged('#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key.bin"')}

    assert hls_playlist_kids(track) is None
