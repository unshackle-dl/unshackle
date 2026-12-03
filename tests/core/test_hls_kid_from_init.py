"""An HLS Widevine key whose PSSH holds a content id and no Key ID takes the Key ID of its init segment."""

from __future__ import annotations

from functools import partial
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import m3u8
from pywidevine.license_protocol_pb2 import WidevinePsshData
from pywidevine.pssh import PSSH

from unshackle.core.drm import PlayReady, Widevine
from unshackle.core.import_service import hls_playlist_kids
from unshackle.core.manifests.hls import HLS
from unshackle.core.tracks.track import Track

INIT_KID = UUID("11111111-1111-1111-1111-111111111111")
PSSH_KID = UUID("22222222-2222-2222-2222-222222222222")
TAG_KID = UUID("33333333-3333-3333-3333-333333333333")

ZERO_KID = UUID(int=0)


def no_kid_pssh(content_id: bytes = b"content-id-only") -> str:
    return PSSH.new(
        system_id=PSSH.SystemId.Widevine,
        init_data=WidevinePsshData(content_id=content_id).SerializeToString(),
    ).dumps()


NO_KID_PSSH = no_kid_pssh()
KEY_LINE = (
    '#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="data:text/plain;base64,{pssh}",'
    'KEYFORMAT="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed",KEYFORMATVERSIONS="1"'
)


def keyed_segment(pssh: str, extra: str = "", init: str = "init.mp4") -> str:
    return f'#EXT-X-MAP:URI="{init}"\n{KEY_LINE.format(pssh=pssh)}{extra}\n#EXTINF:6.0,\n{init}.m4s\n'


def playlist(*segments: str) -> str:
    body = "#EXT-X-DISCONTINUITY\n".join(segments)
    return f"#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:6\n{body}#EXT-X-ENDLIST\n"


def key_of(pssh: str, extra: str = "") -> m3u8.Key:
    return m3u8.loads(playlist(keyed_segment(pssh, extra))).keys[0]


def test_get_drm_keeps_a_pssh_that_has_its_own_kid() -> None:
    pssh = PSSH.new(key_ids=[PSSH_KID], system_id=PSSH.SystemId.Widevine).dumps()
    drm = HLS.get_drm(key_of(pssh), kid=INIT_KID)
    assert drm.kids == [PSSH_KID]
    assert drm.pssh.dumps() == pssh


def test_get_drm_prefers_the_tag_keyid_over_the_init_segment_kid() -> None:
    drm = HLS.get_drm(key_of(NO_KID_PSSH, f",KEYID=0x{TAG_KID.hex}"), kid=INIT_KID)
    assert drm.kids == [TAG_KID]


def test_get_drm_replaces_a_placeholder_pssh_kid_and_ignores_a_placeholder_init_kid() -> None:
    placeholder = PSSH.new(key_ids=[ZERO_KID], system_id=PSSH.SystemId.Widevine).dumps()
    assert HLS.get_drm(key_of(placeholder), kid=INIT_KID).kids == [INIT_KID]
    assert HLS.get_drm(key_of(placeholder), kid=ZERO_KID).kids == [ZERO_KID]


def test_session_key_without_a_kid_does_not_stop_the_parse() -> None:
    with_kid = PSSH.new(key_ids=[PSSH_KID], system_id=PSSH.SystemId.Widevine).dumps()
    drm = HLS.get_all_drm([key_of(NO_KID_PSSH), key_of(with_kid)])
    assert [d.kids for d in drm] == [[PSSH_KID]]


def test_alternate_drm_builds_the_other_system_with_the_init_segment_kid() -> None:
    chosen = object.__new__(PlayReady)
    alternate = HLS.alternate_drm([key_of(NO_KID_PSSH)], chosen, kid=INIT_KID)
    assert [type(d) for d in alternate] == [Widevine] and alternate[0].kids == [INIT_KID]


def test_import_reads_the_kid_of_a_playlist_whose_key_has_none() -> None:
    def get(url: str, headers: Any = None) -> Any:
        return SimpleNamespace(text=playlist(keyed_segment(NO_KID_PSSH)), ok=True, content=b"init")

    track = SimpleNamespace(
        id="vid", url="https://example.test/media.m3u8", get_key_id=lambda init: INIT_KID, held_playlist=lambda: None
    )
    track.playlist_text = partial(Track.playlist_text, track)
    assert hls_playlist_kids(track, SimpleNamespace(get=get)) == {INIT_KID}
