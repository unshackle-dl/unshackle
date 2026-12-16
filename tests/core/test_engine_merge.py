"""boltcutter merges, and decrypts, a segmented track while it downloads (``segment_pipeline.Engine``).

Each test downloads a track the way the merge of unshackle would and compares the bytes. The CENC media comes from
FFmpeg lavfi sources encrypted by Shaka Packager, so no media file is kept in the repo.
"""

from __future__ import annotations

import contextlib
import importlib
import logging
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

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
from unshackle.core.events import events
from unshackle.core.manifests import DASH, HLS, segment_pipeline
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


@pytest.mark.parametrize("decryption", ["boltcutter", "mp4decrypt"])
def test_a_wrong_vault_key_flags_the_pair_and_fails_the_track(server, media, tmp_path, monkeypatch, decryption):
    clear = download(DASH, lambda: dash_track(server, media), tmp_path, "clear.mp4").save_path.read_bytes()
    monkeypatch.setattr(config, "decryption", decryption)
    vault = MemoryVault({KID: WRONG_KEY})
    vaults = vaults_of(vault)
    vaults.get_key(KID)
    monkeypatch.setattr(verify, "DECRYPT_HOOK", resolver(vaults).decrypt_verified)
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda path, **kw: path.read_bytes() == clear)
    ctx = make_ctx(tmp_path, "wrong.mp4")
    with pytest.raises(ValueError, match="run again"):
        DASH.download_track(dash_track(server, media, WRONG_KEY), ctx)
    assert vaults.proved_wrong(KID, WRONG_KEY)
    assert "Decrypting" not in ctx.statuses


def test_a_resume_after_a_failure_in_the_middle_fetches_only_what_the_output_lacks(
    server, media, tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "continue_downloads", True)
    monkeypatch.setattr(importlib.import_module("unshackle.core.downloaders.requests"), "MAX_ATTEMPTS", 1)
    whole = download(DASH, lambda: dash_track(server, media), tmp_path, "whole.mp4")
    init, segments = media
    last = f"/seg{SEGMENTS - 1}.m4s"
    ctx = make_ctx(tmp_path, "resumed.mp4")
    before = len(init) + sum(map(len, segments[:-1]))

    def merged_before_the_last() -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (ctx.save_path.exists() and ctx.save_path.stat().st_size >= before):
            time.sleep(0.01)

    track = dash_track(server, media)
    server.routes.pop(last)
    server.gates[last] = merged_before_the_last
    with pytest.raises(requests.HTTPError):
        DASH.download_track(track, ctx)
    DOWNLOAD_CANCELLED.clear()
    track, server.gates = dash_track(server, media), {}
    server.hits.clear()

    DASH.download_track(track, ctx)
    assert ctx.save_path.read_bytes() == whole.save_path.read_bytes()
    assert [path for path in server.hits if path.startswith("/seg")] == [last]
    assert "Decrypting" not in ctx.statuses
    assert not ctx.save_dir.exists()


def test_a_cancel_keeps_what_the_output_holds_for_the_next_download(server, media, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "continue_downloads", True)
    whole = download(DASH, lambda: dash_track(server, media), tmp_path, "whole.mp4")
    init, segments = media
    last = f"/seg{SEGMENTS - 1}.m4s"
    ctx = make_ctx(tmp_path, "cancelled.mp4")
    before = len(init) + sum(map(len, segments[:-1]))

    def cancel_after_the_rest() -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not (ctx.save_path.exists() and ctx.save_path.stat().st_size >= before):
            time.sleep(0.01)
        DOWNLOAD_CANCELLED.set()

    track = dash_track(server, media)
    server.routes.pop(last)
    server.gates[last] = cancel_after_the_rest
    with contextlib.suppress(Exception):
        DASH.download_track(track, ctx)
    assert DOWNLOAD_CANCELLED.is_set()
    DOWNLOAD_CANCELLED.clear()
    track, server.gates = dash_track(server, media), {}
    server.hits.clear()

    DASH.download_track(track, ctx)
    assert ctx.save_path.read_bytes() == whole.save_path.read_bytes()
    assert [path for path in server.hits if path.startswith("/seg")] == [last]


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


def test_a_refused_aes_128_merge_fails_the_track_and_never_merges_ciphertext(server, tmp_path, monkeypatch):
    from unshackle.core.downloaders.helper import MergeRefused

    def refuse(*args, **kwargs):
        raise MergeRefused("too_large: an init of 1 bytes")

    monkeypatch.setattr(segment_pipeline, "engine_merge", refuse)
    ctx = make_ctx(tmp_path, "refused.ts")
    with pytest.raises(OSError):
        HLS.download_track(aes_track(server, False), ctx)
    assert not ctx.save_path.exists()
    assert DOWNLOAD_CANCELLED.is_set()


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
