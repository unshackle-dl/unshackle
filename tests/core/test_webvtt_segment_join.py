"""The join of WebVTT segments: each segment that starts with a WEBVTT header starts a new block in the output."""

from __future__ import annotations

import importlib
from functools import partial
from http.server import ThreadingHTTPServer
from itertools import pairwise
from pathlib import Path

import pytest
import requests

from tests.core.test_hls_webvtt_discontinuity import MASTER
from tests.core.test_rolling_merge_hls_ism import base, no_cancel, server
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.manifests import DASH, HLS, ISM
from unshackle.core.tracks import Subtitle

__all__ = ["no_cancel", "server"]

CUES = [f"00:00:0{i}.000 --> 00:00:0{i + 1}.000\n{text}" for i, text in ((1, "a"), (5, "b"), (8, "c"))]
SEGMENTS = [f"WEBVTT\n\n{cue}" for cue in CUES]
FINAL = "WEBVTT\n\n" + "\n\n".join(CUES) + "\n"


def dash_track(url: str, count: int) -> Subtitle:
    segments = "".join(f'<SegmentURL media="{i}.vtt"/>' for i in range(count))
    manifest = f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT12S">
  <BaseURL>{url}</BaseURL>
  <Period><AdaptationSet contentType="text" mimeType="text/vtt" lang="en">
    <Representation id="s0" bandwidth="1000"><SegmentList duration="4">{segments}</SegmentList></Representation>
  </AdaptationSet></Period>
</MPD>"""
    return DASH.from_text(manifest, f"{url}manifest.mpd").to_tracks(language="en").subtitles[0]


def hls_track(server: ThreadingHTTPServer, entries: list[str]) -> Subtitle:
    body = "\n".join(entries)
    playlist = f"#EXTM3U\n#EXT-X-VERSION:6\n#EXT-X-TARGETDURATION:4\n{body}\n#EXT-X-ENDLIST\n"
    server.routes["/subs.m3u8"] = playlist.encode()  # type: ignore[attr-defined]
    return HLS.from_text(MASTER, f"{base(server)}master.m3u8").to_tracks(language="en").subtitles[0]


def ism_track(url: str, count: int) -> Subtitle:
    manifest = f"""<?xml version="1.0"?>
<SmoothStreamingMedia MajorVersion="2" MinorVersion="0" Duration="{count}" TimeScale="1">
  <StreamIndex Type="text" Name="text" Language="en" Url="{{start_time}}.vtt">
    <QualityLevel Index="0" Bitrate="1000" FourCC="VTT"/>
    <c t="0" d="1" r="{count}"/>
  </StreamIndex>
</SmoothStreamingMedia>"""
    return ISM.from_text(manifest, f"{url}manifest").to_tracks().subtitles[0]


def make_track(server: ThreadingHTTPServer, kind: str, segments: list[str]) -> Subtitle:
    """A subtitle track of `kind` whose segments the server sends; hls-discontinuity starts a block at the last one."""
    for i, segment in enumerate(segments):
        server.routes[f"/{i}.vtt"] = segment.encode()  # type: ignore[attr-defined]
    if kind == "dash":
        return dash_track(base(server), len(segments))
    if kind == "ism":
        return ism_track(base(server), len(segments))
    entries = [f"#EXTINF:4.0,\n{i}.vtt" for i in range(len(segments))]
    if kind == "hls-discontinuity":
        entries.insert(-1, "#EXT-X-DISCONTINUITY")
    return hls_track(server, entries)


def downloaded(track: Subtitle) -> str:
    track.download(requests.Session(), partial(lambda **kw: None), max_workers=1, progress=partial(lambda **kw: None))
    assert track.path
    return track.path.read_text("utf8")


@pytest.fixture(autouse=True)
def temp_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    monkeypatch.setattr(config, "subtitle", {})


@pytest.mark.parametrize("kind", ["dash", "hls", "hls-discontinuity"])
def test_no_segment_header_reaches_the_cue_text(server, kind):
    assert downloaded(make_track(server, kind, SEGMENTS)) == FINAL


def test_a_header_after_a_byte_order_mark_and_with_crlf_starts_a_new_block(server):
    segments = ["\ufeff" + segment.replace("\n", "\r\n") for segment in SEGMENTS]
    assert downloaded(make_track(server, "dash", segments)) == FINAL


def test_one_segment_stays_as_it_is(server):
    assert downloaded(make_track(server, "dash", SEGMENTS[:1])) == SEGMENTS[0]


def test_an_ism_text_track_keeps_each_header_in_its_own_block(server):
    assert downloaded(make_track(server, "ism", SEGMENTS)) == "\n\n".join(SEGMENTS)


def test_one_file_in_byte_ranges_joins_without_a_change(server):
    """A range can end in the middle of a cue, so only a range that starts with a header starts a new document."""
    server.routes["/one.vtt"] = FINAL.encode()
    entries = [
        f"#EXTINF:4.0,\n#EXT-X-BYTERANGE:{end - start}@{start}\none.vtt"
        for start, end in pairwise([0, 20, FINAL.index("b"), len(FINAL)])
    ]
    assert downloaded(hls_track(server, entries)) == FINAL


@pytest.mark.parametrize("kind", ["dash", "hls"])
def test_a_resumed_download_separates_the_segments_too(server, monkeypatch, kind):
    monkeypatch.setattr(config, "continue_downloads", True)
    monkeypatch.setattr(importlib.import_module("unshackle.core.downloaders.requests"), "MAX_ATTEMPTS", 1)
    track = make_track(server, kind, SEGMENTS)
    last = server.routes.pop("/2.vtt")
    with pytest.raises(requests.HTTPError):
        downloaded(track)
    DOWNLOAD_CANCELLED.clear()
    server.routes["/2.vtt"] = last
    del server.routes["/0.vtt"]

    assert downloaded(track) == FINAL
