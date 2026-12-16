"""An HLS playlist under SAMPLE-AES with MPEG-TS segments or packed ADTS, AC-3 or E-AC-3 audio downloads and decrypts.

The helpers build the streams: FFmpeg makes clear AAC, AC-3 and E-AC-3, and an encrypter written from the "MPEG-2 Stream
Encryption Format for HTTP Live Streaming" encrypts it.
"""

from __future__ import annotations

import dataclasses
import hashlib
import io
import multiprocessing
import subprocess  # nosec B404
import threading
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest
from Cryptodome.Cipher import AES

from tests.core.key_resolver import MemoryVault, key_table, resolver, vaults_of
from tests.core.test_claimed_key_tag import CLAIMED, CLAIMED_KEY
from tests.core.test_rolling_merge_hls_ism import _Handler, base, make_ctx
from unshackle.core import binaries, plugins
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.drm import discovery
from unshackle.core.drm.sample_aes import SampleAES
from unshackle.core.import_service import hls_playlist_kids
from unshackle.core.manifests import HLS
from unshackle.core.manifests.hls import append_packed_audio
from unshackle.core.tracks import Audio
from unshackle.core.tracks.track import Track

pytestmark = pytest.mark.unit

KEY, WRONG = bytes(range(16)), bytes(range(1, 17))
TAG_IV = (7).to_bytes(16, "big")
needs_ffmpeg = pytest.mark.skipif(not binaries.FFMPEG, reason="no FFmpeg")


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


def eac3(size: int, strmtyp: int = 0, substreamid: int = 0) -> bytes:
    """One E-AC-3 syncframe of ``size`` bytes (even): 48 kHz 5.1, bsid 16 and frmsiz ``size // 2 - 1``."""
    words = size // 2 - 1
    byte2 = strmtyp << 6 | substreamid << 3 | words >> 8
    return bytes([0x0B, 0x77, byte2, words & 0xFF, 0x3F, 0x84]) + bytes(n * 7 % 251 for n in range(size - 6))


def ac3(fscod: int, frmsizecod: int, size: int) -> bytes:
    """One AC-3 syncframe (bsid 8) with the codes of the ATSC A/52 frame size table that give ``size`` bytes."""
    return bytes([0x0B, 0x77, 0, 0, fscod << 6 | frmsizecod, 0x40]) + bytes(n * 5 % 251 for n in range(size - 6))


def encrypt_frame(frame: bytes, key: bytes, iv: bytes, cipher: Any = None) -> bytes:
    """SAMPLE-AES of one frame: a 16-byte leader clear, then whole blocks under CBC, a tail under 16 clear.

    The CBC chain starts from ``iv``, or goes on in ``cipher`` (the syncframes of one E-AC-3 audio frame).
    """
    blocks = max(len(frame) - 16, 0) // 16 * 16
    cipher = cipher or AES.new(key, AES.MODE_CBC, iv)
    return frame[:16] + cipher.encrypt(frame[16 : 16 + blocks]) + frame[16 + blocks :]


AC3_KBPS = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640)


def packed_frame(data: bytes, at: int) -> tuple[int, int]:
    """The header before the leader and the length of the ADTS, 48 kHz AC-3 or one-syncframe E-AC-3 frame at ``at``."""
    if data[at : at + 2] != b"\x0b\x77":
        return 7 if data[at + 1] & 1 else 9, (data[at + 3] & 3) << 11 | data[at + 4] << 3 | data[at + 5] >> 5
    if data[at + 5] >> 3 > 10:
        return 0, ((data[at + 2] & 7) << 8 | data[at + 3]) * 2 + 2
    assert data[at + 4] >> 6 == 0, "the test encrypter knows the 48 kHz AC-3 sizes only"
    return 0, AC3_KBPS[(data[at + 4] & 0x3F) >> 1] * 4


def encrypt_packed(data: bytes, key: bytes, iv: bytes) -> bytes:
    """SAMPLE-AES of packed audio: an ADTS frame keeps its header clear before the leader, AC-3 and E-AC-3 start the
    leader at the syncword. ID3 tags stay clear."""
    out, at = bytearray(), 0
    while at < len(data):
        if data[at : at + 3] == b"ID3":
            tag = 10 + sum(byte << shift for byte, shift in zip(data[at + 6 : at + 10], (21, 14, 7, 0), strict=True))
            out += data[at : at + tag]
            at += tag
            continue
        header, length = packed_frame(data, at)
        out += data[at : at + header] + encrypt_frame(data[at + header : at + length], key, iv)
        at += length
    return bytes(out)


def mpeg_crc(data: bytes | bytearray) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = (crc << 1 ^ 0x04C11DB7 if crc & 0x80000000 else crc << 1) & 0xFFFFFFFF
    return crc


SAMPLE_AES_TYPES = {0x1B: 0xDB, 0x0F: 0xCF, 0x81: 0xC1, 0x87: 0xC2}


def escape(nal: bytes) -> bytes:
    """``nal`` with an emulation prevention byte after each two zero bytes that a byte of 3 or less follows."""
    out, zeros = bytearray(), 0
    for byte in nal:
        if zeros >= 2 and byte <= 3:
            out.append(3)
            zeros = 0
        out.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    return bytes(out)


def encrypt_nal(nal: bytes, key: bytes, iv: bytes) -> bytes:
    """SAMPLE-AES of an H.264 slice over 48 bytes: 32 bytes clear, then the first block of each 160 while more than 16
    bytes remain, under one CBC chain; then the NAL unit is escaped again."""
    if not nal or nal[0] & 0x1F not in (1, 5) or len(nal) <= 48:
        return nal
    out, cipher = bytearray(nal), AES.new(key, AES.MODE_CBC, iv)
    for at in range(32, len(out) - 16, 160):
        out[at : at + 16] = cipher.encrypt(bytes(out[at : at + 16]))
    return escape(bytes(out))


def encrypt_h264(es: bytes, key: bytes, iv: bytes) -> bytes:
    pieces = es.split(b"\0\0\1")
    for n, piece in enumerate(pieces[1:], 1):
        nal = piece.rstrip(b"\0")
        pieces[n] = encrypt_nal(nal, key, iv) + piece[len(nal) :]
    return b"\0\0\1".join(pieces)


def payload_at(packet: bytes | bytearray) -> int:
    return 4 + (packet[4] + 1 if packet[3] & 0x20 else 0)


def packetize(pid: int, pes: bytes, field: bytes | None, cc: int) -> tuple[bytes, int]:
    """``pes`` in 188-byte packets from continuity counter ``cc``; the first packet carries the adaptation field body
    ``field`` (a PCR), the last one stuffing. Gives the packets and the next counter."""
    out, pos = bytearray(), 0
    while pos < len(pes):
        chunk = pes[pos : pos + 184 - (0 if field is None else 1 + len(field))]
        room = 184 - len(chunk)
        head = [0x47, (0x40 if not pos else 0) | pid >> 8, pid & 0xFF, (0x30 if room else 0x10) | cc]
        if room:
            body = (field or b"\0")[: room - 1] if room > 1 else b""
            head += [room - 1, *body, *b"\xff" * (room - 1 - len(body))]
        out += bytes(head) + chunk
        pos += len(chunk)
        cc, field = (cc + 1) & 15, None
    return bytes(out), cc


def psi(pid: int, table: bytes) -> bytes:
    """One packet with the PSI section ``table`` and its CRC."""
    section = b"\0" + table + mpeg_crc(table).to_bytes(4, "big")
    return bytes([0x47, 0x40 | pid >> 8, pid & 0xFF, 0x10]) + section + b"\xff" * (184 - len(section))


def encrypt_ts(ts: bytes, key: bytes, iv: bytes) -> bytes:
    """SAMPLE-AES of the H.264, AAC, AC-3 and E-AC-3 streams of an MPEG-TS file: the PMT names the SAMPLE-AES stream
    types, and each PES packet is encrypted and packetized again where it started."""
    packets = [bytearray(ts[at : at + 188]) for at in range(0, len(ts), 188)]
    kinds: dict[int, int] = {}
    current: dict[int, list[bytearray]] = {}
    order: list[bytearray | tuple[int, list[bytearray]]] = []
    for packet in packets:
        pid, start = (packet[1] & 0x1F) << 8 | packet[2], payload_at(packet)
        if pid in kinds and packet[3] & 0x10:
            if packet[1] & 0x40:
                current[pid] = [packet]
                order.append((pid, current[pid]))
            elif pid in current:
                current[pid].append(packet)
            continue
        if pid and packet[1] & 0x40 and packet[start + 1] == 0x02:
            section = start + 1 + packet[start]
            end = section + 3 + ((packet[section + 1] & 0x0F) << 8 | packet[section + 2]) - 4
            i = section + 12 + ((packet[section + 10] & 0x0F) << 8 | packet[section + 11])
            while i < end:
                if packet[i] in SAMPLE_AES_TYPES:
                    kinds[(packet[i + 1] & 0x1F) << 8 | packet[i + 2]] = packet[i]
                    packet[i] = SAMPLE_AES_TYPES[packet[i]]
                i += 5 + ((packet[i + 3] & 0x0F) << 8 | packet[i + 4])
            packet[end : end + 4] = mpeg_crc(packet[section:end]).to_bytes(4, "big")
        order.append(packet)
    out, counters = bytearray(), dict.fromkeys(kinds, 0)
    for item in order:
        if isinstance(item, bytearray):
            out += item
            continue
        pid, run = item
        pes = bytearray(b"".join(packet[payload_at(packet) :] for packet in run))
        head = 9 + pes[8]
        encrypt = encrypt_h264 if kinds[pid] == 0x1B else encrypt_packed
        pes[head:] = encrypt(bytes(pes[head:]), key, iv)
        if pes[4:6] != b"\0\0":
            pes[4:6] = (len(pes) - 6).to_bytes(2, "big")
        field = bytes(run[0][5 : payload_at(run[0])]) if run[0][3] & 0x20 else None
        packed, counters[pid] = packetize(pid, bytes(pes), field, counters[pid])
        out += packed
    return bytes(out)


@pytest.fixture(scope="module")
def clear(tmp_path_factory: pytest.TempPathFactory) -> dict[str, bytes]:
    """Two seconds of AAC as ADTS and as MPEG-TS, of 48 kHz AC-3 and E-AC-3 packed and in MPEG-TS, and one second of
    640x360 H.264 in MPEG-TS without and with B-frames, made by FFmpeg."""
    if not binaries.FFMPEG:
        pytest.skip("no FFmpeg")
    folder = tmp_path_factory.mktemp("clear")
    sine = ["-f", "lavfi", "-i", "sine=frequency=440:duration=2:sample_rate=48000"]
    video = ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=1", "-c:v", "libx264", "-g", "12", "-bf"]
    made = {}
    for name, inputs, codec, rate, fmt in (
        ("adts", sine, "aac", "64k", "adts"),
        ("mpegts", sine, "aac", "64k", "mpegts"),
        ("ac3", sine, "ac3", "192k", "ac3"),
        ("eac3", sine, "eac3", "192k", "eac3"),
        ("ts-ac3", sine, "ac3", "192k", "mpegts"),
        ("ts-eac3", sine, "eac3", "192k", "mpegts"),
        ("h264", [*sine, *video, "0"], "aac", "64k", "mpegts"),
        ("h264-bframes", [*sine, *video, "3"], "eac3", "192k", "mpegts"),
    ):
        path = folder / name
        subprocess.run(  # nosec B603
            [str(binaries.FFMPEG), "-v", "error", *inputs, "-c:a", codec, "-b:a", rate, "-f", fmt, str(path)],
            check=True,
        )
        made[name] = path.read_bytes()
    return made


def frames(path: Path) -> str:
    """The FFmpeg frame MD5s of every stream of ``path``."""
    run = subprocess.run(  # nosec B603
        [str(binaries.FFMPEG), "-v", "error", "-i", str(path), "-map", "0", "-f", "framemd5", "-"],
        capture_output=True,
        check=True,
    )
    return run.stdout.decode()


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
    """``source`` cut at frame bounds into ``count`` packed-audio segments, each with its own ID3 tag."""
    at, bounds = 0, [0]
    while at < len(source):
        at += packed_frame(source, at)[1]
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
    encrypt = encrypt_ts if ext == ".ts" else encrypt_packed
    for i, part in enumerate(parts):
        segment_iv = iv or (sequence + i).to_bytes(16, "big")
        srv.routes[f"/{i}{ext}"] = encrypt(part, KEY, segment_iv)  # type: ignore[attr-defined]
        lines += ["#EXTINF:1.0,", f"{i}{ext}"]
    srv.routes["/a.m3u8"] = "\n".join([*lines, "#EXT-X-ENDLIST"]).encode()  # type: ignore[attr-defined]
    return Audio(
        id_="aud", url=f"{base(srv)}a.m3u8", language="en", descriptor=Track.Descriptor.HLS, codec=Audio.Codec.AAC
    )


@needs_ffmpeg
@pytest.mark.parametrize("fmt", ["adts", "ac3", "eac3"])
@pytest.mark.parametrize("iv", [TAG_IV, None], ids=["tag-iv", "sequence-iv"])
@pytest.mark.parametrize("segmented", [False, True], ids=["after", "decrypt-segments"])
def test_an_identity_packed_audio_playlist_downloads_and_decrypts_to_its_frames(
    server: ThreadingHTTPServer,
    clear: dict[str, bytes],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    iv: bytes | None,
    fmt: str,
    segmented: bool,
) -> None:
    """The decrypted track is the frames of every segment without their ID3 tags, decrypted as they land or after."""
    monkeypatch.setattr(config, "decrypt_segments", segmented)
    tag = '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key.bin"' + (f",IV=0x{iv.hex()}" if iv else "")
    track = serve(server, tag, segments(clear[fmt]), iv)

    HLS.download_track(track, make_ctx(tmp_path, f"a.{fmt}"))

    assert track.path and track.path.read_bytes() == clear[fmt]


@needs_ffmpeg
@pytest.mark.parametrize("fmt", ["adts", "eac3"])
@pytest.mark.parametrize(
    ("method", "count"), [(None, 3), (None, 1), ("AES-128", 3)], ids=["clear", "clear-1", "aes-128"]
)
def test_a_packed_audio_playlist_merges_to_its_frames_without_the_id3_tags(
    server: ThreadingHTTPServer,
    clear: dict[str, bytes],
    tmp_path: Path,
    fmt: str,
    method: str | None,
    count: int,
) -> None:
    """Each segment starts with its own ID3 tag, which mkvmerge reads as bad data in the middle of the track.

    A clear playlist has no EXT-X-KEY tag at all.
    """
    lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:2"]
    if method:
        lines.append(f'#EXT-X-KEY:METHOD={method},URI="key.bin",IV=0x{TAG_IV.hex()}')
    for i, part in enumerate(segments(clear[fmt], count)):
        if method == "AES-128":
            part = AES.new(KEY, AES.MODE_CBC, TAG_IV).encrypt(
                part + bytes([16 - len(part) % 16]) * (16 - len(part) % 16)
            )
        server.routes[f"/{i}.{fmt}"] = part  # type: ignore[attr-defined]
        lines += ["#EXTINF:1.0,", f"{i}.{fmt}"]
    server.routes["/a.m3u8"] = "\n".join([*lines, "#EXT-X-ENDLIST"]).encode()  # type: ignore[attr-defined]
    track = Audio(id_="aud", url=f"{base(server)}a.m3u8", language="en", descriptor=Track.Descriptor.HLS)

    HLS.download_track(track, make_ctx(tmp_path, f"a.{fmt}"))

    assert track.path and track.path.read_bytes() == clear[fmt]


def test_a_packed_audio_segment_keeps_an_id3_tag_that_claims_more_bytes_than_it_holds(tmp_path: Path) -> None:
    segment = tmp_path / "0.aac"
    segment.write_bytes(id3() + b"ID3\4\0\0\x7f\x7f\x7f\x7f" + adts(bytes(20)))
    out = io.BytesIO()

    append_packed_audio(out, segment)

    assert out.getvalue() == segment.read_bytes()[len(id3()) :]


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
            "/0.aac": encrypt_packed(parts[0], KEY, TAG_IV),
            "/1.aac": parts[1],
            "/2.aac": encrypt_packed(parts[2], KEY, TAG_IV),
            "/a.m3u8": "\n".join(lines).encode(),
        }
    )
    track = Audio(id_="aud", url=f"{base(server)}a.m3u8", language="en", descriptor=Track.Descriptor.HLS)
    (tmp_path / "clear.aac").write_bytes(b"".join(parts))

    HLS.download_track(track, make_ctx(tmp_path, "a.aac"))

    assert pcm(track.path) == pcm(tmp_path / "clear.aac")


@needs_ffmpeg
@pytest.mark.parametrize(
    "lead, tag",
    [("", ""), ("#EXT-X-KEY:METHOD=NONE", ""), ("", "#EXT-X-DISCONTINUITY")],
    ids=["untagged", "under-none", "discontinuity"],
)
@pytest.mark.parametrize("segmented", [False, True], ids=["after", "decrypt-segments"])
def test_a_clear_lead_before_the_first_tag_stays_clear(
    server: ThreadingHTTPServer,
    clear: dict[str, bytes],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lead: str,
    tag: str,
    segmented: bool,
) -> None:
    monkeypatch.setattr(config, "decrypt_segments", segmented)
    parts = segments(clear["adts"], 3)
    tag += f'\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key.bin",IV=0x{TAG_IV.hex()}'
    lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:2", lead, "#EXTINF:1.0,", "0.aac", tag]
    lines += ["#EXTINF:1.0,", "1.aac", "#EXTINF:1.0,", "2.aac", "#EXT-X-ENDLIST"]
    server.routes.update(  # type: ignore[attr-defined]
        {
            "/0.aac": parts[0],
            "/1.aac": encrypt_packed(parts[1], KEY, TAG_IV),
            "/2.aac": encrypt_packed(parts[2], KEY, TAG_IV),
            "/a.m3u8": "\n".join(lines).encode(),
        }
    )
    track = Audio(id_="aud", url=f"{base(server)}a.m3u8", language="en", descriptor=Track.Descriptor.HLS)

    HLS.download_track(track, make_ctx(tmp_path, "a.aac"))

    assert track.path and track.path.read_bytes() == clear["adts"]


@needs_ffmpeg
def test_an_identity_mpeg_ts_playlist_decrypts(
    server: ThreadingHTTPServer, clear: dict[str, bytes], tmp_path: Path
) -> None:
    track = serve(server, '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key.bin"', [clear["mpegts"]], None, ext=".ts")
    (tmp_path / "clear.ts").write_bytes(clear["mpegts"])

    HLS.download_track(track, make_ctx(tmp_path, "a.ts"))

    assert pcm(track.path) == pcm(tmp_path / "clear.ts")


@needs_ffmpeg
def test_an_mpeg_ts_playlist_decrypts_to_the_same_bytes_as_it_downloads_and_after_the_download(
    server: ThreadingHTTPServer, clear: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs = []
    for segmented, rolling in ((False, False), (True, False), (True, True)):
        monkeypatch.setattr(config, "decrypt_segments", segmented)
        monkeypatch.setattr(config, "merge_segments", rolling)
        track = serve(
            server, '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key.bin"', [clear["h264-bframes"]] * 3, None, ext=".ts"
        )
        HLS.download_track(track, make_ctx(tmp_path, f"{segmented}-{rolling}.ts"))
        assert track.path
        outputs.append(track.path.read_bytes())

    assert outputs[0] == outputs[1] == outputs[2] and len(outputs[0]) > len(clear["h264-bframes"]) * 2


@needs_ffmpeg
def test_under_decrypt_segments_a_segment_decrypts_before_the_last_one_downloads(
    server: ThreadingHTTPServer, clear: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "decrypt_segments", True)
    track = serve(
        server, f'#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key.bin",IV=0x{TAG_IV.hex()}', segments(clear["adts"], 3), TAG_IV
    )
    landed = threading.Event()
    decrypt_to = SampleAES.decrypt_to

    def decrypt_and_tell(self: SampleAES, *args: Any) -> None:
        decrypt_to(self, *args)
        landed.set()

    monkeypatch.setattr(SampleAES, "decrypt_to", decrypt_and_tell)
    waited: list[bool] = []

    class Gate(dict):
        """Holds the last segment back until a decrypt ends, for at most ten seconds."""

        def get(self, path: str, default: Any = None) -> Any:
            if path == "/2.aac":
                waited.append(landed.wait(10))
            return super().get(path, default)

    server.routes = Gate(server.routes)  # type: ignore[attr-defined]

    HLS.download_track(track, make_ctx(tmp_path, "a.adts"))

    assert waited and all(waited)
    assert track.path and track.path.read_bytes() == clear["adts"]


@needs_ffmpeg
@pytest.mark.parametrize("segmented", [False, True], ids=["after", "decrypt-segments"])
def test_each_key_span_decrypts_with_its_own_key_and_the_media_sequence_iv_of_each_segment(
    server: ThreadingHTTPServer,
    clear: dict[str, bytes],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    segmented: bool,
) -> None:
    """A key change splits the track into key spans, which decrypt after the download also under decrypt_segments."""
    monkeypatch.setattr(config, "decrypt_segments", segmented)
    lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:2", "#EXT-X-MEDIA-SEQUENCE:5"]
    for i, part in enumerate(segments(clear["adts"], 4)):
        key, uri = (KEY, "key.bin") if i < 2 else (WRONG, "other.bin")
        if i in (0, 2):
            lines.append(f'#EXT-X-KEY:METHOD=SAMPLE-AES,URI="{uri}"')
        server.routes[f"/{i}.aac"] = encrypt_packed(part, key, (5 + i).to_bytes(16, "big"))  # type: ignore[attr-defined]
        lines += ["#EXTINF:1.0,", f"{i}.aac"]
    server.routes.update({"/other.bin": WRONG, "/a.m3u8": "\n".join([*lines, "#EXT-X-ENDLIST"]).encode()})  # type: ignore[attr-defined]
    track = Audio(id_="aud", url=f"{base(server)}a.m3u8", language="en", descriptor=Track.Descriptor.HLS)

    HLS.download_track(track, make_ctx(tmp_path, "a.adts"))

    assert track.path and track.path.read_bytes() == clear["adts"]
    assert multiprocessing.active_children() == []


@needs_ffmpeg
def test_under_decrypt_segments_a_wrong_key_stops_the_track_with_one_line_and_no_worker_process(
    server: ThreadingHTTPServer, clear: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "decrypt_segments", True)
    track = serve(
        server, f'#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key.bin",IV=0x{TAG_IV.hex()}', segments(clear["adts"], 3), TAG_IV
    )
    server.routes["/key.bin"] = WRONG  # type: ignore[attr-defined]

    with pytest.raises(click.ClickException, match=r"^The SAMPLE-AES key does not decrypt \d\.aac$"):
        HLS.download_track(track, make_ctx(tmp_path, "a.adts"))

    assert multiprocessing.active_children() == []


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
