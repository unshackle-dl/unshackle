"""boltcutter merges, and decrypts, a segmented track while it downloads (``segment_pipeline.Engine``).

Each test downloads a track the way the merge of unshackle would and compares the bytes. The CENC media comes from
FFmpeg lavfi sources encrypted by Shaka Packager, so no media file is kept in the repo.
"""

from __future__ import annotations

import contextlib
import importlib
import logging
import struct
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

import click
import pytest
import requests
from Cryptodome.Cipher import AES
from Cryptodome.Util.Padding import pad
from pywidevine.pssh import PSSH

from tests.core.key_resolver import MemoryVault, resolver, vaults_of
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.drm import Widevine, key_resolution, verify
from unshackle.core.drm.verify import children, walk
from unshackle.core.events import events
from unshackle.core.manifests import DASH, HLS, ISM, segment_pipeline
from unshackle.core.manifests.ism_init import PIFF_SENC_UUID
from unshackle.core.tracks.track import DownloadContext

KID = UUID("00000000098ac6820000000000000000")
KEY = "13c795e9383efc0387c0bad6a10df73f"
WRONG_KEY = "11" * 16
SEGMENTS = 6

pytestmark = pytest.mark.skipif(
    not (binaries.FFMPEG and binaries.ShakaPackager and binaries.Mp4decrypt), reason="requires ffmpeg and the packagers"
)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        self.server.hits[path] += 1
        if gate := self.server.gates.get(path):
            gate()
        body = self.server.routes.get(path)
        self.send_response(200 if body is not None else 404)
        self.send_header("Content-Length", str(len(body or b"")))
        self.end_headers()
        self.wfile.write(body or b"")

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.routes, srv.gates, srv.hits = {}, {}, Counter()
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    thread.join(timeout=5)


@pytest.fixture(autouse=True)
def engine(monkeypatch):
    """merge_segments and decrypt_segments with boltcutter, no hook of dl, and a clean cancel flag."""
    monkeypatch.setattr(config, "merge_segments", True)
    monkeypatch.setattr(config, "decrypt_segments", True)
    monkeypatch.setattr(config, "decryption", "boltcutter")
    monkeypatch.setattr(config, "decryption_map", {})
    monkeypatch.setattr(config, "continue_downloads", False)
    monkeypatch.setattr(verify, "DECRYPT_HOOK", None)
    DOWNLOAD_CANCELLED.clear()
    yield
    DOWNLOAD_CANCELLED.clear()


@pytest.fixture(scope="module")
def media(tmp_path_factory) -> tuple[bytes, list[bytes]]:
    """The init segment and the media segments of a 12 s H.264 clip, CENC-encrypted with KID and KEY."""
    tmp = tmp_path_factory.mktemp("cenc")
    src = tmp / "src.mp4"
    subprocess.run(
        [str(binaries.FFMPEG), "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i"]
        + ["testsrc2=size=320x180:rate=24:duration=12", "-c:v", "libx264", "-preset", "veryfast"]
        + ["-pix_fmt", "yuv420p", "-x264-params", "keyint=48:min-keyint=48:scenecut=0", str(src)],
        check=True,
    )
    stream = f"in={src},stream=video,init_segment={tmp / 'init.mp4'},segment_template={tmp / 'seg_$Number$.m4s'}"
    subprocess.run(
        [str(binaries.ShakaPackager), stream, "--enable_raw_key_encryption"]
        + ["--keys", f"label=:key_id={KID.hex}:key={KEY}", "--iv", "0123456789abcdef", "--clear_lead", "0"]
        + ["--segment_duration", "2", "--fragment_duration", "2"],
        check=True,
        capture_output=True,
    )
    segments = [(tmp / f"seg_{i}.m4s").read_bytes() for i in range(1, SEGMENTS + 1)]
    return (tmp / "init.mp4").read_bytes(), segments


def base(srv) -> str:
    return f"http://127.0.0.1:{srv.server_address[1]}/"


def make_ctx(tmp_path: Path, name: str) -> DownloadContext:
    statuses: list[str] = []

    def progress(**kw):
        if kw.get("downloaded"):
            statuses.append(kw["downloaded"])

    ctx = DownloadContext(
        save_path=tmp_path / name, save_dir=tmp_path / f"{name}_segments", progress=partial(progress), max_workers=4
    )
    ctx.statuses = statuses
    ctx.license_widevine = lambda *a, **kw: None
    return ctx


def dash_track(srv, media: tuple[bytes, list[bytes]], key: str = KEY):
    init, segments = media
    srv.routes["/init.mp4"] = init
    for i, segment in enumerate(segments):
        srv.routes[f"/seg{i}.m4s"] = segment
    urls = "\n".join(f'<SegmentURL media="seg{i}.m4s"/>' for i in range(len(segments)))
    mpd = f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" profiles="urn:mpeg:dash:profile:isoff-on-demand:2011">
  <BaseURL>{base(srv)}</BaseURL>
  <Period id="0"><AdaptationSet contentType="video" mimeType="video/mp4" lang="en">
    <Representation id="v0" codecs="avc1.640028" bandwidth="1000000" width="320" height="180">
      <SegmentList timescale="1"><Initialization sourceURL="init.mp4"/>{urls}</SegmentList>
    </Representation>
  </AdaptationSet></Period>
</MPD>"""
    track = DASH.from_text(mpd, url=f"{base(srv)}manifest.mpd").to_tracks(language="en").videos[0]
    drm = Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[KID]))
    drm.content_keys[KID] = key
    track.drm = [drm]
    return track


def hls_cenc_track(srv, media: tuple[bytes, list[bytes]]):
    """The CENC media as an HLS playlist with an init section, with its Widevine DRM given by the service."""
    init, segments = media
    srv.routes["/init.mp4"] = init
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-TARGETDURATION:2", '#EXT-X-MAP:URI="init.mp4"']
    for i, segment in enumerate(segments):
        srv.routes[f"/seg{i}.m4s"] = segment
        lines += ["#EXTINF:2.0,", f"seg{i}.m4s"]
    srv.routes["/cenc.m3u8"] = "\n".join([*lines, "#EXT-X-ENDLIST"]).encode()
    master = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=320x180,CODECS="avc1.640028"\ncenc.m3u8\n'
    track = HLS.from_text(master, url=f"{base(srv)}master.m3u8").to_tracks(language="en").videos[0]
    drm = Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[KID]))
    drm.content_keys[KID] = KEY
    track.drm = [drm]
    return track


def splice(moof: bytes, start: int, end: int, data: bytes) -> bytes:
    """The moof with its bytes start to end replaced by data, and the box sizes and the trun data offset moved to match."""
    m = bytearray(moof)
    for kind, body, box_end in walk(moof):
        fields = [body - 8] if body - 8 < start < box_end and end <= box_end else []
        for field in fields + ([body + 8] if kind == b"trun" else []):
            struct.pack_into(">I", m, field, struct.unpack_from(">I", m, field)[0] + len(data) - (end - start))
    m[start:end] = data
    return bytes(m)


def smooth_fragment(segment: bytes, shape: str = "") -> bytes:
    """A Shaka Packager segment as a Smooth Streaming fragment: a moof with a PIFF senc box and no saiz or saio, and its
    mdat.

    With the shape base_offset its tfhd names an absolute base data offset of 0, the first byte of the fragment; with
    no_data_offset its trun gives no data offset.
    """
    boxes = {kind: segment[body - 8 : end] for kind, body, end in children(segment)}
    moof = boxes[b"moof"]
    for kind in (b"saiz", b"saio"):
        start, end = next((body - 8, end) for found, body, end in walk(moof) if found == kind)
        moof = splice(moof, start, end, b"")
    senc = next(body - 8 for kind, body, _ in walk(moof) if kind == b"senc")
    moof = splice(moof, senc + 4, senc + 8, b"uuid" + PIFF_SENC_UUID)
    if shape == "base_offset":
        tfhd = next(body for kind, body, _ in walk(moof) if kind == b"tfhd")
        moof = splice(moof, tfhd + 3, tfhd + 8, bytes([moof[tfhd + 3] | 1]) + moof[tfhd + 4 : tfhd + 8] + bytes(8))
    elif shape == "no_data_offset":
        trun = next(body for kind, body, _ in walk(moof) if kind == b"trun")
        moof = splice(moof, trun + 3, trun + 12, bytes([moof[trun + 3] & ~1 & 0xFF]) + moof[trun + 4 : trun + 8])
    return moof + boxes[b"mdat"]


def codec_private_data(init: bytes) -> str:
    """The SPS and PPS of the avcC box of init, as the CodecPrivateData of a Smooth Streaming manifest."""
    avcc = init[init.index(b"avcC") + 4 :]
    sps_end = 8 + struct.unpack_from(">H", avcc, 6)[0]
    sps, pps = avcc[8:sps_end], avcc[sps_end + 3 : sps_end + 3 + struct.unpack_from(">H", avcc, sps_end + 1)[0]]
    return f"00000001{sps.hex()}00000001{pps.hex()}"


def ism_track(srv, media: tuple[bytes, list[bytes]], key: str = KEY, shape: str = ""):
    """The CENC media as a Smooth Streaming track with PIFF senc boxes, with its Widevine DRM."""
    init, segments = media
    for i, segment in enumerate(segments):
        srv.routes[f"/ism/{i * 20000000}.m4s"] = smooth_fragment(segment, shape)
    manifest = f"""<?xml version="1.0"?>
<SmoothStreamingMedia MajorVersion="2" MinorVersion="0" Duration="{len(segments) * 20000000}" TimeScale="10000000">
  <StreamIndex Type="video" Name="video" Url="{{start time}}.m4s" MaxWidth="320" MaxHeight="180">
    <QualityLevel Index="0" Bitrate="1000000" FourCC="H264" MaxWidth="320" MaxHeight="180"
                  CodecPrivateData="{codec_private_data(init)}"/>
    <c t="0" d="20000000" r="{len(segments)}"/>
  </StreamIndex>
</SmoothStreamingMedia>"""
    track = ISM.from_text(manifest, f"{base(srv)}ism/Manifest").to_tracks(language="en").videos[0]
    drm = Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[KID]))
    drm.content_keys[KID] = key
    track.drm = [drm]
    return track


def segment_paths(parser) -> list[str]:
    """The paths of the segments of the track of the parser, in order."""
    return [f"/seg{i}.m4s" if parser is DASH else f"/ism/{i * 20000000}.m4s" for i in range(SEGMENTS)]


def blank_free(output: bytes) -> bytes:
    """The output with zeros in place of its free boxes. boltcutter makes one free box of a PIFF senc box that it decrypts
    in its merge; the merge of unshackle makes a senc box and a free box of it, and the whole-file decrypt frees both."""
    blank = bytearray(output)
    for kind, body, end in walk(output):
        if kind == b"free":
            blank[body - 8 : end] = bytes(end - body + 8)
    return bytes(blank)


KINDS = pytest.mark.parametrize("parser, make", [(DASH, dash_track), (ISM, ism_track)], ids=["dash", "ism"])


def download(parser, make: Callable, tmp_path: Path, name: str, merge: bool = True) -> DownloadContext:
    config.merge_segments = merge
    ctx = make_ctx(tmp_path, name)
    parser.download_track(make(), ctx)
    return ctx


def test_dash_cenc_segments_decrypt_in_the_engine_into_the_bytes_of_the_whole_file_decrypt(server, media, tmp_path):
    whole = download(DASH, lambda: dash_track(server, media), tmp_path, "whole.mp4", merge=False)
    engine = download(DASH, lambda: dash_track(server, media), tmp_path, "engine.mp4")
    assert engine.save_path.read_bytes() == whole.save_path.read_bytes()
    assert "Merging" in whole.statuses and "Decrypting" in whole.statuses
    assert "Merging" not in engine.statuses and "Decrypting" not in engine.statuses
    assert not engine.save_dir.exists()


def test_hls_cenc_segments_decrypt_in_the_engine_into_the_bytes_of_the_whole_file_decrypt(server, media, tmp_path):
    whole = download(HLS, lambda: hls_cenc_track(server, media), tmp_path, "whole.mp4", merge=False)
    engine = download(HLS, lambda: hls_cenc_track(server, media), tmp_path, "engine.mp4")
    assert engine.save_path.read_bytes() == whole.save_path.read_bytes() != media[0] + b"".join(media[1])
    assert "Merging" not in engine.statuses and "Decrypting" not in engine.statuses


def test_ism_cenc_segments_decrypt_in_the_engine_as_in_the_whole_file_decrypt(server, media, tmp_path):
    whole = download(ISM, lambda: ism_track(server, media), tmp_path, "whole.mp4", merge=False)
    engine = download(ISM, lambda: ism_track(server, media), tmp_path, "engine.mp4")
    assert blank_free(engine.save_path.read_bytes()) == blank_free(whole.save_path.read_bytes())
    assert "Merging" in whole.statuses and "Decrypting" in whole.statuses
    assert "Merging" not in engine.statuses and "Decrypting" not in engine.statuses
    assert not engine.save_dir.exists() and not list(tmp_path.glob("*.first"))


def test_a_stale_first_segment_beside_the_segment_folder_is_never_used(server, media, tmp_path):
    whole = download(ISM, lambda: ism_track(server, media), tmp_path, "whole.mp4", merge=False)
    for name in ("engine.mp4_segments.first", "engine.mp4_segments.first.!dev"):
        (tmp_path / name).write_bytes(smooth_fragment(media[1][-1]))
    engine = download(ISM, lambda: ism_track(server, media), tmp_path, "engine.mp4")
    assert blank_free(engine.save_path.read_bytes()) == blank_free(whole.save_path.read_bytes())


@pytest.mark.parametrize("shape", ["base_offset", "no_data_offset"])
def test_an_ism_fragment_whose_offsets_are_not_moof_relative_keeps_the_whole_file_decrypt(
    server, media, tmp_path, monkeypatch, shape
):
    from unshackle.core.downloaders.helper import MergeRefused

    decrypts: list[bool] = []
    refused: list[MergeRefused] = []
    engine_merge = segment_pipeline.engine_merge

    def spy(*args, **kwargs):
        try:
            return engine_merge(*args, **kwargs)
        except MergeRefused as e:
            refused.append(e)
            raise

    monkeypatch.setattr(segment_pipeline, "engine_merge", spy)
    monkeypatch.setattr(segment_pipeline, "decrypt_track", lambda *a, decrypt=True, **kw: decrypts.append(decrypt))
    monkeypatch.setattr(segment_pipeline, "assert_fragments_decrypted", lambda path: None)
    ctx = download(ISM, lambda: ism_track(server, media, shape=shape), tmp_path, "offset.mp4")
    assert not refused
    assert decrypts == [True]
    assert "Merging" not in ctx.statuses
    assert [server.hits[path] for path in segment_paths(ISM)] == [1] * SEGMENTS


def test_a_refused_merge_downloads_the_track_again_on_the_merge_of_unshackle(server, media, tmp_path, monkeypatch):
    whole = download(DASH, lambda: dash_track(server, media), tmp_path, "whole.mp4", merge=False)
    job = segment_pipeline.Engine.job
    monkeypatch.setattr(segment_pipeline.Engine, "job", lambda self, *a: {**job(self, *a), "init": "00" * 16})
    fallback = download(DASH, lambda: dash_track(server, media), tmp_path, "fallback.mp4")
    assert fallback.save_path.read_bytes() == whole.save_path.read_bytes()
    assert "Decrypting" in fallback.statuses
    assert not DOWNLOAD_CANCELLED.is_set()


def test_a_segment_downloaded_subscriber_keeps_the_merge_of_unshackle(server, media, tmp_path):
    seen: list[bytes] = []

    def on_segment(track, segment: Path) -> None:
        seen.append(segment.read_bytes())

    events.subscribe(events.Types.SEGMENT_DOWNLOADED, on_segment)
    try:
        download(DASH, lambda: dash_track(server, media), tmp_path, "subscribed.mp4")
    finally:
        events.unsubscribe(events.Types.SEGMENT_DOWNLOADED, on_segment)
    assert sorted(seen) == sorted(media[1])


@KINDS
@pytest.mark.parametrize("decryption", ["boltcutter", "mp4decrypt"])
def test_a_wrong_vault_key_flags_the_pair_and_fails_the_track(
    server, media, tmp_path, monkeypatch, decryption, make, parser
):
    clear = download(parser, lambda: make(server, media), tmp_path, "clear.mp4").save_path.read_bytes()
    monkeypatch.setattr(config, "decryption", decryption)
    vault = MemoryVault({KID: WRONG_KEY})
    vaults = vaults_of(vault)
    vaults.get_key(KID)
    monkeypatch.setattr(verify, "DECRYPT_HOOK", resolver(vaults).decrypt_verified)
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda path, **kw: path.read_bytes() == clear)
    ctx = make_ctx(tmp_path, "wrong.mp4")
    # ISM decrypts in segments with boltcutter only; the whole-file decrypt asks the other vaults for a key
    whole_file = parser is ISM and decryption == "mp4decrypt"
    with pytest.raises((ValueError, click.ClickException), match="no content keys" if whole_file else "run again"):
        parser.download_track(make(server, media, WRONG_KEY), ctx)
    assert vaults.proved_wrong(KID, WRONG_KEY)
    assert ("Decrypting" in ctx.statuses) is whole_file


@pytest.mark.parametrize("refused", [False, True], ids=["merged", "refused"])
@KINDS
def test_a_resume_after_a_failure_in_the_middle_fetches_only_what_the_output_lacks(
    server, media, tmp_path, monkeypatch, parser, make, refused
):
    """With refused, boltcutter refuses the resumed merge, and unshackle merges the whole track again."""
    monkeypatch.setattr(config, "continue_downloads", True)
    monkeypatch.setattr(importlib.import_module("unshackle.core.downloaders.requests"), "MAX_ATTEMPTS", 1)
    whole = download(parser, lambda: make(server, media), tmp_path, "whole.mp4")
    paths = segment_paths(parser)
    last = paths[-1]
    ctx = make_ctx(tmp_path, "resumed.mp4")
    before = whole.save_path.stat().st_size - len(server.routes[last])

    def merged_before_the_last() -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (ctx.save_path.exists() and ctx.save_path.stat().st_size >= before):
            time.sleep(0.01)

    track = make(server, media)
    body = server.routes.pop(last)
    server.gates[last] = merged_before_the_last
    with pytest.raises(requests.HTTPError):
        parser.download_track(track, ctx)
    DOWNLOAD_CANCELLED.clear()
    server.routes[last], server.gates = body, {}
    track = make(server, media)
    server.hits.clear()
    if refused:
        job = segment_pipeline.Engine.job
        monkeypatch.setattr(segment_pipeline.Engine, "job", lambda self, *a: {**job(self, *a), "init": "00" * 16})

    parser.download_track(track, ctx)
    content = blank_free if parser is ISM and refused else bytes
    assert content(ctx.save_path.read_bytes()) == content(whole.save_path.read_bytes())
    assert ("Decrypting" in ctx.statuses) is refused
    assert not ctx.save_dir.exists()
    if not refused:
        # ISM builds the init that decrypts the rest from segment 0 again
        assert [path for path in paths if server.hits[path]] == ([last] if parser is DASH else [paths[0], last])


@KINDS
def test_a_cancel_keeps_what_the_output_holds_for_the_next_download(server, media, tmp_path, monkeypatch, make, parser):
    monkeypatch.setattr(config, "continue_downloads", True)
    whole = download(parser, lambda: make(server, media), tmp_path, "whole.mp4")
    paths = segment_paths(parser)
    last = paths[-1]
    ctx = make_ctx(tmp_path, "cancelled.mp4")
    before = whole.save_path.stat().st_size - len(server.routes[last])

    def cancel_after_the_rest() -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (ctx.save_path.exists() and ctx.save_path.stat().st_size >= before):
            time.sleep(0.01)
        DOWNLOAD_CANCELLED.set()

    track = make(server, media)
    body = server.routes.pop(last)
    server.gates[last] = cancel_after_the_rest
    with contextlib.suppress(Exception):
        parser.download_track(track, ctx)
    assert DOWNLOAD_CANCELLED.is_set()
    DOWNLOAD_CANCELLED.clear()
    server.routes[last], server.gates = body, {}
    track = make(server, media)
    server.hits.clear()

    parser.download_track(track, ctx)
    assert ctx.save_path.read_bytes() == whole.save_path.read_bytes()
    assert [path for path in paths if server.hits[path]] == ([last] if parser is DASH else [paths[0], last])


AES_KEY = bytes(range(16))
OTHER_KEY = bytes(range(16, 32))
PARTS = [bytes([0xA0 + i]) * (150 + 37 * i) for i in range(5)]


def aes_track(srv, rotate: bool):
    """The PARTS under AES-128: one key with no IV attribute and an init segment, or, with rotate, two keys and no
    init segment, the second key with its own IV and over a segment with no padding."""
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-TARGETDURATION:4"]
    srv.routes["/key0.bin"], srv.routes["/key1.bin"] = AES_KEY, OTHER_KEY
    if not rotate:
        srv.routes["/init.mp4"] = b"INIT" * 10
        lines.append('#EXT-X-MAP:URI="init.mp4"')
    lines.append(f'#EXT-X-KEY:METHOD=AES-128,URI="{base(srv)}key0.bin"')
    for i, part in enumerate(PARTS):
        key, iv = AES_KEY, i.to_bytes(16, "big")
        if rotate and i == 3:
            lines.append(f'#EXT-X-KEY:METHOD=AES-128,URI="{base(srv)}key1.bin",IV=0x{"77" * 16}')
        if rotate and i >= 3:
            key, iv = OTHER_KEY, bytes([0x77]) * 16
        data = part[:32] if rotate and i == 4 else pad(part, 16)
        srv.routes[f"/part{i}.ts"] = AES.new(key, AES.MODE_CBC, iv).encrypt(data)
        lines += ["#EXTINF:4.0,", f"part{i}.ts"]
    srv.routes["/media.m3u8"] = "\n".join([*lines, "#EXT-X-ENDLIST"]).encode()
    master = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1920x1080,CODECS="avc1.640028"\nmedia.m3u8\n'
    return HLS.from_text(master, url=f"{base(srv)}master.m3u8").to_tracks(language="en").videos[0]


@pytest.mark.parametrize("rotate", [False, True], ids=["one-key", "two-keys"])
def test_a_refused_aes_128_merge_decrypts_after_the_download(server, tmp_path, monkeypatch, rotate):
    """No byte of the partial output or of the .clear segment that the refused merge leaves gets into the output."""
    from unshackle.core.downloaders.helper import MergeRefused

    def refuse(track, ctx, *args):
        ctx.save_path.write_bytes(server.routes["/part0.ts"])
        (ctx.save_dir / "segments" / "1.clear").write_bytes(b"stale")
        raise MergeRefused("too_large: an init of 1 bytes")

    monkeypatch.setattr(config, "continue_downloads", True)
    monkeypatch.setattr(segment_pipeline, "engine_merge", refuse)
    whole = download(HLS, lambda: aes_track(server, rotate), tmp_path, "whole.ts", merge=False)
    fallback = download(HLS, lambda: aes_track(server, rotate), tmp_path, "fallback.ts")
    assert fallback.save_path.read_bytes() == whole.save_path.read_bytes()
    assert "Merging" in fallback.statuses
    assert not DOWNLOAD_CANCELLED.is_set()


@pytest.mark.parametrize("rotate", [False, True], ids=["one-key", "two-keys"])
def test_aes_128_segments_decrypt_in_the_engine_into_the_bytes_of_the_merge_of_unshackle(
    server, tmp_path, caplog, rotate
):
    decrypted: list[object] = []

    def on_decrypted(track, drm, segment) -> None:
        decrypted.append(drm)

    events.subscribe(events.Types.TRACK_DECRYPTED, on_decrypted)
    try:
        with caplog.at_level(logging.WARNING):
            whole = download(HLS, lambda: aes_track(server, rotate), tmp_path, "whole.ts", merge=False)
            warned = [r.getMessage() for r in caplog.records]
            caplog.clear()
            engine = download(HLS, lambda: aes_track(server, rotate), tmp_path, "engine.ts")
    finally:
        events.unsubscribe(events.Types.TRACK_DECRYPTED, on_decrypted)
    assert engine.save_path.read_bytes() == whole.save_path.read_bytes()
    assert [r.getMessage() for r in caplog.records] == warned
    assert ("PKCS7 unpad failed for 4.ts" in " ".join(warned)) is rotate
    assert "Merging" in whole.statuses and "Merging" not in engine.statuses
    assert len({id(drm) for drm in decrypted[len(decrypted) // 2 :]}) == (2 if rotate else 1)
