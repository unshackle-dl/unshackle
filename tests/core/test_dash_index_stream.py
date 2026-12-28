"""An encrypted SegmentBase file streams through the merge of boltcutter in groups of the subsegments of its sidx.

Each test compares the output with the collapse, which downloads the file in one pass and then decrypts it.
"""

from __future__ import annotations

import errno
import importlib
import logging
import struct
import subprocess
import threading
from collections.abc import Callable
from http.server import ThreadingHTTPServer
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
import requests
from pywidevine.pssh import PSSH
from requests import HTTPError, Response

from tests.core.key_resolver import key_table
from tests.core.test_dash_collapse_integration import _Handler
from tests.core.test_early_key_check import Cdm, Run, Vault
from tests.core.test_engine_merge import KEY, KID, WRONG_KEY, base, engine
from tests.core.test_engine_merge import make_ctx as engine_ctx
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.downloaders import helper
from unshackle.core.drm import CustomDRM, Widevine
from unshackle.core.drm.verify import DownloadAgain, children, offsets_not_moof_relative
from unshackle.core.manifests import DASH
from unshackle.core.manifests import dash as dash_module
from unshackle.core.manifests import segment_pipeline
from unshackle.core.tracks.track import DownloadContext, parse_sidx

__all__ = ("engine",)

pytestmark = pytest.mark.skipif(
    not (binaries.FFMPEG and binaries.ShakaPackager), reason="requires ffmpeg and Shaka Packager"
)

requests_module = importlib.import_module("unshackle.core.downloaders.requests")
SOURCES = {
    "video": ["testsrc2=size=320x180:rate=24:duration=12", "-c:v", "libx264", "-preset", "veryfast"]
    + ["-pix_fmt", "yuv420p", "-x264-params", "keyint=48:min-keyint=48:scenecut=0"],
    "audio": ["sine=duration=12:sample_rate=48000", "-c:a", "aac"],
}


class Handler(_Handler):
    def do_GET(self) -> None:
        self.server.ignore_range = self.server.whole_file(self.headers.get("Range"))
        if self.server.refuse(self.headers.get("Range")):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            super().do_GET()

    def send_header(self, keyword: str, value: str) -> None:
        """With a cut, the server closes the connection after that many bytes of a body."""
        super().send_header(keyword, value)
        if keyword == "Content-Length" and self.server.cut and int(value) > self.server.cut:
            self.close_connection = True
            self.wfile = Cut(self.wfile, self.server.cut)


class Cut:
    """A response file that writes the headers and then the first limit bytes of the body."""

    def __init__(self, wfile: Any, limit: int) -> None:
        self.wfile, self.limit, self.head = wfile, limit, True

    def write(self, data: bytes) -> int:
        self.wfile.write(data if self.head else data[: self.limit])
        self.head = False
        return len(data)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.wfile, name)


def make_ctx(tmp_path: Path, name: str) -> DownloadContext:
    """As many workers as the video has groups: a file with fewer groups takes the collapse."""
    ctx = engine_ctx(tmp_path, name)
    ctx.max_workers = 3
    return ctx


@pytest.fixture
def server() -> Any:
    srv: Any = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.lock, srv.requests, srv.routes = threading.Lock(), [], {}
    srv.unknown_total, srv.content_range, srv.cut = False, None, 0
    srv.handle_error = lambda *args: None
    srv.refuse = srv.whole_file = lambda byte_range: False
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    thread.join(timeout=5)


@pytest.fixture(scope="module")
def files(tmp_path_factory: pytest.TempPathFactory) -> dict[str, bytes]:
    """A 12 s clip of each kind as one CENC file with a sidx of six subsegments of 2 s."""
    tmp = tmp_path_factory.mktemp("on-demand")
    for kind, source in SOURCES.items():
        src, out = tmp / f"{kind}.src.mp4", tmp / f"{kind}.mp4"
        command = [str(binaries.FFMPEG), "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", *source, str(src)]
        subprocess.run(command, check=True)
        subprocess.run(
            [str(binaries.ShakaPackager), f"in={src},stream={kind},output={out}", "--enable_raw_key_encryption"]
            + ["--keys", f"label=:key_id={KID.hex}:key={KEY}", "--iv", "0123456789abcdef", "--clear_lead", "0"]
            + ["--segment_duration", "2", "--fragment_duration", "2"],
            check=True,
            capture_output=True,
        )
    return {kind: (tmp / f"{kind}.mp4").read_bytes() for kind in SOURCES}


def index_of(data: bytes) -> tuple[int, int, list[tuple[int, int, int]]]:
    """The first byte of the sidx, the byte after it, and its subsegments."""
    at, end = next((body - 8, end) for kind, body, end in children(data) if kind == b"sidx")
    return at, end, parse_sidx(data[at:end], at)[1]


@pytest.fixture(autouse=True)
def small_parts(monkeypatch: pytest.MonkeyPatch, files: dict[str, bytes]) -> None:
    """A file of any size can stream, and a group holds two subsegments of the video."""
    subsegments = index_of(files["video"])[2]
    pair = max(b[2] - a[1] for a, b in pairwise(subsegments)) + 1
    monkeypatch.setattr(requests_module, "INDEX_GROUPS_MIN_SIZE", 1)
    monkeypatch.setattr(requests_module, "RANGE_PARALLEL_MIN_SIZE", 1)
    monkeypatch.setattr(requests_module, "RANGE_PARALLEL_PART_SIZE", pair)


def track_of(srv: Any, data: bytes, kind: str = "video", key: str | None = KEY, index: str | None = "") -> Any:
    """The file as a DASH track with its Widevine DRM; index replaces its indexRange, and None leaves it out."""
    at, end, _ = index_of(data)
    index_range = "" if index is None else f'indexRange="{index or f"{at}-{end - 1}"}"'
    srv.routes["/media.mp4"] = data
    size = 'width="320" height="180"' if kind == "video" else ""
    mpd = f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT12S">
  <BaseURL>{base(srv)}</BaseURL>
  <Period>
    <AdaptationSet contentType="{kind}" mimeType="{kind}/mp4" lang="en">
      <Representation id="r0" codecs="{"avc1.640028" if kind == "video" else "mp4a.40.2"}" bandwidth="1000000" {size}>
        <BaseURL>media.mp4</BaseURL>
        <SegmentBase {index_range}><Initialization range="0-{at - 1}"/></SegmentBase>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""
    tracks = DASH.from_text(mpd, url=f"{base(srv)}manifest.mpd").to_tracks(language="en")
    track = (tracks.videos or tracks.audio)[0]
    drm = Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[KID]))
    if key:
        drm.content_keys[KID] = key
    track.drm = [drm]
    return track


def collapsed(srv: Any, tmp_path: Path, make: Callable[[], Any]) -> bytes:
    """The output of the collapse, and no request left in the list of the server."""
    ctx = make_ctx(tmp_path, "whole.mp4")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(DASH, "index_groups", staticmethod(lambda *args: None))
        DASH.download_track(make(), ctx)
    srv.requests.clear()
    return ctx.save_path.read_bytes()


def streamed(srv: Any, tmp_path: Path, track: Any) -> DownloadContext:
    ctx = make_ctx(tmp_path, "track.mp4")
    DASH.download_track(track, ctx)
    return ctx


def media_ranges(srv: Any, data: bytes) -> list[tuple[int, int]]:
    """The ranges past the sidx that the server got, in file order."""
    start = index_of(data)[1]
    moof = f"bytes={start}-{start + dash_module.FIRST_MOOF_LIMIT - 1}"
    ranges = [
        tuple(map(int, value.removeprefix("bytes=").split("-")))
        for _, value in srv.requests
        if value not in (None, moof)
    ]
    return sorted((first, last) for first, last in ranges if first >= start)


@pytest.mark.parametrize("kind", SOURCES)
def test_the_file_streams_in_groups_into_the_bytes_of_the_collapse(
    server: Any, files: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    data = files[kind]
    subsegments = index_of(data)[2]
    if kind == "audio":
        monkeypatch.setattr(requests_module, "RANGE_PARALLEL_PART_SIZE", subsegments[1][2] - subsegments[0][1] + 1)
    whole = collapsed(server, tmp_path, lambda: track_of(server, data, kind))
    ctx = streamed(server, tmp_path, track_of(server, data, kind))
    assert ctx.save_path.read_bytes() == whole != data
    assert "Decrypting" not in ctx.statuses and "Merging" not in ctx.statuses
    ranges = media_ranges(server, data)
    assert 1 < len(ranges) < len(subsegments)
    assert {first for first, _ in ranges} < {first for _, first, _ in subsegments}
    assert (ranges[0][0], ranges[-1][1]) == (index_of(data)[1], len(data) - 1)
    assert all(before[1] + 1 == after[0] for before, after in pairwise(ranges))
    assert len(server.requests) == len(ranges) + 3, "the init, the index, the first moof and one request for each group"
    assert not ctx.save_dir.exists()


def test_the_key_test_gets_the_seconds_of_each_group(
    server: Any, files: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    given: list[list[float]] = []
    monkeypatch.setattr(dash_module, "prove_first", lambda *args: given.append(args[8]))
    streamed(server, tmp_path, track_of(server, files["video"]))
    assert given == [[pytest.approx(4), pytest.approx(4)]], "the last group has no next one to end at"


def resized(data: bytes, by: int) -> bytes:
    """The file with the size of the last reference of its sidx changed by that many bytes."""
    at = index_of(data)[1] - 12
    return data[:at] + struct.pack(">I", struct.unpack_from(">I", data, at)[0] + by) + data[at + 4 :]


def hierarchical(data: bytes) -> bytes:
    at = index_of(data)[1] - 12
    return data[:at] + bytes([data[at] | 0x80]) + data[at + 1 :]


def gap(data: bytes) -> bytes:
    """The file with a free box between the sidx and the first subsegment."""
    at, end, _ = index_of(data)
    field = at + (24 if data[at + 8] == 0 else 32)
    return (
        data[:field]
        + struct.pack(">I", 16)
        + data[field + 4 : end]
        + struct.pack(">I", 16)
        + b"free"
        + bytes(8)
        + data[end:]
    )


@pytest.mark.parametrize(
    "change",
    [hierarchical, lambda data: resized(data, -100), lambda data: resized(data, 100), gap],
    ids=["hierarchical", "stops-early", "past-the-end", "gap"],
)
def test_an_index_that_does_not_cover_the_file_keeps_the_collapse(
    server: Any, files: dict[str, bytes], tmp_path: Path, change: Callable[[bytes], bytes]
) -> None:
    data = change(files["video"])
    assert data != files["video"]
    whole = collapsed(server, tmp_path, lambda: track_of(server, data))
    ctx = streamed(server, tmp_path, track_of(server, data))
    assert ctx.save_path.read_bytes() == whole
    assert "Decrypting" in ctx.statuses


@pytest.mark.parametrize("index", [None, "nonsense", "0-9", "5-4"])
def test_an_index_range_that_names_no_sidx_keeps_the_collapse(
    server: Any, files: dict[str, bytes], tmp_path: Path, index: str | None
) -> None:
    whole = collapsed(server, tmp_path, lambda: track_of(server, files["video"]))
    ctx = streamed(server, tmp_path, track_of(server, files["video"], index=index))
    assert ctx.save_path.read_bytes() == whole
    assert "Decrypting" in ctx.statuses


@pytest.mark.parametrize(
    "limit",
    ["small", "large-index", "large-subsegment", "large-moof", "few-groups", "one-worker", "speed", "mp4decrypt"]
    + ["no-merge"],
)
def test_a_track_that_gains_nothing_keeps_the_collapse_and_reads_no_index(
    server: Any, files: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    data = files["video"]
    whole = collapsed(server, tmp_path, lambda: track_of(server, data))
    ctx = make_ctx(tmp_path, "track.mp4")
    if limit == "small":
        monkeypatch.setattr(requests_module, "INDEX_GROUPS_MIN_SIZE", len(data) + 1)
    elif limit == "large-index":
        monkeypatch.setattr(dash_module, "SAMPLE_PROBE_LIMIT", index_of(data)[1] - 1)
    elif limit == "large-subsegment":
        monkeypatch.setattr(requests_module, "MERGE_MEMORY", 1000)
    elif limit == "large-moof":
        monkeypatch.setattr(dash_module, "FIRST_MOOF_LIMIT", 100)
    elif limit == "few-groups":
        ctx.max_workers = 4
    elif limit == "one-worker":
        ctx.max_workers = 1
    elif limit == "speed":
        requests_module.set_speed_limit(1 << 30)
    elif limit == "mp4decrypt":
        monkeypatch.setattr(config, "decryption", "mp4decrypt")
    else:
        monkeypatch.setattr(config, "merge_segments", False)
    DASH.download_track(track_of(server, data), ctx)
    assert "Decrypting" in ctx.statuses
    if limit != "mp4decrypt":
        assert ctx.save_path.read_bytes() == whole
    head = ("/media.mp4", f"bytes=0-{index_of(data)[1] - 1}")
    assert (head in server.requests) is (limit in ("large-subsegment", "large-moof", "few-groups"))


def test_a_clear_track_keeps_the_collapse(server: Any, files: dict[str, bytes], tmp_path: Path) -> None:
    clear = collapsed(server, tmp_path, lambda: track_of(server, files["video"]))
    track = track_of(server, clear)
    track.drm = None
    ctx = streamed(server, tmp_path, track)
    assert ctx.save_path.read_bytes() == clear
    assert not ctx.save_dir.exists() and ("/media.mp4", f"bytes=0-{index_of(clear)[1] - 1}") not in server.requests


def test_groups_need_the_whole_file_with_no_empty_subsegment_and_no_plugin(
    server: Any, files: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = files["video"]
    at, end, subsegments = index_of(data)
    url, last = f"{base(server)}media.mp4", len(data) - 1
    ctx = make_ctx(tmp_path, "track.mp4")

    def groups(first: int = at, drm: Any = None) -> Any:
        track = track_of(server, server.routes.get("/media.mp4", data))
        return DASH.index_groups(
            track, ctx, requests.Session(), drm or track.drm[0], data[:at], [(url, f"{first}-{last}")]
        )

    indexed = groups()
    assert indexed and indexed[0] == data[:end] and len(indexed[2]) == 3
    assert groups(subsegments[1][1]) is None, "the manifest lists only a part of the file"

    monkeypatch.setattr(requests_module, "RANGE_PARALLEL_PART_SIZE", 1)
    sizes = [last_byte - first + 1 for _, first, last_byte in subsegments]
    empty = bytearray(data)
    struct.pack_into(">I", empty, end - 12 * len(sizes), 0)
    struct.pack_into(">I", empty, end - 12 * (len(sizes) - 1), sizes[0] + sizes[1])
    server.routes["/media.mp4"] = bytes(empty)
    assert groups() is None, "an empty group has no byte range"

    server.routes["/media.mp4"] = data
    monkeypatch.setattr(dash_module, "can_use", lambda *args: True)
    assert groups() and groups(drm=CustomDRM.__new__(CustomDRM)) is None


@pytest.mark.parametrize("fault", ["cut", "whole-file", "refused"])
@pytest.mark.parametrize("source", ["licence", "vault"])
def test_ranges_that_fail_or_that_boltcutter_refuses_download_again_in_the_collapse(
    server: Any,
    files: dict[str, bytes],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    source: str,
    fault: str,
) -> None:
    """A vault key fails in the test on the first groups, before the batch."""
    data = files["video"]
    whole = collapsed(server, tmp_path, lambda: track_of(server, data))
    for name, value in (("RETRY_WAIT", 0), ("MIN_RESUME_PROGRESS", 1), ("MIN_REQUEST_CHUNK", 1024)):
        monkeypatch.setattr(requests_module, name, value)
    smallest = min(last - first + 1 for _, first, last in index_of(data)[2])
    monkeypatch.setattr(requests_module, "REQUEST_CHUNK_SIZE", smallest // 2)
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    track = track_of(server, data, key=KEY if source == "licence" else None)
    licence: Any = make_ctx(tmp_path, "").license_widevine
    if source == "vault":
        run = Run(monkeypatch, Vault(tmp_path / "v.db", {KID: KEY}), cdm=Cdm({KID: KEY}))
        licence = run.keys.licence_for(track, None, key_table())
    statuses: list[str] = []
    if fault == "cut":
        # the reads of the index and of the first moof end before the cut
        monkeypatch.setattr(dash_module, "FIRST_MOOF_LIMIT", smallest // 2)
        server.cut = smallest // 2
    elif fault == "refused":
        job = segment_pipeline.Engine.job
        monkeypatch.setattr(segment_pipeline.Engine, "job", lambda self, *a: {**job(self, *a), "init": "00" * 16})
    else:
        first = index_of(data)[1]
        moof = f"bytes={first}-{first + dash_module.FIRST_MOOF_LIMIT - 1}"
        server.whole_file = lambda value: not (value or "").startswith("bytes=0-") and value != moof
    with caplog.at_level(logging.DEBUG, logger="track"):
        track.download(
            requests.Session(),
            licence,
            max_workers=3,
            progress=lambda **kw: statuses.append(str(kw.get("downloaded"))),
            adaptive_workers=True,
        )
    assert track.path.read_bytes() == whole
    assert not DOWNLOAD_CANCELLED.is_set() and "[red]FAILED" not in statuses and "Decrypting" in statuses
    assert sum("again" in record.message for record in caplog.records) == 1
    assert track.data["dash"]["grouped"]


def answer(status: int) -> HTTPError:
    response = Response()
    response.status_code = status
    return HTTPError(f"{status}", response=response)


@pytest.mark.parametrize(
    ("error", "again", "cancelled", "raised"),
    [
        (OSError("the body ended early"), True, False, DownloadAgain),
        (answer(503), True, False, DownloadAgain),
        (answer(404), True, False, HTTPError),
        (OSError(errno.ENOSPC, "No space left on device"), True, False, OSError),
        (ValueError("a hook stopped the batch"), True, False, ValueError),
        (OSError("the body ended early"), True, True, OSError),
        (OSError("the body ended early"), False, False, OSError),
    ],
    ids=["cut", "503", "404", "disk", "hook", "cancelled", "no-other-way"],
)
def test_only_a_network_failure_of_a_batch_with_another_way_leaves_the_other_tracks_running(
    monkeypatch: pytest.MonkeyPatch, error: Exception, again: bool, cancelled: bool, raised: type[Exception]
) -> None:
    def run(*args: Any) -> Any:
        if cancelled:
            DOWNLOAD_CANCELLED.set()
        raise error
        yield

    monkeypatch.setattr(helper, "build_job", lambda *args: {"tuning": {}})
    monkeypatch.setattr(helper, "run", run)
    with pytest.raises(raised) as caught:
        list(helper.requests([], {}, 3, True, again=again))
    assert type(caught.value) is raised
    assert DOWNLOAD_CANCELLED.is_set() is (raised is not DownloadAgain)


@pytest.fixture
def jobs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The jobs that boltcutter got."""
    sent: list[dict[str, Any]] = []
    run = helper.run
    monkeypatch.setattr(helper, "run", lambda job, spec: sent.append(job) or run(job, spec))
    return sent


@pytest.mark.parametrize("adaptive", [True, False])
def test_groups_follow_the_adaptive_option_and_never_go_below_their_workers(
    server: Any, files: dict[str, bytes], tmp_path: Path, jobs: list[dict[str, Any]], adaptive: bool
) -> None:
    ctx = make_ctx(tmp_path, "track.mp4")
    ctx.adaptive_workers = adaptive
    DASH.download_track(track_of(server, files["video"]), ctx)
    assert [(len(job["segments"]), job["adaptive"], job["tuning"]["adaptive_min"]) for job in jobs] == [
        (3, adaptive, 3)
    ]


def test_a_batch_of_segments_may_adapt_below_its_workers(
    server: Any, files: dict[str, bytes], tmp_path: Path, jobs: list[dict[str, Any]]
) -> None:
    server.routes["/media.mp4"] = files["video"]
    url = f"{base(server)}media.mp4"
    list(requests_module.requests([url, url], tmp_path, "{i}.mp4", max_workers=3, adaptive=True))
    assert [job["tuning"]["adaptive_min"] for job in jobs] == [requests_module.ADAPTIVE_MIN]


def test_a_file_with_absolute_sample_offsets_downloads_once_in_the_collapse(
    server: Any, files: dict[str, bytes], tmp_path: Path
) -> None:
    """FFmpeg writes a base data offset in each tfhd by default, which boltcutter refuses in a merge."""
    src, out = tmp_path / "clear.mp4", tmp_path / "absolute.mp4"
    src.write_bytes(collapsed(server, tmp_path, lambda: track_of(server, files["video"])))
    subprocess.run(
        [str(binaries.FFMPEG), "-nostdin", "-v", "error", "-y", "-i", str(src), "-c", "copy"]
        + ["-encryption_scheme", "cenc-aes-ctr", "-encryption_key", KEY, "-encryption_kid", KID.hex]
        + ["-movflags", "frag_keyframe+empty_moov+global_sidx+skip_trailer", str(out)],
        check=True,
    )
    data = out.read_bytes()
    assert offsets_not_moof_relative(out)
    whole = collapsed(server, tmp_path, lambda: track_of(server, data))
    track = track_of(server, data)
    assert streamed(server, tmp_path, track).save_path.read_bytes() == whole != data
    assert ("/media.mp4", f"bytes=0-{index_of(data)[1] - 1}") in server.requests, "the index is usable"
    assert "grouped" not in track.data["dash"]


@pytest.mark.parametrize("part", [None, 1000], ids=["same-groups", "other-groups"])
def test_a_resumed_run_fetches_only_the_group_that_failed(
    server: Any, files: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, part: int | None
) -> None:
    monkeypatch.setattr(config, "continue_downloads", True)
    monkeypatch.setattr(requests_module, "MAX_ATTEMPTS", 1)
    data = files["video"]
    whole = collapsed(server, tmp_path, lambda: track_of(server, data))
    ctx = make_ctx(tmp_path, "track.mp4")
    last = f"-{len(data) - 1}"
    waiting = threading.Event()

    def refuse_the_last(byte_range: str | None) -> bool:
        """Fail the last group once the other groups are in the output."""
        if not (byte_range or "").endswith(last):
            return False
        held = index_of(data)[2][4][1]
        for _ in range(500):
            if ctx.save_path.exists() and ctx.save_path.stat().st_size >= held:
                break
            waiting.wait(0.01)
        return True

    server.refuse = refuse_the_last
    with pytest.raises(OSError):
        DASH.download_track(track_of(server, data), ctx)
    DOWNLOAD_CANCELLED.clear()
    server.refuse = lambda byte_range: False
    server.requests.clear()
    if part:
        monkeypatch.setattr(requests_module, "RANGE_PARALLEL_PART_SIZE", part)
    DASH.download_track(track_of(server, data), ctx)
    assert ctx.save_path.read_bytes() == whole
    assert len(media_ranges(server, data)) == (6 if part else 1)
    assert not ctx.save_dir.exists()


def test_what_a_collapse_left_behind_is_not_adopted(server: Any, files: dict[str, bytes], tmp_path: Path) -> None:
    data = files["video"]
    whole = collapsed(server, tmp_path, lambda: track_of(server, data))
    (tmp_path / "track.mp4").write_bytes(data[: len(data) // 2])
    (tmp_path / "track.mp4.!dev").write_bytes(data[: len(data) // 2])
    assert streamed(server, tmp_path, track_of(server, data)).save_path.read_bytes() == whole


@pytest.mark.parametrize("vault_key", [KEY, WRONG_KEY], ids=["right", "wrong"])
def test_a_vault_key_is_proved_on_the_first_group(
    server: Any, files: dict[str, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vault_key: str
) -> None:
    data = files["video"]
    whole = collapsed(server, tmp_path, lambda: track_of(server, data))
    run = Run(monkeypatch, Vault(tmp_path / "v.db", {KID: vault_key}), cdm=Cdm({KID: KEY}))
    track = track_of(server, data, key=None)
    ctx = make_ctx(tmp_path, "track.mp4")
    ctx.license_widevine = run.keys.licence_for(track, None, key_table())
    DASH.download_track(track, ctx)
    assert run.early and run.cdm.calls == ([KID] if vault_key == WRONG_KEY else [])
    assert ctx.save_path.read_bytes() == whole
    assert len(media_ranges(server, data)) == 3
