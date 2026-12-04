"""The single-track server_cdm route licenses with the server's configured DRM system.

A client that holds a local PlayReady device asks for PlayReady, but a server whose
config.cdm maps the service to a Widevine device has no PlayReady device to answer with.
The batch route already ignores the client's choice; this route must match it, down to
licensing a PlayReady-only track with the Widevine device. With no server mapping, the
client's choice decides, and the type the routes plan with must be the type of the device
they load.
"""

import asyncio
import json
from types import SimpleNamespace
from uuid import UUID

import pytest
import pywidevine.pssh as wv_pssh_mod

import unshackle.core.cdm as cdm_mod
import unshackle.core.cdm.detect as detect_mod
import unshackle.core.drm as drm_mod
from tests.remote.sessions import launch_session, session_entry
from unshackle.core.api import handlers, key_policy, server_keys
from unshackle.core.api.errors import APIError
from unshackle.core.api.key_policy import KeyPolicy
from unshackle.core.cdm.choice import choose_cdm
from unshackle.core.remote_protocol import LicensingMode, Licensor

pytestmark = pytest.mark.unit

KID = UUID("161219ec3df64e0eadbb3827c0ccc46d")
WV_PSSH = "AAAAOHBzc2gAAAAA7e+LqXnWSs6jyCfc1R0h7QAAABgSEBYSGew99k4OrbtjJ8DMxG1I49yVmwY="
PR_PSSH = "UFI="


class _FakeWidevine:
    def __init__(self, pssh=None, **kwargs):
        self.kids = [KID]
        self.content_keys: dict = {}
        self.pssh = pssh

    def get_content_keys(self, cdm, certificate, licence):
        self.content_keys = {KID: "key_wv"}


class _FakePlayReady:
    def __init__(self, pssh=None, pssh_b64=None, kid=None, **kwargs):
        self.kids = [KID]
        self.content_keys: dict = {}
        self.pssh_b64 = pssh_b64
        self.data = {"pssh_b64": pssh_b64} if pssh_b64 else {}

    @classmethod
    def from_pssh_b64(cls, pssh_b64, kid=None):
        return cls(pssh_b64=pssh_b64, kid=kid)

    def absorb(self, *others):
        pass

    def get_content_keys(self, cdm, certificate, licence):
        self.content_keys = {KID: "key_pr"}


# track_pssh matches on class name, so name the fakes after the DRM classes
_FakePlayReady.__name__ = "PlayReady"
_FakeWidevine.__name__ = "Widevine"


def _pr_drm():
    return _FakePlayReady(pssh_b64=PR_PSSH)


def _wv_drm():
    return _FakeWidevine(pssh=SimpleNamespace(dumps=lambda: WV_PSSH))


def _session(track):
    # handle_single_server_cdm looks config.cdm up by the service class name, so the fake needs the tag as its name
    service = type("EXAMPLE", (SimpleNamespace,), {})(
        get_widevine_service_certificate=lambda **k: None,
        get_widevine_license=lambda **k: b"",
        get_playready_license=lambda **k: b"",
        fairplay_bridge=lambda: None,
    )
    return session_entry(service_instance=service, tracks={"vid": track})


@pytest.fixture
def env(monkeypatch):
    """Fake DRM classes and PSSH parsers; the CDM is a namespace that names its device."""
    monkeypatch.setattr(drm_mod, "Widevine", _FakeWidevine)
    monkeypatch.setattr(drm_mod, "PlayReady", _FakePlayReady)
    monkeypatch.setattr(wv_pssh_mod, "PSSH", lambda data: SimpleNamespace(data=data))
    monkeypatch.setitem(cdm_mod.__dict__, "load_cdm", lambda name, **k: SimpleNamespace(device=name))
    monkeypatch.setattr(detect_mod, "is_widevine_cdm", lambda cdm: cdm.device.startswith("wv"))
    monkeypatch.setattr(detect_mod, "is_playready_cdm", lambda cdm: cdm.device.startswith("pr"))
    monkeypatch.setattr(handlers, "ensure_track_drm", lambda track, session=None, init_data=None, **_: None)
    monkeypatch.setattr(server_keys, "ensure_track_drm", lambda track, session=None, init_data=None, **_: None)
    monkeypatch.setattr(server_keys, "check_vaults", lambda kids, name, **_: None)
    monkeypatch.setattr(server_keys, "cache_to_vaults", lambda keys, name, **_: None)
    monkeypatch.setattr(server_keys, "find_title_for_track", lambda tid, session: SimpleNamespace())
    monkeypatch.setattr(handlers.config, "serve", {"users": {}}, raising=False)
    # the device name says what the device is, in place of the .wvd / .prd file on disk
    monkeypatch.setattr(
        server_keys, "device_system", lambda name, cfg: {"wv": "widevine", "pr": "playready"}.get(name[:2])
    )


async def _license(monkeypatch, track, body):
    session = _session(track)

    async def fake_get_session(sid, req):
        return session

    monkeypatch.setattr(handlers, "get_validated_session", fake_get_session)
    resp = await handlers.session_license_handler({"track_id": "vid", "mode": "server_cdm", **body}, "sess", None)
    return json.loads(resp.body)


async def test_server_type_wins_over_client_request(env, monkeypatch):
    monkeypatch.setattr(handlers.config, "cdm", {"EXAMPLE": "wv_dev"}, raising=False)
    monkeypatch.setattr(server_keys, "require_track_pssh", lambda track, pssh, drm_type: None)

    track = SimpleNamespace(id="vid", drm=[_pr_drm(), _wv_drm()])
    body = await _license(monkeypatch, track, {"drm_type": "playready", "pssh": PR_PSSH})

    assert body["drm_type"] == "widevine"
    assert body["keys"] == {KID.hex: "key_wv"}
    assert not hasattr(track, "pr_pssh"), "the discarded client PSSH must not persist on the track"


async def test_playready_only_track_licenses_with_widevine_server(env, monkeypatch):
    """The batch route licenses a PlayReady-only header with the Widevine device; so must this one."""
    monkeypatch.setattr(handlers.config, "cdm", {"EXAMPLE": "wv_dev"}, raising=False)

    track = SimpleNamespace(id="vid", drm=[_pr_drm()])
    body = await _license(monkeypatch, track, {"drm_type": "playready"})

    assert body["drm_type"] == "widevine"
    assert body["keys"] == {KID.hex: "key_wv"}


async def test_client_type_decides_without_server_mapping(env, monkeypatch):
    """No config.cdm entry for the service: the tier's devices answer in the client's order."""
    monkeypatch.setattr(handlers.config, "cdm", {}, raising=False)
    tier = KeyPolicy({"server_cdm": True, "devices": ["wv_dev"], "playready_devices": ["pr_dev"]})
    monkeypatch.setattr(handlers, "request_policy", lambda request: tier)

    track = SimpleNamespace(id="vid", drm=[_pr_drm(), _wv_drm()])
    body = await _license(monkeypatch, track, {"drm_type": "playready"})
    assert body["drm_type"] == "playready"
    assert body["keys"] == {KID.hex: "key_pr"}

    track = SimpleNamespace(id="vid", drm=[_pr_drm(), _wv_drm()])
    body = await _license(monkeypatch, track, {"drm_type": "widevine"})
    assert body["drm_type"] == "widevine"
    assert body["keys"] == {KID.hex: "key_wv"}


async def test_quality_keyed_mapping_resolves_to_the_device_it_loads(env, monkeypatch):
    """A quality-tier mapping falls through to cdm.default on both the type probe and the device lookup.

    The type probe used to take the first tier's device (Widevine) while the device lookup
    returned the global default (PlayReady), so the route loaded a PlayReady device for a
    Widevine licence and failed with "is not a Widevine device".
    """
    monkeypatch.setattr(
        handlers.config,
        "cdm",
        {
            "EXAMPLE": {"<=1080": "wv_tier", ">1080": {"widevine": "wv_tier", "playready": "pr_tier"}},
            "default": "pr_dev",
        },
        raising=False,
    )

    track = SimpleNamespace(id="vid", drm=[_pr_drm(), _wv_drm()])
    body = await _license(monkeypatch, track, {"drm_type": "widevine"})

    assert body["drm_type"] == "playready"
    assert body["keys"] == {KID.hex: "key_pr"}


async def test_both_systems_mapped_follow_the_client(env, monkeypatch):
    """A mapping with a device per system settles nothing, so with no loaded device the client's choice goes first."""
    monkeypatch.setattr(
        handlers.config, "cdm", {"EXAMPLE": {"widevine": "wv_dev", "playready": "pr_dev"}}, raising=False
    )

    track = SimpleNamespace(id="vid", drm=[_pr_drm(), _wv_drm()])
    body = await _license(monkeypatch, track, {"drm_type": "widevine"})

    assert body["drm_type"] == "widevine"


async def test_no_candidate_header_is_a_client_error(env, monkeypatch):
    monkeypatch.setattr(handlers.config, "cdm", {"EXAMPLE": "pr_dev"}, raising=False)

    track = SimpleNamespace(id="vid", drm=[_wv_drm()])
    with pytest.raises(APIError, match="No PSSH on track"):
        await _license(monkeypatch, track, {"drm_type": "widevine"})


async def test_track_preference_goes_first_when_the_server_has_that_device(env, monkeypatch):
    """A track that prefers PlayReady licenses with PlayReady even on a Widevine-mapped server."""
    monkeypatch.setattr(handlers.config, "cdm", {"EXAMPLE": {"widevine": "wv_dev", "default": "pr_dev"}}, raising=False)

    track = SimpleNamespace(id="vid", drm=[_pr_drm(), _wv_drm()], drm_preference="pr")
    body = await _license(monkeypatch, track, {"drm_type": "widevine"})

    assert body["drm_type"] == "playready"
    assert body["keys"] == {KID.hex: "key_pr"}


async def test_track_preference_falls_back_with_a_warning(env, monkeypatch, caplog):
    """With no PlayReady device the preference cannot be met: Widevine licenses and the client hears why."""
    monkeypatch.setattr(handlers.config, "cdm", {"EXAMPLE": "wv_dev"}, raising=False)

    track = SimpleNamespace(id="vid", drm=[_pr_drm(), _wv_drm()], drm_preference="pr")
    with caplog.at_level("WARNING", logger=handlers.log.name):
        body = await _license(monkeypatch, track, {"drm_type": "playready"})

    assert body["drm_type"] == "widevine"
    assert "wants playready DRM but the server has no device for it" in caplog.text


BOTH = {"EXAMPLE1": {"widevine": "wv_device", "playready": "pr_device"}}


@pytest.mark.parametrize(
    ("mapping", "server_cdm", "wanted"),
    [
        (BOTH, True, "playready"),
        ({"EXAMPLE1": "wv_device"}, True, None),
        ({"EXAMPLE1": {"widevine": "wv_device"}}, True, None),
        ({}, False, "playready"),
    ],
)
def test_the_server_device_follows_the_client_only_when_both_systems_are_mapped(
    monkeypatch, mapping, server_cdm, wanted
):
    asked: list = []
    monkeypatch.setattr(handlers.config, "cdm", mapping, raising=False)
    monkeypatch.setattr(key_policy, "load_service_config", lambda tag: {})
    monkeypatch.setattr(
        handlers, "load_full_cdm", lambda service, profile, cdm_type, app_config=None: asked.append(cdm_type)
    )
    monkeypatch.setattr(handlers.Services, "load", lambda tag: object)
    monkeypatch.setattr(handlers, "instantiate_service", lambda *a, **k: SimpleNamespace())

    licensor = Licensor.SERVER_CDM if server_cdm else Licensor.NO_DEVICE
    launch_session("EXAMPLE1", "t", {"cdm_type": "playready"}, licensor=licensor)

    assert asked == [wanted]


@pytest.mark.parametrize("system", ["widevine", "playready"])
def test_the_tracks_response_names_the_system_of_the_loaded_device(monkeypatch, system):
    from unshackle.core.api import session_store as store_mod
    from unshackle.core.tracks import Tracks

    monkeypatch.setattr(handlers.config, "cdm", BOTH, raising=False)
    monkeypatch.setattr(handlers.config, "serve", {"users": {}}, raising=False)
    monkeypatch.setattr(store_mod.bus, "publish", lambda topic, data: None)

    class StubService:
        session = SimpleNamespace(headers={}, cookies=[])
        ctx = SimpleNamespace(obj=SimpleNamespace(cdm=SimpleNamespace(is_playready=system == "playready")))

        def fairplay_bridge(self):
            return None

        def get_tracks(self, title):
            return Tracks()

        def get_chapters(self, title):
            raise NotImplementedError

    async def run():
        store = store_mod.get_session_store()
        entry = await store.create(
            service_tag="EXAMPLE1", service_instance=StubService(), session_id="both", owner_key=None
        )
        entry.presence.attached()
        entry.title_map = {"t1": "Title"}
        entry.licensing = LicensingMode(Licensor.SERVER_CDM)
        try:
            resp = await handlers.session_tracks_handler({"title_id": "t1"}, "both")
            return json.loads(resp.body)
        finally:
            await store.delete("both")

    assert asyncio.run(run())["server_cdm_type"] == system


@pytest.mark.parametrize(
    ("mapping", "both"),
    [
        (BOTH, True),
        ({"default": {"Widevine": "wv_device", "PlayReady": "pr_device"}}, True),
        ({"EXAMPLE1": {"widevine": "wv_device", "playready": None}}, False),
        ({"EXAMPLE1": {"widevine": "wv_device", "default": "pr_device"}}, False),
        ({"EXAMPLE1": "wv_device"}, False),
    ],
)
def test_both_systems_need_a_device_each(monkeypatch, mapping, both):
    monkeypatch.setattr(handlers.config, "cdm", mapping, raising=False)
    assert choose_cdm(handlers.config.cdm, "EXAMPLE1").both is both


@pytest.mark.parametrize("cdm_type", [5, ["playready"], {"a": 1}])
def test_a_cdm_type_that_is_not_a_string_takes_the_first_listed_device(monkeypatch, cdm_type):
    monkeypatch.setattr(handlers.config, "cdm", BOTH, raising=False)
    monkeypatch.setitem(cdm_mod.__dict__, "load_cdm", lambda name, **k: name)
    assert handlers.load_full_cdm("EXAMPLE1", None, cdm_type) == "wv_device"


def _reply_then_licence(monkeypatch, track, drm_type, loaded=None):
    """The tracks reply's server_cdm_type, then the system the single route licenses ``track`` with for ``drm_type``."""
    from unshackle.core.api import session_store as store_mod
    from unshackle.core.tracks import Tracks

    monkeypatch.setattr(store_mod.bus, "publish", lambda topic, data: None)
    service = type(
        "EXAMPLE",
        (),
        {
            "session": SimpleNamespace(headers={}, cookies=[]),
            "ctx": SimpleNamespace(obj=SimpleNamespace(cdm=loaded)),
            "get_tracks": lambda self, title: Tracks([track]),
            "get_chapters": lambda self, title: [],
            "decrypts_samples": lambda self, track: False,
            "fairplay_bridge": lambda self: None,
            "get_widevine_service_certificate": lambda self, **k: None,
            "get_widevine_license": lambda self, **k: b"",
            "get_playready_license": lambda self, **k: b"",
        },
    )()

    async def run():
        store = store_mod.get_session_store()
        entry = await store.create(service_tag="EXAMPLE", service_instance=service, session_id="head", owner_key=None)
        entry.presence.attached()
        entry.title_map = {"t1": "Title"}
        entry.licensing = LicensingMode(Licensor.SERVER_CDM)
        try:
            reply = json.loads((await handlers.session_tracks_handler({"title_id": "t1"}, "head")).body)
            body = {"track_id": str(track.id), "mode": "server_cdm", "drm_type": drm_type}
            licence = json.loads((await handlers.session_license_handler(body, "head")).body)
            return reply["server_cdm_type"], licence["drm_type"]
        finally:
            await store.delete("head")

    return asyncio.run(run())


def _video(*drm):
    from langcodes import Language

    from unshackle.core.tracks import Track, Video

    return Video(
        url="https://example.com/v.mpd",
        language=Language.get("en"),
        descriptor=Track.Descriptor.URL,
        codec=Video.Codec.AVC,
        range_=Video.Range.SDR,
        width=1920,
        height=1080,
        id_="vid",
        drm=list(drm),
    )


def test_the_tracks_reply_names_the_licence_head_of_a_dual_entry_against_the_client(env, monkeypatch):
    monkeypatch.setattr(
        handlers.config, "cdm", {"EXAMPLE": {"widevine": "wv_dev", "playready": "pr_dev"}}, raising=False
    )
    loaded = SimpleNamespace(is_playready=True)

    assert _reply_then_licence(monkeypatch, _video(_pr_drm(), _wv_drm()), "widevine", loaded) == ("playready",) * 2


def test_the_tracks_reply_names_the_licence_head_without_a_mapping_against_the_client(env, monkeypatch):
    """With no mapping a system the tracks carry goes before a client choice they do not carry."""
    monkeypatch.setattr(handlers.config, "cdm", {}, raising=False)
    tier = KeyPolicy({"server_cdm": True, "devices": ["wv_dev"], "playready_devices": ["pr_dev"]})
    monkeypatch.setattr(handlers, "request_policy", lambda request: tier)

    assert _reply_then_licence(monkeypatch, _video(_pr_drm()), "widevine") == ("playready",) * 2
