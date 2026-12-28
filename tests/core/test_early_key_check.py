"""A vault content key is tested on the first segments of a track before the rest download, with segment decryption on.

A wrong pair is flagged as the whole-file decrypt flags it, the track asks the next vault and then the CDM, and the
download goes on with no segment fetched twice. The media is CENC from Shaka Packager, judged by the real FFmpeg.
"""

from __future__ import annotations

import sqlite3
import struct
import subprocess
import threading
from collections import Counter
from collections.abc import Callable
from http.server import ThreadingHTTPServer
from importlib import import_module
from pathlib import Path
from typing import Any
from uuid import UUID

import click
import pytest
import requests
from pywidevine.pssh import PSSH

from tests.core.key_resolver import MemoryVault, key_table, resolver, vaults_of
from tests.core.test_engine_merge import (
    KEY,
    KID,
    SEGMENTS,
    WRONG_KEY,
    Handler,
    base,
    codec_private_data,
    engine,
    make_ctx,
    smooth_fragment,
    splice,
)
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED, DownloadCancelled
from unshackle.core.downloaders.requests import requests as default_downloader
from unshackle.core.drm import Widevine, key_resolution, verify
from unshackle.core.drm.key_resolution import ContentKeyResolver
from unshackle.core.drm.verify import CipherKids, walk
from unshackle.core.manifests import DASH, HLS, ISM
from unshackle.core.manifests import dash as dash_module
from unshackle.vaults.SQLite import SQLite

__all__ = ["engine"]

KID2 = UUID(hex="22222222222222222222222222222222")
KEY2 = "22" * 16
UNUSED = UUID(hex="99999999999999999999999999999999")
UNUSED_KEY = "ab" * 16
DEADLINE = 30

pytestmark = pytest.mark.skipif(
    not (binaries.FFMPEG and binaries.ShakaPackager and binaries.Mp4decrypt), reason="requires ffmpeg and the packagers"
)

Media = tuple[bytes, list[bytes]]


class Origin(ThreadingHTTPServer):
    request_queue_size = 256


@pytest.fixture
def server():
    """The origin of test_engine_merge, with a listen queue that takes the connections of 12 tracks at once."""
    srv = Origin(("127.0.0.1", 0), Handler)
    srv.routes, srv.gates, srv.hits = {}, {}, Counter()
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    thread.join(timeout=5)


def package(tmp: Path, kid: UUID, key: str, scheme: str = "cenc", lead: int = 0) -> Media:
    """The init and the media segments of a 12 s 640x360 H.264 clip, encrypted with ``kid`` and ``key``."""
    src = tmp / "src.mp4"
    if not src.exists():
        subprocess.run(
            [str(binaries.FFMPEG), "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i"]
            + ["testsrc2=size=640x360:rate=24:duration=12", "-c:v", "libx264", "-preset", "veryfast"]
            + ["-pix_fmt", "yuv420p", "-x264-params", "keyint=48:min-keyint=48:scenecut=0", str(src)],
            check=True,
        )
    out = tmp / f"{kid.hex}-{key}-{scheme}-{lead}"
    out.mkdir()
    stream = f"in={src},stream=video,init_segment={out / 'init.mp4'},segment_template={out / 'seg_$Number$.m4s'}"
    subprocess.run(
        [str(binaries.ShakaPackager), stream, "--enable_raw_key_encryption", "--protection_scheme", scheme]
        + ["--keys", f"label=:key_id={kid.hex}:key={key}", "--iv", "0123456789abcdef", "--clear_lead", str(lead)]
        + ["--segment_duration", "2", "--fragment_duration", "2"],
        check=True,
        capture_output=True,
    )
    return (out / "init.mp4").read_bytes(), [(out / f"seg_{i}.m4s").read_bytes() for i in range(1, SEGMENTS + 1)]


def rotate(segment: bytes, kid: UUID | None, first: int = 0, entry: bytes | None = None) -> bytes:
    """The segment with a seig sample group after its tfdt that names ``kid`` for the samples of its traf from ``first`` on,
    or marks them clear for None. ``entry`` replaces the seig entry."""
    tfdt_end = next(end for kind, _, end in walk(segment) if kind == b"tfdt")
    trun = next(body for kind, body, _ in walk(segment) if kind == b"trun")
    samples = struct.unpack_from(">I", segment, trun + 4)[0]
    entry = entry or (bytes([0, 0, 1, 8]) + kid.bytes if kid else bytes(20))
    sgpd = struct.pack(">I4sI4sII", 24 + len(entry), b"sgpd", 1 << 24, b"seig", len(entry), 1) + entry
    runs = struct.pack(">IIII", first, 0, samples - first, 0x10001)
    sbgp = struct.pack(">I4sI4sI", 36, b"sbgp", 0, b"seig", 2) + runs
    moof_end = next(end for kind, _, end in walk(segment) if kind == b"moof")
    moof = splice(segment[:moof_end], tfdt_end, tfdt_end, sgpd + sbgp)
    saio = next(body for kind, body, _ in walk(moof) if kind == b"saio")
    field = saio + 4 + (8 if moof[saio + 3] & 1 else 0) + 4
    struct.pack_into(
        ">I", (moof := bytearray(moof)), field, struct.unpack_from(">I", moof, field)[0] + len(sgpd + sbgp)
    )
    return bytes(moof) + segment[moof_end:]


@pytest.fixture(scope="module")
def clips(tmp_path_factory) -> dict[str, Media]:
    """CENC with KID, CENC with KID2, the KID clip whose last three segments a seig group gives KID2, CBCS, CENC
    with a clear lead of 6 s, and the KID clip whose fourth segment (only in the middle window) KEY2 encrypts."""
    tmp = tmp_path_factory.mktemp("early")
    first, second = package(tmp, KID, KEY), package(tmp, KID2, KEY2)
    other = package(tmp, KID, KEY2)
    rotated = (first[0], first[1][:3] + [rotate(s, KID2) for s in second[1][3:]])
    return {
        "cenc": first,
        "kid2": second,
        "rotated": rotated,
        "cbcs": package(tmp, KID, KEY, "cbcs"),
        "lead": package(tmp, KID, KEY, lead=6),
        "middle": (first[0], first[1][:3] + other[1][3:4] + first[1][4:]),
    }


def widevine(*kids: UUID) -> Widevine:
    return Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=list(kids)))


def dash_track(srv: Any, media: Media, at: str) -> Any:
    init, segments = media
    srv.routes[f"/{at}/init.mp4"] = init
    for i, segment in enumerate(segments):
        srv.routes[f"/{at}/seg{i}.m4s"] = segment
    urls = "".join(f'<SegmentURL media="seg{i}.m4s"/>' for i in range(len(segments)))
    mpd = f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT12S"
     profiles="urn:mpeg:dash:profile:isoff-on-demand:2011">
  <BaseURL>{base(srv)}{at}/</BaseURL>
  <Period id="0"><AdaptationSet contentType="video" mimeType="video/mp4" lang="en">
    <Representation id="v0" codecs="avc1.640028" bandwidth="1000000" width="640" height="360">
      <SegmentList timescale="1" duration="2"><Initialization sourceURL="init.mp4"/>{urls}</SegmentList>
    </Representation>
  </AdaptationSet></Period>
</MPD>"""
    return DASH.from_text(mpd, url=f"{base(srv)}{at}/manifest.mpd").to_tracks(language="en").videos[0]


def hls_track(srv: Any, media: Media, at: str) -> Any:
    init, segments = media
    srv.routes[f"/{at}/init.mp4"] = init
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-TARGETDURATION:2", '#EXT-X-MAP:URI="init.mp4"']
    for i, segment in enumerate(segments):
        srv.routes[f"/{at}/seg{i}.m4s"] = segment
        lines += ["#EXTINF:2.0,", f"seg{i}.m4s"]
    srv.routes[f"/{at}/media.m3u8"] = "\n".join([*lines, "#EXT-X-ENDLIST"]).encode()
    master = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=640x360,CODECS="avc1.640028"\nmedia.m3u8\n'
    return HLS.from_text(master, url=f"{base(srv)}{at}/master.m3u8").to_tracks(language="en").videos[0]


def ism_track(srv: Any, media: Media, at: str) -> Any:
    init, segments = media
    for i, segment in enumerate(segments):
        srv.routes[f"/{at}/{i * 20000000}.m4s"] = smooth_fragment(segment)
    manifest = f"""<?xml version="1.0"?>
<SmoothStreamingMedia MajorVersion="2" MinorVersion="0" Duration="{len(segments) * 20000000}" TimeScale="10000000">
  <StreamIndex Type="video" Name="video" Url="{{start time}}.m4s" MaxWidth="640" MaxHeight="360">
    <QualityLevel Index="0" Bitrate="1000000" FourCC="H264" MaxWidth="640" MaxHeight="360"
                  CodecPrivateData="{codec_private_data(init)}"/>
    <c t="0" d="20000000" r="{len(segments)}"/>
  </StreamIndex>
</SmoothStreamingMedia>"""
    return ISM.from_text(manifest, f"{base(srv)}{at}/Manifest").to_tracks(language="en").videos[0]


BUILD = {"dash": (DASH, dash_track), "hls": (HLS, hls_track), "ism": (ISM, ism_track)}


def set_mode(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """whole: merge, then decrypt the file; engine: boltcutter merges and decrypts; pool: the mp4decrypt segment pool."""
    monkeypatch.setattr(config, "merge_segments", mode != "whole")
    monkeypatch.setattr(config, "decrypt_segments", mode != "whole")
    monkeypatch.setattr(config, "decryption", "mp4decrypt" if mode == "pool" else "boltcutter")


class Cdm:
    """The licence of the CDM: it gives ``keys``, records each call, and waits for ``release`` once ``entered`` is set."""

    def __init__(self, keys: dict[UUID, str] | None = None, hold: bool = False) -> None:
        self.keys = keys or {}
        self.calls: list[UUID] = []
        self.entered, self.release = threading.Event(), threading.Event()
        if not hold:
            self.release.set()

    def __call__(self, drm: Widevine, **_: Any) -> None:
        named = [*drm.kids, *drm.fragment_kids]
        self.calls.extend(kid for kid in named if kid not in drm.content_keys)
        self.entered.set()
        assert self.release.wait(DEADLINE)
        drm.content_keys.update({kid: key for kid, key in self.keys.items() if kid in named})


class Run:
    """One run of dl: its vaults, the resolver with both decrypt hooks installed, and the CDM."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *loaded: Any, cdm: Cdm | None = None) -> None:
        self.vaults = vaults_of(*loaded)
        self.keys = resolver(self.vaults)
        self.cdm = cdm or Cdm()
        self.early: list[str] = []
        monkeypatch.setattr(Widevine, "get_content_keys", lambda drm, **kw: self.cdm(drm, **kw))
        monkeypatch.setattr(verify, "DECRYPT_HOOK", self.keys.decrypt_verified)
        monkeypatch.setattr(verify, "EARLY_HOOK", self.prove_first)

    def prove_first(self, drm: Any, stage: Callable[[], Path], *args: Any, **kwargs: Any) -> None:
        def staged() -> Path:
            self.early.append(threading.current_thread().name)
            return stage()

        self.keys.prove_first(drm, staged, *args, **kwargs)

    def download(
        self, kind: str, srv: Any, media: Media, tmp_path: Path, at: str, *kids: UUID, workers: int = 4
    ) -> Path:
        """Download the track as Track.download does, again for each DownloadAgain; the output path."""
        parser, build = BUILD[kind]
        track = build(srv, media, at)
        track.drm = [widevine(*(kids or (KID,)))]
        ctx = make_ctx(tmp_path, f"{at}.mp4")
        ctx.max_workers = workers
        ctx.license_widevine = self.keys.licence_for(track, None, key_table())
        while True:
            try:
                parser.download_track(track, ctx)
                break
            except verify.DownloadAgain:
                ctx.progress(completed=0)
        self.vaults.wait_writes()
        return ctx.save_path


def rows(db: Path) -> dict[str, list[tuple]]:
    """The keys and the bad-key flags of a SQLite vault, with no row id and no time."""
    with sqlite3.connect(db) as c:
        keys = sorted(c.execute("select kid, key_ from TEST"))
        flags = sorted(row[:4] for row in c.execute("select * from bad_keys"))
    return {"keys": keys, "flags": flags}


def segment_hits(srv: Any, at: str) -> list[int]:
    return [srv.hits[path] for path in sorted(srv.routes) if path.startswith(f"/{at}/") and "init" not in path]


class Vault(SQLite):
    """A SQLite vault that records each lookup in ``asked``."""

    def __init__(self, path: Path, keys: dict[UUID, str], name: str = "local") -> None:
        super().__init__(name, str(path))
        self.asked: list[UUID | str] = []
        for kid, key in keys.items():
            self.add_key("TEST", kid, key)

    def get_key(self, kid: UUID | str, service: str) -> str | None:
        self.asked.append(kid)
        return super().get_key(kid, service)


def samples(output: Any) -> Any:
    """The media data of a clear output, which every decrypter writes alike while its boxes can differ."""
    if not isinstance(output, bytes):
        return output
    return b"".join(output[body:end] for kind, body, end in verify.children(output) if kind == b"mdat")


def outcome(monkeypatch, srv, clips, tmp_path, kind, mode, clip, keys, cdm_keys, at, kids) -> dict[str, Any]:
    """The vault rows, the copies to a second vault, the CDM calls and the output of one download."""
    set_mode(monkeypatch, mode)
    DOWNLOAD_CANCELLED.clear()
    local, second = Vault(tmp_path / f"{at}.db", keys), MemoryVault(name="second")
    run = Run(monkeypatch, local, second, cdm=Cdm(cdm_keys))
    try:
        path = run.download(kind, srv, clips[clip], tmp_path, at, *kids)
        output = path.read_bytes()
    except (click.ClickException, ValueError, Widevine.Exceptions.CEKNotFound) as e:
        assert "\n" not in str(e)
        output, path = type(e), tmp_path / f"{at}.mp4"
    return {
        "vault": rows(tmp_path / f"{at}.db"),
        "copied": second.added,
        "cdm": run.cdm.calls,
        "output": samples(output),
        "exists": path.exists(),
        "hits": segment_hits(srv, at),
    }


CASES = {
    "one-wrong-of-two": ("cenc", {KID: WRONG_KEY, UNUSED: UNUSED_KEY}, {KID: KEY}, (KID, UNUSED)),
    "all-right": ("cenc", {KID: KEY, UNUSED: UNUSED_KEY}, {}, (KID, UNUSED)),
    "rotation-second-wrong": ("rotated", {KID: KEY, KID2: WRONG_KEY}, {KID2: KEY2}, (KID, KID2)),
    "cbcs": ("cbcs", {KID: WRONG_KEY}, {KID: KEY}, (KID,)),
    "wrong-licence-key": ("cenc", {}, {KID: WRONG_KEY}, (KID,)),
}
PATHS = [
    ("dash", "engine"),
    ("dash", "pool"),
    ("hls", "engine"),
    ("hls", "pool"),
    ("ism", "engine"),
]


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("kind, mode", PATHS, ids=[f"{k}-{m}" for k, m in PATHS])
def test_a_segment_path_flags_stores_and_writes_what_the_whole_file_decrypt_does(
    server, clips, tmp_path, monkeypatch, kind, mode, case
):
    clip, keys, cdm_keys, kids = CASES[case]
    if case == "cbcs" and (kind, mode) != ("hls", "engine"):
        pytest.skip("the cbcs clip is served over HLS; the mp4decrypt pool leaves cbcs HLS segments encrypted")
    whole = outcome(monkeypatch, server, clips, tmp_path, kind, "whole", clip, keys, cdm_keys, "whole", kids)
    segments = outcome(monkeypatch, server, clips, tmp_path, kind, mode, clip, keys, cdm_keys, "segments", kids)
    assert {k: v for k, v in segments.items() if k != "hits"} == {k: v for k, v in whole.items() if k != "hits"}
    assert isinstance(whole["output"], bytes)
    if case != "rotation-second-wrong":
        assert set(segments["hits"]) == {1}


def test_a_wrong_key_with_no_other_source_fails_with_one_line_and_no_file(server, clips, tmp_path, monkeypatch):
    for mode, at in (("whole", "whole"), ("engine", "engine"), ("pool", "pool")):
        result = outcome(monkeypatch, server, clips, tmp_path, "dash", mode, "cenc", {KID: WRONG_KEY}, {}, at, (KID,))
        assert result["vault"]["flags"] == [("TEST", KID.hex, WRONG_KEY, "local")]
        assert result["output"] is Widevine.Exceptions.CEKNotFound
        if mode != "whole":
            assert not result["exists"] and result["cdm"] == [KID] and result["hits"] == [1, 1, 1, 1, 0, 0]


def test_three_vaults_wrong_wrong_right_flag_two_and_fetch_each_segment_once(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "engine")
    keys = ["01" * 16, "02" * 16, KEY]
    vaults = [Vault(tmp_path / f"v{i}.db", {KID: key}, f"v{i}") for i, key in enumerate(keys)]
    run = Run(monkeypatch, *vaults)
    path = run.download("dash", server, clips["cenc"], tmp_path, "three")
    assert [rows(tmp_path / f"v{i}.db")["flags"] for i in range(3)] == [
        [("TEST", KID.hex, key, f"v{source}") for key, source in ((keys[0], 0), (keys[1], 1))]
    ] * 3
    assert [vault.asked.count(KID) for vault in vaults] == [3, 2, 1] and run.cdm.calls == []
    assert set(segment_hits(server, "three")) == {1} and path.exists()


def test_every_vault_wrong_then_the_cdm_key_finishes_the_track(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "pool")
    vaults = [Vault(tmp_path / f"v{i}.db", {KID: f"{i:02x}" * 16}, f"v{i}") for i in (1, 2)]
    run = Run(monkeypatch, *vaults, cdm=Cdm({KID: KEY}))
    path = run.download("dash", server, clips["cenc"], tmp_path, "cdm")
    assert all(run.vaults.proved_wrong(KID, f"{i:02x}" * 16) for i in (1, 2))
    assert run.cdm.calls == [KID] and set(segment_hits(server, "cdm")) == {1} and path.exists()


def test_tracks_that_share_a_bad_key_wait_for_one_test_and_one_round_of_queries(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "engine")
    wrong, right = (
        Vault(tmp_path / "wrong.db", {KID: WRONG_KEY}, "wrong"),
        Vault(tmp_path / "right.db", {KID: KEY}, "right"),
    )
    run = Run(monkeypatch, wrong, right)
    failures: list[BaseException] = []

    def one(i: int) -> None:
        try:
            run.download("dash", server, clips["cenc"], tmp_path, f"t{i}")
        except BaseException as e:
            failures.append(e)

    threads = [threading.Thread(target=one, args=(i,), name=f"track-{i}") for i in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(DEADLINE)
    assert not failures
    assert rows(tmp_path / "wrong.db")["flags"] == [("TEST", KID.hex, WRONG_KEY, "wrong")]
    assert wrong.asked.count(KID) == 2 and right.asked.count(KID) == 1
    assert len(run.early) == 1 and run.cdm.calls == []
    assert all(set(segment_hits(server, f"t{i}")) == {1} for i in range(12))


def test_a_paused_track_sends_no_request_while_another_track_goes_on(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "engine")
    cdm = Cdm({KID: KEY}, hold=True)
    run = Run(monkeypatch, Vault(tmp_path / "v.db", {KID: WRONG_KEY, KID2: KEY2}), cdm=cdm)
    failures: list[BaseException] = []

    def paused() -> None:
        try:
            run.download("dash", server, clips["cenc"], tmp_path, "paused")
        except BaseException as e:
            failures.append(e)

    thread = threading.Thread(target=paused)
    thread.start()
    assert cdm.entered.wait(DEADLINE)
    before = segment_hits(server, "paused")
    other = run.download("dash", server, clips["kid2"], tmp_path, "other", KID2)
    assert segment_hits(server, "paused") == before == [1, 1, 1, 1, 0, 0] and other.exists()
    cdm.release.set()
    thread.join(DEADLINE)
    assert not failures and set(segment_hits(server, "paused")) == {1}


def test_a_cancel_in_the_pause_leaves_nothing_and_the_next_run_resumes(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "engine")
    monkeypatch.setattr(config, "continue_downloads", True)
    cdm = Cdm({KID: KEY}, hold=True)
    run = Run(monkeypatch, Vault(tmp_path / "v.db", {KID: WRONG_KEY}), cdm=cdm)
    failures: list[BaseException] = []

    def cancelled() -> None:
        try:
            run.download("dash", server, clips["cenc"], tmp_path, "cancel")
        except BaseException as e:
            failures.append(e)

    thread = threading.Thread(target=cancelled)
    thread.start()
    assert cdm.entered.wait(DEADLINE)
    DOWNLOAD_CANCELLED.set()
    cdm.release.set()
    thread.join(DEADLINE)
    DOWNLOAD_CANCELLED.clear()
    assert [type(e) for e in failures] == [DownloadCancelled]
    assert not list(tmp_path.glob("cancel.mp4*")) and run.vaults.proved_wrong(KID, WRONG_KEY)
    assert segment_hits(server, "cancel") == [1, 1, 1, 1, 0, 0]
    again = Run(monkeypatch, Vault(tmp_path / "v.db", {}), cdm=Cdm({KID: KEY}))
    assert again.download("dash", server, clips["cenc"], tmp_path, "cancel").exists()


def test_the_leftovers_of_a_killed_pause_are_removed(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "engine")
    folder = tmp_path / "killed.mp4_segments.first"
    folder.mkdir()
    (folder / "0.mp4").write_bytes(b"torn")
    (tmp_path / "killed.mp4_segments.first.mp4").write_bytes(b"probe")
    run = Run(monkeypatch, MemoryVault({KID: KEY}))
    path = run.download("dash", server, clips["cenc"], tmp_path, "killed")
    clear = Run(monkeypatch, MemoryVault({KID: KEY}))
    set_mode(monkeypatch, "whole")
    assert path.read_bytes() == clear.download("dash", server, clips["cenc"], tmp_path, "whole").read_bytes()
    assert not folder.exists() and not folder.with_name(folder.name + ".mp4").exists()


def test_a_proven_key_and_a_cdm_key_skip_the_test(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "engine")
    run = Run(monkeypatch, MemoryVault({KID: KEY}))
    run.download("dash", server, clips["cenc"], tmp_path, "first")
    run.download("dash", server, clips["cenc"], tmp_path, "second")
    cdm = Run(monkeypatch, cdm=Cdm({KID: KEY}))
    cdm.download("dash", server, clips["cenc"], tmp_path, "cdm")
    assert run.early == ["MainThread"] and cdm.early == []
    assert ContentKeyResolver.LICENSE_KEY_CACHE == {KID: KEY}


@pytest.mark.parametrize("mode", ["engine", "pool"])
def test_a_clear_lead_stages_more_segments_until_encrypted_media_follows(server, clips, tmp_path, monkeypatch, mode):
    set_mode(monkeypatch, mode)
    run = Run(monkeypatch, Vault(tmp_path / "v.db", {KID: WRONG_KEY}), cdm=Cdm({KID: KEY}))
    path = run.download("dash", server, clips["lead"], tmp_path, "lead")
    assert rows(tmp_path / "v.db")["flags"] == [("TEST", KID.hex, WRONG_KEY, "local")]
    assert run.cdm.calls == [KID] and set(segment_hits(server, "lead")) == {1} and path.exists()


def test_a_kid_the_track_does_not_use_gives_no_test_to_each_track(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "engine")
    run = Run(monkeypatch, Vault(tmp_path / "v.db", {KID: KEY, UNUSED: UNUSED_KEY}))
    for i in range(3):
        run.download("dash", server, clips["cenc"], tmp_path, f"t{i}", KID, UNUSED)
    assert run.early == ["MainThread"]


def test_a_download_again_cancels_the_stream_mux_of_the_failed_content_key(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "engine")
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    run = Run(monkeypatch, Vault(tmp_path / "v.db", {KID: KEY, KID2: WRONG_KEY}), cdm=Cdm({KID2: KEY2}))
    late = (clips["cenc"][0], clips["cenc"][1][:4] + clips["rotated"][1][4:])
    track = dash_track(server, late, "mux")
    track.drm = [widevine(KID, KID2)]
    merges: list[bool | None] = []
    track.download(
        requests.Session(),
        run.keys.licence_for(track, None, key_table()),
        progress=lambda **_: None,
        on_merge=lambda _, path, done: merges.append(done),
    )
    assert merges == [None, True, False]
    assert rows(tmp_path / "v.db")["flags"] == [("TEST", KID2.hex, WRONG_KEY, "local")]
    assert track.path and samples(track.path.read_bytes()) == samples(clear_output(clips["cenc"], tmp_path))


def clear_output(media: Media, tmp_path: Path) -> bytes:
    """The init and the segments of ``media`` decrypted by mp4decrypt."""
    src, out = tmp_path / "cipher.mp4", tmp_path / "plain.mp4"
    src.write_bytes(media[0] + b"".join(media[1]))
    subprocess.run([str(binaries.Mp4decrypt), "--key", f"{KID.hex}:{KEY}", str(src), str(out)], check=True)
    return out.read_bytes()


def test_first_segments_with_no_kid_record_judge_no_kid(clips, tmp_path):
    init, segments = clips["rotated"]
    path = tmp_path / "rotated.mp4"
    path.write_bytes(init + b"".join(segments))
    kids = CipherKids(init)
    for i in range(3, SEGMENTS):
        (tmp_path / f"{i}.m4s").write_bytes(segments[i])
        kids.read(i, tmp_path / f"{i}.m4s")
    resumed = kids.kid_map(path, range(SEGMENTS))
    assert resumed is not None and set(resumed.windows) == {KID2}
    assert min(start for start, _ in resumed.windows[KID2]) >= 6
    kids.segments.pop(4)
    assert kids.kid_map(path, range(SEGMENTS)) == verify.kid_windows(path, init)


def staged_counts(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record the number of files in the staging folder each time a DASH track adopts it."""
    staged: list[int] = []
    adopt = dash_module.adopt_first
    monkeypatch.setattr(
        dash_module, "adopt_first", lambda folder, *a: (staged.append(len(list(folder.iterdir()))), adopt(folder, *a))
    )
    return staged


def test_a_good_vault_key_stages_the_first_round_and_fetches_each_segment_once(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "engine")
    staged = staged_counts(monkeypatch)
    run = Run(monkeypatch, Vault(tmp_path / "v.db", {KID: KEY}))
    path = run.download("dash", server, clips["cenc"], tmp_path, "round", workers=5)
    assert staged == [5] and set(segment_hits(server, "round")) == {1} and path.exists()
    assert rows(tmp_path / "v.db")["flags"] == []


@pytest.mark.parametrize("kind", ["dash", "hls"])
def test_a_downloader_that_ignores_skip_fetches_each_segment_once(server, clips, tmp_path, monkeypatch, kind):
    """The first segment waits for its second request while a first round runs, so that the two downloads overlap."""
    set_mode(monkeypatch, "pool")
    parser, build = BUILD[kind]
    requested_again = threading.Event()

    def ignores_skip(*, skip: Any = (), **kwargs: Any) -> Any:
        yield from default_downloader(**kwargs)

    def service_track(*args: Any) -> Any:
        track = build(*args)
        track.downloader = ignores_skip
        return track

    def hold() -> None:
        if server.hits["/service/seg0.m4s"] > 1:
            requested_again.set()
        elif any(thread.name.startswith("first-round") for thread in threading.enumerate()):
            requested_again.wait(DEADLINE)

    monkeypatch.setitem(BUILD, kind, (parser, service_track))
    server.gates["/service/seg0.m4s"] = hold
    run = Run(monkeypatch, Vault(tmp_path / "v.db", {KID: KEY}))
    path = run.download(kind, server, clips["cenc"], tmp_path, "service", workers=6)
    assert run.early and set(segment_hits(server, "service")) == {1} and path.exists()


def test_a_resumed_track_stages_only_the_first_segments(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "engine")
    staged = staged_counts(monkeypatch)
    (tmp_path / "kept.mp4_segments").mkdir()
    (tmp_path / "kept.mp4_segments" / "5.mp4").write_bytes(b"kept")
    run = Run(monkeypatch, Vault(tmp_path / "v.db", {KID: KEY}))
    run.download("dash", server, clips["cenc"], tmp_path, "kept", workers=5)
    assert staged == [4]


def decodes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, float | None]]:
    """Record the file and the start of each FFmpeg decode of the key check, which still runs."""
    seen: list[tuple[str, float | None]] = []
    real = key_resolution.ffmpeg_decodes

    def record(path: Path, start: float | None = None, **kw: Any) -> bool:
        seen.append((path.name, start))
        return real(path, start=start, **kw)

    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", record)
    return seen


def test_the_check_after_a_passed_test_decodes_only_the_middle_and_the_last_window(
    server, clips, tmp_path, monkeypatch
):
    set_mode(monkeypatch, "engine")
    seen = decodes(monkeypatch)
    run = Run(monkeypatch, Vault(tmp_path / "v.db", {KID: KEY}))
    path = run.download("dash", server, clips["cenc"], tmp_path, "skip")
    assert sorted(seen) == [("skip.mp4", 6.0), ("skip.mp4", 8.0), ("skip.mp4_segments.first.mp4", 0.0)]
    assert path.exists() and rows(tmp_path / "v.db")["flags"] == []


def test_a_pair_that_another_track_tested_keeps_every_window(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "engine")
    seen = decodes(monkeypatch)
    run = Run(monkeypatch, Vault(tmp_path / "v.db", {KID: KEY}))
    run.download("dash", server, clips["cenc"], tmp_path, "one")
    seen.clear()
    run.download("dash", server, clips["cenc"], tmp_path, "two")
    assert sorted(seen) == [("two.mp4", 0.0), ("two.mp4", 6.0), ("two.mp4", 8.0)]


def test_a_failed_test_raises_its_own_error_while_the_first_round_still_downloads(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "engine")
    for wait in ("HEDGE_STALL_WAIT", "HEDGE_MIN_WAIT"):
        monkeypatch.setattr(import_module("unshackle.core.downloaders.requests"), wait, 60.0)
    DOWNLOAD_CANCELLED.clear()
    run = Run(monkeypatch, Vault(tmp_path / "v.db", {KID: WRONG_KEY}))
    tested = threading.Event()

    def early(*args: Any, **kwargs: Any) -> None:
        try:
            run.prove_first(*args, **kwargs)
        finally:
            tested.set()

    monkeypatch.setattr(verify, "EARLY_HOOK", early)
    server.gates["/busy/seg5.m4s"] = lambda: tested.wait(DEADLINE)
    with pytest.raises(Widevine.Exceptions.CEKNotFound):
        run.download("dash", server, clips["cenc"], tmp_path, "busy", workers=6)
    assert server.hits["/busy/seg5.m4s"] == 1


def test_a_wrong_key_that_only_the_middle_window_shows_is_flagged(server, clips, tmp_path, monkeypatch):
    set_mode(monkeypatch, "engine")
    seen = decodes(monkeypatch)
    run = Run(monkeypatch, Vault(tmp_path / "v.db", {KID: KEY}))
    with pytest.raises(Widevine.Exceptions.CEKNotFound):
        run.download("dash", server, clips["middle"], tmp_path, "middle")
    assert ("middle.mp4", 6.0) in seen and ("middle.mp4", 0.0) not in seen
    assert rows(tmp_path / "v.db")["flags"] == [("TEST", KID.hex, KEY, "local")]
