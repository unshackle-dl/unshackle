"""What `HLS.download_track` hands on: the file that TRACK_DECRYPTED names, and the Range of each byte-ranged request."""

from __future__ import annotations

import dataclasses
from collections import Counter
from pathlib import Path

import pytest

from tests.core.test_rolling_merge_hls_ism import (
    CIPHER,
    aes128_track,
    base,
    hls_track,
    make_ctx,
    no_cancel,
    no_decrypt,
    no_ffprobe,
    plugin_track,
    server,
    widevine,
)
from tests.drm_plugins import EXAMPLE
from unshackle.core import plugins
from unshackle.core.config import config
from unshackle.core.events import events
from unshackle.core.manifests import HLS
from unshackle.core.tracks import Video

__all__ = ["no_cancel", "no_ffprobe", "server"]


@pytest.mark.parametrize("kind", ["aes-128", "segment-plugin", "track-plugin", "widevine"])
def test_track_decrypted_names_a_file_that_exists(server, tmp_path, monkeypatch, example_plugins, kind):
    monkeypatch.setattr(config, "merge_segments", False)
    if kind == "aes-128":
        track = aes128_track(server)
    elif kind.endswith("-plugin"):
        copy = dataclasses.replace(
            EXAMPLE, mode=kind.removesuffix("-plugin"), decrypt=lambda drm, src, dst: dst.write_bytes(src.read_bytes())
        )
        monkeypatch.setattr(plugins, "PLUGINS", {"example": copy})
        no_decrypt(monkeypatch)
        track = plugin_track(server, CIPHER)
    else:
        no_decrypt(monkeypatch)
        track = hls_track(server, False)
        track.drm = [widevine()]
    named: list[tuple[Path, bool]] = []

    def on_decrypted(track, drm, segment):
        named.append((segment, segment.exists()))

    ctx = make_ctx(tmp_path, "out.mp4")
    ctx.license_widevine = lambda *a, **kw: None
    events.subscribe(events.Types.TRACK_DECRYPTED, on_decrypted)
    try:
        HLS.download_track(track, ctx)
    finally:
        events.unsubscribe(events.Types.TRACK_DECRYPTED, on_decrypted)

    assert len(named) == 1
    assert named[0][1], f"{named[0][0].name} does not exist"


BYTE_RANGED = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-TARGETDURATION:4
#EXT-X-MAP:URI="all.mp4",BYTERANGE="100@0"
#EXT-X-BYTERANGE:150@100
#EXTINF:4.0,
all.mp4
#EXT-X-BYTERANGE:187
#EXTINF:4.0,
all.mp4
#EXT-X-DISCONTINUITY
#EXT-X-MAP:URI="all.mp4",BYTERANGE="100@1220"
#EXT-X-BYTERANGE:224
#EXTINF:4.0,
all.mp4
#EXT-X-MAP:URI="all.mp4",BYTERANGE="100"
#EXT-X-BYTERANGE:261@661
#EXTINF:4.0,
all.mp4
#EXT-X-BYTERANGE:298
#EXTINF:4.0,
all.mp4
#EXT-X-ENDLIST
"""


def test_byte_ranges_follow_the_previous_media_segment(server, tmp_path, monkeypatch):
    """RFC 8216 4.3.2.2: a range with no offset starts after the previous Media Segment, across a discontinuity.

    An EXT-X-MAP range is not a Media Segment, so it moves no segment offset; rfc8216bis 4.4.4.5 makes its offset
    required, and one with none starts at byte 0, as ffmpeg, hls.js and yt-dlp read it.
    """
    monkeypatch.setattr(config, "merge_segments", False)
    server.routes["/all.mp4"] = bytes(1320)
    server.routes["/v.m3u8"] = BYTE_RANGED.encode()
    track = Video(url=f"{base(server)}v.m3u8", language="en", codec=Video.Codec.AVC, descriptor=Video.Descriptor.HLS)

    HLS.download_track(track, make_ctx(tmp_path, "out.mp4"))

    segments = ["100-249", "250-436", "437-660", "661-921", "922-1219"]
    inits = ["0-99", "1220-1319", "0-99"]
    ranged = [r for r in server.ranges if r]
    assert Counter(ranged) == Counter(f"bytes={r}" for r in segments + inits)
