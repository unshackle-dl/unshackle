"""The log lines that name where the content keys of a run with no local CDM come from."""

from __future__ import annotations

import pytest

from tests.core.key_resolver import key_table, resolver
from tests.core.test_claimed_key_tag import CLAIMED, KEY, KID
from tests.remote.key_source import MemoryKeySource, one_title
from unshackle.core import plugins
from unshackle.core.drm import ClearKeyCTR, CustomDRM, key_resolution
from unshackle.core.drm.cenc import drm_stub
from unshackle.core.drm.custom import PEER_KEYS
from unshackle.core.drm.key_resolution import needs_no_cdm_system
from unshackle.core.title_source import KeyArrival
from unshackle.core.tracks import Audio, Track, Video


def tracks(*drms: list) -> list:
    """A video track with the first DRM list and audio tracks with the rest; an empty list is a clear track."""
    return [
        (Video if i == 0 else Audio)(
            id_=f"t{i}",
            url="https://example.com/x.m3u8",
            language="en",
            descriptor=Track.Descriptor.HLS,
            drm=drm or None,
        )
        for i, drm in enumerate(drms)
    ]


@pytest.mark.parametrize(
    ("drms", "no_cdm"),
    [
        pytest.param(lambda: [[CustomDRM(CLAIMED.id, kids=[KID])], []], True, id="service-plugin-video-clear-audio"),
        pytest.param(lambda: [[CustomDRM(CLAIMED.id, kids=[KID])]] * 2, True, id="service-plugin-only"),
        pytest.param(lambda: [[ClearKeyCTR(None, bytes(16), b"OggS")], []], True, id="whole-file-video-clear-audio"),
        pytest.param(
            lambda: [[CustomDRM(CLAIMED.id, kids=[KID])], [drm_stub("playready", [KID.hex])]], False, id="cdm-audio"
        ),
        pytest.param(lambda: [[], []], False, id="all-clear"),
    ],
)
def test_the_server_keys_line_skips_clear_tracks_and_keeps_the_cdm_line_for_a_cdm_drm(
    monkeypatch: pytest.MonkeyPatch, drms, no_cdm: bool
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {CLAIMED.id: CLAIMED})

    assert needs_no_cdm_system(tracks(*drms())) is no_cdm


@pytest.mark.parametrize(
    ("arrival", "source"), [(KeyArrival.EXPORT, "export"), (KeyArrival.SERVER, "server")], ids=["export", "server"]
)
def test_the_content_keys_line_names_the_export_or_the_server(
    monkeypatch: pytest.MonkeyPatch, arrival: KeyArrival, source: str
) -> None:
    logged: list = []
    monkeypatch.setattr(key_resolution, "log_event", lambda operation, **kw: logged.append((operation, kw)))
    keys_source = MemoryKeySource({KID: KEY})
    keys_source.key_arrival = arrival
    drm = CustomDRM(PEER_KEYS.id, kids=[KID], drm_type="FairPlay")
    [track] = tracks([drm])
    keys = resolver(source=keys_source)
    keys.licence_for(track, one_title(track), key_table())(drm, track_kid=KID)
    keys.wait_vault_writes()

    [message] = [kw["message"] for operation, kw in logged if operation == "drm_content_keys"]
    assert message == f"Got 1 FairPlay content key(s) from the {source}"
