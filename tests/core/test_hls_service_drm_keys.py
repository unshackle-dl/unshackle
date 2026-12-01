"""A playlist whose key tags name key systems unshackle cannot license is licensed with another DRM of the track.

Such a playlist carries no Widevine, PlayReady or AES-128 tag. The service puts its own DRM on the track, or
``HLS.download_track`` builds one for the CDM, and the download then reads the playlist as one with no key tag.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import Mock
from uuid import UUID

import m3u8
import pytest
from pywidevine.pssh import PSSH

from unshackle.core.cdm.detect import cdm_type_stub
from unshackle.core.constants import DOWNLOAD_LICENCE_ONLY
from unshackle.core.drm import ClearKey, PlayReady
from unshackle.core.drm.cenc import drm_stub
from unshackle.core.manifests.hls import HLS
from unshackle.core.manifests.hls_keys import key_spans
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


def hls_video(tmp_path: Path, text: str) -> Video:
    playlist_file = tmp_path / "media.m3u8"
    playlist_file.write_text(text, encoding="utf-8")
    track = Video(
        url="https://example.test/media.m3u8",
        language="en",
        descriptor=Track.Descriptor.HLS,
        codec=Video.Codec.HEVC,
    )
    track.from_file = playlist_file
    track.downloader = lambda **kwargs: pytest.fail("a segment was requested")
    return track


def download(track: Video, cdm: Any, licence: Any = None, licence_only: bool = False) -> None:
    ctx = DownloadContext(
        save_path=Path(track.from_file).with_name("video.mp4"),
        save_dir=Path(track.from_file).with_name("video_segments"),
        progress=lambda **_: None,
        license_widevine=licence or (lambda drm, track_kid=None: pytest.fail("a licence was requested")),
        cdm=cdm,
    )
    if licence_only:
        DOWNLOAD_LICENCE_ONLY.set()
    try:
        HLS.download_track(track=track, ctx=ctx)
    finally:
        DOWNLOAD_LICENCE_ONLY.clear()


def init_kid_probe(monkeypatch: Any, kid: UUID | None) -> Mock:
    """The KID normally comes from the init segment; these tests are offline."""
    probe = Mock(return_value=kid)
    monkeypatch.setattr(HLS, "get_track_kid_from_init", probe)
    return probe


def test_key_tags_no_licence_route_can_use_are_dropped() -> None:
    manifest = m3u8.loads(playlist(SKD_KEY))

    assert HLS.drop_unsupported_keys(manifest)

    assert manifest.keys == []
    assert all(segment.keys == [] for segment in manifest.segments)
    assert HLS.single_init_no_rotation(manifest.segments, key_spans(manifest, manifest.segments), None, None)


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
    track = hls_video(tmp_path, playlist(SKD_KEY))
    track.drm = [drm_stub("playready", [KID.hex])]
    init_kid_probe(monkeypatch, KID)
    licensed: list[tuple[str, UUID | None]] = []

    download(
        track,
        None,
        lambda drm, track_kid=None: licensed.append((type(drm).__name__, track_kid)),
        licence_only=True,
    )

    assert licensed == [("PlayReady", KID)]


@pytest.mark.parametrize("method", ["SAMPLE-AES", "SAMPLE-AES-CTR"])
@pytest.mark.parametrize("system, drm_class", [("playready", "PlayReady"), ("widevine", "Widevine")])
def test_a_track_with_no_drm_licenses_through_the_cdm(
    tmp_path: Path, monkeypatch: Any, caplog: pytest.LogCaptureFixture, system: str, drm_class: str, method: str
) -> None:
    track = hls_video(tmp_path, playlist(SKD_KEY.replace("SAMPLE-AES", method)))
    probe = init_kid_probe(monkeypatch, KID)
    licensed: list[tuple[str, list[UUID], UUID | None]] = []

    with caplog.at_level("DEBUG", logger="HLS"):
        download(
            track,
            cdm_type_stub(system),
            lambda drm, track_kid=None: licensed.append((type(drm).__name__, drm.kids, track_kid)),
            licence_only=True,
        )

    assert licensed == [(drm_class, [KID], KID)]
    assert [type(drm).__name__ for drm in track.drm] == [drm_class]
    assert probe.call_count == 1
    lines = [record.getMessage() for record in caplog.records if KID.hex in record.getMessage()]
    assert len(lines) == 1 and track.id in lines[0] and drm_class in lines[0]


def two_inits(between: str, lead_key: str = "") -> str:
    """A playlist with a lead under ``ad.mp4``, then the segments of ``init.mp4`` with the FairPlay key tag."""
    return playlist(SKD_KEY).replace(
        '#EXT-X-MAP:URI="init.mp4",BYTERANGE="994@0"\n',
        f'#EXT-X-MAP:URI="ad.mp4"\n{lead_key}#EXTINF:6.0,\nad.m4s\n{between}#EXT-X-MAP:URI="init.mp4"\n',
    )


@pytest.mark.parametrize(
    "text, skip_lead",
    [
        pytest.param(two_inits("#EXT-X-DISCONTINUITY\n", f"{SKD_KEY}\n"), True, id="filtered-encrypted-lead"),
        pytest.param(two_inits("#EXT-X-DISCONTINUITY\n"), False, id="clear-lead"),
    ],
)
def test_the_key_id_comes_from_the_init_segment_of_the_encrypted_segments(
    tmp_path: Path, monkeypatch: Any, text: str, skip_lead: bool
) -> None:
    track = hls_video(tmp_path, text)
    if skip_lead:
        track.OnSegmentFilter = lambda segment: segment.uri.startswith("ad")
    licensed: list[UUID | None] = []
    init_kid_probe(monkeypatch, None).side_effect = lambda master, track, session, init_section=None, pssh=False: {
        "init.mp4": KID
    }.get(init_section.uri)

    download(
        track,
        cdm_type_stub("playready"),
        lambda drm, track_kid=None: licensed.append(track_kid),
        licence_only=True,
    )

    assert licensed == [KID]


def filter_first_segment(track: Video) -> None:
    track.OnSegmentFilter = lambda segment: segment.uri == "seg0.m4s"


@pytest.mark.parametrize(
    "cdm", [pytest.param(cdm_type_stub("playready"), id="bridge"), pytest.param(None, id="refused")]
)
def test_a_key_tag_on_a_skipped_segment_stays_in_force(tmp_path: Path, monkeypatch: Any, cdm: Any) -> None:
    """python-m3u8 puts a key tag on the next segment only, and ``--sample`` can skip that segment."""
    track = hls_video(tmp_path, playlist(SKD_KEY))
    filter_first_segment(track)
    init_kid_probe(monkeypatch, KID)
    licensed: list[UUID | None] = []

    def run() -> None:
        download(track, cdm, lambda drm, track_kid=None: licensed.append(track_kid), licence_only=True)

    if cdm:
        run()
        assert licensed == [KID]
    else:
        with pytest.raises(NotImplementedError, match="com.apple.streamingkeydelivery"):
            run()


TWO_KEYS = playlist(SKD_KEY).replace("seg0.m4s\n", f"seg0.m4s\n{SKD_KEY.replace('asset', 'other')}\n")


@pytest.mark.parametrize(
    "text, skip_first, pssh",
    [
        pytest.param(playlist(SKD_KEY), False, True, id="one-init-one-key"),
        pytest.param(two_inits("#EXT-X-DISCONTINUITY\n"), False, True, id="clear-lead"),
        pytest.param(two_inits("#EXT-X-DISCONTINUITY\n", f"{SKD_KEY}\n"), False, False, id="two-inits"),
        pytest.param(TWO_KEYS, False, False, id="two-keys"),
        pytest.param(TWO_KEYS, True, False, id="sample-of-the-second-key"),
    ],
)
def test_the_pssh_names_the_key_id_only_of_one_init_segment_with_one_key(
    tmp_path: Path, monkeypatch: Any, text: str, skip_first: bool, pssh: bool
) -> None:
    """With an all-zero tenc, a decrypter gives the one content key to every segment, so a second key is garbage."""
    track = hls_video(tmp_path, text)
    if skip_first:
        filter_first_segment(track)
    probe = init_kid_probe(monkeypatch, KID)

    download(track, cdm_type_stub("playready"), lambda drm, track_kid=None: None, licence_only=True)

    assert [call.kwargs["pssh"] for call in probe.call_args_list] == [pssh]


@pytest.mark.parametrize(
    "text, kid, cdm",
    [
        pytest.param(playlist(SKD_KEY), KID, None, id="no-cdm"),
        pytest.param(playlist(SKD_KEY), KID, object(), id="cdm-of-neither-system"),
        pytest.param(
            playlist(SKD_KEY).replace('#EXT-X-MAP:URI="init.mp4",BYTERANGE="994@0"\n', ""),
            KID,
            cdm_type_stub("playready"),
            id="no-init-segment",
        ),
        pytest.param(playlist(SKD_KEY), None, cdm_type_stub("playready"), id="no-key-id"),
        pytest.param(playlist(SKD_KEY), UUID(int=0), cdm_type_stub("playready"), id="all-zero-key-id"),
        pytest.param(
            playlist(SKD_KEY),
            UUID("00010203-0405-0607-0809-0a0b0c0d0e0f"),
            cdm_type_stub("playready"),
            id="placeholder-key-id",
        ),
        pytest.param(two_inits("", f"{SKD_KEY}\n"), KID, cdm_type_stub("playready"), id="init-changes-in-place"),
        pytest.param(
            playlist(SKD_KEY, '#EXT-X-KEY:METHOD=AES-256,URI="skd://keys.example/asset",KEYFORMAT="other"'),
            KID,
            cdm_type_stub("playready"),
            id="not-sample-encryption",
        ),
    ],
)
def test_a_track_with_no_drm_that_cannot_be_bridged_is_refused_before_the_download(
    tmp_path: Path, monkeypatch: Any, text: str, kid: UUID | None, cdm: Any
) -> None:
    track = hls_video(tmp_path, text)
    probe = init_kid_probe(monkeypatch, kid)

    with pytest.raises(NotImplementedError, match="com.apple.streamingkeydelivery"):
        download(track, cdm)

    assert not track.drm
    assert probe.called == (kid != KID)


def test_a_licence_with_no_content_key_stops_the_bridge_before_a_segment(tmp_path: Path, monkeypatch: Any) -> None:
    track = hls_video(tmp_path, playlist(SKD_KEY))
    init_kid_probe(monkeypatch, KID)

    with pytest.raises(PlayReady.Exceptions.CEKNotFound, match=KID.hex):
        download(track, cdm_type_stub("playready"), lambda drm, track_kid=None: None)


def test_a_track_whose_drm_cannot_stand_in_is_refused_before_the_download(tmp_path: Path, monkeypatch: Any) -> None:
    """The refusal comes before a segment is requested: a ClearKey would otherwise write the ciphertext as the output."""
    track = hls_video(tmp_path, playlist(SKD_KEY))
    track.drm = [ClearKey(key=bytes(16))]
    init_kid_probe(monkeypatch, KID)

    with pytest.raises(NotImplementedError, match="com.apple.streamingkeydelivery"):
        download(track, cdm_type_stub("playready"))
