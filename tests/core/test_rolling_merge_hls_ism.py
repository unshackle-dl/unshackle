"""Rolling merge through ``HLS.download_track`` and ``ISM.download_track``.

Same localhost-server shape as the DASH collapse test. Each parser downloads one unencrypted
track twice, with ``merge_segments`` off and on, and the two output files must be byte
identical with no segment directory left behind, and the rolling run must report no Merging
phase (the post-download run must). A second HLS case with a discontinuity checks that an
ineligible playlist keeps the post-download merge and still produces the same bytes. The shared
download, rolling merge and decrypt hand-off are tested on their own in test_segment_pipeline.
The last test runs Track.download for each descriptor and counts the TRACK_DOWNLOADED events.
"""

from __future__ import annotations

import dataclasses
import threading
from concurrent.futures import Future
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
import requests
from Cryptodome.Cipher import AES
from Cryptodome.Util.Padding import pad
from pywidevine.pssh import PSSH

from tests.core.key_resolver import MemoryVault, resolver, vaults_of
from tests.core.test_hls_kid_from_init import KEY_LINE, no_kid_pssh
from tests.core.test_ism_init import piff_fragment
from tests.drm_plugins import EXAMPLE, FINISHED
from unshackle.core import constants, plugins
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.drm import ClearKeyCENC, CustomDRM, Widevine
from unshackle.core.drm import cenc as cenc_module
from unshackle.core.drm import key_resolution, verify
from unshackle.core.events import events
from unshackle.core.manifests import DASH, HLS, ISM
from unshackle.core.manifests import dash as dash_module
from unshackle.core.manifests import hls as hls_module
from unshackle.core.manifests import segment_pipeline
from unshackle.core.manifests.ism_init import PIFF_SENC_UUID
from unshackle.core.tracks import Video
from unshackle.core.tracks import track as track_module
from unshackle.core.tracks.track import DownloadContext

INIT = bytes(range(100))
PARTS = [bytes([0xA0 + i]) * (150 + 37 * i) for i in range(5)]
KID = UUID(hex="11111111111111111111111111111111")
AES_KEY = bytes(range(16))
DECRYPTED_INIT = b"decrypted-init" * 8
# one PIFF fragment per index, each with its own mdat payload so a misordered append shows up
PIFF_PARTS = [piff_fragment().replace(b"\xab" * 64, bytes([0xC0 + i]) * 64) for i in range(len(PARTS))]


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        getattr(self.server, "ranges", []).append(self.headers.get("Range"))
        body = self.server.routes.get(self.path.split("?")[0])
        if body is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if byte_range := self.headers.get("Range"):
            start, end = map(int, byte_range.removeprefix("bytes=").split("-"))
            body = body[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/*")
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture(autouse=True)
def no_ffprobe(monkeypatch):
    """The fake init segments hold no stream for FFprobe to read, so the KID probe goes on to the boxes."""
    monkeypatch.setattr(cenc_module, "ffprobe", lambda data: {})


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.routes = {"/init.mp4": INIT}
    srv.ranges = []
    for i, part in enumerate(PARTS):
        srv.routes[f"/part{i}.m4s"] = srv.routes[f"/x.ism/part{i}.m4s"] = part
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    thread.join(timeout=5)


@pytest.fixture(autouse=True)
def no_cancel():
    DOWNLOAD_CANCELLED.clear()
    yield
    DOWNLOAD_CANCELLED.clear()


def base(srv) -> str:
    return f"http://127.0.0.1:{srv.server_address[1]}/"


def make_ctx(tmp_path, name):
    statuses: list[str] = []

    def progress(**kw):
        if kw.get("downloaded"):
            statuses.append(kw["downloaded"])

    ctx = DownloadContext(
        save_path=tmp_path / name,
        save_dir=tmp_path / f"{name}_segments",
        progress=partial(progress),
        max_workers=4,
    )
    ctx.statuses = statuses
    return ctx


def hls_track(srv, discontinuity: bool):
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-TARGETDURATION:4", '#EXT-X-MAP:URI="init.mp4"']
    for i in range(len(PARTS)):
        if discontinuity and i == 2:
            lines += ["#EXT-X-DISCONTINUITY", '#EXT-X-MAP:URI="init.mp4"']
        lines += ["#EXTINF:4.0,", f"part{i}.m4s"]
    lines.append("#EXT-X-ENDLIST")
    srv.routes["/media.m3u8"] = "\n".join(lines).encode()
    master = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1920x1080,CODECS="avc1.640028"\nmedia.m3u8\n'
    return HLS.from_text(master, url=f"{base(srv)}master.m3u8").to_tracks(language="en").videos[0]


def ism_track(srv):
    # audio: the init synthesis needs only CodecPrivateData, no first-segment parse
    manifest = f"""<?xml version="1.0"?>
<SmoothStreamingMedia MajorVersion="2" MinorVersion="0" Duration="{len(PARTS) * 20000000}" TimeScale="10000000">
  <StreamIndex Type="audio" Name="audio" Language="en" Url="part{{start_time}}.m4s">
    <QualityLevel Index="0" Bitrate="128000" FourCC="AACL" AudioTag="255" SamplingRate="48000"
                  Channels="2" BitsPerSample="16" PacketSize="4" CodecPrivateData="1190"/>
    <c t="0" d="1" r="{len(PARTS)}"/>
  </StreamIndex>
</SmoothStreamingMedia>
"""
    return ISM.from_text(manifest, f"{base(srv)}x.ism/manifest").to_tracks().audio[0]


def dash_track(srv):
    segment_urls = "\n".join(f'          <SegmentURL media="part{i}.m4s"/>' for i in range(len(PARTS)))
    mpd = f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" profiles="urn:mpeg:dash:profile:isoff-on-demand:2011">
  <BaseURL>{base(srv)}</BaseURL>
  <Period id="0">
    <AdaptationSet contentType="video" mimeType="video/mp4" lang="en">
      <Representation id="v0" codecs="avc1.640028" bandwidth="1000000" width="1920" height="1080">
        <SegmentList timescale="1">
          <Initialization sourceURL="init.mp4"/>
{segment_urls}
        </SegmentList>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""
    return DASH.from_text(mpd, url=f"{base(srv)}manifest.mpd").to_tracks(language="en").videos[0]


def widevine() -> Widevine:
    return Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[KID]))


def download_both_ways(parser, make, tmp_path, monkeypatch, expect_rolling: bool) -> tuple[bytes, bytes]:
    monkeypatch.setattr(config, "merge_segments", False)
    plain = make_ctx(tmp_path, "plain.mp4")
    parser.download_track(make(), plain)
    assert "Merging" in plain.statuses

    monkeypatch.setattr(config, "merge_segments", True)
    rolling = make_ctx(tmp_path, "rolling.mp4")
    parser.download_track(make(), rolling)
    assert not rolling.save_dir.exists() or not list(rolling.save_dir.glob("*"))
    # the rolling path never reports a Merging phase; an ineligible track must still report one
    assert ("Merging" not in rolling.statuses) == expect_rolling
    return plain.save_path.read_bytes(), rolling.save_path.read_bytes()


def test_hls_single_init_rolling_matches_post_merge(server, tmp_path, monkeypatch):
    plain, rolling = download_both_ways(HLS, lambda: hls_track(server, False), tmp_path, monkeypatch, True)
    assert rolling == plain == INIT + b"".join(PARTS)


def test_hls_discontinuity_keeps_post_merge(server, tmp_path, monkeypatch):
    plain, rolling = download_both_ways(HLS, lambda: hls_track(server, True), tmp_path, monkeypatch, False)
    assert rolling == plain
    assert INIT in rolling[len(INIT) :]


@pytest.mark.parametrize(
    "parser, make",
    [(HLS, lambda srv: hls_track(srv, False)), (ISM, ism_track), (DASH, dash_track)],
    ids=["hls", "ism", "dash"],
)
def test_incomplete_rolling_merge_raises_and_leaves_no_output(server, tmp_path, monkeypatch, parser, make):
    monkeypatch.setattr(config, "merge_segments", True)
    # a drain that never reaches the end must not ship a short file as a finished track
    monkeypatch.setattr(segment_pipeline.RollingMerge, "add", lambda self, *a, **kw: None)
    ctx = make_ctx(tmp_path, "short.mp4")
    with pytest.raises(FileNotFoundError, match="Rolling merge appended 0 of"):
        parser.download_track(make(server), ctx)
    assert not ctx.save_path.exists()


class FakeDRM:
    """The attributes the ISM merge reads from a licensed DRM: the KID for the synthesised tenc."""

    kids = [KID]


CIPHER = [b"CIPHER%d" % i + b"X" * (50 + i) for i in range(len(PARTS))]


def keyed_example() -> CustomDRM:
    """An EXAMPLE plugin DRM that holds the content key of KID."""
    drm = CustomDRM("example", kids=[KID])
    drm.content_keys[KID] = "00" * 16
    return drm


class FakeSegmentDecrypter:
    """Per-segment decryption that hands each segment straight back, with a fixed decrypted init."""

    track_keys: list[str] = []

    def __init__(self, drm, init_content, workdir, max_workers):
        self.submitted: list = []

    def init_bytes(self) -> bytes:
        return DECRYPTED_INIT

    def submit(self, segment, output) -> Future:
        self.submitted.append(segment)
        future: Future = Future()
        future.set_result(segment)
        return future

    def finish(self) -> bytes:
        return DECRYPTED_INIT

    def close(self) -> None:
        pass


def no_decrypt(monkeypatch, mark: bytes = b"") -> list[tuple[object, bool]]:
    """Stub the decrypt step and its check, and return the (drm, decrypt) of each decrypt call.

    The merged file is compared byte for byte; the stub puts `mark` in front of it. The pipeline decrypts
    a merged track; HLS itself decrypts each key range of a post-download merge.
    """
    calls: list[tuple[object, bool]] = []

    def decrypt_track(drm, path, licence=None, track_kid=None, decrypt=True, track=None):
        calls.append((drm, decrypt))
        if mark:
            path.write_bytes(mark + path.read_bytes())

    for module in (segment_pipeline, hls_module):
        monkeypatch.setattr(module, "decrypt_track", decrypt_track)
    monkeypatch.setattr(segment_pipeline, "assert_fragments_decrypted", lambda *a, **kw: None)
    return calls


def test_ism_encrypted_rolling_matches_post_merge(server, tmp_path, monkeypatch):
    for i, part in enumerate(PIFF_PARTS):
        server.routes[f"/x.ism/part{i}.m4s"] = part
    decrypted = no_decrypt(monkeypatch)
    drms: list[FakeDRM] = []

    def make():
        track = ism_track(server)
        drms.append(FakeDRM())
        track.drm = [drms[-1]]
        return track

    plain, rolling = download_both_ways(ISM, make, tmp_path, monkeypatch, True)
    # each run hands its licensed DRM to the decrypt step
    assert decrypted == [(drms[0], True), (drms[1], True)]
    assert rolling == plain
    # every fragment went through the PIFF to CENC rewrite, and the head carries the KID
    assert PIFF_SENC_UUID not in rolling
    assert rolling.count(b"senc") == len(PIFF_PARTS)
    assert bytes.fromhex(KID.hex) in rolling
    assert rolling.index(b"moov") < rolling.index(b"moof")
    for i in range(len(PIFF_PARTS)):
        assert bytes([0xC0 + i]) * 64 in rolling


def test_hls_segment_decrypt_rolling_writes_decrypted_init(server, tmp_path, monkeypatch):
    monkeypatch.setattr(hls_module, "can_use", lambda *a, **kw: True)
    monkeypatch.setattr(hls_module, "make_decrypter", FakeSegmentDecrypter)
    decrypted = no_decrypt(monkeypatch)

    def make():
        track = hls_track(server, False)
        track.drm = [widevine()]
        return track

    def download(name, merge_segments):
        monkeypatch.setattr(config, "merge_segments", merge_segments)
        ctx = make_ctx(tmp_path, name)
        ctx.license_widevine = lambda *a, **kw: None
        HLS.download_track(make(), ctx)
        return ctx

    plain = download("plain.mp4", False)
    rolling = download("rolling.mp4", True)
    assert "Merging" in plain.statuses and "Merging" not in rolling.statuses
    assert "Decrypting" in rolling.statuses
    assert rolling.save_path.read_bytes() == plain.save_path.read_bytes() == DECRYPTED_INIT + b"".join(PARTS)
    assert not rolling.save_dir.exists() or not list(rolling.save_dir.glob("*"))
    # the segments are already clear, so the decrypt step only checks them
    assert [decrypt for _, decrypt in decrypted] == [False, False]


def test_dash_hands_the_drm_to_the_decrypt_step(server, tmp_path, monkeypatch):
    decrypted = no_decrypt(monkeypatch)
    drm = FakeDRM()
    track = dash_track(server)
    track.drm = [drm]
    monkeypatch.setattr(config, "merge_segments", False)
    ctx = make_ctx(tmp_path, "dash.mp4")
    DASH.download_track(track, ctx)
    assert decrypted == [(drm, True)]
    assert ctx.save_path.read_bytes() == INIT + b"".join(PARTS)
    assert track.drm is None


@pytest.mark.parametrize("merge_segments", [False, True], ids=["post-merge", "rolling"])
def test_dash_segment_decrypt_writes_decrypted_init_and_only_checks(server, tmp_path, monkeypatch, merge_segments):
    monkeypatch.setattr(dash_module, "can_use", lambda *a, **kw: True)
    monkeypatch.setattr(dash_module, "make_decrypter", FakeSegmentDecrypter)
    monkeypatch.setattr(config, "merge_segments", merge_segments)
    decrypted = no_decrypt(monkeypatch)
    track = dash_track(server)
    track.drm = [widevine()]
    ctx = make_ctx(tmp_path, "dash.mp4")
    ctx.license_widevine = lambda *a, **kw: None
    DASH.download_track(track, ctx)
    assert ctx.save_path.read_bytes() == DECRYPTED_INIT + b"".join(PARTS)
    assert [decrypt for _, decrypt in decrypted] == [False]


@pytest.mark.parametrize("merge_segments", [False, True], ids=["post-merge", "rolling"])
def test_dash_segment_plugin_decrypts_each_segment_then_finishes(
    server, tmp_path, monkeypatch, example_plugins, merge_segments
):
    monkeypatch.setattr(config, "merge_segments", merge_segments)
    monkeypatch.setattr(
        plugins,
        "PLUGINS",
        {
            "example": dataclasses.replace(
                EXAMPLE, decrypt=lambda drm, src, dst: dst.write_bytes(src.read_bytes().upper())
            )
        },
    )
    decrypted = no_decrypt(monkeypatch)
    drm = keyed_example()
    track = dash_track(server)
    track.drm = [drm]
    ctx = make_ctx(tmp_path, "dash.mp4")
    DASH.download_track(track, ctx)
    assert ctx.save_path.read_bytes() == INIT + b"".join(PARTS).upper()
    assert FINISHED == [ctx.save_path]
    assert decrypted == [(drm, False)]


@pytest.mark.parametrize("site", ["session-drm", "plugin"])
def test_hls_licence_failure_cancels_the_other_tracks(server, tmp_path, example_plugins, site):
    drm = CustomDRM("example") if site == "plugin" else widevine()
    track = hls_track(server, False)
    track.drm = [drm]
    licensed: list[object] = []

    def refuse(drm, **kw):
        licensed.append(drm)
        raise PermissionError("EXAMPLE licence refused")

    ctx = make_ctx(tmp_path, "refused.mp4")
    ctx.license_widevine = refuse
    with pytest.raises(PermissionError, match="EXAMPLE licence refused"):
        HLS.download_track(track, ctx)
    assert licensed == [drm]
    assert DOWNLOAD_CANCELLED.is_set()
    assert ctx.statuses[-2:] == ["LICENSING", "[red]FAILED"]


@pytest.mark.parametrize("mode", ["segment", "track"])
@pytest.mark.parametrize("playlist", ["plain", "discontinuity", "init", "method-none"])
@pytest.mark.parametrize("hooked", [False, True])
def test_hls_plugin_decrypts_every_segment_once(server, tmp_path, monkeypatch, example_plugins, mode, playlist, hooked):
    """A segment plugin decrypts each segment, then finishes the merged file; a track plugin decrypts each merged block.

    With the hook of dl installed, the content key resolver runs the whole-track decrypt.
    """
    monkeypatch.setattr(
        HLS,
        "merge_segments",
        staticmethod(
            lambda segments, save_path, progress=None: save_path.write_bytes(b"".join(map(Path.read_bytes, segments)))
        ),
    )
    runs: list[bytes] = []

    def run_tool(drm, src, dst):
        runs.append(src.read_bytes())
        dst.write_bytes(src.read_bytes().swapcase())

    monkeypatch.setattr(plugins, "PLUGINS", {"example": dataclasses.replace(EXAMPLE, mode=mode, decrypt=run_tool)})

    hook = resolver(vaults_of(MemoryVault())).decrypt_verified if hooked else None
    monkeypatch.setattr(verify, "DECRYPT_HOOK", hook)
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda *args, **kwargs: True)
    parts = CIPHER
    for i, part in enumerate(parts):
        server.routes[f"/part{i}.m4s"] = part
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-TARGETDURATION:4"]
    if playlist == "method-none":
        lines.append("#EXT-X-KEY:METHOD=NONE")
    server.routes["/init.mp4"] = b"INIT"
    if playlist == "init":
        lines.append('#EXT-X-MAP:URI="init.mp4"')
    for i in range(len(parts)):
        if playlist == "discontinuity" and i == 2:
            lines.append("#EXT-X-DISCONTINUITY")
        lines += ["#EXTINF:4.0,", f"part{i}.m4s"]
    server.routes["/v.m3u8"] = "\n".join([*lines, "#EXT-X-ENDLIST"]).encode()
    track = Video(url=f"{base(server)}v.m3u8", language="en", codec=Video.Codec.HEVC, descriptor=Video.Descriptor.HLS)
    drm = keyed_example()
    track.drm = [drm]

    ctx = make_ctx(tmp_path, "plugin.mp4")
    ctx.license_widevine = lambda *a, **kw: None
    HLS.download_track(track, ctx)
    init = b"INIT" if playlist == "init" else b""
    plain = b"".join(parts).swapcase()
    assert ctx.save_path.read_bytes() == (init.swapcase() if mode == "track" else init) + plain
    assert len(runs) == (len(parts) if mode == "segment" else 2 if playlist == "discontinuity" else 1)
    assert len(FINISHED) == (mode == "segment")


def plugin_track(srv, parts: list[bytes], method_none: bool = False) -> Video:
    """An HLS track of `parts` with no init segment, whose EXAMPLE plugin DRM holds its content key."""
    for i, part in enumerate(parts):
        srv.routes[f"/part{i}.ts"] = part
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:4"]
    if method_none:
        lines.append("#EXT-X-KEY:METHOD=NONE")
    for i in range(len(parts)):
        lines += ["#EXTINF:4.0,", f"part{i}.ts"]
    srv.routes["/ts.m3u8"] = "\n".join([*lines, "#EXT-X-ENDLIST"]).encode()
    track = Video(url=f"{base(srv)}ts.m3u8", language="en", codec=Video.Codec.HEVC, descriptor=Video.Descriptor.HLS)
    drm = keyed_example()
    track.drm = [drm]
    return track


@pytest.mark.parametrize("merge_segments", [False, True])
@pytest.mark.parametrize("method_none", [False, True])
def test_hls_segment_plugin_decrypts_as_segments_land(
    server, tmp_path, monkeypatch, example_plugins, merge_segments, method_none
):
    """A segment plugin decrypts on the decrypter pool, joins the rolling merge, and finishes before the decode check."""
    monkeypatch.setattr(config, "merge_segments", merge_segments)
    order: list[str] = []
    threads: set[str] = set()

    def run_tool(drm, src, dst):
        threads.add(threading.current_thread().name)
        dst.write_bytes(src.read_bytes().swapcase())

    def finish(drm, path, track):
        order.append("finish")
        return True

    monkeypatch.setattr(plugins, "PLUGINS", {"example": dataclasses.replace(EXAMPLE, decrypt=run_tool, finish=finish)})

    def decrypt_track(drm, path, licence=None, track_kid=None, decrypt=True, track=None):
        order.append(f"check decrypt={decrypt}")

    for module in (segment_pipeline, hls_module):
        monkeypatch.setattr(module, "decrypt_track", decrypt_track)
    parts = CIPHER
    ctx = make_ctx(tmp_path, "plugin.ts")
    ctx.license_widevine = lambda *a, **kw: None
    HLS.download_track(plugin_track(server, parts, method_none), ctx)

    assert ctx.save_path.read_bytes() == b"".join(parts).swapcase()
    assert threading.main_thread().name not in threads
    assert order == ["finish", "check decrypt=False"]
    assert ("Merging" in ctx.statuses) is not merge_segments
    assert not ctx.save_dir.exists() or not list(ctx.save_dir.glob("*"))


def test_hls_segment_plugin_resumes_with_its_clear_segments(server, tmp_path, monkeypatch, example_plugins):
    """A failed segment plugin download keeps its decrypted segments, and the next run decrypts only the others."""
    monkeypatch.setattr(config, "continue_downloads", True)
    runs: list[bytes] = []
    fail = threading.Event()
    fail.set()
    others_done = threading.Event()

    def run_tool(drm, src, dst):
        data = src.read_bytes()
        if fail.is_set() and data.startswith(b"CIPHER3"):
            others_done.wait(10)
            raise RuntimeError("EXAMPLE decrypt failed")
        dst.write_bytes(data.swapcase())
        runs.append(data[:7])
        if len(runs) == len(parts) - 1:
            others_done.set()

    monkeypatch.setattr(plugins, "PLUGINS", {"example": dataclasses.replace(EXAMPLE, decrypt=run_tool)})
    no_decrypt(monkeypatch)
    parts = CIPHER
    ctx = make_ctx(tmp_path, "plugin.ts")
    ctx.license_widevine = lambda *a, **kw: None
    with pytest.raises(RuntimeError, match="EXAMPLE decrypt failed"):
        HLS.download_track(plugin_track(server, parts), ctx)
    kept = {int(path.stem) for path in ctx.save_dir.rglob("*.clear")}
    assert kept == {0, 1, 2, 4}

    fail.clear()
    runs.clear()
    HLS.download_track(plugin_track(server, parts), ctx)
    assert runs == [b"CIPHER3"]
    assert ctx.save_path.read_bytes() == b"".join(parts).swapcase()


def aes128_track(srv):
    """The PARTS under one AES-128 key with no IV attribute, so each segment's IV is its media sequence number."""
    for i, part in enumerate(PARTS):
        srv.routes[f"/part{i}.m4s"] = AES.new(AES_KEY, AES.MODE_CBC, i.to_bytes(16, "big")).encrypt(pad(part, 16))
    srv.routes["/key.bin"] = AES_KEY
    track = hls_track(srv, False)
    key_line = f'#EXT-X-KEY:METHOD=AES-128,URI="{base(srv)}key.bin"\n'
    srv.routes["/media.m3u8"] = srv.routes["/media.m3u8"].decode().replace("#EXTINF", key_line + "#EXTINF", 1).encode()
    return track


def test_hls_aes128_keeps_post_merge(server, tmp_path, monkeypatch):
    plain, rolling = download_both_ways(HLS, lambda: aes128_track(server), tmp_path, monkeypatch, False)
    assert rolling == plain == INIT + b"".join(PARTS)


def test_hls_rekey_takes_the_kid_from_the_init_segment_of_the_new_key(server, tmp_path, monkeypatch):
    """Each key carries a PSSH with a content id and no Key ID, so only the init segment names the KID."""
    later_kid = UUID(hex="22222222222222222222222222222222")
    later_init = bytes(range(100, 200))
    server.routes["/init2.mp4"] = later_init
    no_decrypt(monkeypatch)
    monkeypatch.setattr(config, "merge_segments", False)

    def key_line(content_id: bytes) -> str:
        return KEY_LINE.format(pssh=no_kid_pssh(content_id))

    track = hls_track(server, False)
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-TARGETDURATION:4", '#EXT-X-MAP:URI="init.mp4"', key_line(b"a")]
    for i in range(len(PARTS)):
        if i == 2:
            lines += ["#EXT-X-DISCONTINUITY", '#EXT-X-MAP:URI="init2.mp4"', key_line(b"b")]
        lines += ["#EXTINF:4.0,", f"part{i}.m4s"]
    server.routes["/media.m3u8"] = "\n".join(lines + ["#EXT-X-ENDLIST"]).encode()
    # the real probe needs FFprobe and a tenc box; the KID follows the init bytes the parser hands over
    monkeypatch.setattr(
        type(track), "get_key_id", lambda self, init_data=None, **kw: {later_init: later_kid}.get(init_data, KID)
    )

    licensed: list[UUID] = []
    ctx = make_ctx(tmp_path, "rekey.mp4")
    ctx.license_widevine = lambda drm, track_kid=None: licensed.append(track_kid)
    HLS.download_track(track, ctx)

    assert licensed == [KID, later_kid]


@pytest.mark.parametrize("system", ["Widevine", "ClearKeyCENC"])
@pytest.mark.parametrize("kind", ["dash", "hls", "ism", "url"])
def test_each_manifest_kind_licenses_through_the_licence_step(server, tmp_path, monkeypatch, kind, system):
    """A licence-only run of every download path: the step picks the systems and the KID for each kind.

    The fake inits name no KID, so DASH and URL pass none, and HLS and ISM take the KID their DRM names.
    """
    drm = widevine() if system == "Widevine" else ClearKeyCENC(kids=[KID])
    licensed: list[tuple[object, object]] = []

    def licence(drm, track_kid=None):
        licensed.append((drm, track_kid))

    track = make_track(server, kind, encrypted=False)
    track.drm = [drm]
    ctx = make_ctx(tmp_path, f"{kind}.mp4")
    ctx.license_widevine = licence
    monkeypatch.setattr(constants.DOWNLOAD_LICENCE_ONLY, "is_set", lambda: True)

    if kind == "url":
        track.download(requests.Session(), licence, progress=ctx.progress)
    else:
        {"dash": DASH, "hls": HLS, "ism": ISM}[kind].download_track(track, ctx)

    expected = {
        ("dash", "Widevine"): [(drm, None)],
        ("dash", "ClearKeyCENC"): [(drm, None)],
        ("hls", "Widevine"): [(drm, KID)],
        ("hls", "ClearKeyCENC"): [],
        ("ism", "Widevine"): [(drm, KID)],
        ("ism", "ClearKeyCENC"): [],
        ("url", "Widevine"): [(drm, None)],
        ("url", "ClearKeyCENC"): [(drm, None)],
    }
    assert licensed == expected[(kind, system)]


MARK = b"clear:"


def make_track(srv, kind: str, encrypted: bool):
    if kind == "url":
        track = Video(url=f"{base(srv)}init.mp4", language="en", descriptor=Video.Descriptor.URL)
    elif kind == "ism":
        if encrypted:
            for i, part in enumerate(PIFF_PARTS):
                srv.routes[f"/x.ism/part{i}.m4s"] = part
        track = ism_track(srv)
    elif kind == "hls":
        track = hls_track(srv, False)
    else:
        track = dash_track(srv)
    if encrypted:
        track.drm = [widevine()]
    return track


@pytest.mark.parametrize("encrypted", [False, True], ids=["clear", "drm"])
@pytest.mark.parametrize(
    "kind, merge_segments",
    [("dash", False), ("dash", True), ("hls", False), ("hls", True), ("ism", False), ("ism", True), ("url", False)],
    ids=["dash-post-merge", "dash-rolling", "hls-post-merge", "hls-rolling", "ism-post-merge", "ism-rolling", "url"],
)
def test_track_downloaded_fires_once_on_the_decrypted_file(
    server, tmp_path, monkeypatch, kind, merge_segments, encrypted
):
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    monkeypatch.setattr(config, "merge_segments", merge_segments)
    monkeypatch.setattr(track_module.Track, "get_key_id", lambda *a, **kw: None)
    no_decrypt(monkeypatch, mark=MARK)
    order: list[str] = []
    downloaded: list[tuple[object, bytes]] = []

    def on_downloaded(track):
        order.append("downloaded")
        downloaded.append((track.drm, track.path.read_bytes()[: len(MARK)]))

    def on_decrypted(track, drm, segment):
        order.append("decrypted")

    events.subscribe(events.Types.TRACK_DOWNLOADED, on_downloaded)
    events.subscribe(events.Types.TRACK_DECRYPTED, on_decrypted)
    try:
        make_track(server, kind, encrypted).download(
            requests.Session(), partial(lambda *a, **kw: None), progress=partial(lambda **kw: None)
        )
    finally:
        events.unsubscribe(events.Types.TRACK_DOWNLOADED, on_downloaded)
        events.unsubscribe(events.Types.TRACK_DECRYPTED, on_decrypted)

    assert order.count("downloaded") == 1 and order[-1] == "downloaded"
    drm, head = downloaded[0]
    assert not drm
    assert (head == MARK) == encrypted


@pytest.mark.parametrize(
    "kind, merge_segments",
    [("dash", True), ("hls", False), ("hls", True), ("ism", True), ("url", False)],
    ids=["dash", "hls-post-merge", "hls-rolling", "ism", "url"],
)
def test_a_service_sample_decrypt_runs_before_track_downloaded(server, tmp_path, monkeypatch, kind, merge_segments):
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    monkeypatch.setattr(config, "merge_segments", merge_segments)
    monkeypatch.setattr(segment_pipeline, "assert_fragments_decrypted", lambda *a, **kw: None)
    entries: list[int] = []

    def decrypt_file(path, key_for):
        entries.append(key_for(None, SimpleNamespace(index=1)))
        path.write_bytes(MARK + path.read_bytes())

    monkeypatch.setattr(segment_pipeline.cbcs, "decrypt_file", decrypt_file)
    order: list[tuple[str, object]] = []

    def downloaded(track):
        order.append(("downloaded", track.path.read_bytes()[: len(MARK)]))

    def decrypted(track, drm, segment):
        order.append(("decrypted", drm))

    events.subscribe(events.Types.TRACK_DOWNLOADED, downloaded)
    events.subscribe(events.Types.TRACK_DECRYPTED, decrypted)
    try:
        make_track(server, kind, encrypted=False).download(
            requests.Session(),
            partial(lambda *a, **kw: None),
            progress=partial(lambda **kw: None),
            sample_decrypter=lambda entry: f"key{entry}",
        )
    finally:
        events.unsubscribe(events.Types.TRACK_DOWNLOADED, downloaded)
        events.unsubscribe(events.Types.TRACK_DECRYPTED, decrypted)

    assert entries == ["key1"]
    assert order == [("decrypted", None), ("downloaded", MARK)]


def test_a_url_track_decrypts_with_its_track_kid(server, tmp_path, monkeypatch):
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    monkeypatch.setattr(track_module.Track, "get_key_id", lambda *a, **kw: KID)
    monkeypatch.setattr(segment_pipeline, "assert_fragments_decrypted", lambda *a, **kw: None)
    kids: list[UUID | None] = []

    def decrypt_track(drm, path, licence=None, track_kid=None, decrypt=True, track=None):
        kids.append(track_kid)

    monkeypatch.setattr(segment_pipeline, "decrypt_track", decrypt_track)
    make_track(server, "url", encrypted=True).download(
        requests.Session(), partial(lambda *a, **kw: None), progress=partial(lambda **kw: None)
    )

    assert kids == [KID]


@pytest.mark.parametrize("kind", ["dash", "hls", "ism", "url"])
def test_a_failing_track_downloaded_hook_fails_the_track_and_removes_its_file(server, tmp_path, monkeypatch, kind):
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    ctx = make_ctx(tmp_path, "unused")

    def reject(track):
        raise ValueError("EXAMPLE rejected the track")

    events.subscribe(events.Types.TRACK_DOWNLOADED, reject)
    try:
        with pytest.raises(ValueError, match="EXAMPLE rejected the track"):
            make_track(server, kind, encrypted=False).download(
                requests.Session(), partial(lambda *a, **kw: None), progress=ctx.progress
            )
    finally:
        events.unsubscribe(events.Types.TRACK_DOWNLOADED, reject)

    assert DOWNLOAD_CANCELLED.is_set()
    assert ctx.statuses[-1] == "[red]FAILED"
    assert not list(tmp_path.glob("Video_*")) and not list(tmp_path.glob("Audio_*"))
