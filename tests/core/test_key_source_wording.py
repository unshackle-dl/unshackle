"""The log lines that name where the content keys of a run with no local CDM come from."""

from __future__ import annotations

from dataclasses import replace

import pytest

from tests.core.key_resolver import key_table, resolver
from tests.core.test_claimed_key_tag import CLAIMED, KEY, KID
from tests.drm_plugins import OTHER as HELD
from tests.remote.key_source import MemoryKeySource, one_title
from unshackle.core import plugins
from unshackle.core.drm import ClearKeyCTR, CustomDRM, key_resolution
from unshackle.core.drm.cenc import drm_stub
from unshackle.core.drm.custom import PEER_KEYS
from unshackle.core.drm.key_resolution import no_cdm_source
from unshackle.core.title_source import KeyArrival
from unshackle.core.tracks import Audio, Track, Video


def tracks(*drms: list | str) -> list:
    """A video track with the first DRM list and audio tracks with the rest; an empty list is a clear track and a
    string is a track with no DRM object whose drm_preference is that string."""
    made = []
    for i, drm in enumerate(drms):
        preference = drm if isinstance(drm, str) else None
        track = (Video if i == 0 else Audio)(
            id_=f"t{i}",
            url="https://example.com/x.m3u8",
            language="en",
            descriptor=Track.Descriptor.HLS,
            drm=None if preference else drm or None,
        )
        track.drm_preference = preference
        made.append(track)
    return made


SECOND = replace(CLAIMED, id="example", label="EXAMPLE")
TYPED = replace(CLAIMED, id="typed", label="TYPED", drm_type="FairPlay")


SERVER_KEYS = "keys from the server"


@pytest.mark.parametrize(
    ("drms", "source"),
    [
        pytest.param(lambda: ["claimed", "claimed"], "server CLAIMED licensing", id="plugin-preference-no-drm-object"),
        pytest.param(lambda: ["claimed", []], "server CLAIMED licensing", id="plugin-preference-clear-audio"),
        pytest.param(
            lambda: [[CustomDRM(CLAIMED.id, kids=[KID])], "claimed"], "server CLAIMED licensing", id="plugin-drm-object"
        ),
        pytest.param(lambda: ["claimed", "example"], SERVER_KEYS, id="two-plugin-labels"),
        pytest.param(
            lambda: [[CustomDRM(TYPED.id, kids=[KID])], "typed"], "server FairPlay licensing", id="plugin-drm-type"
        ),
        pytest.param(lambda: [[CustomDRM(HELD.id, kids=[KID])], []], SERVER_KEYS, id="held-plugin"),
        pytest.param(lambda: [HELD.id, []], None, id="preference-of-a-plugin-with-no-key-tags"),
        pytest.param(lambda: [[ClearKeyCTR(None, bytes(16), b"OggS")], []], SERVER_KEYS, id="whole-file-clear-audio"),
        pytest.param(lambda: [[ClearKeyCTR(None, bytes(16), b"OggS")], "claimed"], SERVER_KEYS, id="whole-file-plugin"),
        pytest.param(lambda: ["claimed", [drm_stub("playready", [KID.hex])]], None, id="plugin-video-cdm-audio"),
        pytest.param(
            lambda: [[CustomDRM(CLAIMED.id, kids=[KID])], [drm_stub("widevine", [KID.hex])]], None, id="cdm-audio"
        ),
        pytest.param(lambda: ["widevine", []], None, id="cdm-preference"),
        pytest.param(lambda: [[], []], None, id="all-clear"),
    ],
)
def test_the_no_cdm_line_names_the_plugin_or_the_server_keys_and_keeps_the_cdm_line_for_a_cdm_drm(
    monkeypatch: pytest.MonkeyPatch, drms, source: str | None
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {p.id: p for p in (CLAIMED, SECOND, TYPED, HELD)})

    assert no_cdm_source(tracks(*drms())) == source


def test_a_plugin_preference_on_a_dash_track_keeps_the_cdm_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {CLAIMED.id: CLAIMED})
    [video] = tracks("claimed")
    video.descriptor = Track.Descriptor.DASH
    video.drm = [drm_stub("widevine", [KID.hex])]

    assert no_cdm_source([video]) is None


def test_a_plugin_preference_the_client_has_not_loaded_names_the_plugin_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {})

    assert no_cdm_source(tracks("claimed", "claimed")) == "server claimed licensing"


@pytest.mark.parametrize(
    ("server_types", "label"),
    [({"claimed": "FairPlay"}, "FairPlay"), ({"claimed": "Made up"}, "claimed"), (["claimed"], "claimed")],
    ids=["known_type", "unknown_type", "not_a_mapping"],
)
def test_a_plugin_the_client_has_not_loaded_shows_the_drm_type_of_the_server_only_when_core_knows_it(
    monkeypatch: pytest.MonkeyPatch, server_types: object, label: str
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {})

    assert no_cdm_source(tracks("claimed", "claimed"), server_types) == f"server {label} licensing"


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
