"""A failed track stops the other tracks of its title, wherever it fails.

The pool downloads two real tracks from a loopback server. The sibling is in the middle of its segments when the other
track fails, and the server counts the segments that it asks for after that.
"""

from __future__ import annotations

import importlib
import threading
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
import requests

from tests.core.test_kid_windows import box
from unshackle.commands.dl import download_tracks_in_passes
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED, AnyTrack
from unshackle.core.manifests import DASH
from unshackle.core.tracks import Subtitle, Video
from unshackle.core.tracks.track import NotMP4

requests_downloader = importlib.import_module("unshackle.core.downloaders.requests")

WAIT = 10.0
WORKERS = 2
SEGMENTS = 8

INIT = box(b"ftyp", b"isom" + bytes(4)) + box(b"moov", box(b"free", bytes(8)))
MEDIA = box(b"free", bytes(64)) + box(b"mdat", bytes(2000))
WHOLE = f"bytes=0-{requests_downloader.RANGE_PARALLEL_MIN_SIZE - 1}"
"""The Range of the one-pass download of a file; the reads of its init segment ask for less."""


class Handler(BaseHTTPRequestHandler):
    server: Server

    def do_GET(self) -> None:
        wanted = self.headers.get("Range")
        status, body = 200, MEDIA
        if self.path.startswith("/gone") or (self.path == "/media.mp4" and wanted in (WHOLE, None)):
            status, body = 404, b""
        elif self.path == "/media.mp4":
            first, last = map(int, wanted.removeprefix("bytes=").split("-"))
            status, body = 206, (INIT + MEDIA)[first : last + 1]
        elif self.path.endswith("init.mp4"):
            body = INIT
        elif self.path.startswith("/html"):
            body = b"<html>error</html>"
        elif self.path.startswith("/sibling"):
            self.server.hold(self.path)
        self.send_response(status)
        if status == 206:
            self.send_header("Content-Range", f"bytes {first}-{first + len(body) - 1}/{len(INIT + MEDIA)}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


class Server(ThreadingHTTPServer):
    """Holds each segment of the sibling until the other track failed, and each later one until the sibling ended.

    The two short waits run out only in a pool that does not cancel, so that its sibling downloads to its end.
    """

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.busy, self.failed, self.ended = threading.Event(), threading.Event(), threading.Event()
        self.late: set[str] = set()
        self.url = f"http://127.0.0.1:{self.server_address[1]}/"

    def hold(self, path: str) -> None:
        if self.failed.is_set():
            self.late.add(path)
            self.ended.wait(1)
            return
        self.busy.set()
        self.failed.wait(WAIT)
        DOWNLOAD_CANCELLED.wait(0.5)

    def handle_error(self, *args: Any) -> None:
        pass


@pytest.fixture
def server() -> Any:
    srv = Server()
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


def dash_track(server: Server, name: str, segments: str) -> Video:
    mpd = f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"><BaseURL>{server.url}</BaseURL><Period>
<AdaptationSet contentType="video" mimeType="video/mp4" lang="en">
<Representation id="{name}" codecs="avc1.640028" bandwidth="1000000" width="320" height="180">{segments}</Representation>
</AdaptationSet></Period></MPD>"""
    return DASH.from_text(mpd, url=f"{server.url}{name}.mpd").to_tracks(language="en").videos[0]


def segmented(server: Server, name: str, count: int = 3) -> Video:
    urls = "".join(f'<SegmentURL media="{name}/{i}.mp4"/>' for i in range(count))
    init = f'<Initialization sourceURL="{name}/init.mp4"/>'
    return dash_track(server, name, f'<SegmentList timescale="1" duration="2">{init}{urls}</SegmentList>')


def one_file(server: Server) -> Video:
    init = f'<SegmentBase><Initialization range="0-{len(INIT) - 1}"/></SegmentBase>'
    return dash_track(server, "one", f"<BaseURL>media.mp4</BaseURL>{init}")


class LateFailure(Video):
    """A track of a service whose own step after the download fails."""

    def download(self, *args: Any, **kwargs: Any) -> None:
        super().download(*args, **kwargs)
        assert self.path
        raise ValueError("the step after the download failed")


def subclassed(server: Server) -> Video:
    track = segmented(server, "good")
    track.__class__ = LateFailure
    return track


def subtitle_file(server: Server) -> Subtitle:
    return Subtitle(url=f"{server.url}gone/s.vtt", language="en", codec=Subtitle.Codec.WebVTT)


@pytest.mark.parametrize(
    ("make", "error"),
    [
        pytest.param(partial(segmented, name="html"), NotMP4, id="after-the-merge"),
        pytest.param(one_file, requests.HTTPError, id="one-file-dash"),
        pytest.param(subclassed, ValueError, id="track-subclass"),
        pytest.param(subtitle_file, requests.HTTPError, id="url-track"),
    ],
)
def test_a_failed_track_stops_a_sibling_that_still_downloads(
    server: Server, tmp_path: Any, monkeypatch: pytest.MonkeyPatch, make: Any, error: type[Exception]
) -> None:
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    monkeypatch.setattr(requests_downloader, "MAX_ATTEMPTS", 1)
    failing, sibling = make(server), segmented(server, "sibling", SEGMENTS)

    def run_one(track: AnyTrack, _index: int) -> None:
        if track is failing:
            assert server.busy.wait(WAIT)
        try:
            track.download(
                requests.Session(),
                partial(lambda *args, **kwargs: None),
                max_workers=WORKERS,
                progress=partial(lambda **kwargs: None),
            )
        finally:
            (server.failed if track is failing else server.ended).set()

    with pytest.raises(error):
        download_tracks_in_passes(
            [failing, sibling], 2, run_one, skip_subtitle_errors=False, on_subtitle_skipped=lambda track: None
        )

    assert not sibling.path and len(server.late) <= WORKERS
    assert not DOWNLOAD_CANCELLED.is_set()
