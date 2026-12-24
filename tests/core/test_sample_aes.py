"""The SAMPLE-AES decrypter of MPEG-TS segments and packed ADTS, AC-3 and E-AC-3 audio, and the choice of key tag,
Key ID and IV."""

from __future__ import annotations

import dataclasses
import multiprocessing
import os
import signal
import subprocess  # nosec B404
import sys
import time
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
    encrypt_h264,
    encrypt_nal,
    encrypt_packed,
    encrypt_ts,
    escape,
    frames,
    id3,
    mpeg_crc,
    needs_ffmpeg,
    packetize,
    payload_at,
    pcm,
    psi,
    segments,
    serve,
    server,
    tagged,
)
from unshackle.core import plugins
from unshackle.core.constants import DOWNLOAD_CANCELLED, DownloadCancelled
from unshackle.core.drm import CustomDRM, cenc
from unshackle.core.drm.sample_aes import SampleAES, decrypt_nal, decrypt_packed_audio, decrypt_ts
from unshackle.core.drm.segment_decrypt import SampleAESDecrypter
from unshackle.core.manifests import HLS
from unshackle.core.manifests.hls_key_plan import HlsKeyPlan, uri_kid
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.tracks import Audio
from unshackle.core.tracks.segment_store import decrypted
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
    with pytest.raises(ValueError, match="^No ADTS, AC-3 or E-AC-3 frame at byte 0 of the audio$"):
        decrypt_packed_audio(data, KEY, TAG_IV)


def test_the_syncframes_of_one_eac3_audio_frame_share_one_cbc_chain() -> None:
    """Independent substream 0 starts an audio frame; a dependent substream or substream 1 goes on in its chain."""
    frames = [[eac3(100), eac3(68, strmtyp=1), eac3(52, substreamid=1)], [eac3(100), eac3(84, strmtyp=1)]]
    encrypted = b""
    for audio_frame in frames:
        cipher = AES.new(KEY, AES.MODE_CBC, TAG_IV)
        encrypted += b"".join(encrypt_frame(syncframe, KEY, TAG_IV, cipher) for syncframe in audio_frame)

    assert decrypt_packed_audio(id3() + encrypted, KEY, TAG_IV) == b"".join(b"".join(f) for f in frames)


TS = ("mpegts", "ts-ac3", "ts-eac3", "h264", "h264-bframes")


@needs_ffmpeg
@pytest.mark.parametrize("fmt", ["adts", "ac3", "eac3", *TS])
def test_a_segment_decrypts_in_place_and_a_wrong_key_keeps_the_ciphertext(
    clear: dict[str, bytes], tmp_path: Path, fmt: str
) -> None:
    """An MPEG-TS segment decrypts to the frames of its clear source, the last PES packet of each stream too."""
    source = clear[fmt] if fmt in TS else id3() + clear[fmt]
    encrypted = (encrypt_ts if fmt in TS else encrypt_packed)(source, KEY, TAG_IV)
    (tmp_path / "clear").write_bytes(clear[fmt])
    segment = tmp_path / "0.seg"
    segment.write_bytes(encrypted)

    with pytest.raises(click.ClickException, match="^The SAMPLE-AES key does not decrypt 0.seg$"):
        SampleAES(WRONG, TAG_IV).decrypt(segment)
    assert segment.read_bytes() == encrypted and sorted(tmp_path.iterdir()) == [tmp_path / "0.seg", tmp_path / "clear"]

    SampleAES(KEY, TAG_IV).decrypt(segment)
    if fmt in TS:
        assert encrypted != clear[fmt] and frames(segment) == frames(tmp_path / "clear")
    else:
        assert segment.read_bytes() == clear[fmt]


def encrypted_segments(clear: dict[str, bytes], folder: Path) -> tuple[list[Path], list[bytes]]:
    """Each MPEG-TS source as segment ``i`` of ``folder``, encrypted with the media sequence IV ``5 + i``."""
    folder.mkdir()
    ivs = [(5 + i).to_bytes(16, "big") for i in range(len(TS))]
    files = [folder / f"{i}.ts" for i in range(len(TS))]
    for path, fmt, iv in zip(files, TS, ivs, strict=True):
        path.write_bytes(encrypt_ts(clear[fmt], KEY, iv))
    return files, ivs


@needs_ffmpeg
def test_the_worker_processes_decrypt_each_segment_with_its_iv_to_the_bytes_of_the_serial_decrypt(
    clear: dict[str, bytes], tmp_path: Path
) -> None:
    """The seam takes the IV at the index of each segment, and a key span after the download takes its own list."""
    serial, ivs = encrypted_segments(clear, tmp_path / "serial")
    span, _ = encrypted_segments(clear, tmp_path / "span")
    seam, _ = encrypted_segments(clear, tmp_path / "seam")
    for path, iv in zip(serial, ivs, strict=True):
        SampleAES(KEY).decrypt(path, iv)
    pool = SampleAESDecrypter(2)
    pool.decrypt_span(SampleAES(KEY), span, ivs)
    pool.close()
    pool = SampleAESDecrypter(2, SampleAES(KEY), ivs)
    outputs = [pool.submit(path, decrypted(path)) for path in reversed(seam)]
    pool.finish()

    assert [path.read_bytes() for path in span] == [path.read_bytes() for path in serial]
    assert [future.result().read_bytes() for future in reversed(outputs)] == [path.read_bytes() for path in serial]
    (tmp_path / "clear").write_bytes(clear[TS[-1]])
    assert frames(serial[-1]) == frames(tmp_path / "clear")
    assert multiprocessing.active_children() == []


@needs_ffmpeg
def test_a_wrong_key_or_a_broken_segment_on_a_worker_stops_with_one_coded_line_and_keeps_the_segment(
    clear: dict[str, bytes], tmp_path: Path
) -> None:
    segment, broken = tmp_path / "0.ts", tmp_path / "1.ts"
    segment.write_bytes(encrypt_ts(clear["h264"], KEY, TAG_IV))
    broken.write_bytes(b"G" + bytes(400))
    pool = SampleAESDecrypter(2, SampleAES(WRONG), [TAG_IV, TAG_IV])
    try:
        with pytest.raises(click.ClickException, match="^The SAMPLE-AES key does not decrypt 0.ts$") as wrong:
            pool.submit(segment, decrypted(segment)).result()
        with pytest.raises(click.ClickException, match="^1.ts: No MPEG-TS sync byte at byte 188$") as refused:
            pool.submit(broken, decrypted(broken)).result()
    finally:
        pool.close()

    for error in (wrong.value, refused.value):
        assert error.error_code is APIErrorCode.DRM_ERROR  # type: ignore[attr-defined]
        assert error.__cause__ is None and (error.__context__ is None or error.__suppress_context__)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["0.ts", "1.ts"]
    assert segment.read_bytes() == encrypt_ts(clear["h264"], KEY, TAG_IV)
    assert multiprocessing.active_children() == []


@needs_ffmpeg
def test_a_cancel_stops_a_key_span_and_leaves_no_worker_process(clear: dict[str, bytes], tmp_path: Path) -> None:
    files, ivs = encrypted_segments(clear, tmp_path / "span")
    pool = SampleAESDecrypter(2)
    DOWNLOAD_CANCELLED.set()
    try:
        with pytest.raises(DownloadCancelled):
            pool.decrypt_span(SampleAES(KEY), files, ivs)
        assert multiprocessing.active_children()
    finally:
        DOWNLOAD_CANCELLED.clear()
        pool.close()

    assert multiprocessing.active_children() == []


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill sends no SIGINT to one process on Windows")
@needs_ffmpeg
def test_a_worker_process_leaves_ctrl_c_to_the_parent(clear: dict[str, bytes], tmp_path: Path) -> None:
    files, ivs = encrypted_segments(clear, tmp_path / "span")
    pool = SampleAESDecrypter(2)
    try:
        pool.decrypt_span(SampleAES(KEY), files[:2], ivs[:2])
        workers = multiprocessing.active_children()
        for worker in workers:
            os.kill(worker.pid, signal.SIGINT)  # type: ignore[arg-type]
        pool.decrypt_span(SampleAES(KEY), files[2:], ivs[2:])
        assert workers and all(worker.is_alive() for worker in workers)
    finally:
        pool.close()


@pytest.mark.skipif(sys.platform == "win32", reason="os.kill(pid, 0) does not probe a process on Windows")
def test_a_worker_process_ends_with_a_parent_that_ends_without_closing_the_pool() -> None:
    parent = subprocess.run(  # nosec B603
        [
            sys.executable,
            "-c",
            "import multiprocessing, os\n"
            "from unshackle.core.drm.segment_decrypt import SampleAESDecrypter\n"
            "if __name__ == '__main__':\n"
            "    pool = SampleAESDecrypter(2)\n"
            "    pool.procs.submit(abs, -1).result()\n"
            "    print(*(worker.pid for worker in multiprocessing.active_children()), flush=True)\n"
            "    os._exit(0)\n",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=60,
    )
    workers = [int(pid) for pid in parent.stdout.split()]

    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    deadline = time.monotonic() + 10
    while any(alive(pid) for pid in workers) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert workers and not any(alive(pid) for pid in workers)


def test_the_resume_identity_of_the_seam_changes_with_the_key_and_with_the_ivs() -> None:
    pools = [
        SampleAESDecrypter(1, SampleAES(KEY), [TAG_IV]),
        SampleAESDecrypter(1, SampleAES(WRONG), [TAG_IV]),
        SampleAESDecrypter(1, SampleAES(KEY), [LICENCE_IV]),
        SampleAESDecrypter(1, SampleAES(KEY), [TAG_IV]),
    ]
    keys = [pool.track_keys for pool in pools]
    for pool in pools:
        pool.close()

    assert keys[0] == keys[3] and len({str(k) for k in keys[:3]}) == 3


@pytest.mark.parametrize("size", [48, 49, 64, 65, 207, 208, 209, 368, 369])
def test_a_slice_keeps_its_leader_and_each_block_that_ends_at_its_end_clear(size: int) -> None:
    """A block decrypts only when more than 16 bytes remain from its start; a slice of 48 bytes or less is all clear."""
    nal = b"\x65" + bytes(n % 251 + 1 for n in range(size - 1))
    encrypted = encrypt_nal(nal, KEY, TAG_IV)

    assert decrypt_nal(encrypted, KEY, TAG_IV) == nal
    assert encrypted[:32] == nal[:32] and (encrypted == nal) is (size <= 48)
    if (size - 32) % 160 == 16:
        assert encrypted[-16:] == nal[-16:]


def pes_packets(ts: bytes, pid: int) -> tuple[list[bytes], list[int]]:
    """The PES packets of ``pid`` and the continuity counters of its packets."""
    pes: list[bytes] = []
    counters = []
    for at in range(0, len(ts), 188):
        packet = ts[at : at + 188]
        if (packet[1] & 0x1F) << 8 | packet[2] == pid:
            counters.append(packet[3] & 15)
            if packet[1] & 0x40:
                pes.append(b"")
            pes[-1] += packet[payload_at(packet) :]
    return pes, counters


def clear_h264_ts(es: bytes, field: bytes) -> bytes:
    """A PAT, a PMT with one H.264 stream on PID 0x100, and one PES of ``es`` whose first packet has the adaptation
    field body ``field``."""
    pes = b"\0\0\1\xe0" + (len(es) + 8).to_bytes(2, "big") + b"\x80\x80\x05\x21\0\x01\0\x01" + es
    pat = psi(0, bytes([0x00, 0xB0, 13, 0, 1, 0xC1, 0, 0, 0, 1, 0xF0, 0x00]))
    pmt = psi(0x1000, bytes([0x02, 0xB0, 18, 0, 1, 0xC1, 0, 0, 0xE1, 0x00, 0xF0, 0, 0x1B, 0xE1, 0x00, 0xF0, 0]))
    return pat + pmt + packetize(0x100, pes, field, 0)[0]


@pytest.mark.parametrize("rest", [160, 17], ids=["208-byte-slice", "one-packet"])
def test_a_slice_whose_ciphertext_needed_escape_bytes_decrypts_to_the_clear_pes_with_its_length_and_counters(
    rest: int,
) -> None:
    """The ciphertext block 00 00 00 ... gets an emulation prevention byte, so the decrypted PES is shorter than the
    encrypted one: the PES length goes down and stuffing fills the packets, which keep their counters and PCR.

    The 208-byte slice ends at its last 16-byte block, before the zero byte of the next 4-byte start code."""
    block = AES.new(KEY, AES.MODE_ECB).decrypt(bytes(3) + bytes(range(1, 14)))
    first = bytes(a ^ b for a, b in zip(block, TAG_IV, strict=True))
    nal = b"\x65" + bytes(range(1, 32)) + first + bytes(n % 251 + 1 for n in range(rest))
    assert escape(nal) == nal
    es = b"\0\0\0\1\x09\xf0\0\0\0\1" + nal + b"\0\0\0\1\x41\x9a"
    pcr = b"\x10\x00\x00\x5d\xc0\x7e\x00"
    clear_ts = clear_h264_ts(es, pcr)

    encrypted = encrypt_ts(clear_ts, KEY, TAG_IV)
    decrypted = decrypt_ts(encrypted, KEY, TAG_IV)

    [clear_pes], _ = pes_packets(clear_ts, 0x100)
    [encrypted_pes], _ = pes_packets(encrypted, 0x100)
    [decrypted_pes], counters = pes_packets(decrypted, 0x100)
    assert len(encrypted) == len(decrypted) and len(encrypted_pes) > len(clear_pes) and decrypted_pes == clear_pes
    assert counters == list(range(len(counters))) and decrypted[: 2 * 188] == clear_ts[: 2 * 188]
    assert decrypted[2 * 188 + 5 : 2 * 188 + 5 + len(pcr)] == pcr


def test_a_slice_split_over_two_pes_packets_decrypts_across_the_boundary() -> None:
    """A slice NAL can run over a PES packet boundary, so the decryptor joins the stream of a PID first.
    Its decrypted NAL is zero-padded to its encrypted length, keeping every PES boundary and timestamp in place."""
    block = AES.new(KEY, AES.MODE_ECB).decrypt(bytes(3) + bytes(range(1, 14)))
    first_block = bytes(a ^ b for a, b in zip(block, TAG_IV, strict=True))
    nal = b"\x65" + bytes(range(1, 32)) + first_block + bytes(n % 251 + 1 for n in range(500))
    assert escape(nal) == nal
    es = b"\0\0\0\1\x09\xf0\0\0\0\1" + nal + b"\0\0\0\1\x41\x9a"
    encrypted_es = encrypt_h264(es, KEY, TAG_IV)
    padding = len(encrypted_es) - len(es)
    assert padding > 0
    # The cut falls inside the first encrypted block of the slice, after the clear part.
    cut = 50
    chunks = (encrypted_es[:cut], encrypted_es[cut:])

    def pes(chunk: bytes) -> bytes:
        return b"\0\0\1\xe0" + (len(chunk) + 8).to_bytes(2, "big") + b"\x80\x80\x05\x21\0\1\0\1" + chunk

    pat = psi(0, bytes([0x00, 0xB0, 13, 0, 1, 0xC1, 0, 0, 0, 1, 0xF0, 0x00]))
    pmt = psi(0x1000, bytes([0x02, 0xB0, 18, 0, 1, 0xC1, 0, 0, 0xE1, 0x00, 0xF0, 0, 0xDB, 0xE1, 0x00, 0xF0, 0]))
    clear_pmt = psi(0x1000, bytes([0x02, 0xB0, 18, 0, 1, 0xC1, 0, 0, 0xE1, 0x00, 0xF0, 0, 0x1B, 0xE1, 0x00, 0xF0, 0]))
    pes_parts = (pes(chunks[0]), pes(chunks[1]))
    first, cc = packetize(0x100, pes_parts[0], None, 0)
    second, _ = packetize(0x100, pes_parts[1], None, cc)
    encrypted = pat + pmt + first + second

    decrypted = decrypt_ts(encrypted, KEY, TAG_IV)

    [one, two], counters = pes_packets(decrypted, 0x100)
    assert len(one) == len(pes_parts[0]) and one[:14] == pes_parts[0][:14]
    assert len(two) == len(pes_parts[1]) and two[:14] == pes_parts[1][:14]
    clear_es = b""
    for packet in (one, two):
        head = 9 + packet[8]
        length = packet[4] << 8 | packet[5]
        clear_es += packet[head : 6 + length if length else len(packet)]
    assert clear_es == es[:10] + nal + bytes(padding) + es[10 + len(nal) :]
    assert decrypted[: len(pat) + len(clear_pmt)] == pat + clear_pmt
    assert len(decrypted) == len(encrypted) and counters == list(range(len(counters)))


def test_a_psi_table_that_does_not_fit_its_packet_is_refused() -> None:
    ts = bytearray(clear_h264_ts(b"\0\0\1\x09\xf0", b""))
    ts[188 + 7] = 200

    with pytest.raises(ValueError, match="^The PSI table at byte 188 does not fit its MPEG-TS packet$"):
        decrypt_ts(bytes(ts), KEY, TAG_IV)


def test_an_mpeg_ts_segment_with_a_broken_packet_is_refused_and_keeps_its_ciphertext(tmp_path: Path) -> None:
    segment = tmp_path / "0.ts"
    segment.write_bytes(b"\x47" + bytes(187) + b"\x00" + bytes(187))

    with pytest.raises(click.ClickException, match="^0.ts: No MPEG-TS sync byte at byte 188$"):
        SampleAES(KEY, TAG_IV).decrypt(segment)
    assert segment.read_bytes() == b"\x47" + bytes(187) + b"\x00" + bytes(187)


@needs_ffmpeg
@pytest.mark.parametrize(("stream_type", "shown"), [(0x0F, "0x0f"), (0x24, "0x24")], ids=["clear-aac", "hevc"])
def test_an_mpeg_ts_segment_with_no_sample_aes_stream_type_is_refused(
    clear: dict[str, bytes], stream_type: int, shown: str
) -> None:
    """HEVC has no SAMPLE-AES stream type in MPEG-TS."""
    ts = bytearray(clear["mpegts"])
    for at in range(0, len(ts), 188):
        if ts[at + 1] & 0x40 and ts[at + 5] == 0x02:
            end = at + 5 + 3 + ((ts[at + 6] & 0x0F) << 8 | ts[at + 7]) - 4
            ts[ts.index(0x0F, at + 17, end)] = stream_type
            ts[end : end + 4] = mpeg_crc(ts[at + 5 : end]).to_bytes(4, "big")

    with pytest.raises(
        ValueError, match=f"^The MPEG-TS segment holds no SAMPLE-AES stream \\(stream types: {shown}\\)$"
    ):
        decrypt_ts(bytes(ts), KEY, TAG_IV)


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
