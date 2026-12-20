"""ensure_track_drm reads the DRM headers of a DASH or ISM track from its manifest, then from its init segment."""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

import pytest

from tests.core.test_all_drm import playready_object
from tests.core.test_cenc import init, kid_pssh, widevine_box
from tests.core.test_hls_kid_from_init import NO_KID_PSSH
from tests.core.test_ism_drm_systemid import MANIFEST
from tests.core.test_kid_windows import encv
from tests.core.test_playready_bare_header import PR_URN, WV_URN
from unshackle.core.drm import PlayReady, Widevine
from unshackle.core.drm.discovery import ensure_track_drm
from unshackle.core.manifests import DASH, ISM
from unshackle.core.tracks import Video

pytestmark = pytest.mark.unit

REP_KID, SET_KID, INIT_KID = UUID(int=0xA), UUID(int=0xB), UUID(int=0xC)


def protection(kid: UUID | None) -> str:
    """A Widevine ContentProtection that names ``kid``, or nothing for None."""
    if kid is None:
        return ""
    return f'<ContentProtection schemeIdUri="{WV_URN}"><cenc:pssh>{kid_pssh(kid)}</cenc:pssh></ContentProtection>'


def dash_track(in_representation: UUID | None, in_set: UUID | None) -> Video:
    mpd = f"""<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:cenc="urn:mpeg:cenc:2013" type="static" mediaPresentationDuration="PT2S">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4" lang="en">
      {protection(in_set)}
      <Representation id="v0" codecs="avc1.640028" bandwidth="1000000" width="1920" height="1080">
        {protection(in_representation)}
        <BaseURL>v0.mp4</BaseURL>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""
    return DASH.from_text(mpd, url="https://cdn.example/manifest.mpd").to_tracks(language="en").videos[0]


def ism_track(system: str, header: str) -> Video:
    text = MANIFEST.format(system_id=system.removeprefix("urn:uuid:"), pssh=header)
    manifest = ISM.from_text(text, "https://cdn.example/Manifest").manifest
    return Video(
        id_="v",
        url="https://cdn.example/Manifest",
        language="en",
        codec=Video.Codec.AVC,
        descriptor=Video.Descriptor.ISM,
        data={"ism": {"manifest": manifest}},
    )


def headers(track: Any) -> list[tuple[type, list[UUID]]]:
    return [(type(drm), drm.kids) for drm in track.drm or []]


@pytest.mark.parametrize(
    ("in_representation", "in_set", "expected"),
    [
        (REP_KID, None, [REP_KID]),
        (None, SET_KID, [SET_KID]),
        (REP_KID, SET_KID, [REP_KID, SET_KID]),
        (None, None, [INIT_KID]),
    ],
    ids=["representation", "adaptation-set", "both", "init-segment"],
)
def test_dash_reads_the_manifest_before_the_init_segment(
    in_representation: UUID | None, in_set: UUID | None, expected: list[UUID]
) -> None:
    track = dash_track(in_representation, in_set)
    assert not track.drm

    ensure_track_drm(track, init_data=init(widevine_box(INIT_KID), encv(INIT_KID)))

    assert headers(track) == [(Widevine, [kid]) for kid in expected]


def test_ism_reads_the_wrmheader_of_a_playready_object() -> None:
    track = ism_track(PR_URN, playready_object(SET_KID))

    ensure_track_drm(track)

    assert headers(track) == [(PlayReady, [SET_KID])]


@pytest.mark.parametrize(
    ("system", "header"), [(PR_URN, "AAAA"), (WV_URN, NO_KID_PSSH)], ids=["unparseable", "no-key-id"]
)
def test_a_broken_ism_header_leaves_no_drm_and_one_warning(
    system: str, header: str, caplog: pytest.LogCaptureFixture
) -> None:
    track = ism_track(system, header)

    ensure_track_drm(track)

    assert not track.drm
    assert len([record for record in caplog.records if record.levelno >= logging.WARNING]) == 1
