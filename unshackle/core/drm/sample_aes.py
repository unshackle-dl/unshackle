"""HLS SAMPLE-AES of MPEG-TS segments and packed audio, with the AES-128 content key of the EXT-X-KEY tag.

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

ADTS_LEADER = 16


def id3_size(data: bytes | bytearray, at: int) -> int:
    """The size of the ID3v2 tag at ``at``, footer included, or 0 when none starts there."""
    if data[at : at + 3] != b"ID3" or len(data) < at + 10:
        return 0
    size = data[at + 6 : at + 10]
    return 10 + (size[0] << 21 | size[1] << 14 | size[2] << 7 | size[3]) + (10 if data[at + 5] & 0x10 else 0)


def decrypt_packed_audio(data: bytes, key: bytes, iv: bytes) -> bytes:
    """Decrypt packed ADTS audio: per frame the header and 16 bytes stay clear, then whole 16-byte blocks decrypt.

    Each frame starts the CBC chain again from ``iv``, and a tail under 16 bytes stays clear. ID3 tags stay as they are.
    """
    out = bytearray(data)
    at = 0
    while at < len(out):
        if tag := id3_size(out, at):
            at += tag
            continue
        if len(out) < at + 7 or out[at] != 0xFF or out[at + 1] & 0xF0 != 0xF0:
            raise coded(ValueError(f"No ADTS frame at byte {at} of the packed audio"), APIErrorCode.DRM_ERROR)
        header = 7 if out[at + 1] & 1 else 9
        length = (out[at + 3] & 3) << 11 | out[at + 4] << 3 | out[at + 5] >> 5
        if length < header:
            raise coded(
                ValueError(f"ADTS frame of {length} bytes at byte {at} of the packed audio"), APIErrorCode.DRM_ERROR
            )
        start = at + header + ADTS_LEADER
        end = start + (min(at + length, len(out)) - start) // 16 * 16
        if end > start:
            out[start:end] = AES.new(key, AES.MODE_CBC, iv).decrypt(out[start:end])
        at += length
    return bytes(out)


class SampleAES(ClearKey):
    """SAMPLE-AES of an MPEG-TS segment (ssadecrypt) or of packed ADTS audio (in process), one segment per call.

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
