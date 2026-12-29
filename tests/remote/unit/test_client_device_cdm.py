"""A remote client's own CDM behind the server's stand-in: the relay, the key policy and the config overlay."""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import click
import pytest
from pywidevine import Cdm, DeviceTypes
from pywidevine.pssh import PSSH

from tests.remote.key_source import remote_session
from tests.remote.sessions import hold_session, launch_session, session_entry, stub_validated_session
from unshackle.core.api import handlers, key_policy, server_keys
from unshackle.core.api.errors import APIError
from unshackle.core.api.input_bridge import InputBridge
from unshackle.core.cdm.client_relay import ClientDeviceCdm, answer_cdm_call
from unshackle.core.remote_protocol import APIErrorCode, LicensingMode, Licensor

pytestmark = pytest.mark.unit

MSL_PSSH = PSSH("AAAANHBzc2gAAAAA7e+LqXnWSs6jyCfc1R0h7QAAABQIARIQAAAAAAPSZ0kAAAAAAAAAAA==")
SESSION_KID = UUID("00000000-03d2-6749-0000-000000000000")
CONTENT_KID = UUID("11111111-2222-3333-4444-555555555555")


class FakeWidevineCdm:
    """Records the calls a relayed exchange makes on the client's device."""

    is_playready = False

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.closed: list[bytes] = []

    def open(self) -> bytes:
        return b"local-session"

    def close(self, session_id: bytes) -> None:
        self.closed.append(session_id)

    def set_service_certificate(self, session_id: bytes, certificate: str) -> None:
        self.calls.append(("certificate", certificate))

    def get_license_challenge(self, session_id: bytes, pssh: PSSH, license_type: str, privacy_mode: bool) -> bytes:
        self.calls.append(("challenge", pssh.dumps(), license_type, privacy_mode))
        return b"challenge-bytes"

    def parse_license(self, session_id: bytes, license_message: bytes) -> None:
        self.calls.append(("license", license_message))

    def get_keys(self, session_id: bytes) -> list[Any]:
        return [
            SimpleNamespace(kid=SESSION_KID, type="OPERATOR_SESSION", key=b"\x01" * 16, permissions=["allow_encrypt"]),
            SimpleNamespace(kid=CONTENT_KID, type="CONTENT", key=b"\x02" * 16, permissions=[]),
        ]


class DirectBridge:
    """Answers each call at once on the client's CDM, as the client's session channel would."""

    def __init__(self, cdm: Any) -> None:
        self.cdm = cdm
        self.sessions: dict[str, bytes] = {}

    def request_cdm(self, call: dict[str, Any]) -> dict[str, Any]:
        return json.loads(json.dumps(answer_cdm_call(self.cdm, json.loads(json.dumps(call)), self.sessions)))


def test_a_key_exchange_through_the_stand_in_returns_only_session_keys() -> None:
    device = FakeWidevineCdm()
    cdm = ClientDeviceCdm(DirectBridge(device), is_playready=False, security_level=1, system_id=4464)

    session_id = cdm.open()
    cdm.set_service_certificate(session_id, "Q0VSVA==")
    challenge = cdm.get_license_challenge(session_id, MSL_PSSH, "OFFLINE", True)
    cdm.parse_license(session_id, b"licence")
    keys = cdm.get_keys(session_id)

    assert challenge == b"challenge-bytes"
    assert device.calls == [
        ("certificate", "Q0VSVA=="),
        ("challenge", MSL_PSSH.dumps(), "OFFLINE", True),
        ("license", b"licence"),
    ]
    assert [(k.kid, k.type, k.key, k.permissions) for k in keys] == [
        (SESSION_KID, "OPERATOR_SESSION", b"\x01" * 16, ["allow_encrypt"])
    ]


def test_the_client_refuses_to_hand_over_playready_keys() -> None:
    device = SimpleNamespace(is_playready=True)
    answer = answer_cdm_call(device, {"op": "keys", "session": "x", "license": "bGljZW5jZQ=="}, {})
    assert "stay on this machine" in answer["error"]


def test_the_client_refuses_a_challenge_for_the_other_drm_system() -> None:
    answer = answer_cdm_call(FakeWidevineCdm(), {"op": "challenge", "drm": "playready", "init_data": "<x/>"}, {})
    assert "not a playready device" in answer["error"]


def test_the_overlay_keeps_only_the_client_identity() -> None:
    server = {"esn": "SERVER", "Kpe": "server-kpe", "esn_map": {7000: "server-template"}, "endpoints": {"a": "b"}}
    merged, identity = handlers.client_config_overlay(
        server,
        ("esn", "Kpe", "Kph", "esn_map"),
        {"esn": "CLIENT", "esn_map": {"4464": "client-template"}, "endpoints": {"a": "evil"}},
    )
    assert identity is True
    assert merged == {
        "esn": "CLIENT",
        "esn_map": {7000: "server-template", "4464": "client-template"},
        "endpoints": {"a": "b"},
    }


def test_the_overlay_keeps_the_server_identity_when_the_client_sends_none() -> None:
    server = {"esn": "SERVER", "Kph": "k", "esn_map": {7000: "t"}, "other": 1}
    merged, identity = handlers.client_config_overlay(server, ("esn", "Kph", "esn_map"), {"esn_map": {"1": "c"}})
    assert identity is False
    assert merged == {"esn": "SERVER", "Kph": "k", "esn_map": {7000: "t", "1": "c"}, "other": 1}


def test_the_overlay_names_the_ignored_keys_in_one_short_log_line(caplog: pytest.LogCaptureFixture) -> None:
    keys = [f"k{n}" for n in range(1000)]
    handlers.client_config_overlay({}, ("esn",), {"esn": "CLIENT", "preferences": {}, **dict.fromkeys(keys, "")})
    [line] = caplog.messages
    assert line == f"Ignoring service_config.{', '.join(keys)[:2000]}: the service does not take it from a client"


@pytest.mark.parametrize("supplied", [["esn"], {"esn": ["a"]}, {"esn": {"k": {"nested": 1}}}, {"esn": "x" * 20000}])
def test_the_overlay_rejects_ill_formed_client_config(supplied: Any) -> None:
    with pytest.raises(APIError):
        handlers.client_config_overlay({}, ("esn",), supplied)


def test_a_relaying_client_gets_a_stand_in_with_its_device_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    built: dict = {}

    class Declares:
        CLIENT_CONFIG = ("esn",)

    monkeypatch.setattr(key_policy, "load_service_config", lambda tag: {"esn": "SERVER"})
    monkeypatch.setattr(
        handlers,
        "served_context",
        lambda obj, plan, keys: built.update(cdm=obj.cdm, config=obj.config, params={**plan.params, **keys}),
    )
    monkeypatch.setattr(handlers.Services, "load", lambda tag: Declares)
    monkeypatch.setattr(handlers, "instantiate_service", lambda *a, **k: SimpleNamespace())

    data = {
        "cdm_type": "widevine",
        "cdm_security_level": 1,
        "cdm_system_id": 4464,
        "cdm_device_type": "ANDROID",
        "service_config": {"esn": "CLIENT"},
    }
    bridge = InputBridge()
    launch_session("EXAMPLE1", "t", data, licensor=Licensor.CLIENT_DEVICE, input_bridge=bridge)

    cdm = built["cdm"]
    assert isinstance(cdm, ClientDeviceCdm)
    assert (cdm.is_playready, cdm.security_level, cdm.system_id, cdm.device_type) == (
        False,
        1,
        4464,
        DeviceTypes.ANDROID,
    )
    assert cdm.bridge is bridge
    assert built["config"] == {"esn": "CLIENT"}
    assert built["params"]["client_identity"] is True


def test_a_lent_device_session_never_licenses_live() -> None:
    refusal = server_keys.live_licence_refusal(session_entry(licensing=LicensingMode(Licensor.LENT_DEVICE)), object())
    assert refusal is not None
    assert refusal.details == {"reason": "server_device"}


class RelayService:
    """Records each callback. Its certificate callback answers through its licence callback, as some services do."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes | str]] = []

    def get_widevine_service_certificate(self, *, challenge: bytes, **_: Any) -> bytes:
        self.calls.append(("certificate", challenge))
        return self.get_widevine_license(challenge=challenge)

    def get_widevine_license(self, *, challenge: bytes, **_: Any) -> bytes:
        self.calls.append(("widevine", challenge))
        return b"LIC"

    def get_playready_license(self, *, challenge: str, **_: Any) -> str:
        self.calls.append(("playready", challenge))
        return "LIC"


def relay_service(monkeypatch: pytest.MonkeyPatch, licensor: Licensor) -> RelayService:
    """The service of a validated session of *licensor* with one track, "vid"."""
    service = RelayService()
    tracks = {"vid": SimpleNamespace(id="vid", drm=[])}
    stub_validated_session(
        monkeypatch, session_entry(licensing=LicensingMode(licensor), service_instance=service, tracks=tracks)
    )
    return service


def relay_request(drm_type: str, challenge: bytes, certificate: bool) -> Any:
    return {
        "track_id": "vid",
        "drm_type": drm_type,
        "challenge": base64.b64encode(challenge).decode(),
        "is_certificate": certificate,
    }


@pytest.mark.parametrize(
    ("drm_type", "challenge", "certificate"),
    [
        pytest.param("playready", b"<challenge/>", True, id="playready-marked-certificate"),
        pytest.param("playready", Cdm.service_certificate_challenge, True, id="playready-certificate-bytes"),
        pytest.param("widevine", b"licence-challenge", True, id="widevine-marked-certificate"),
        pytest.param("widevine", Cdm.service_certificate_challenge + b"\x00", True, id="widevine-longer-request"),
        pytest.param("widevine", Cdm.service_certificate_challenge, False, id="widevine-unmarked"),
    ],
)
async def test_a_lent_device_session_relays_no_licence_challenge(
    monkeypatch: pytest.MonkeyPatch, drm_type: str, challenge: bytes, certificate: bool
) -> None:
    service = relay_service(monkeypatch, Licensor.LENT_DEVICE)
    with pytest.raises(APIError) as caught:
        await handlers.session_license_handler(relay_request(drm_type, challenge, certificate), "sess")
    assert service.calls == []
    assert caught.value.error_code is APIErrorCode.SERVER_CDM_CAPPED
    assert caught.value.details == {"reason": "server_device"}


def test_a_lent_device_session_relays_the_certificate_request_of_the_client(monkeypatch: pytest.MonkeyPatch) -> None:
    service = relay_service(monkeypatch, Licensor.LENT_DEVICE)
    client: Any = remote_session(None, {})
    client.client = SimpleNamespace(
        post=lambda route, body: json.loads(asyncio.run(handlers.session_license_handler(body, "sess")).text or "")
    )
    request = Cdm.service_certificate_challenge
    track: Any = SimpleNamespace(id="vid")
    assert client.get_widevine_service_certificate(challenge=request, title=None, track=track) == b"LIC"
    assert service.calls == [("certificate", request), ("widevine", request)]


@pytest.mark.parametrize(
    ("drm_type", "certificate", "callback"),
    [
        ("widevine", True, "certificate"),
        ("widevine", False, "widevine"),
        ("playready", True, "playready"),
        ("playready", False, "playready"),
    ],
)
async def test_a_client_device_session_relays_each_challenge(
    monkeypatch: pytest.MonkeyPatch, drm_type: str, certificate: bool, callback: str
) -> None:
    service = relay_service(monkeypatch, Licensor.CLIENT_DEVICE)
    await handlers.session_license_handler(relay_request(drm_type, b"challenge", certificate), "sess")
    assert service.calls[0][0] == callback


def test_a_vault_only_miss_raises_the_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_keys, "check_vaults", lambda kids, service, **_: None)
    monkeypatch.setattr(handlers, "ensure_track_drm", lambda *a, **k: None)
    monkeypatch.setattr(server_keys, "ensure_track_drm", lambda *a, **k: None)
    refusal = server_keys.live_licence_refusal(session_entry(licensing=LicensingMode(Licensor.LENT_DEVICE)), object())
    with pytest.raises(APIError) as caught:
        server_keys.handle_single_server_cdm(
            SimpleNamespace(),
            None,
            SimpleNamespace(drm=[]),
            MSL_PSSH.dumps(),
            "widevine",
            None,
            refusal=refusal,
            vault_only=True,
        )
    assert caught.value is refusal


def test_a_vault_only_hit_needs_no_server_device(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        server_keys, "check_vaults", lambda kids, service, **_: ({SESSION_KID.hex: "k"}, {SESSION_KID.hex: "v"})
    )
    monkeypatch.setattr(handlers, "ensure_track_drm", lambda *a, **k: None)
    monkeypatch.setattr(server_keys, "ensure_track_drm", lambda *a, **k: None)
    monkeypatch.setattr(
        server_keys, "resolve_device_name", lambda *a, **k: pytest.fail("a vault-only lookup loads no device")
    )
    sources: dict = {}
    keys = server_keys.handle_single_server_cdm(
        SimpleNamespace(), None, SimpleNamespace(drm=[]), MSL_PSSH.dumps(), "widevine", None, sources, vault_only=True
    )
    assert keys == {SESSION_KID.hex: "k"} and sources == {SESSION_KID.hex: "v"}


def test_the_client_stops_with_a_clear_message_when_no_vault_has_the_key() -> None:
    from unshackle.core.remote_service import RemoteService

    svc = object.__new__(RemoteService)
    with pytest.raises(click.ClickException, match="in no vault"):
        svc.license_locally(SimpleNamespace(id="vid", drm=None), {"reason": "server_device"})


class ClosingBridge(DirectBridge):
    """A client whose unshackle predates the ``close`` call, so it refuses it."""

    def request_cdm(self, call: dict[str, Any]) -> dict[str, Any]:
        if call["op"] == "close":
            raise RuntimeError("The client's CDM refused the call: unknown CDM call 'close'")
        return super().request_cdm(call)


def test_closing_the_stand_in_session_closes_the_client_session() -> None:
    device = FakeWidevineCdm()
    bridge = DirectBridge(device)
    cdm = ClientDeviceCdm(bridge, is_playready=False)

    session_id = cdm.open()
    cdm.get_license_challenge(session_id, MSL_PSSH)
    cdm.close(session_id)

    assert device.closed == [b"local-session"]
    assert bridge.sessions == {}


def test_a_client_that_refuses_close_does_not_stop_the_service() -> None:
    device = FakeWidevineCdm()
    cdm = ClientDeviceCdm(ClosingBridge(device), is_playready=False)

    session_id = cdm.open()
    cdm.get_license_challenge(session_id, MSL_PSSH)
    cdm.close(session_id)
    cdm.close(cdm.open())

    assert cdm.get_keys(session_id) == []


def test_a_lent_device_gives_the_service_the_server_config_back(monkeypatch: pytest.MonkeyPatch) -> None:
    built: dict = {}
    server_device = object()

    class Declares:
        CLIENT_CONFIG = ("esn", "esn_map")

    monkeypatch.setattr(
        key_policy, "load_service_config", lambda tag: {"esn": "SERVER", "esn_map": {7000: "s"}, "other": 1}
    )
    monkeypatch.setattr(handlers, "load_full_cdm", lambda *a: server_device)
    monkeypatch.setattr(handlers, "served_context", lambda obj, *a: built.update(cdm=obj.cdm, config=obj.config))
    monkeypatch.setattr(handlers.Services, "load", lambda tag: Declares)
    monkeypatch.setattr(handlers, "instantiate_service", lambda *a, **k: SimpleNamespace())

    data = {"cdm_type": "widevine", "service_config": {"esn": "CLIENT", "esn_map": {"1": "c"}}}
    launch_session("EXAMPLE1", "t", data, licensor=Licensor.CLIENT_DEVICE)
    service_config = built["config"]
    assert service_config["esn"] == "CLIENT"

    assert built["cdm"].lend_server_device() is server_device
    assert service_config == {"esn": "SERVER", "esn_map": {7000: "s"}, "other": 1}


@click.command()
@click.option("--server-side", is_flag=True, default=False)
def server_side_cli(server_side: bool) -> None: ...


class ServerSideService:
    SERVER_DEVICE_OPTIONS = ("server_side",)
    cli = server_side_cli


@pytest.mark.parametrize(
    ("entry", "client_type", "server_side", "client_device", "loaded"),
    [
        pytest.param({"playready": "pr", "widevine": "wv"}, "widevine", True, False, "pr", id="server-cdm-session"),
        pytest.param({"widevine": "wv", "playready": "pr"}, "playready", True, False, "wv", id="first-listed-wins"),
        pytest.param({"playready": "pr", "widevine": "wv"}, "widevine", False, False, "wv", id="follows-the-client"),
        pytest.param({"playready": "pr", "widevine": "wv"}, "widevine", True, True, "pr", id="lent-device"),
    ],
)
def test_a_server_device_option_takes_the_first_listed_device_of_a_dual_entry(
    monkeypatch: pytest.MonkeyPatch, entry: dict, client_type: str, server_side: bool, client_device: bool, loaded: str
) -> None:
    built: dict = {}
    devices: list = []
    monkeypatch.setattr(handlers.config, "cdm", {"EXAMPLE1": entry}, raising=False)
    monkeypatch.setattr(handlers, "device_system", lambda name, cfg: {"wv": "widevine", "pr": "playready"}[name])
    monkeypatch.setattr(server_keys, "device_system", lambda name, cfg: {"wv": "widevine", "pr": "playready"}[name])
    monkeypatch.setattr("unshackle.core.cdm.load_cdm", lambda name, **k: devices.append(name))
    monkeypatch.setattr(handlers, "served_context", lambda obj, *a: built.update(cdm=obj.cdm))
    monkeypatch.setattr(handlers.Services, "load", lambda tag: ServerSideService)
    monkeypatch.setattr(handlers, "instantiate_service", lambda *a, **k: SimpleNamespace())

    data = {"cdm_type": client_type, "service_params": {"server_side": server_side}}
    launch_session("EXAMPLE1", "t", data, licensor=Licensor.CLIENT_DEVICE if client_device else Licensor.SERVER_CDM)
    if client_device:
        built["cdm"].lend_server_device()
    assert devices == [loaded]


@pytest.mark.parametrize(("server_side", "cdm_type"), [(True, None), (False, "widevine")])
def test_a_track_listing_with_a_server_device_option_ignores_the_client_system(
    monkeypatch: pytest.MonkeyPatch, server_side: bool, cdm_type: str | None
) -> None:
    loaded: list = []
    service = SimpleNamespace(authenticate=lambda cookies, credential: None)
    monkeypatch.setattr(key_policy, "load_service_config", lambda tag: {})
    monkeypatch.setattr(handlers, "resolve_handler_proxy", lambda *a: (None, []))
    monkeypatch.setattr(handlers, "resolve_server_account", lambda *a: None)
    monkeypatch.setattr(handlers, "server_login_material", lambda *a: (None, None))
    monkeypatch.setattr(handlers, "load_full_cdm", lambda service, profile, cdm_type, cfg: loaded.append(cdm_type))
    monkeypatch.setattr(handlers, "served_context", lambda *a: None)
    monkeypatch.setattr(handlers.Services, "load", lambda tag: ServerSideService)
    monkeypatch.setattr(handlers, "instantiate_service", lambda *a, **k: service)

    data = {"cdm_type": "widevine", "service_params": {"server_side": server_side}}
    handlers.launch_served(handlers.LIST, data, "EXAMPLE1", "t", None)
    assert loaded == [cdm_type]


def lent_device_session() -> Any:
    return session_entry(
        licensing=LicensingMode(Licensor.LENT_DEVICE),
        client_auth=True,
        cache_tag="_sessions/abc/sid/EXAMPLE1",
        service_instance=SimpleNamespace(
            session=SimpleNamespace(
                headers={"Authorization": "Bearer server", "User-Agent": "ua"},
                cookies=[SimpleNamespace(name="account", value="client")],
            )
        ),
    )


def test_a_lent_device_session_returns_no_cache_at_the_end(monkeypatch: pytest.MonkeyPatch) -> None:
    from unshackle.core.api import session_store

    session = lent_device_session()

    async def validated(session_id: str, request: Any, needs_channel: bool = True) -> Any:
        return session

    monkeypatch.setattr(handlers, "get_validated_session", validated)
    monkeypatch.setattr(session_store, "get_session_store", session_store.SessionStore)
    monkeypatch.setattr(handlers, "collect_cache_files", lambda tag, withhold=(): {"MSL/server-esn": "tokens"})

    response = asyncio.run(handlers.session_delete_handler("sid", None))

    assert "cache" not in json.loads(response.body)


def test_a_lent_device_session_keeps_its_auth_headers_and_track_secrets() -> None:
    session = lent_device_session()

    headers, cookies = handlers.client_session_auth(session)

    assert headers == {"User-Agent": "ua"}
    assert handlers.cookie_values(cookies) == {"account": "client"}
    assert handlers.scrub_track_data({"token": "server", "id": 1}, session) == {"id": 1}


def test_a_lent_device_without_the_vault_grant_asks_the_server_for_no_key() -> None:
    import logging

    from unshackle.core.remote_service import RemoteService

    svc = object.__new__(RemoteService)
    svc.log = logging.getLogger("test")
    hold_session(svc, "sid")
    svc.licensing = LicensingMode(Licensor.LENT_DEVICE)
    svc.client_licensed = set()
    svc.deferred_refusals = {}
    svc.client = SimpleNamespace(post=lambda *a, **k: pytest.fail("the server refuses every key request"))
    track = SimpleNamespace(id="vid", drm=None)

    svc.batch_keys(SimpleNamespace(tracks=SimpleNamespace(videos=[track], audio=[])))
    with pytest.raises(click.ClickException, match="cannot read the server vault"):
        svc.license_track(track, None)


@pytest.mark.parametrize(
    ("fields", "forbidden"),
    [
        ({"licensing": LicensingMode(Licensor.CLIENT_DEVICE)}, True),
        ({"licensing": LicensingMode(Licensor.CLIENT_DEVICE, server_vault=True)}, False),
        ({}, False),
    ],
)
def test_the_server_licence_route_follows_the_licensing_mode(
    monkeypatch: pytest.MonkeyPatch, fields: dict, forbidden: bool
) -> None:
    """A session that the client's device licenses reaches the server licence route only for the server vault."""
    with pytest.raises(APIError) as caught:
        handlers.license_response({"mode": "server_cdm", "track_id": "none"}, session_entry(**fields), "sess", None)
    assert (caught.value.error_code is APIErrorCode.FORBIDDEN) is forbidden
