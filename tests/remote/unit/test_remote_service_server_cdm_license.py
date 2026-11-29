"""The client's single-track server_cdm licence returns the content keys and follows the server's DRM system.

The server's config.cdm mapping decides the system, so the client sends the header of the
system the server reported at session create, not the one its local device asked for, and
takes the system the server answered with for the next call. The relay keeps the caller's system.
"""

import logging
from types import SimpleNamespace
from uuid import UUID

import pytest

from tests.remote.key_source import remote_keys
from unshackle.core.remote_protocol import LicensingMode, Licensor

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
    svc._session_id = "sess"
    svc.log = logging.getLogger("test-remote-license")
    svc.client = _Client(answer)
    return svc


def test_server_type_picks_the_header_and_the_posted_type():
    svc = _service("widevine", {"keys": {KID.hex: "k"}, "drm_type": "widevine"})
    track = SimpleNamespace(id="vid", drm=[_PlayReady(), _Widevine()])

    assert svc.license_track(track, None) == {KID: "k"}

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
    import click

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


def test_a_refused_server_cdm_licence_logs_one_warning(caplog):
    from unshackle.core.remote_service import RemoteError

    svc = _service("widevine", {})

    def refuse(endpoint, payload, expect=()):
        raise RemoteError("Server error [SERVICE_ERROR]: refused", "SERVICE_ERROR")

    svc.client.post = refuse
    track = SimpleNamespace(id="vid", drm=[_Widevine()])

    assert svc.license_track(track, None) == {}
    assert [r.levelname for r in caplog.records if r.levelname in ("WARNING", "ERROR")] == ["WARNING"]


def test_the_kid_dl_needs_goes_to_the_server():
    svc = _service("widevine", {"keys": {KID.hex: "k"}, "drm_type": "widevine"})
    track = SimpleNamespace(id="vid", drm=[_Widevine()])

    svc.license_track(track, None, KID)

    assert svc.client.posts[0]["kid"] == KID.hex


def test_the_header_of_the_drm_dl_licenses_goes_before_the_tracks():
    svc = _service("widevine", {"keys": {}})
    later = _Widevine()
    later.pssh = SimpleNamespace(dumps=lambda: "LATER")

    svc.license_track(SimpleNamespace(id="vid", drm=[_Widevine()]), later)

    assert svc.client.posts[0]["pssh"] == "LATER"


def test_a_track_with_no_header_sends_nothing_and_gets_no_keys():
    svc = _service("widevine", {})
    track = SimpleNamespace(id="vid", drm=[])

    assert svc.license_track(track, None) == {}
    assert svc.client.posts == []


def test_a_deferred_refusal_raises_before_any_request():
    import click

    svc = _service("widevine", {})
    svc.deferred_refusals["vid"] = "capped"

    with pytest.raises(click.ClickException, match="^capped$"):
        svc.license_track(SimpleNamespace(id="vid", drm=[_Widevine()]), None)
    assert svc.client.posts == []
