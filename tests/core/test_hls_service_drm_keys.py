"""A playlist whose key tags name key systems unshackle cannot license is licensed with another DRM of the track.

Such a playlist carries no Widevine, PlayReady or AES-128 tag. The service puts its own DRM on the track, or
``HLS.download_track`` builds one for the CDM, and the download then reads the playlist as one with no key tag.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import m3u8
import pytest
from pywidevine.pssh import PSSH
from requests import Session

from tests.core.key_resolver import key_table, resolver
from tests.core.test_cenc import widevine_box
from tests.core.test_kid_windows import box, encv, movie, sinf
from tests.core.test_playready_multi_header import KEY_A, KEY_B, FakeCdm
from unshackle.core.api.server_keys import require_track_pssh
from unshackle.core.cdm.detect import cdm_type_stub
from unshackle.core.constants import DOWNLOAD_LICENCE_ONLY
from unshackle.core.drm import ClearKey, PlayReady, Widevine, cenc
from unshackle.core.drm.cenc import drm_stub
from unshackle.core.drm.key_resolution import ContentKeyResolver
from unshackle.core.manifests.hls import HLS
from unshackle.core.manifests.hls_keys import key_spans
from unshackle.core.tracks import Video
from unshackle.core.tracks.track import DownloadContext, Track

KID = UUID("33333333-3333-3333-3333-333333333333")
SKD_KEY = (
    '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://keys.example/asset",'
    'KEYFORMAT="com.apple.streamingkeydelivery",KEYFORMATVERSIONS="1"'
)
NONE_KEY = "#EXT-X-KEY:METHOD=NONE"
WIDEVINE_KEY = (
    '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="data:text/plain;base64,'
    f'{PSSH.new(key_ids=[KID], system_id=PSSH.SystemId.Widevine).dumps()}",'
    'KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",KEYFORMATVERSIONS="1"'
)


@pytest.fixture(autouse=True)
def no_ffprobe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cenc, "ffprobe", lambda data: {})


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


def download(
    track: Video,
    cdm: Any,
    licence: Any = None,
    licence_only: bool = False,
    session: Any = None,
    fairplay_bridge: bool = True,
) -> None:
    ctx = DownloadContext(
        save_path=Path(track.from_file).with_name("video.mp4"),
        save_dir=Path(track.from_file).with_name("video_segments"),
        progress=lambda **_: None,
        license_widevine=licence or (lambda drm, track_kid=None: pytest.fail("a licence was requested")),
        cdm=cdm,
        session=session,
        fairplay_bridge=fairplay_bridge,
    )
    if licence_only:
        DOWNLOAD_LICENCE_ONLY.set()
    try:
        HLS.download_track(track=track, ctx=ctx)
    finally:
        DOWNLOAD_LICENCE_ONLY.clear()


def test_key_tags_no_licence_route_can_use_are_dropped() -> None:
    manifest = m3u8.loads(playlist(SKD_KEY))

    assert HLS.drop_unsupported_keys(manifest)

    assert manifest.keys == []
    assert all(segment.keys == [] for segment in manifest.segments)
    assert all(not span.keys for span in key_spans(manifest, manifest.segments))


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


IDENTITY_KEY = '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="https://keys.example/key"'


@pytest.mark.parametrize(
    "text, unsupported",
    [
        pytest.param(playlist(IDENTITY_KEY), False, id="no-keyformat"),
        pytest.param(playlist(f'{IDENTITY_KEY},KEYFORMAT="identity"'), False, id="identity"),
        pytest.param(playlist(SKD_KEY), True, id="fairplay"),
        pytest.param(playlist(IDENTITY_KEY, SKD_KEY), True, id="identity-beside-fairplay"),
        pytest.param(playlist(SKD_KEY).replace("seg0.m4s\n", f"seg0.m4s\n{IDENTITY_KEY}\n"), True, id="identity-later"),
        pytest.param(
            playlist(SKD_KEY).replace("seg0.m4s\n", f"seg0.m4s\n{NONE_KEY}\n{IDENTITY_KEY}\n"),
            False,
            id="identity-after-a-clear-tag",
        ),
        pytest.param(
            playlist(IDENTITY_KEY).replace("seg0.m4s\n", f"seg0.m4s\n{SKD_KEY}\n"), False, id="fairplay-later"
        ),
    ],
)
def test_only_a_key_tag_of_a_drm_system_is_unsupported(text: str, unsupported: bool) -> None:
    """An identity key file is the content key itself: no DRM system serves it."""
    assert HLS.only_unsupported_keys(m3u8.loads(text)) is unsupported


def test_the_server_builds_no_stub_for_an_identity_sample_aes_track(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr("unshackle.core.tracks.track.utf8_text", lambda response: playlist(IDENTITY_KEY))
    track = hls_video(tmp_path, playlist(IDENTITY_KEY))
    session = InitServer(init=encrypted_init(KID))

    assert not track.load_drm_from_playlist(session, bridge=True)
    assert not track.drm
    assert "init.mp4" not in session.requests


def test_a_playlist_with_no_key_tag_is_left_alone() -> None:
    assert not HLS.drop_unsupported_keys(m3u8.loads(playlist()))


def test_the_drm_of_the_service_licenses_the_track(tmp_path: Path) -> None:
    track = hls_video(tmp_path, playlist(SKD_KEY))
    track.drm = [drm_stub("playready", [KID.hex])]
    licensed: list[tuple[str, UUID | None]] = []

    download(
        track,
        None,
        lambda drm, track_kid=None: licensed.append((type(drm).__name__, track_kid)),
        licence_only=True,
        session=InitServer(init=encrypted_init(KID)),
    )

    assert licensed == [("PlayReady", KID)]


@pytest.mark.parametrize("method", ["SAMPLE-AES", "SAMPLE-AES-CTR"])
@pytest.mark.parametrize("system, drm_class", [("playready", "PlayReady"), ("widevine", "Widevine")])
def test_a_track_with_no_drm_licenses_through_the_cdm(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, system: str, drm_class: str, method: str
) -> None:
    track = hls_video(tmp_path, playlist(SKD_KEY.replace("SAMPLE-AES", method)))
    session = InitServer(init=encrypted_init(KID))
    licensed: list[tuple[str, list[UUID], UUID | None]] = []

    with caplog.at_level("DEBUG", logger="HLS"):
        download(
            track,
            cdm_type_stub(system),
            lambda drm, track_kid=None: licensed.append((type(drm).__name__, drm.kids, track_kid)),
            licence_only=True,
            session=session,
        )

    assert licensed == [(drm_class, [KID], KID)]
    assert [type(drm).__name__ for drm in track.drm] == [drm_class]
    assert session.requests == ["init.mp4"]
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
    tmp_path: Path, text: str, skip_lead: bool
) -> None:
    track = hls_video(tmp_path, text)
    if skip_lead:
        track.OnSegmentFilter = lambda segment: segment.uri.startswith("ad")
    licensed: list[UUID | None] = []
    session = InitServer(ad=encrypted_init(OTHER_KID), init=encrypted_init(KID))

    download(
        track,
        cdm_type_stub("playready"),
        lambda drm, track_kid=None: licensed.append(track_kid),
        licence_only=True,
        session=session,
    )

    assert licensed == [KID]
    assert session.requests == ["init.mp4"]


def filter_first_segment(track: Video) -> None:
    track.OnSegmentFilter = lambda segment: segment.uri == "seg0.m4s"


@pytest.mark.parametrize(
    "cdm", [pytest.param(cdm_type_stub("playready"), id="bridge"), pytest.param(None, id="refused")]
)
def test_a_key_tag_on_a_skipped_segment_stays_in_force(tmp_path: Path, cdm: Any) -> None:
    """python-m3u8 puts a key tag on the next segment only, and ``--sample`` can skip that segment."""
    track = hls_video(tmp_path, playlist(SKD_KEY))
    filter_first_segment(track)
    licensed: list[UUID | None] = []

    def run() -> None:
        download(
            track,
            cdm,
            lambda drm, track_kid=None: licensed.append(track_kid),
            licence_only=True,
            session=InitServer(init=encrypted_init(KID)),
        )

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
        pytest.param(TWO_KEYS, False, False, id="two-keys"),
        pytest.param(TWO_KEYS, True, False, id="sample-of-the-second-key"),
    ],
)
def test_one_keyed_init_segment_reads_its_pssh_only_in_a_one_key_playlist(
    tmp_path: Path, text: str, skip_first: bool, pssh: bool
) -> None:
    """With an all-zero tenc, a decrypter gives the one content key to every segment, so a second key is garbage."""
    track = hls_video(tmp_path, text)
    if skip_first:
        filter_first_segment(track)
    licensed: list[UUID | None] = []
    session = InitServer()

    if pssh:
        download(
            track, cdm_type_stub("playready"), lambda drm, track_kid=None: licensed.append(track_kid), True, session
        )
    else:
        with pytest.raises(NotImplementedError, match="com.apple.streamingkeydelivery"):
            download(track, cdm_type_stub("playready"), session=session)

    assert licensed == ([KID] if pssh else [])
    assert session.requests == ["init.mp4"]


OTHER_KID = UUID("44444444-4444-4444-4444-444444444444")
ZERO_KID = UUID(int=0)
CLEAR_INIT = movie(box(b"avc1", bytes(78)))


def encrypted_init(tenc: UUID, *pssh: UUID, piff: bool = False) -> bytes:
    """An init segment with one Widevine pssh box for each KID of ``pssh``."""
    return movie(encv(tenc, piff), others=b"".join(widevine_box(kid) for kid in pssh))


ZERO_INIT = encrypted_init(ZERO_KID, KID)


def stitched(*inits: str, keyed_from: int = 1, clear_from: int | None = None) -> str:
    """A playlist with one discontinuity block for each init segment, where block ``keyed_from`` holds the key tag.

    Block ``clear_from`` holds a METHOD=NONE tag.
    """
    blocks = [f'#EXT-X-MAP:URI="{name}"\n#EXTINF:6.0,\n{i}.m4s\n' for i, name in enumerate(inits)]
    blocks[keyed_from] = f"{SKD_KEY}\n{blocks[keyed_from]}"
    if clear_from is not None:
        blocks[clear_from] = f"{NONE_KEY}\n{blocks[clear_from]}"
    body = "#EXT-X-DISCONTINUITY\n".join(blocks)
    return f"#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:6\n{body}#EXT-X-ENDLIST\n"


def read_init(manifest: m3u8.M3U8, session: Session) -> Any:
    return HLS.init_reader(manifest, session)


class InitServer(Session):
    """A session that serves a clear lead and a main init with an all-zero tenc by name, and the given ``files``.

    A name with no bytes gives HTTP 404 with a clear init.
    """

    def __init__(self, **files: bytes | None) -> None:
        super().__init__()
        self.files = {f"{name}.mp4": data for name, data in {"lead": CLEAR_INIT, "init": ZERO_INIT, **files}.items()}
        self.requests: list[str] = []

    def get(self, url: str, **_: Any) -> SimpleNamespace:  # type: ignore[override]
        name = url.rsplit("/", 1)[-1]
        self.requests.append(name)
        data = self.files.get(name)
        if data is None:
            return SimpleNamespace(ok=False, status_code=404, content=CLEAR_INIT)
        return SimpleNamespace(ok=True, status_code=200, content=data)


STITCHED_ZERO = [
    pytest.param(stitched("lead.mp4", "init.mp4", "lead.mp4"), {}, ["init.mp4", "lead.mp4"], id="clear-lead-and-tail"),
    pytest.param(
        stitched("lead.mp4", "init.mp4", "lead.mp4", keyed_from=0),
        {},
        ["lead.mp4", "init.mp4"],
        id="tag-on-the-clear-lead",
    ),
    pytest.param(
        stitched("lead.mp4", "init.mp4", "again.mp4", "init.mp4", "again.mp4"),
        {"again": encrypted_init(ZERO_KID, KID, KID)},
        ["init.mp4", "again.mp4"],
        id="two-encrypted-inits-of-one-kid",
    ),
    pytest.param(
        stitched("lead.mp4", "init.mp4", "real.mp4"),
        {"real": encrypted_init(KID)},
        ["init.mp4", "real.mp4"],
        id="a-later-real-tenc-of-the-kid",
    ),
    pytest.param(
        stitched("lead.mp4", "real.mp4", "lead.mp4", keyed_from=0),
        {"real": encrypted_init(KID)},
        ["lead.mp4", "real.mp4"],
        id="tag-on-the-clear-lead-of-a-real-tenc",
    ),
    pytest.param(stitched("lead.mp4", "init.mp4", "lead.mp4", clear_from=2), {}, ["init.mp4"], id="method-none-tail"),
]


@pytest.mark.parametrize(
    "text, bridged",
    [
        pytest.param(stitched("lead.mp4", "init.mp4", "lead.mp4", clear_from=2), True, id="tail-with-its-own-init"),
        pytest.param(
            stitched("lead.mp4", "init.mp4", "init.mp4", clear_from=2), False, id="tail-under-the-encrypted-init"
        ),
        pytest.param(playlist(NONE_KEY), False, id="no-key"),
        pytest.param(playlist(SKD_KEY, NONE_KEY), False, id="one-span-of-both"),
    ],
)
def test_a_method_none_tag_counts_only_when_no_encrypted_segment_shares_its_init(text: str, bridged: bool) -> None:
    """A decrypter that reads the encrypted init segment treats clear samples as encrypted and writes wrong frames."""
    manifest = m3u8.loads(text)

    assert HLS.drop_unsupported_keys(manifest) == bridged

    assert (manifest.keys == [] and all(segment.keys == [] for segment in manifest.segments)) == bridged


def test_the_drm_of_the_service_licenses_a_track_with_a_method_none_tail(tmp_path: Path) -> None:
    track = hls_video(tmp_path, stitched("lead.mp4", "init.mp4", "lead.mp4", clear_from=2))
    track.drm = [drm_stub("playready", [KID.hex])]
    licensed: list[UUID | None] = []

    download(track, None, lambda drm, track_kid=None: licensed.append(track_kid), True, InitServer())

    assert licensed == [KID]


def test_the_key_id_of_two_keys_comes_from_the_init_after_a_method_none_lead(tmp_path: Path) -> None:
    text = stitched("lead.mp4", "real.mp4", "real.mp4", clear_from=0)
    text = text.replace("#EXTINF:6.0,\n2.m4s", f"{SKD_KEY.replace('asset', 'other')}\n#EXTINF:6.0,\n2.m4s")
    manifest = m3u8.loads(text, "https://example.test/media.m3u8")
    session = InitServer(real=encrypted_init(KID))

    assert HLS.get_bridge_kids(manifest, manifest.segments, hls_video(tmp_path, ""), read_init(manifest, session)) == [
        KID
    ]
    assert session.requests == ["real.mp4"]


def test_a_method_none_tail_under_the_encrypted_init_is_refused(tmp_path: Path) -> None:
    with pytest.raises(NotImplementedError, match="com.apple.streamingkeydelivery"):
        download(
            hls_video(tmp_path, stitched("lead.mp4", "init.mp4", "init.mp4", clear_from=2)),
            cdm_type_stub("playready"),
            session=InitServer(),
        )


@pytest.mark.parametrize("text, files, requests", STITCHED_ZERO)
def test_a_stitched_one_key_playlist_takes_the_key_id_that_every_encrypted_init_names(
    tmp_path: Path, text: str, files: dict[str, bytes], requests: list[str]
) -> None:
    """The tail is a keyed span with an init segment of its own, because a key tag governs until the next one."""
    session = InitServer(**files)
    licensed: list[UUID | None] = []

    download(
        hls_video(tmp_path, text),
        cdm_type_stub("playready"),
        lambda drm, track_kid=None: licensed.append(track_kid),
        licence_only=True,
        session=session,
    )

    assert licensed == [KID]
    assert session.requests == requests


@pytest.mark.parametrize(
    "tail",
    [
        pytest.param(encrypted_init(ZERO_KID, OTHER_KID), id="other-pssh-kid"),
        pytest.param(encrypted_init(OTHER_KID, KID), id="other-tenc-kid"),
        pytest.param(encrypted_init(ZERO_KID), id="no-pssh"),
        pytest.param(encrypted_init(ZERO_KID, KID, OTHER_KID), id="two-kids-in-the-pssh"),
        pytest.param(encrypted_init(ZERO_KID, piff=True), id="piff-tenc"),
        pytest.param(None, id="failed-request"),
        pytest.param(b"", id="empty-body"),
        pytest.param(b"<html>moov</html>", id="no-init-segment"),
        pytest.param(CLEAR_INIT[:-1], id="cut-init-segment"),
        pytest.param(box(b"moov"), id="no-sample-table"),
        pytest.param(movie(box(b"avc1", bytes(78), sinf(ZERO_KID))), id="tenc-in-a-clear-entry"),
        pytest.param(movie(box(b"avc1", bytes(78), sinf(ZERO_KID, piff=True))), id="piff-tenc-in-a-clear-entry"),
        pytest.param(movie(box(b"encv", bytes(78))), id="encrypted-entry-with-no-tenc"),
    ],
)
def test_a_stitched_one_key_playlist_is_refused_when_an_init_can_hold_another_key_id(
    tmp_path: Path, tail: bytes | None
) -> None:
    session = InitServer(tail=tail)
    track = hls_video(tmp_path, stitched("lead.mp4", "init.mp4", "lead.mp4", "tail.mp4"))

    with pytest.raises(NotImplementedError, match="com.apple.streamingkeydelivery"):
        download(track, cdm_type_stub("playready"), session=session)

    assert session.requests[-1] == "tail.mp4"


def test_a_first_encrypted_init_with_no_key_id_stops_the_reads(tmp_path: Path) -> None:
    manifest = m3u8.loads(stitched("lead.mp4", "init.mp4", "tail.mp4"), "https://example.test/media.m3u8")
    session = InitServer(init=encrypted_init(ZERO_KID), tail=ZERO_INIT)

    assert HLS.get_bridge_kids(manifest, manifest.segments, hls_video(tmp_path, ""), read_init(manifest, session)) == []
    assert session.requests == ["init.mp4"]


def test_an_all_zero_key_id_from_ffprobe_reads_the_pssh(tmp_path: Path, monkeypatch: Any) -> None:
    zero = {"streams": [{"tags": {"enc_key_id": "AAAAAAAAAAAAAAAAAAAAAA=="}}]}
    monkeypatch.setattr(cenc, "ffprobe", lambda data: zero)
    manifest = m3u8.loads(stitched("lead.mp4", "init.mp4", "lead.mp4"), "https://example.test/media.m3u8")
    session = InitServer()

    assert HLS.get_bridge_kids(manifest, manifest.segments, hls_video(tmp_path, ""), read_init(manifest, session)) == [
        KID
    ]


def test_a_stitched_playlist_with_two_keys_is_refused(tmp_path: Path) -> None:
    text = stitched("lead.mp4", "init.mp4", "lead.mp4")
    text = text.replace("#EXTINF:6.0,\n2.m4s", f"{SKD_KEY.replace('asset', 'other')}\n#EXTINF:6.0,\n2.m4s")

    with pytest.raises(NotImplementedError, match="com.apple.streamingkeydelivery"):
        download(hls_video(tmp_path, text), cdm_type_stub("playready"), session=InitServer())


def test_a_first_init_segment_that_cannot_be_read_stops_the_reads(tmp_path: Path) -> None:
    session = InitServer(init=None)
    manifest = m3u8.loads(stitched("lead.mp4", "init.mp4", "tail.mp4"), "https://example.test/media.m3u8")

    assert HLS.get_bridge_kids(manifest, manifest.segments, hls_video(tmp_path, ""), read_init(manifest, session)) == []
    assert session.requests == ["init.mp4"]


ROTATION = stitched("init.mp4", "rot.mp4", keyed_from=0)
TWO_URIS = ROTATION.replace(
    '#EXT-X-MAP:URI="rot.mp4"', f'{SKD_KEY.replace("asset", "other")}\n#EXT-X-MAP:URI="rot.mp4"'
)
ROTATIONS = [
    pytest.param(ROTATION, {}, [KID, OTHER_KID], ["init.mp4", "rot.mp4"], id="one-uri"),
    pytest.param(TWO_URIS, {}, [KID, OTHER_KID], ["init.mp4", "rot.mp4"], id="two-uris"),
    pytest.param(
        stitched("lead.mp4", "init.mp4", "rot.mp4", "init.mp4", "lead.mp4"),
        {},
        [KID, OTHER_KID],
        ["init.mp4", "rot.mp4", "lead.mp4"],
        id="clear-lead-and-tail",
    ),
    pytest.param(
        stitched("lead.mp4", "init.mp4", "rot.mp4", keyed_from=0),
        {},
        [KID, OTHER_KID],
        ["lead.mp4", "init.mp4", "rot.mp4"],
        id="tag-on-the-clear-lead",
    ),
    pytest.param(
        stitched("init.mp4", "rot.mp4", "zero.mp4", "tail.mp4", keyed_from=0),
        {"zero": ZERO_INIT, "tail": None},
        [KID, OTHER_KID],
        ["init.mp4", "rot.mp4", "zero.mp4", "tail.mp4"],
        id="an-all-zero-and-a-failed-later-init",
    ),
    pytest.param(
        ROTATION,
        {"rot": encrypted_init(UUID("00010203-0405-0607-0809-0a0b0c0d0e0f"))},
        [KID],
        ["init.mp4", "rot.mp4"],
        id="a-placeholder-later-key-id",
    ),
    pytest.param(ROTATION, {"rot": encrypted_init(KID)}, [KID], ["init.mp4", "rot.mp4"], id="the-same-key-id-twice"),
    pytest.param(
        stitched("init.mp4", "rot.mp4", "lead.mp4", keyed_from=0, clear_from=2),
        {},
        [KID, OTHER_KID],
        ["init.mp4", "rot.mp4"],
        id="a-method-none-tail-is-not-read",
    ),
]


def rotation_server(**files: bytes | None) -> InitServer:
    """An InitServer whose ``init.mp4`` names ``KID`` and whose ``rot.mp4`` names ``OTHER_KID``, unless ``files`` differ."""
    return InitServer(**{"init": encrypted_init(KID), "rot": encrypted_init(OTHER_KID), **files})


@pytest.mark.parametrize("text, files, kids, requests", ROTATIONS)
@pytest.mark.parametrize("system", ["playready", "widevine"])
def test_a_rotation_licenses_each_real_key_id_of_its_init_segments(
    tmp_path: Path, system: str, text: str, files: dict[str, bytes | None], kids: list[UUID], requests: list[str]
) -> None:
    """A licence step for each KID: the resolver skips the licence of a KID whose content key it holds."""
    session = rotation_server(**files)
    track = hls_video(tmp_path, text)
    licensed: list[UUID | None] = []

    download(
        track,
        cdm_type_stub(system),
        lambda drm, track_kid=None: licensed.append(track_kid),
        licence_only=True,
        session=session,
    )

    assert licensed == kids
    assert session.requests == requests
    assert track.drm is not None and len(track.drm) == 1
    drm = track.drm[0]
    if isinstance(drm, PlayReady):
        assert [drm.header_kids(header) for header in drm.distinct_headers()] == [[kid] for kid in kids]
    else:
        assert drm.pssh.key_ids == kids


def test_a_playready_rotation_sends_a_challenge_for_each_key_id(tmp_path: Path) -> None:
    """A WRMHEADER 4.0 holds one KID, so one header that names both would license the first content key only."""
    track = hls_video(tmp_path, ROTATION)
    download(
        track,
        cdm_type_stub("playready"),
        lambda drm, track_kid=None: None,
        licence_only=True,
        session=rotation_server(),
    )
    cdm = FakeCdm({KID: KEY_A, OTHER_KID: KEY_B})
    assert track.drm is not None

    track.drm[0].get_content_keys(cdm=cdm, certificate=lambda **_: None, licence=lambda **_: "<License>x</License>")

    assert cdm.challenged == [[KID], [OTHER_KID]]
    assert track.drm[0].content_keys == {KID: KEY_A, OTHER_KID: KEY_B}


@pytest.mark.parametrize("drm_class", [PlayReady, Widevine])
def test_a_rotation_licenses_the_second_key_id_when_the_run_holds_the_first(
    tmp_path: Path, monkeypatch: Any, drm_class: type[PlayReady | Widevine]
) -> None:
    track = hls_video(tmp_path, ROTATION)
    keys = resolver()
    monkeypatch.setattr(ContentKeyResolver, "LICENSE_KEY_CACHE", {KID: KEY_A})
    challenges: list[list[UUID]] = []

    def get_content_keys(self: PlayReady | Widevine, **_: Any) -> None:
        challenges.append(list(self.kids))
        self.content_keys.update({KID: KEY_A, OTHER_KID: KEY_B})

    monkeypatch.setattr(drm_class, "get_content_keys", get_content_keys)

    download(
        track,
        cdm_type_stub(drm_class.__name__.lower()),
        keys.licence_for(track, None, key_table()),
        licence_only=True,
        session=rotation_server(),
    )

    assert challenges == [[KID, OTHER_KID]]
    assert track.drm is not None and track.drm[0].content_keys == {KID: KEY_A, OTHER_KID: KEY_B}


@pytest.mark.parametrize("drm_class", [PlayReady, Widevine])
def test_a_rotation_with_no_content_key_for_a_later_key_id_stops_before_a_segment(
    tmp_path: Path, drm_class: type[PlayReady | Widevine]
) -> None:
    def licence(drm: Any, track_kid: UUID | None = None) -> None:
        drm.content_keys[KID] = KEY_A

    with pytest.raises(drm_class.Exceptions.CEKNotFound, match=OTHER_KID.hex):
        download(
            hls_video(tmp_path, ROTATION), cdm_type_stub(drm_class.__name__.lower()), licence, session=rotation_server()
        )


def test_the_server_names_every_key_id_of_a_rotation(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr("unshackle.core.tracks.track.utf8_text", lambda response: ROTATION)
    track = hls_video(tmp_path, ROTATION)

    assert track.load_drm_from_playlist(rotation_server(), bridge=True)

    assert track.drm is not None
    assert [drm.kids for drm in track.drm] == [[KID, OTHER_KID], [KID, OTHER_KID]]
    for kid in (KID, OTHER_KID):
        require_track_pssh(track, drm_stub("playready", [kid.hex]).pssh_b64 or "", "playready")
    require_track_pssh(track, drm_stub("widevine", [KID.hex, OTHER_KID.hex]).pssh.dumps(), "widevine")


@pytest.mark.parametrize("text, files, requests", STITCHED_ZERO)
def test_the_server_takes_the_same_key_id_of_a_stitched_playlist(
    tmp_path: Path, monkeypatch: Any, text: str, files: dict[str, bytes], requests: list[str]
) -> None:
    session = InitServer(**files)
    monkeypatch.setattr("unshackle.core.tracks.track.utf8_text", lambda response: text)
    track = hls_video(tmp_path, text)

    assert track.load_drm_from_playlist(session, bridge=True)

    assert track.drm is not None
    assert [drm.kids for drm in track.drm] == [[KID], [KID]]
    assert session.requests == requests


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
        pytest.param(playlist(IDENTITY_KEY), KID, cdm_type_stub("playready"), id="identity-sample-aes"),
    ],
)
def test_a_track_with_no_drm_that_cannot_be_bridged_is_refused_before_the_download(
    tmp_path: Path, text: str, kid: UUID | None, cdm: Any
) -> None:
    track = hls_video(tmp_path, text)
    session = InitServer(init=encrypted_init(kid or ZERO_KID))

    with pytest.raises(NotImplementedError, match="None of the key systems are supported: SAMPLE-AES"):
        download(track, cdm, session=session)

    assert not track.drm
    assert session.requests == ([] if kid == KID else ["init.mp4"])


def test_a_licence_with_no_content_key_stops_the_bridge_before_a_segment(tmp_path: Path) -> None:
    track = hls_video(tmp_path, playlist(SKD_KEY))

    with pytest.raises(PlayReady.Exceptions.CEKNotFound, match=KID.hex):
        download(
            track,
            cdm_type_stub("playready"),
            lambda drm, track_kid=None: None,
            session=InitServer(init=encrypted_init(KID)),
        )


def test_a_track_whose_drm_cannot_stand_in_is_refused_before_the_download(tmp_path: Path) -> None:
    """The refusal comes before a segment is requested: a ClearKey would otherwise write the ciphertext as the output."""
    track = hls_video(tmp_path, playlist(SKD_KEY))
    track.drm = [ClearKey(key=bytes(16))]

    with pytest.raises(NotImplementedError, match="com.apple.streamingkeydelivery"):
        download(track, cdm_type_stub("playready"))
