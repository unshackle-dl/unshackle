"""Server key resolution for a track and a batch: the vault, the licence cap and the server CDM."""

from types import SimpleNamespace
from uuid import UUID

import pytest
from pywidevine.pssh import PSSH

from tests.core.key_resolver import MemoryVault, StandInCdm, vaults_of
from tests.remote.sessions import session_entry
from unshackle.core.api import server_keys
from unshackle.core.api.key_policy import KeyPolicy
from unshackle.core.api.server_keys import ServerKeys
from unshackle.core.config import config
from unshackle.core.drm import Widevine
from unshackle.core.remote_protocol import LicensingMode, Licensor
from unshackle.core.tracks import Audio, Video

pytestmark = pytest.mark.unit

KID = UUID("161219ec3df64e0eadbb3827c0ccc46d")
INIT_KID = UUID("75982fac2cd8412a990a59c0ef2d4bb1")
CAP_DETAILS = {"reason": "server_cdm_max_height", "max_height": 1080}
CAPPED = LicensingMode(Licensor.SERVER_CDM, 1080)


def pssh(kid):
    return PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[kid])


INIT = pssh(INIT_KID).dump()


class Service:
    """A service whose licence writes a key for the first KID of the track's current DRM onto that DRM."""

    def __init__(self):
        self.licensed = []

    def fairplay_bridge(self):
        return None

    def get_widevine_service_certificate(self, **_):
        return None

    def get_widevine_license(self, *, challenge, title, track):
        drm = track.drm[0]
        self.licensed.append(drm.kids[0])
        drm.content_keys[drm.kids[0]] = drm.kids[0].hex[::-1]
        return b"stand-in"


def media(kind, tid, drm, **attrs):
    track = kind.__new__(kind)
    track.id, track.drm, track.drm_preference = tid, drm, None
    for name, value in attrs.items():
        setattr(track, name, value)
    return track


@pytest.fixture
def server(monkeypatch):
    """A ServerKeys over a memory vault and a stand-in CDM, for a session whose server CDM caps at 1080p."""
    monkeypatch.setattr(config, "cdm", {}, raising=False)
    vault = MemoryVault()
    service = Service()

    def keys(licensing=CAPPED):
        session = session_entry(service_instance=service, licensing=licensing)
        shared = {"vaults": vaults_of(vault, service="SVC"), ("cdm", "dev"): StandInCdm()}
        return ServerKeys(session, KeyPolicy({"devices": ["dev"]}), shared)

    return SimpleNamespace(keys=keys, vault=vault, service=service)


def test_a_key_missing_from_the_manifest_pssh_comes_from_the_init_segment_pssh(server):
    manifest = [Widevine(pssh=pssh(KID))]
    track = media(Video, "vid", manifest, height=1080, width=1920)

    result = server.keys(LicensingMode(Licensor.SERVER_CDM)).resolve_track(track, None, ["widevine"], INIT_KID, INIT)

    assert result.keys == {INIT_KID.hex: INIT_KID.hex[::-1]}
    assert result.refusal is None and result.drm_type == "widevine"
    assert result.pssh == track.drm[0].pssh.dumps() != manifest[0].pssh.dumps()
    assert server.service.licensed == [KID, INIT_KID]


def test_a_refusal_stays_when_the_init_segment_pssh_also_has_no_vault_key(server):
    manifest = [Widevine(pssh=pssh(KID))]
    track = media(Video, "vid", manifest, height=2160, width=3840)
    keys = server.keys()

    result = keys.resolve_track(track, None, ["widevine"], INIT_KID, INIT)

    assert result.refusal == CAP_DETAILS and result.keys == {}
    assert track.drm is manifest
    assert server.service.licensed == [] and not keys.keys_by_pssh


def test_a_vault_key_serves_a_track_above_the_cap(server):
    server.vault.keys[INIT_KID] = "v" * 32
    track = media(Video, "vid", [Widevine(pssh=pssh(KID))], height=2160, width=3840)

    result = server.keys().resolve_track(track, None, ["widevine"], INIT_KID, INIT)

    assert result.refusal is None
    assert result.keys == {INIT_KID.hex: "v" * 32}
    assert result.sources == {INIT_KID.hex: "memory"}


def test_a_capped_track_leaves_its_pssh_to_a_sibling_under_the_cap(server):
    shared = [Widevine(pssh=pssh(KID))]
    keys = server.keys()

    capped = keys.resolve_track(media(Video, "vid", shared, height=2160, width=3840), None, ["widevine"], None)
    audio = keys.resolve_track(media(Audio, "aud", shared), None, ["widevine"], None)

    assert capped.refusal == CAP_DETAILS and capped.keys == {}
    assert audio.refusal is None
    assert audio.keys == {KID.hex: KID.hex[::-1]}
    assert server.service.licensed == [KID]


def test_a_batch_keys_each_track_or_says_why_not(server, monkeypatch):
    other = UUID("0123456789abcdef0123456789abcdef")
    server.vault.keys[other] = "a" * 32
    keys = server.keys()
    monkeypatch.setattr(server_keys, "load_server_vaults", lambda name: keys.shared["vaults"])
    session = keys.session
    session.tracks = {
        "vid": media(Video, "vid", [Widevine(pssh=pssh(KID))], height=2160, width=3840, data={}),
        "aud": media(Audio, "aud", [Widevine(pssh=pssh(other))], data={}),
        "sub": media(Audio, "sub", None, data={}),
    }

    batch = server_keys.resolve_batch(session, ["vid", "aud", "sub", "gone"], "widevine", keys.policy)

    assert batch.capped_tracks == {"vid": CAP_DETAILS}
    assert batch.keys == {"aud": {other.hex: "a" * 32}}
    assert batch.vault_keys == [other.hex]
    assert batch.clear_tracks == ["sub"]
    assert batch.drm_types == {"aud": "widevine"} and batch.drm_type == "widevine"
    assert session.served_keys == {other.hex: ("a" * 32, "memory")}
    assert server.service.licensed == []
