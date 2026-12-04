"""The client's single-track server_cdm licence returns the content keys and follows the server's DRM system.

The server's config.cdm mapping decides the system, so the client sends the header of the
system the server reported at session create, not the one its local device asked for, and
takes the system the server answered with for the next call. The relay keeps the caller's system.
"""

import logging
from types import SimpleNamespace
from uuid import UUID

import click
import pytest

from tests.core.key_resolver import key_table, resolver
from tests.remote.key_source import remote_keys
from tests.remote.sessions import hold_session
from unshackle.core.api.errors import categorize_exception
from unshackle.core.remote_protocol import APIErrorCode, LicensingMode, Licensor

pytestmark = pytest.mark.unit

KID = UUID("161219ec3df64e0eadbb3827c0ccc46d")


class _PlayReady:
    def __init__(self):
        self.pssh_b64 = "PR"
        self.content_keys: dict = {}


class _Widevine:
    def __init__(self):
        self.pssh = SimpleNamespace(dumps=lambda: "WV")
        self.content_keys: dict = {}


# track_pssh matches on the DRM class name, so name the fakes after the DRM classes
_PlayReady.__name__ = "PlayReady"
_Widevine.__name__ = "Widevine"


class _Client:
    def __init__(self, answer):
        self.answer = answer
        self.posts: list = []

    def post(self, endpoint, payload, expect=()):
        self.posts.append(payload)
        return self.answer


def _service(server_type, answer):
    svc = remote_keys(server_cdm_type=server_type)
    svc._track_alias = {}
    svc._title_alias = {}
    hold_session(svc, "sess")
    svc.log = logging.getLogger("test-remote-license")
    svc.client = _Client(answer)
    return svc


def test_server_type_picks_the_header_and_the_posted_type():
    svc = _service("widevine", {"keys": {KID.hex: "k"}, "drm_type": "widevine"})
    track = SimpleNamespace(id="vid", drm=[_PlayReady(), _Widevine()])

    assert svc.license_track(track, None).keys == {KID: "k"}

    assert svc.client.posts == [{"track_id": "vid", "drm_type": "widevine", "mode": "server_cdm", "pssh": "WV"}]
    assert all(drm.content_keys == {} for drm in track.drm)


def test_missing_header_of_the_server_type_sends_the_other_one():
    """A PlayReady-only track under a Widevine server: the header goes with its own system name."""
    svc = _service("widevine", {"keys": {KID.hex: "k"}, "drm_type": "widevine"})
    track = SimpleNamespace(id="vid", drm=[_PlayReady()])

    svc.license_track(track, None)

    assert svc.client.posts[0]["drm_type"] == "playready"
    assert svc.client.posts[0]["pssh"] == "PR"


def test_response_type_refreshes_the_server_type():
    svc = _service("widevine", {"keys": {KID.hex: "k"}, "drm_type": "playready"})
    track = SimpleNamespace(id="vid", drm=[_PlayReady(), _Widevine()])

    svc.license_track(track, None)

    assert svc.server_cdm_type == "playready"


def test_proxy_mode_keeps_the_callers_type():
    svc = _service("widevine", {"license": "bGlj"})
    svc.licensing = LicensingMode(Licensor.CLIENT_DEVICE)
    svc.drain_server_logs = lambda: None
    track = SimpleNamespace(id="vid", drm=[_PlayReady(), _Widevine()])

    licence = svc.proxy_license(b"chal", track, "playready")

    assert licence == b"lic"
    assert svc.client.posts[0]["drm_type"] == "playready"
    assert svc.client.posts[0]["pssh"] == "PR"


def test_a_refused_relayed_licence_raises_a_click_exception_with_the_server_message(caplog):
    from unshackle.core.remote_service import RemoteError

    svc = _service("widevine", {})
    svc.licensing = LicensingMode(Licensor.CLIENT_DEVICE)
    svc.drain_server_logs = lambda: None

    def refuse(endpoint, payload, expect=()):
        raise RemoteError("Licence request failed: refused", "SERVICE_ERROR")

    svc.client.post = refuse
    track = SimpleNamespace(id="vid", drm=[_PlayReady()])

    with pytest.raises(click.ClickException, match="^Licence request failed: refused$"):
        svc.proxy_license(b"chal", track, "playready")

    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_a_refused_server_cdm_licence_is_one_drm_error_line(caplog):
    from unshackle.core.remote_service import RemoteError

    svc = _service("widevine", {})

    def refuse(endpoint, payload, expect=()):
        raise RemoteError("Server error [SERVICE_ERROR]: refused", "SERVICE_ERROR")

    svc.client.post = refuse
    track = SimpleNamespace(id="vid", drm=[_Widevine()])

    with pytest.raises(click.ClickException) as raised:
        svc.license_track(track, None)

    assert str(raised.value) == "The server CDM licence for track vid failed: Server error [SERVICE_ERROR]: refused"
    assert raised.value.error_code == APIErrorCode.DRM_ERROR  # type: ignore[attr-defined]
    assert not [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")]


def test_the_kid_dl_needs_goes_to_the_server():
    svc = _service("widevine", {"keys": {KID.hex: "k"}, "drm_type": "widevine"})
    track = SimpleNamespace(id="vid", drm=[_Widevine()])

    svc.license_track(track, None, KID)

    assert svc.client.posts[0]["kid"] == KID.hex


def test_the_header_of_the_drm_dl_licenses_goes_before_the_tracks():
    svc = _service("widevine", {"keys": {KID.hex: "k"}})
    later = _Widevine()
    later.pssh = SimpleNamespace(dumps=lambda: "LATER")

    svc.license_track(SimpleNamespace(id="vid", drm=[_Widevine()]), later)

    assert svc.client.posts[0]["pssh"] == "LATER"


def test_a_track_with_no_header_sends_nothing_and_is_a_drm_error():
    svc = _service("widevine", {})
    track = SimpleNamespace(id="vid", drm=[])

    with pytest.raises(click.ClickException, match="^Track vid has no PSSH to send to the server CDM$") as raised:
        svc.license_track(track, None)

    assert raised.value.error_code == APIErrorCode.DRM_ERROR  # type: ignore[attr-defined]
    assert svc.client.posts == []


def test_a_deferred_refusal_raises_before_any_request():
    svc = _service("widevine", {})
    svc.deferred_refusals["vid"] = "capped"

    with pytest.raises(click.ClickException, match="^capped$"):
        svc.license_track(SimpleNamespace(id="vid", drm=[_Widevine()]), None)
    assert svc.client.posts == []


class _Track(SimpleNamespace):
    """A track whose text never holds the KIDs of its DRM."""

    def __str__(self):
        return "VID | [H.265] | ko"


KID_404 = UUID("40400000-0000-4000-8000-000000000001")
KID_429 = UUID("00000429-0000-4000-8000-000000000001")
PLACEHOLDER = UUID("00010203-0405-0607-0809-0a0b0c0d0e0f")
LOCAL_VAULTS = "none of your vaults, and this API key cannot read the server vault"
ALL_VAULTS = "no vault, neither the server's nor yours"


def _drm(*kids, keys=()):
    drm = _Widevine()
    drm.kids = list(kids)
    drm.content_keys = dict.fromkeys(keys, "k")
    return drm


def _lent_device(vaults):
    """A remote session on the server's device whose refusal comes from the call of license_track that gives ``vaults``."""
    svc = _service("widevine", {"error_code": APIErrorCode.SERVER_CDM_CAPPED, "details": {"reason": "server_device"}})
    svc.licensing = LicensingMode(Licensor.LENT_DEVICE, server_vault=vaults == ALL_VAULTS)
    return svc


@pytest.mark.parametrize("vaults", [LOCAL_VAULTS, ALL_VAULTS])
@pytest.mark.parametrize(
    ("drm", "track_drm", "kid", "named"),
    [
        pytest.param(_drm(KID, KID_429), [], KID_404, [KID_404], id="the-kid-dl-needs"),
        pytest.param(_drm(KID, KID_404), [], KID_429, [KID_429], id="the-kid-dl-needs-with-429"),
        pytest.param(_drm(KID, KID_404, keys=[KID]), [], None, [KID_404], id="the-drm-without-the-held-kid"),
        pytest.param(_drm(KID_404, KID_429, PLACEHOLDER), [], None, [KID_429, KID_404], id="sorted-real-kids"),
        pytest.param(None, [_drm(KID_404), _drm(KID_404, KID_429)], None, [KID_429, KID_404], id="the-track-drm"),
        pytest.param(_drm(KID_404), [_drm(KID)], None, [KID_404], id="the-drm-before-the-track-drm"),
        pytest.param(_drm(KID_404), [], PLACEHOLDER, [KID_404], id="a-placeholder-kid"),
        pytest.param(_drm(PLACEHOLDER), [], PLACEHOLDER, [], id="only-placeholders"),
        pytest.param(_drm(KID, keys=[KID]), [], None, [], id="every-kid-held"),
    ],
)
def test_the_server_device_refusal_is_a_drm_error_that_names_the_missing_kid(vaults, drm, track_drm, kid, named):
    svc = _lent_device(vaults)

    with pytest.raises(click.ClickException) as caught:
        svc.license_track(_Track(id="vid", drm=track_drm or [drm]), drm, kid)

    assert len(svc.client.posts) == (vaults == ALL_VAULTS)
    assert categorize_exception(caught.value).error_code is APIErrorCode.DRM_ERROR
    article = "A" if len(named) > 1 else "The"
    of_kid = f" of KID {', '.join(k.hex for k in named)}" if named else ""
    assert caught.value.message == (
        f"{article} content key{of_kid} for VID | [H.265] | ko is in {vaults}; "
        "drop the service's server-identity option to license it locally"
    )


@pytest.mark.parametrize("vaults", [LOCAL_VAULTS, ALL_VAULTS])
def test_the_server_device_refusal_in_a_download_names_only_the_kid_dl_needs(vaults):
    drm = _drm(KID, KID_404)
    prepare_drm = resolver(source=_lent_device(vaults)).licence_for(_Track(id="vid", drm=[drm]), None, key_table())

    with pytest.raises(click.ClickException, match=f"^The content key of KID {KID_404.hex} for .* is in {vaults};"):
        prepare_drm(drm, track_kid=KID_404)
