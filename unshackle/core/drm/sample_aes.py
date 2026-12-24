"""HLS SAMPLE-AES of MPEG-TS segments and packed ADTS, AC-3 and E-AC-3 audio, with the content key of the EXT-X-KEY tag.

The "MPEG-2 Stream Encryption Format for HTTP Live Streaming" encrypts samples in place with AES-128-CBC.
"""

from __future__ import annotations

import contextlib
import threading
from concurrent.futures import BrokenExecutor, Executor
from pathlib import Path

import click
from Cryptodome.Cipher import AES

from unshackle.core import binaries, process_exit
from unshackle.core.constants import DOWNLOAD_CANCELLED, DownloadCancelled
from unshackle.core.drm.clearkey import SYNC_BYTE, TS_PACKET_SIZE, ClearKey
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.utils.subprocess import ffmpeg_decodes

LEADER = 16
AC3_KBPS = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640)
AC3_RATES = (48000, 44100, 32000)
CLEAR_TYPES = {0xDB: 0x1B, 0xCF: 0x0F, 0xC1: 0x81, 0xC2: 0x87}
H264 = 0xDB


def id3_size(data: bytes, at: int) -> int:
    """The size of the ID3v2 tag at ``at``, footer included, or 0 when none starts there."""
    if data[at : at + 3] != b"ID3" or len(data) < at + 10:
        return 0
    size = data[at + 6 : at + 10]
    return 10 + (size[0] << 21 | size[1] << 14 | size[2] << 7 | size[3]) + (10 if data[at + 5] & 0x10 else 0)


def frame_at(data: bytes, at: int) -> tuple[int, int, bool] | None:
    """The header bytes before the clear leader, the length and the CBC restart of the ADTS, AC-3 or E-AC-3 frame at
    ``at``, else None.

    The 16-byte clear leader of an AC-3 or E-AC-3 syncframe starts at its syncword. E-AC-3 (bsid 11 to 16) restarts the
    CBC chain only at an audio frame, which starts at independent substream 0, not at each syncframe.
    """
    head = data[at : at + 7]
    if len(head) == 7 and head[0] == 0xFF and head[1] & 0xF0 == 0xF0:
        return 7 if head[1] & 1 else 9, (head[3] & 3) << 11 | head[4] << 3 | head[5] >> 5, True
    if len(head) < 6 or head[:2] != b"\x0b\x77":
        return None
    bsid = head[5] >> 3
    if 10 < bsid <= 16:
        strmtyp, substreamid = head[2] >> 6, head[2] >> 3 & 7
        return 0, ((head[2] & 7) << 8 | head[3]) * 2 + 2, strmtyp != 1 and substreamid == 0
    fscod, frmsizecod = head[4] >> 6, head[4] & 0x3F
    if bsid > 16 or fscod > 2 or frmsizecod > 37:
        return None
    words = AC3_KBPS[frmsizecod >> 1] * 96000 // AC3_RATES[fscod] + (frmsizecod & 1 if fscod == 1 else 0)
    return 0, words * 2, True


def decrypt_packed_audio(data: bytes, key: bytes, iv: bytes) -> bytes:
    """Decrypt packed ADTS, AC-3 or E-AC-3 audio into its frames, without the ID3 tags.

    Each audio frame starts the CBC chain again from ``iv``, and a tail under 16 bytes stays clear. The FFmpeg AC-3
    and E-AC-3 demuxers and mkvmerge read an ID3 tag between frames as bad data, so the output drops the tags.
    """
    out = bytearray()
    cipher = None
    at = 0
    while at < len(data):
        if tag := id3_size(data, at):
            at += tag
            continue
        if not (frame := frame_at(data, at)):
            raise ValueError(f"No ADTS, AC-3 or E-AC-3 frame at byte {at} of the audio")
        header, length, restart = frame
        if length < header:
            raise ValueError(f"ADTS frame of {length} bytes at byte {at} of the audio")
        if restart or not cipher:
            cipher = AES.new(key, AES.MODE_CBC, iv)
        stop = min(at + length, len(data))
        start = min(at + header + LEADER, stop)
        end = start + (stop - start) // 16 * 16
        out += data[at:start] + cipher.decrypt(data[start:end]) + data[end:stop]
        at += length
    return bytes(out)


def decrypt_nal(nal: bytes, key: bytes, iv: bytes) -> bytes:
    """Decrypt one H.264 slice NAL unit: 32 bytes clear, then the first 16-byte block of each 160 under one CBC chain.

    The packager encrypts the NAL unit with its emulation prevention bytes and then escapes it again, so one unescape
    gives the clear NAL unit as it was. A block decrypts only when more than 16 bytes remain from its start.
    """
    unescaped = nal.replace(b"\x00\x00\x03", b"\x00\x00")
    if len(unescaped) <= 48:
        return nal
    out = bytearray(unescaped)
    stop = 32 + len(range(32, len(out) - 16, 160)) * 160
    blocks = bytearray((stop - 32) // 10)
    for k in range(16):
        blocks[k::16] = out[32 + k : stop : 160]
    clear = AES.new(key, AES.MODE_CBC, iv).decrypt(blocks)
    for k in range(16):
        out[32 + k : stop : 160] = clear[k::16]
    return bytes(out)


def decrypt_video(es: bytes, key: bytes, iv: bytes, *, pad: bool = False) -> bytes:
    """Decrypt each slice NAL unit (type 1 or 5) of the H.264 elementary stream ``es``; other bytes stay as they are.

    ``pad`` restores a decrypted slice to its encrypted length with trailing zero bytes, so PES packet boundaries keep
    their offsets and timestamps.
    """
    pieces = es.split(b"\x00\x00\x01")
    for n, piece in enumerate(pieces[1:], 1):
        nal = piece.rstrip(b"\x00")
        if nal and nal[0] & 0x1F in (1, 5):
            clear = decrypt_nal(nal, key, iv)
            if pad and len(clear) < len(nal):
                clear += bytes(len(nal) - len(clear))
            pieces[n] = clear + piece[len(nal) :]
    return b"\x00\x00\x01".join(pieces)


def mpeg_crc(data: bytes | bytearray) -> int:
    """The CRC-32/MPEG-2 of a PSI section."""
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = (crc << 1 ^ 0x04C11DB7 if crc & 0x80000000 else crc << 1) & 0xFFFFFFFF
    return crc


def stuffed(packet: bytes, start: int, chunk: bytes) -> bytes:
    """``packet`` with ``chunk`` as its payload from ``start`` on; adaptation-field stuffing fills the room it leaves."""
    head = bytes([*packet[:3], packet[3] | 0x20])
    room = TS_PACKET_SIZE - 5 - len(chunk)
    field = packet[5:start] if packet[3] & 0x20 else b""
    if room and not field:
        field = b"\x00"
    return head + bytes([room]) + field + b"\xff" * (room - len(field)) + chunk


def write_pes(
    out: bytearray,
    slots: list[tuple[int, int]],
    stream_type: int,
    key: bytes,
    iv: bytes,
    clear: bytes | None = None,
) -> None:
    """Decrypt the PES packet in the payloads of ``slots`` (packet offset, payload offset) and write it back over them.

    The packets keep their place, header, continuity counter and adaptation field. A NAL unit can lose escape bytes, so
    the PES length goes down by as much and adaptation-field stuffing takes the bytes it frees from the last packets.
    ``clear`` replaces the decrypted elementary stream when a caller has already decrypted it across a PES boundary.
    """
    payload = b"".join(out[start : at + TS_PACKET_SIZE] for at, start in slots)
    if len(payload) < 9 or payload[:3] != b"\x00\x00\x01":
        raise ValueError(f"No PES start code at byte {slots[0][1]}")
    head = 9 + payload[8]
    length = payload[4] << 8 | payload[5]
    end = 6 + length if length else len(payload)
    es = payload[head:end]
    if clear is None:
        clear = (decrypt_video if stream_type == H264 else decrypt_packed_audio)(es, key, iv)
    shrink = len(es) - len(clear)
    pes = bytearray(payload[:head] + clear + payload[end:])
    if length:
        pes[4:6] = (length - shrink).to_bytes(2, "big")
    sizes = [at + TS_PACKET_SIZE - start for at, start in slots]
    for n in reversed(range(len(sizes))):
        if not shrink:
            break
        freed = min(shrink, sizes[n] - 1)
        sizes[n] -= freed
        shrink -= freed
    if shrink:
        raise ValueError(f"The PES packet at byte {slots[0][0]} lost more bytes than its packets can stuff")
    pos = 0
    for (at, start), size in zip(slots, sizes, strict=True):
        if size == at + TS_PACKET_SIZE - start:
            out[start : at + TS_PACKET_SIZE] = pes[pos : pos + size]
        else:
            out[at : at + TS_PACKET_SIZE] = stuffed(out[at : at + TS_PACKET_SIZE], start - at, pes[pos : pos + size])
        pos += size


def write_stream(
    out: bytearray, groups: list[list[tuple[int, int]]], stream_type: int, key: bytes, iv: bytes
) -> None:
    """Decrypt the PES groups of one PID, joining the stream when a NAL or audio frame crosses a PES boundary."""
    parsed = []
    for slots in groups:
        payload = b"".join(out[start : at + TS_PACKET_SIZE] for at, start in slots)
        if len(payload) < 9 or payload[:3] != b"\x00\x00\x01":
            raise ValueError(f"No PES start code at byte {slots[0][1]}")
        head = 9 + payload[8]
        length = payload[4] << 8 | payload[5]
        end = 6 + length if length else len(payload)
        parsed.append((slots, payload[head:end]))

    def aligned(es: bytes) -> bool:
        if not es:
            return True
        if stream_type == H264:
            return es.startswith((b"\x00\x00\x01", b"\x00\x00\x00\x01"))
        return bool(frame_at(es, 0) or id3_size(es, 0))

    if all(aligned(es) for _, es in parsed):
        for slots, _ in parsed:
            write_pes(out, slots, stream_type, key, iv)
        return
    stream = b"".join(es for _, es in parsed)
    if stream_type == H264:
        clear = decrypt_video(stream, key, iv, pad=True)
    else:
        clear = decrypt_packed_audio(stream, key, iv)
    lengths = [len(es) for _, es in parsed]
    shrink = len(stream) - len(clear)
    for n in reversed(range(len(lengths))):
        take = min(shrink, lengths[n])
        lengths[n] -= take
        shrink -= take
        if not shrink:
            break
    if shrink:
        raise ValueError("The decrypted stream lost more bytes than its PES packets can stuff")
    pos = 0
    for (slots, _), size in zip(parsed, lengths, strict=True):
        write_pes(out, slots, stream_type, key, iv, clear[pos : pos + size])
        pos += size


def decrypt_ts(data: bytes, key: bytes, iv: bytes) -> bytes:
    """Decrypt the H.264, AAC, AC-3 and E-AC-3 PES packets of the MPEG-TS segment ``data``, the last one too, and write
    the clear ``stream_type`` of each in the PMT.

    The parser refuses a packet without its sync byte, a PSI table that does not fit its packet and a segment with no
    SAMPLE-AES ``stream_type`` (HEVC has none). A partial last packet stays as it is.
    """
    out = bytearray(data)
    pmts: set[int] = set()
    seen: set[int] = set()
    streams: dict[int, int] = {}
    pes: dict[int, list[list[tuple[int, int]]]] = {}
    for at in range(0, len(data) - TS_PACKET_SIZE + 1, TS_PACKET_SIZE):
        if data[at] != SYNC_BYTE:
            raise ValueError(f"No MPEG-TS sync byte at byte {at}")
        pid = (data[at + 1] & 0x1F) << 8 | data[at + 2]
        control = data[at + 3] >> 4 & 3
        start = at + 4 + (data[at + 4] + 1 if control & 2 else 0)
        if not control & 1 or start >= at + TS_PACKET_SIZE:
            continue
        unit_start = data[at + 1] & 0x40
        if pid in streams:
            if unit_start:
                pes.setdefault(pid, []).append([])
            if pid in pes:
                pes[pid][-1].append((at, start))
            continue
        if not unit_start or (pid and pid not in pmts):
            continue
        table, end = start + 1 + data[start], at + TS_PACKET_SIZE
        crc = table + 3 + ((data[table + 1] & 0x0F) << 8 | data[table + 2]) - 4 if table + 3 <= end else end
        if not table + (12 if pid else 8) <= crc <= end - 4:
            raise ValueError(f"The PSI table at byte {at} does not fit its MPEG-TS packet")
        if not pid:
            pmts.update(
                (data[i + 2] & 0x1F) << 8 | data[i + 3] for i in range(table + 8, crc, 4) if data[i : i + 2] != b"\0\0"
            )
            continue
        i = table + 12 + ((data[table + 10] & 0x0F) << 8 | data[table + 11])
        while i + 5 <= crc:
            seen.add(data[i])
            if data[i] in CLEAR_TYPES:
                streams[(data[i + 1] & 0x1F) << 8 | data[i + 2]] = data[i]
                out[i] = CLEAR_TYPES[data[i]]
            i += 5 + ((data[i + 3] & 0x0F) << 8 | data[i + 4])
        out[crc : crc + 4] = mpeg_crc(out[table:crc]).to_bytes(4, "big")
    for pid, groups in pes.items():
        write_stream(out, groups, streams[pid], key, iv)
    if not streams:
        types = ", ".join(f"0x{kind:02x}" for kind in sorted(seen)) or "none"
        raise ValueError(f"The MPEG-TS segment holds no SAMPLE-AES stream (stream types: {types})")
    return bytes(out)


CHECK = threading.Lock()
"""Holds back each other segment of a content key until its first decode check ends."""


def decrypt_file(source: str, output: str, key: bytes, iv: bytes) -> None:
    """Decrypt the segment file ``source`` into ``output``: a module function of paths, so a spawned worker can run it."""
    data = Path(source).read_bytes()
    decrypt = decrypt_ts if data[0] == SYNC_BYTE else decrypt_packed_audio
    Path(output).write_bytes(decrypt(data, key, iv))


class SampleAES(ClearKey):
    """SAMPLE-AES of an MPEG-TS segment or of packed audio, one segment per call.

    A wrong key decrypts to noise without an error, so the first segment of each content key must decode; the output
    must also keep half the input size. ``decodes`` holds the verdict of that first segment. ``licence_iv`` is true when
    the IV comes from the licence, so no media-sequence IV replaces it.
    """

    decodes: bool | None = None
    licence_iv = False

    def decrypt(self, path: Path, iv: bytes | None = None, workers: Executor | None = None) -> None:
        """Decrypt the segment ``path`` in place; a failure keeps the ciphertext and stops the track."""
        output = path.with_name(f"{path.stem}.decrypted{path.suffix}")
        try:
            self.decrypt_to(path, output, iv, workers)
            output.replace(path)
        finally:
            with contextlib.suppress(OSError):
                output.unlink(missing_ok=True)

    def decrypt_to(self, path: Path, output: Path, iv: bytes | None = None, workers: Executor | None = None) -> None:
        """Decrypt the segment ``path`` into ``output`` with ``iv``, else the IV of the cipher, on ``workers`` when given.

        A segment the cipher cannot read, a stopped worker and a wrong key each raise one coded line.
        """
        size = path.stat().st_size
        if not size:
            output.write_bytes(b"")
            return
        args = (str(path), str(output), self.key, iv or self.iv)
        try:
            workers.submit(decrypt_file, *args).result() if workers else decrypt_file(*args)
        except ValueError as e:
            raise coded(click.ClickException(f"{path.name}: {e}"), APIErrorCode.DRM_ERROR) from None
        except BrokenExecutor:
            if DOWNLOAD_CANCELLED.is_set() or process_exit.stopping():
                raise DownloadCancelled() from None
            raise coded(
                click.ClickException(f"A SAMPLE-AES worker process stopped on {path.name}"), APIErrorCode.DRM_ERROR
            ) from None
        if output.stat().st_size < size // 2 or not self.decoded(output):
            raise coded(
                click.ClickException(f"The SAMPLE-AES key does not decrypt {path.name}"), APIErrorCode.DRM_ERROR
            )

    def decoded(self, output: Path) -> bool:
        """Whether the first segment of this content key decodes, checked once by FFmpeg when it is present."""
        if self.decodes is not None:
            return self.decodes
        with CHECK:
            if self.decodes is None:
                self.decodes = not binaries.FFMPEG or ffmpeg_decodes(output)
        return self.decodes


__all__ = ("SampleAES", "decrypt_file", "decrypt_packed_audio", "decrypt_ts")
