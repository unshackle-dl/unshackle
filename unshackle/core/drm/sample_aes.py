"""HLS SAMPLE-AES of MPEG-TS segments and packed ADTS, AC-3 and E-AC-3 audio, with the content key of the EXT-X-KEY tag.

The "MPEG-2 Stream Encryption Format for HTTP Live Streaming" encrypts samples in place with AES-128-CBC.
"""

from __future__ import annotations

import contextlib
import subprocess  # nosec B404
from pathlib import Path

import click
from Cryptodome.Cipher import AES

from unshackle.core import binaries
from unshackle.core.drm.clearkey import SYNC_BYTE, TS_PACKET_SIZE, ClearKey
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.utils.subprocess import FFMPEG_CHECK_TIMEOUT, ToolFailed, ffmpeg_decodes, run_tool

LEADER = 16
AC3_KBPS = (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640)
AC3_RATES = (48000, 44100, 32000)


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
            raise coded(
                ValueError(f"No ADTS, AC-3 or E-AC-3 frame at byte {at} of the packed audio"), APIErrorCode.DRM_ERROR
            )
        header, length, restart = frame
        if length < header:
            raise coded(
                ValueError(f"ADTS frame of {length} bytes at byte {at} of the packed audio"), APIErrorCode.DRM_ERROR
            )
        if restart or not cipher:
            cipher = AES.new(key, AES.MODE_CBC, iv)
        stop = min(at + length, len(data))
        start = min(at + header + LEADER, stop)
        end = start + (stop - start) // 16 * 16
        out += data[at:start] + cipher.decrypt(data[start:end]) + data[end:stop]
        at += length
    return bytes(out)


class SampleAES(ClearKey):
    """SAMPLE-AES of an MPEG-TS segment (ssadecrypt) or of packed audio (in process), one segment per call.

    ssadecrypt exits 0 on a wrong key and stops without an error at the first packet it cannot read, so each MPEG-TS
    segment must be whole packets, the output must keep half the input size, and the first segment of each content key
    must decode. ``licence_iv`` is true when the IV comes from the licence, so no media-sequence IV replaces it.
    """

    checked = False
    licence_iv = False

    def decrypt(self, path: Path) -> None:
        """Decrypt the segment ``path`` in place; a failure keeps the ciphertext and stops the track."""
        data = path.read_bytes()
        if not data:
            return
        output = path.with_name(f"{path.stem}.decrypted{path.suffix}")
        try:
            ts = data[0] == SYNC_BYTE
            if ts:
                self.ssadecrypt(path, data, output)
            else:
                output.write_bytes(decrypt_packed_audio(data, self.key, self.iv))
            if (
                not output.is_file()
                or output.stat().st_size < len(data) // 2
                or (not self.checked and binaries.FFMPEG and not decodes(output, ts))
            ):
                raise coded(
                    click.ClickException(f"The SAMPLE-AES key does not decrypt {path.name}"), APIErrorCode.DRM_ERROR
                )
            self.checked = True
            output.replace(path)
        finally:
            with contextlib.suppress(OSError):
                output.unlink(missing_ok=True)

    def ssadecrypt(self, path: Path, data: bytes, output: Path) -> None:
        """Decrypt the MPEG-TS segment ``path``, which holds ``data``, into ``output`` with ssadecrypt."""
        if not binaries.Ssadecrypt:
            raise coded(
                click.ClickException("ssadecrypt executable not found but is required."), APIErrorCode.DRM_ERROR
            )
        if set(data[: len(data) // TS_PACKET_SIZE * TS_PACKET_SIZE : TS_PACKET_SIZE]) != {SYNC_BYTE}:
            raise coded(click.ClickException(f"{path.name} is not whole MPEG-TS packets"), APIErrorCode.DRM_ERROR)
        cmd = [str(binaries.Ssadecrypt), "--key", self.key.hex(), "--iv", self.iv.hex(), str(path), str(output)]
        try:
            run_tool("ssadecrypt", cmd, "ssadecrypt")
        except ToolFailed as e:
            raise coded(e, APIErrorCode.DRM_ERROR) from None


def decodes(path: Path, ts: bool) -> bool:
    """Whether FFmpeg decodes ``path``; MPEG-TS gets a remux first, which rewrites the PES lengths ssadecrypt leaves stale."""
    if not ts:
        return ffmpeg_decodes(path)
    copy = path.with_name(f"{path.stem}.check.ts")
    try:
        subprocess.run(  # nosec B603
            [str(binaries.FFMPEG), "-nostdin", "-v", "error", "-i", str(path), "-map", "0", "-c", "copy"]
            + ["-f", "mpegts", str(copy)],
            capture_output=True,
            timeout=FFMPEG_CHECK_TIMEOUT,
        )
        return ffmpeg_decodes(copy if copy.is_file() else path)
    except subprocess.TimeoutExpired:
        return True
    finally:
        copy.unlink(missing_ok=True)


__all__ = ("SampleAES", "decrypt_packed_audio")
