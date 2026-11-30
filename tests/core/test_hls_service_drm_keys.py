"""A service can license a playlist whose key tags name key systems unshackle cannot license itself.

Such a playlist carries no Widevine, PlayReady or AES-128 tag. The service puts its own DRM on the track, and
``HLS.download_track`` then reads the playlist as one with no key tag.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID

import m3u8
import pytest
from pywidevine.pssh import PSSH

from unshackle.core.cdm.detect import cdm_type_stub
from unshackle.core.constants import DOWNLOAD_LICENCE_ONLY
from unshackle.core.drm import ClearKey
from unshackle.core.drm.cenc import drm_stub
from unshackle.core.manifests.hls import HLS
from unshackle.core.tracks import Video
from unshackle.core.tracks.track import DownloadContext, Track

KID = UUID("33333333-3333-3333-3333-333333333333")
SKD_KEY = (
    '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://keys.example/asset",'
    'KEYFORMAT="com.apple.streamingkeydelivery",KEYFORMATVERSIONS="1"'
)
WIDEVINE_KEY = (
    '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="data:text/plain;base64,'
    f'{PSSH.new(key_ids=[KID], system_id=PSSH.SystemId.Widevine).dumps()}",'
    'KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",KEYFORMATVERSIONS="1"'
)


def playlist(*key_tags: str) -> str:
    return (
        "#EXTM3U\n#EXT-X-VERSION:6\n#EXT-X-TARGETDURATION:6\n"
        '#EXT-X-MAP:URI="init.mp4",BYTERANGE="994@0"\n'
        + "".join(f"{tag}\n" for tag in key_tags)
        + "#EXTINF:6.0,\nseg0.m4s\n#EXTINF:6.0,\nseg1.m4s\n#EXT-X-ENDLIST\n"
    )


def test_key_tags_no_licence_route_can_use_are_dropped() -> None:
    manifest = m3u8.loads(playlist(SKD_KEY))

    assert HLS.drop_unsupported_keys(manifest)

    assert manifest.keys == []
    assert all(segment.keys == [] for segment in manifest.segments)
    assert HLS.single_init_no_rotation(manifest.segments, None, None)


@pytest.mark.parametrize(
    "key_tag",
    [
        pytest.param(WIDEVINE_KEY, id="widevine"),
        pytest.param('#EXT-X-KEY:METHOD=AES-128,URI="key"', id="aes-128"),
        pytest.param("#EXT-X-KEY:METHOD=NONE", id="none"),
        pytest.param(
            '#EXT-X-KEY:METHOD=AES-256,URI="skd://keys.example/asset",KEYFORMAT="com.apple.streamingkeydelivery"',
            id="aes-256",
        ),
        pytest.param(
            '#EXT-X-KEY:METHOD=AES-256-GCM,URI="skd://keys.example/asset",KEYFORMAT="com.apple.streamingkeydelivery"',
            id="aes-256-gcm",
        ),
    ],
)
def test_a_key_tag_unshackle_can_read_keeps_every_tag(key_tag: str) -> None:
    manifest = m3u8.loads(playlist(SKD_KEY, key_tag))
    before = list(manifest.keys)
    segment_keys = [list(segment.keys) for segment in manifest.segments]

    assert not HLS.drop_unsupported_keys(manifest)

    assert manifest.keys == before
    assert [segment.keys for segment in manifest.segments] == segment_keys


def test_a_playlist_with_no_key_tag_is_left_alone() -> None:
    assert not HLS.drop_unsupported_keys(m3u8.loads(playlist()))


def test_the_drm_of_the_service_licenses_the_track(tmp_path: Path, monkeypatch: Any) -> None:
    playlist_file = tmp_path / "media.m3u8"
    playlist_file.write_text(playlist(SKD_KEY), encoding="utf-8")
    track = Video(
        url="https://example.test/media.m3u8",
        language="en",
        descriptor=Track.Descriptor.HLS,
        codec=Video.Codec.HEVC,
    )
    track.from_file = playlist_file
    drm = drm_stub("playready", [KID.hex])
    track.drm = [drm]
    # the KID normally comes from the init segment; this test is offline
    monkeypatch.setattr(HLS, "get_track_kid_from_init", staticmethod(lambda *args, **kwargs: KID))
    licensed: list[tuple[str, UUID | None]] = []
    ctx = DownloadContext(
        save_path=tmp_path / "video.mp4",
        save_dir=tmp_path / "video_segments",
        progress=lambda **_: None,
        license_widevine=lambda drm, track_kid=None: licensed.append((type(drm).__name__, track_kid)),
        cdm=None,
    )

    DOWNLOAD_LICENCE_ONLY.set()
    try:
        HLS.download_track(track=track, ctx=ctx)
    finally:
        DOWNLOAD_LICENCE_ONLY.clear()

    assert licensed == [("PlayReady", KID)]


def test_a_track_without_drm_still_refuses_the_key_tag(tmp_path: Path, monkeypatch: Any) -> None:
    playlist_file = tmp_path / "media.m3u8"
    playlist_file.write_text(playlist(SKD_KEY), encoding="utf-8")
    track = Video(
        url="https://example.test/media.m3u8",
        language="en",
        descriptor=Track.Descriptor.HLS,
        codec=Video.Codec.HEVC,
    )
    track.from_file = playlist_file
    monkeypatch.setattr(HLS, "get_track_kid_from_init", staticmethod(lambda *args, **kwargs: None))
    ctx = DownloadContext(
        save_path=tmp_path / "video.mp4",
        save_dir=tmp_path / "video_segments",
        progress=lambda **_: None,
        license_widevine=lambda drm, track_kid=None: None,
        cdm=None,
    )

    DOWNLOAD_LICENCE_ONLY.set()
    try:
        with pytest.raises(NotImplementedError, match="com.apple.streamingkeydelivery"):
            HLS.download_track(track=track, ctx=ctx)
    finally:
        DOWNLOAD_LICENCE_ONLY.clear()


@pytest.mark.parametrize(
    "drm",
    [
        pytest.param(None, id="no-drm"),
        pytest.param(ClearKey(key=bytes(16)), id="aes-128-session-key"),
    ],
)
def test_a_track_whose_drm_cannot_stand_in_is_refused_before_the_download(tmp_path: Path, drm: Any) -> None:
    """The refusal comes before a segment is requested: a ClearKey would otherwise write the ciphertext as the output."""
    playlist_file = tmp_path / "media.m3u8"
    playlist_file.write_text(playlist(SKD_KEY), encoding="utf-8")
    track = Video(
        url="https://example.test/media.m3u8",
        language="en",
        descriptor=Track.Descriptor.HLS,
        codec=Video.Codec.HEVC,
    )
    track.from_file = playlist_file
    track.drm = [drm] if drm else None
    track.downloader = lambda **kwargs: pytest.fail("a segment was requested")
    ctx = DownloadContext(
        save_path=tmp_path / "video.mp4",
        save_dir=tmp_path / "video_segments",
        progress=lambda **_: None,
        license_widevine=lambda drm, track_kid=None: pytest.fail("a licence was requested"),
        cdm=cdm_type_stub("playready"),
    )

    with pytest.raises(NotImplementedError, match="com.apple.streamingkeydelivery"):
        HLS.download_track(track=track, ctx=ctx)
