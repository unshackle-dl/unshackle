"""A bare UTF-16LE WRMHEADER licenses on both server CDM routes and meets the client PSSH check like its wrapped form."""

import base64
import json
from types import SimpleNamespace
from uuid import UUID

import pytest
from pyplayready.system.pssh import PSSH
from pyplayready.system.wrmheader import WRMHeader

import unshackle.core.cdm as cdm_mod
import unshackle.core.cdm.detect as detect_mod
from tests.core.test_playready_bare_header import bare_header
from tests.remote.sessions import session_entry
from unshackle.core.api import handlers, server_keys
from unshackle.core.api.errors import APIError
from unshackle.core.drm import PlayReady
from unshackle.core.remote_protocol import APIErrorCode

pytestmark = pytest.mark.unit

KID = UUID("161219ec3df64e0eadbb3827c0ccc46d")
OTHER_KID = UUID("43de497c6d1945f49acc2951696ec628")
KEY = "11" * 16


def bare(kid: UUID) -> str:
    """Base64 of a bare v4.0 WRMHEADER that names ``kid``."""
    return bare_header("4.0.0.0", kid)


def wrapped(kid: UUID) -> str:
    """The same header in a PlayReady Object."""
    return PlayReady.pro_b64_for(WRMHeader(base64.b64decode(bare(kid))))


FORMS = pytest.mark.parametrize("form", [bare, wrapped], ids=["bare", "wrapped"])


@FORMS
def test_pssh_kids_reads_both_forms(form):
    assert server_keys.pssh_kids(form(KID), "playready") == {KID}


@FORMS
def test_the_client_pssh_check_passes_and_refuses_both_forms_alike(form):
    track = SimpleNamespace(id="vid", drm=[PlayReady.from_pssh_b64(bare(KID))])

    server_keys.require_track_pssh(track, form(KID), "playready")
    with pytest.raises(APIError) as refused:
        server_keys.require_track_pssh(track, form(OTHER_KID), "playready")

    assert refused.value.error_code is APIErrorCode.FORBIDDEN


class FakeCdm:
    """A PlayReady CDM that licenses ``KID`` for any header that names it."""

    def __init__(self):
        self.headers: list[WRMHeader] = []

    def open(self):
        return b"session"

    def get_license_challenge(self, session_id, header):
        self.headers.append(header)
        return "CHAL"

    def parse_license(self, session_id, licence):
        pass

    def get_keys(self, session_id):
        named = any(KID in PlayReady.header_kids(header) for header in self.headers)
        return [SimpleNamespace(key_id=KID, key=bytes.fromhex(KEY))] if named else []

    def close(self, session_id):
        pass


class Service:
    """A service whose PlayReady licence notes the PSSH it was given."""

    def __init__(self):
        self.pssh: list[str] = []

    def fairplay_bridge(self) -> None:
        return None

    def get_playready_license(self, *, challenge, title, track, pssh_b64=None):
        self.pssh.append(pssh_b64)
        return "<License>stand-in</License>"


@pytest.fixture
def licence(monkeypatch):
    cdm, service = FakeCdm(), Service()
    monkeypatch.setitem(cdm_mod.__dict__, "load_cdm", lambda *a, **k: cdm)
    monkeypatch.setattr(detect_mod, "is_playready_cdm", lambda c: c is cdm)
    monkeypatch.setattr(handlers, "ensure_track_drm", lambda track, session=None, init_data=None, **_: None)
    monkeypatch.setattr(server_keys, "ensure_track_drm", lambda track, session=None, init_data=None, **_: None)
    monkeypatch.setattr(server_keys, "resolve_device_name", lambda *a, **k: "dev")
    monkeypatch.setattr(server_keys, "check_vaults", lambda kids, name, **_: None)
    monkeypatch.setattr(server_keys, "cache_to_vaults", lambda keys, name, **_: None)
    monkeypatch.setattr(server_keys, "find_title_for_track", lambda tid, session: SimpleNamespace())
    monkeypatch.setattr(server_keys, "detect_cdm_type_for_service", lambda tag, cfg, client=None: "playready")
    monkeypatch.setattr(server_keys, "fetch_init_segment", lambda track, sess: None)
    monkeypatch.setattr(handlers.config, "serve", {"users": {}}, raising=False)

    def post(data, track):
        session = session_entry(service_tag="EX", service_instance=service, tracks={"vid": track})

        async def get_session(sid, req):
            return session

        monkeypatch.setattr(handlers, "get_validated_session", get_session)
        return handlers.session_license_handler({"mode": "server_cdm", "drm_type": "playready", **data}, "sess", None)

    return SimpleNamespace(post=post, cdm=cdm, service=service)


def assert_licensed(licence, keys):
    assert keys == {KID.hex: KEY}
    assert [PlayReady.header_kids(header) for header in licence.cdm.headers] == [[KID]]
    assert licence.service.pssh and all(b64 != bare(KID) and PSSH(b64).wrm_headers for b64 in licence.service.pssh)


async def test_the_single_route_licenses_a_bare_client_pssh(licence):
    track = SimpleNamespace(id="vid", drm=[PlayReady.from_pssh_b64(bare(KID))])

    resp = await licence.post({"track_id": "vid", "pssh": bare(KID)}, track)

    assert_licensed(licence, json.loads(resp.body)["keys"])


async def test_the_batch_route_licenses_a_track_that_holds_a_bare_header(licence):
    drm = PlayReady.from_pssh_b64(bare(KID))
    drm.data["pssh_b64"] = bare(KID)
    track = SimpleNamespace(id="vid", drm=[drm])

    resp = await licence.post({"track_ids": ["vid"]}, track)

    assert_licensed(licence, json.loads(resp.body)["keys"]["vid"])
