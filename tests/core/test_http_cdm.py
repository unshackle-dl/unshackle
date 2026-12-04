"""The shared bookkeeping of the HTTP CDMs: sessions, API cache keys and their merge with licence keys; the key vaults stay with content-key resolution."""

from __future__ import annotations

import base64
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from pywidevine.cdm import Cdm as WidevineCdm
from pywidevine.pssh import PSSH

from tests.core.key_resolver import MemoryVault, key_table, resolver, vaults_of
from tests.core.test_playready_multi_header import _drm, _wrm_header
from unshackle.core.cdm.custom_remote_cdm import CustomRemoteCDM, CustomRemoteCDMExceptions
from unshackle.core.cdm.decrypt_labs_remote_cdm import DecryptLabsRemoteCDM, DecryptLabsRemoteCDMExceptions
from unshackle.core.cdm.http_cdm import HttpCdm, HttpCdmExceptions
from unshackle.core.cdm.loader import load_remote_cdm
from unshackle.core.drm import PlayReady, Widevine

pytestmark = pytest.mark.unit

KID_A = UUID("00112233445566778899aabbccddeeff")
KID_B = UUID("ffeeddccbbaa99887766554433221100")
KEY_A, KEY_B, KEY_X = "01" * 16, "02" * 16, "0f" * 16


class StubCdm(HttpCdm):
    """An adapter whose API answers from fixed lists and records what it was asked."""

    def __init__(
        self,
        cached: list[dict[str, Any]] | None = None,
        licence: list[dict[str, Any]] | None = None,
        device: str = "L3",
    ) -> None:
        super().__init__("https://cdm.example/", device, None, "EXAMPLE", {})
        self.cached = cached
        self.licence = licence or []
        self.challenges = 0
        self.required: list[list[str] | None] = []
        self.bodies: list[dict[str, Any]] = []

    def _request_challenge(
        self,
        session: dict[str, Any],
        body: dict[str, Any],
        license_type: str,
        privacy_mode: bool,
    ) -> bytes:
        self.challenges += 1
        self.required.append(session.get("required_kids"))
        if self.cached is not None and self._take_cached_keys(session, self.cached):
            return b""
        return self._keep_challenge(session, b"challenge", "remote-1")

    def _request_keys(self, session: dict[str, Any], body: dict[str, Any]) -> list[dict[str, Any]]:
        self.bodies.append(body)
        return self.licence


def key(kid: UUID, value: str) -> dict[str, str]:
    return {"kid": kid.hex, "key": value, "type": "CONTENT"}


def widevine(*kids: UUID) -> Widevine:
    return Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=list(kids)), kid=kids[-1])


def playready(*kids: UUID) -> PlayReady:
    return _drm(_wrm_header(*kids))


def licensed(cdm: StubCdm, *kids: UUID) -> dict[UUID, str]:
    """Run one challenge and licence round and return the content keys of the session."""
    session_id = cdm.open()
    cdm.set_required_kids(list(kids), session_id=session_id)
    if cdm.get_license_challenge(session_id, PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=list(kids))):
        cdm.parse_license(session_id, b"licence")
    return {k.kid: k.key.hex() for k in cdm.get_keys(session_id, "CONTENT")}


def test_cached_keys_covering_every_kid_need_no_licence() -> None:
    cdm = StubCdm(cached=[key(KID_A, KEY_A)])
    assert licensed(cdm, KID_A) == {KID_A: KEY_A}
    assert cdm.bodies == []


def test_partial_cached_keys_merge_with_the_licence() -> None:
    cdm = StubCdm(cached=[key(KID_A, KEY_A)], licence=[key(KID_A, KEY_X), key(KID_B, KEY_B)])
    assert licensed(cdm, KID_A, KID_B) == {KID_A: KEY_A, KID_B: KEY_B}
    assert cdm.bodies[0]["session_id"] == "remote-1"


def test_an_unknown_session_raises_the_shared_exception() -> None:
    cdm = StubCdm()
    session_id = cdm.open()
    cdm.close(session_id)
    with pytest.raises(CustomRemoteCDMExceptions.InvalidSession):
        cdm.get_keys(session_id)
    assert CustomRemoteCDMExceptions is DecryptLabsRemoteCDMExceptions is HttpCdmExceptions


def test_widevine_skips_the_licence_when_the_cdm_holds_cached_keys() -> None:
    def licence(**_: Any) -> bytes:
        raise AssertionError("no licence request when the cache holds every key")

    drm = widevine(KID_A)
    cdm = StubCdm(cached=[key(KID_A, KEY_A)])
    drm.get_content_keys(cdm, certificate=lambda **_: None, licence=licence)
    assert drm.content_keys == {KID_A: KEY_A}
    assert cdm.required == [[KID_A.hex]]


@pytest.mark.parametrize(
    ("cdm", "privacy_cert"),
    [
        (DecryptLabsRemoteCDM(secret="s", device_name="L2"), True),
        (DecryptLabsRemoteCDM(secret="s", device_name="L3"), False),
        (CustomRemoteCDM(host="https://cdm.test", device={"name": "L1"}), True),
        (CustomRemoteCDM(host="https://cdm.test", device={"name": "L2"}), False),
    ],
)
def test_only_the_listed_devices_get_the_common_privacy_certificate(cdm: HttpCdm, privacy_cert: bool) -> None:
    session_id = cdm.open()
    cdm.set_service_certificate(session_id, None)
    assert (cdm.get_service_certificate(session_id) is not None) is privacy_cert


class L1StubCdm(StubCdm):
    privacy_cert_devices = ("L3",)

    def __init__(self) -> None:
        super().__init__(licence=[key(KID_A, KEY_A)])
        self.sent: list[dict[str, Any]] = []

    def _request_challenge(self, session: dict[str, Any], body: dict[str, Any], *rest: Any) -> bytes:
        self.sent.append(body)
        return super()._request_challenge(session, body, *rest)


def test_widevine_gives_a_listed_device_the_common_privacy_certificate_when_the_service_has_none() -> None:
    drm = widevine(KID_A)
    cdm = L1StubCdm()
    drm.get_content_keys(cdm, certificate=lambda **_: None, licence=lambda **_: b"licence")
    assert base64.b64decode(cdm.sent[0]["service_certificate"]) == base64.b64decode(WidevineCdm.common_privacy_cert)
    assert drm.content_keys == {KID_A: KEY_A}


SYSTEMS = pytest.mark.parametrize(
    ("make_drm", "device"), [(widevine, "L3"), (playready, "SL3000")], ids=["widevine", "playready"]
)


def resolve(drm: Widevine | PlayReady, cdm: StubCdm, vaults: Any, track_kid: UUID) -> int:
    """License ``drm`` for ``track_kid`` as dl does and return the number of licence requests to the service."""
    keys = resolver(vaults, cdm=cdm)
    sent: list[int] = []

    def licence(**_: Any) -> str:
        sent.append(1)
        return "<License>licence</License>"

    keys.service.get_widevine_license = keys.service.get_playready_license = licence
    keys.licence_for(SimpleNamespace(drm=[drm]), None, key_table(), False)(drm, track_kid=track_kid)
    keys.wait_vault_writes()
    return len(sent)


@SYSTEMS
def test_each_vault_is_asked_once_and_gets_one_push(make_drm: Callable[..., Any], device: str) -> None:
    stores = [
        MemoryVault(name="local"),
        MemoryVault(local=False, name="remote"),
        MemoryVault(local=False, name="other"),
    ]
    vaults = vaults_of(*stores)
    cdm = StubCdm(licence=[key(KID_A, KEY_A)], device=device)
    assert resolve(make_drm(KID_A), cdm, vaults, KID_A) == 1
    for store in stores:
        assert store.asked == [KID_A], store.name
        assert store.pushes == [{KID_A: KEY_A}], store.name


@SYSTEMS
def test_a_vault_key_no_decode_proved_is_in_no_push(make_drm: Callable[..., Any], device: str) -> None:
    stores = [MemoryVault(name="local"), MemoryVault({KID_A: KEY_X}, local=False, name="remote")]
    stores.append(MemoryVault(local=False, name="other"))
    vaults = vaults_of(*stores)
    cdm = StubCdm(licence=[key(KID_B, KEY_B)], device=device)
    drm = make_drm(KID_A, KID_B)
    assert resolve(drm, cdm, vaults, KID_B) == 1
    assert drm.content_keys == {KID_A: KEY_X, KID_B: KEY_B}
    assert [push for store in stores for push in store.pushes if KID_A in push] == []


@SYSTEMS
def test_a_vault_key_and_the_api_cache_covering_the_track_send_no_licence(
    make_drm: Callable[..., Any], device: str
) -> None:
    vaults = vaults_of(MemoryVault(name="local"), MemoryVault({KID_A: KEY_A}, local=False, name="remote"))
    cdm = StubCdm(cached=[key(KID_B, KEY_B)], licence=[key(KID_A, KEY_A), key(KID_B, KEY_B)], device=device)
    drm = make_drm(KID_A, KID_B)
    assert resolve(drm, cdm, vaults, KID_B) == 0
    assert drm.content_keys == {KID_A: KEY_A, KID_B: KEY_B}
    assert cdm.required == [[KID_B.hex]]


@SYSTEMS
def test_a_licence_without_the_vault_kid_is_not_sent_again(make_drm: Callable[..., Any], device: str) -> None:
    vaults = vaults_of(MemoryVault({KID_B: KEY_B}, name="local"))
    cdm = StubCdm(licence=[key(KID_A, KEY_A)], device=device)
    drm = make_drm(KID_A, KID_B)
    assert resolve(drm, cdm, vaults, KID_A) == 1
    assert drm.content_keys == {KID_A: KEY_A, KID_B: KEY_B}


def test_a_caching_block_in_a_remote_cdm_entry_still_loads() -> None:
    entry = {"type": "custom_api", "host": "https://cdm.example", "caching": {"enabled": True, "use_vaults": True}}
    cdm = load_remote_cdm("EXAMPLE_CDM", entry, "widevine", "EXAMPLE")
    assert isinstance(cdm, CustomRemoteCDM)


def test_playready_keeps_its_required_kids_when_every_kid_is_known() -> None:
    drm = playready(KID_A)
    drm.content_keys[KID_A] = KEY_A
    cdm = StubCdm(cached=[], licence=[key(KID_A, KEY_A)], device="SL3000")
    drm._license_header(cdm, drm.pssh.wrm_headers[0], drm.pssh_b64, [KID_A], lambda **_: "<License>licence</License>")
    assert cdm.required == [[KID_A.hex]]
