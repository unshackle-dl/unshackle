"""The AES-128 segments of an HLS track that boltcutter does not merge decrypt on a thread pool as they land.

Each output is compared with the plaintext and with the output of the decrypt after the download, which
``decrypt_segments: false`` still takes. The keys rotate and most tags have no IV, so a segment that takes the key or
the IV of another segment changes the output.
"""

from __future__ import annotations

import importlib
import subprocess
import sys
import threading
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
import requests

from tests.core.test_clearkey import IV as CBC_IV
from tests.core.test_clearkey import KEY, clear_ts
from tests.core.test_clearkey import encrypt as aes_cbc
from tests.core.test_hls_keys import K1, K2, KEYS, NONE, PLAIN, SEQUENCE, TWO_WV
from tests.core.test_hls_keys import download as audio_download
from tests.core.test_hls_keys import playlist
from tests.core.test_hls_subtitle_segments import TEXT, cue
from tests.core.test_hls_subtitle_segments import download as subtitle_download
from tests.core.test_hls_subtitle_segments import fixed
from tests.core.test_resume_hls_integration import server as server  # noqa: F401
from unshackle.core import binaries
from unshackle.core.cdm.detect import cdm_type_stub
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.drm import clearkey
from unshackle.core.drm.clearkey import ClearKey
from unshackle.core.drm.segment_decrypt import AES128Decrypter
from unshackle.core.events import events
from unshackle.core.manifests import hls as hls_module
from unshackle.core.manifests.hls import HLS
from unshackle.core.tracks import Subtitle, Video
from unshackle.core.tracks.track import DownloadContext, Track

CUT = "#EXT-X-DISCONTINUITY"
IV = bytes(range(100, 116))
K2_IV = f"{K2},IV=0x{IV.hex()}"
ADS = {0: [K1], 2: [CUT, NONE], 3: [CUT, K2_IV], 4: [K2], 5: [CUT, K1]}
"""Two keys, one tag with an IV among tags with none, a clear span, and four merge blocks."""


def cipher(i: int, key: str | None, iv: bytes | None = None) -> bytes:
    return aes_cbc(PLAIN[i], KEYS[key], iv or (SEQUENCE + i).to_bytes(16, "big")) if key else PLAIN[i]


SEGMENTS = [cipher(0, "k1"), cipher(1, "k1"), cipher(2, None), cipher(3, "k2", IV), cipher(4, "k2"), cipher(5, "k1")]


@pytest.fixture(autouse=True)
def clean_run(monkeypatch: pytest.MonkeyPatch) -> Any:
    """No FFmpeg, so the blocks join as a binary copy and the output is the sum of the segments."""
    monkeypatch.setattr(binaries, "FFMPEG", None)
    monkeypatch.setattr(config, "sample", None)
    monkeypatch.setattr(config, "decrypt_segments", True)
    monkeypatch.setattr(config, "merge_segments", True)
    monkeypatch.setattr(config, "decryption", "boltcutter")
    monkeypatch.setattr(config, "continue_downloads", False)
    DOWNLOAD_CANCELLED.clear()
    yield
    DOWNLOAD_CANCELLED.clear()


@pytest.fixture
def in_place(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The segments that the decrypt after the download takes."""
    names: list[str] = []
    decrypt = ClearKey.decrypt
    monkeypatch.setattr(ClearKey, "decrypt", lambda drm, path: (names.append(path.name), decrypt(drm, path))[1])
    return names


def download(
    server: Any,
    folder: Path,
    tags: dict[int, list[str]] = ADS,
    segments: list[bytes] = SEGMENTS,
    workers: int = 4,
    drop: tuple[int, ...] = (),
) -> bytes:
    """The output of HLS.download_track on `segments`; an empty one answers with status 404."""
    server.routes |= {f"/{name}": key for name, key in KEYS.items()}
    server.routes["/media.m3u8"] = playlist(tags).encode()
    server.routes |= {f"/s{i}.ts": data or None for i, data in enumerate(segments)}
    track = Video(
        url=f"http://127.0.0.1:{server.server_address[1]}/media.m3u8",
        language="en",
        descriptor=Track.Descriptor.HLS,
        codec=Video.Codec.AVC,
    )
    track.OnSegmentFilter = lambda segment: segment.uri in {f"s{i}.ts" for i in drop}
    ctx = DownloadContext(
        save_path=folder / "video.mp4",
        save_dir=folder / "video.mp4_segments",
        progress=lambda **_: None,
        session=requests.Session(),
        max_workers=workers,
    )
    HLS.download_track(track, ctx)
    return ctx.save_path.read_bytes()


@pytest.mark.parametrize(
    "sample, drop, wanted",
    [
        pytest.param(None, (), range(6), id="whole-track"),
        pytest.param((6, 36), (), range(1, 6), id="sample-past-the-first-tag"),
        pytest.param((24, 36), (), [4, 5], id="sample-past-the-tag-with-an-iv"),
        pytest.param(None, (1, 3), [0, 2, 4, 5], id="filter-with-holes"),
    ],
)
def test_the_pool_gives_the_bytes_of_the_decrypt_after_the_download(
    server: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_place: list[str],
    sample: tuple[int, int] | None,
    drop: tuple[int, ...],
    wanted: Any,
) -> None:
    monkeypatch.setattr(config, "sample", sample)
    blocks: list[str] = []
    merge = HLS.merge_segments
    monkeypatch.setattr(
        HLS,
        "merge_segments",
        lambda segments, **kw: (blocks.extend(s.name for s in segments), merge(segments, **kw))[1],
    )

    pooled = download(server, tmp_path / "pool", drop=drop)

    assert pooled == b"".join(PLAIN[i] for i in wanted)
    assert in_place == []
    asked = [path[1:] for path in server.requests if path != "/media.m3u8"]
    first = next(i for i, name in enumerate(asked) if name.endswith(".ts"))
    assert set(asked[:first]) <= KEYS.keys() and not set(asked[first:]) & KEYS.keys()

    monkeypatch.setattr(config, "decrypt_segments", False)
    after, blocks[:] = list(blocks), []
    assert download(server, tmp_path / "loop", drop=drop) == pooled
    assert len(in_place) == len(wanted) - (2 in wanted)
    assert after == blocks


def test_a_segment_decrypts_before_the_last_one_lands(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    decrypted, seen = threading.Event(), []
    decrypt_to = ClearKey.decrypt_to
    monkeypatch.setattr(ClearKey, "decrypt_to", lambda *args: (decrypt_to(*args), decrypted.set())[0])

    def landed(track: Any, segment: Path) -> None:
        if segment.stem == "5":
            seen.append(decrypted.wait(10))

    events.subscribe(events.Types.SEGMENT_DOWNLOADED, landed)
    try:
        output = download(server, tmp_path, workers=1)
    finally:
        events.unsubscribe(events.Types.SEGMENT_DOWNLOADED, landed)

    assert seen == [True]
    assert output == b"".join(PLAIN)


@pytest.mark.parametrize("decryption", ["shaka", "mp4decrypt"])
def test_the_pool_takes_a_track_with_one_block_that_boltcutter_does_not_decrypt(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_place: list[str], decryption: str
) -> None:
    monkeypatch.setattr(config, "decryption", decryption)

    output = download(server, tmp_path, {0: [K1]}, [cipher(i, "k1") for i in range(6)])

    assert output == b"".join(PLAIN)
    assert in_place == []


def test_packed_audio_keeps_the_decrypt_after_the_download(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_place: list[str]
) -> None:
    segments: list[str | None] = ["k1"] * 3 + ["k2"] * 3
    tags = {0: [K1], 3: [CUT, K2]}

    assert audio_download(server, tmp_path, monkeypatch, tags, segments, cdm=None) == b"".join(PLAIN)
    assert len(in_place) == 6


def test_a_subtitle_keeps_the_decrypt_after_the_download(server: Any, tmp_path: Path, in_place: list[str]) -> None:
    output = subtitle_download(server, tmp_path, {0: [K1], 3: [CUT, K2]}, TEXT, Subtitle.Codec.WebVTT)

    assert output == fixed(*(cue(i, i if i < 3 else i + 18) for i in range(6)))
    assert len(in_place) == 6


def test_a_content_key_of_another_length_keeps_the_decrypt_after_the_download(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_place: list[str]
) -> None:
    key = bytes(range(24))
    monkeypatch.setattr(HLS, "get_drm", lambda *args, **kwargs: ClearKey(key))
    segments = [aes_cbc(data, key, (SEQUENCE + i).to_bytes(16, "big")) for i, data in enumerate(PLAIN)]

    assert download(server, tmp_path, {0: [K1], 3: [CUT]}, segments) == b"".join(PLAIN)
    assert len(in_place) == 6


def test_a_widevine_track_asks_for_no_aes_128_pair(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hls_module, "decrypt_track", lambda *args, **kwargs: None)
    monkeypatch.setattr(hls_module, "check_decrypted", lambda *args: None)
    monkeypatch.setattr(HLS, "aes_pairs", lambda *args: pytest.fail("a Widevine tag is no AES-128 tag"))
    server.routes |= {"/init.mp4": b"init"}
    tags = {at: ['#EXT-X-MAP:URI="init.mp4"', *found] for at, found in TWO_WV.items()}

    def licence(drm: Any, track_kid: Any = None) -> None:
        drm.content_keys.update({kid: "01" * 16 for kid in drm.kids})

    audio_download(server, tmp_path, monkeypatch, tags, cdm=cdm_type_stub("widevine"), licence=licence)


def test_the_run_after_a_failed_one_gives_the_same_bytes(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first run gets a wrong content key, so no segment that it decrypted may reach the output of the second."""
    monkeypatch.setattr(config, "continue_downloads", True)
    monkeypatch.setattr(importlib.import_module("unshackle.core.downloaders.requests"), "MAX_ATTEMPTS", 1)
    tags = {0: [K1], 3: [CUT]}
    segments = [cipher(i, "k1") for i in range(6)]
    with monkeypatch.context() as first, pytest.raises(requests.HTTPError):
        first.setitem(KEYS, "k1", bytes(16))
        download(server, tmp_path, tags, [*segments[:5], b""], workers=1)
    stale = {path.name for path in tmp_path.rglob("*.clear")}
    assert stale and stale <= {f"{i}.clear" for i in range(5)}
    DOWNLOAD_CANCELLED.clear()

    assert download(server, tmp_path, tags, segments) == b"".join(PLAIN)


def test_a_segment_file_that_windows_locks_stays_out_of_the_merge(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pool cannot remove the ciphertext, so each index has two files until the store drops the ciphertext."""
    unlink, locked = Path.unlink, []

    def refuse(path: Path, missing_ok: bool = False) -> None:
        if path.suffix == ".ts" and threading.current_thread() is not threading.main_thread():
            locked.append(path.name)
            raise PermissionError(path)
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse)

    assert download(server, tmp_path) == b"".join(PLAIN)
    assert sorted(locked) == ["0.ts", "1.ts", "3.ts", "4.ts", "5.ts"]


def test_a_segment_that_is_no_ciphertext_passes_with_one_warning(
    server: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    plain = [clear_ts(), PLAIN[1], b"x" * 33, clear_ts(8), PLAIN[4], PLAIN[5]]
    segments = [plain[0], cipher(1, "k1"), plain[2], plain[3], cipher(4, "k1"), cipher(5, "k1")]

    output = download(server, tmp_path, {0: [K1], 3: [CUT]}, segments)

    assert output == b"".join(plain)
    assert len([r for r in caplog.records if "passing segment through" in r.getMessage()]) == 1


def test_the_segments_of_one_content_key_do_not_share_an_iv(tmp_path: Path) -> None:
    """Two threads that each set the IV of the one ClearKey could decrypt with the IV of the other."""
    drm, ivs = ClearKey(key=KEY), [bytes([i]) * 16 for i in range(1, 4)]
    pool = AES128Decrypter([(drm, iv) for iv in ivs])
    for i, iv in enumerate(ivs):
        (tmp_path / f"{i}.ts").write_bytes(aes_cbc(PLAIN[i], KEY, iv))
        pool.submit(tmp_path / f"{i}.ts", tmp_path / f"{i}.clear")
    pool.finish()

    assert [(tmp_path / f"{i}.clear").read_bytes() for i in range(3)] == PLAIN[:3]
    assert drm.iv == bytes(16)


def test_a_disk_error_of_the_pool_keeps_its_own_name(
    server: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*args: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ClearKey, "decrypt_to", full)

    with pytest.raises(OSError, match="No space left"):
        download(server, tmp_path)


@pytest.mark.parametrize("blocks", [1, 4, 5])
@pytest.mark.parametrize("padded", [True, False])
def test_a_segment_longer_than_one_chunk_decrypts_as_one_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocks: int, padded: bool
) -> None:
    monkeypatch.setattr(clearkey, "CHUNK", 32)
    # each block but the last ends as a PKCS7 padding does, and only the last one can hold the padding
    plain = b"\x01" * 16 * (blocks - 1) + bytes(16)
    data = aes_cbc(plain[: -5 if padded else None])
    (tmp_path / "0.ts").write_bytes(data if padded else data[:-16])

    ClearKey(key=KEY).decrypt_to(tmp_path / "0.ts", tmp_path / "0.clear", CBC_IV)

    assert (tmp_path / "0.clear").read_bytes() == (plain[:-5] if padded else plain)


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Runs ts_spans on what a Python program prints in place of FFprobe."""

    def run(program: str) -> Any:
        popen = subprocess.Popen
        monkeypatch.setattr(binaries, "FFProbe", Path("ffprobe"))
        monkeypatch.setattr(subprocess, "Popen", lambda _, **kwargs: popen([sys.executable, "-c", program], **kwargs))
        (tmp_path / "0.ts").touch()
        return hls_module.ts_spans(tmp_path / "0.ts")

    return run


STREAMS = """
print("program|stream|codec_type=video|start_time=0.5|duration=1stream|codec_type=audio|start_time=1|duration=1")
print("stream|codec_type=video|start_time=1.5|duration=2")
print("stream|codec_type=audio|start_time=1.25|duration=2")
print("stream|codec_type=audio|start_time=1|duration=2.5")
print("stream|codec_type=data|start_time=N/A|duration=N/A")
print("format|format_name=mpegts|start_time=1")
"""


def test_ts_spans_ends_each_kind_at_its_latest_packet(probe: Any) -> None:
    packets = """
print("packet|codec_type=video|pts_time=4|duration_time=0.5|")
print("packet|codec_type=video|pts_time=3|duration_time=0.5side_data|")
print("packet|codec_type=audio|pts_time=3.25|duration_time=N/A")
print("packet|codec_type=audio|pts_time=N/A|duration_time=9")
print("packet|codec_type=data|pts_time=9|duration_time=9")
"""
    video, audio = (Fraction(3, 2), Fraction(9, 2)), (Fraction(1), Fraction(7, 2))

    assert probe(packets + STREAMS) == (1, {"video": video, "audio": audio})


@pytest.mark.parametrize(
    "program",
    [
        pytest.param(STREAMS.replace("mpegts", "aac"), id="another-format"),
        pytest.param(STREAMS.replace("duration=2.5", "duration=N/A"), id="no-duration"),
        pytest.param(STREAMS + "raise SystemExit(1)", id="exit-1"),
        pytest.param("", id="no-output"),
    ],
)
def test_ts_spans_of_a_file_with_no_usable_times(probe: Any, program: str) -> None:
    assert probe(program) is None


def test_ts_spans_does_not_hold_the_packets(probe: Any) -> None:
    """A film has about 500,000 packets, and the blocks of a track are probed at the same time."""
    rows = 'for i in range(30000): print(f"packet|codec_type=video|pts_time={i}.000000|duration_time=1.000000")'
    tracemalloc.start()
    try:
        _, spans = probe(rows + STREAMS)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert spans["video"][1] == 30000
    assert peak < 500_000


def test_ts_spans_stops_an_ffprobe_that_hangs(probe: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    timer, limits = threading.Timer, []
    monkeypatch.setattr(threading, "Timer", lambda limit, stop: (limits.append(limit), timer(0.5, stop))[1])

    assert probe(STREAMS + "import sys, time; sys.stdout.flush(); time.sleep(30)") is None
    assert limits == [60]


def test_ts_lengths_of_blocks_with_one_that_ffprobe_cannot_read(monkeypatch: pytest.MonkeyPatch) -> None:
    spans = {f"{i}.ts": (Fraction(i), {"video": (Fraction(i), Fraction(i + 2))}) for i in range(4)}
    monkeypatch.setattr(binaries, "FFProbe", Path("ffprobe"))
    monkeypatch.setattr(hls_module, "ts_spans", lambda path: spans.get(path.name))
    blocks = [Path(name) for name in spans]

    assert hls_module.ts_lengths(blocks) == [2, 2, 2, None]
    assert hls_module.ts_lengths([*blocks, Path("bad.ts")]) == [None] * 5


def test_ts_lengths_reads_no_more_blocks_after_one_that_is_no_mpeg_ts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Packed audio in many blocks costs the probes that run already, not one for each block."""
    stopped, probed = threading.Event(), []

    class Pool(ThreadPoolExecutor):
        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            super().shutdown(wait=False, cancel_futures=cancel_futures)
            stopped.set()

    def spans(path: Path) -> None:
        probed.append(path)
        if path.name != "0.aac":
            stopped.wait(1)

    monkeypatch.setattr(binaries, "FFProbe", Path("ffprobe"))
    monkeypatch.setattr(hls_module, "ThreadPoolExecutor", Pool)
    monkeypatch.setattr(hls_module.os, "cpu_count", lambda: 2)
    monkeypatch.setattr(hls_module, "ts_spans", spans)

    assert hls_module.ts_lengths([Path(f"{i}.aac") for i in range(12)]) == [None] * 12
    assert len(probed) < 12
