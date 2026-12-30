"""A remote session of a DRM plugin, by the dl flag or the service's SOLE_DRM: the server loads only its device."""

from __future__ import annotations

import dataclasses
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest

import unshackle.core.cdm as cdm_mod
from tests.drm_plugins import EXAMPLE, FLAGGED, ExampleDevice
from tests.remote.sessions import launch_session
from tests.remote.unit.test_server_vault_push import NO_DEVICE, cdm_only_client
from unshackle.core import plugins
from unshackle.core.api import handlers, key_policy, routes, server_keys
from unshackle.core.api.errors import APIError
from unshackle.core.api.key_policy import KeyPolicy
from unshackle.core.cdm import loader
from unshackle.core.config import config
from unshackle.core.remote_protocol import APIErrorCode, Licensor
from unshackle.core.run_plan import session_request
from unshackle.core.service import Service
from unshackle.core.title_source import KeyArrival

pytestmark = pytest.mark.unit


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The parent context the served service gets and the DRM system of each device the server loads."""
    seen: dict[str, Any] = {"loads": []}

    def instantiate(parent_ctx: Any, *a: Any) -> Any:
        seen["ctx"] = parent_ctx
        return SimpleNamespace(authenticate=lambda cookies, credential: None)

    monkeypatch.setattr(key_policy, "load_service_config", lambda tag: {})
    monkeypatch.setattr(handlers, "resolve_handler_proxy", lambda *a: (None, []))
    monkeypatch.setattr(handlers, "load_full_cdm", lambda *a, **_: seen["loads"].append(a[2]))
    monkeypatch.setattr(handlers.Services, "load", lambda tag: SimpleNamespace())
    monkeypatch.setattr(handlers, "instantiate_service", instantiate)
    monkeypatch.setattr(handlers, "request_policy", lambda request: KeyPolicy({"server_cdm": True}))
    return seen


def test_the_server_gives_the_requested_plugin_to_the_service_and_loads_its_device(
    monkeypatch: pytest.MonkeyPatch, served: dict[str, Any]
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {"example": FLAGGED})
    body = session_request({"plugin_drm": "example"}, {})

    launch_session("EXAMPLE", "t", {**body, "cdm_type": "widevine"}, licensor=Licensor.SERVER_CDM)

    assert body["dl_params"] == {"plugin_drm": "example"}
    assert served["ctx"].params["plugin_drm"] == "example"
    assert served["loads"] == ["example"]


def test_a_server_without_the_plugin_answers_one_coded_line(
    monkeypatch: pytest.MonkeyPatch, served: dict[str, Any]
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {"example": EXAMPLE})

    with pytest.raises(APIError) as e:
        launch_session("EXAMPLE", "t", {"dl_params": {"plugin_drm": "example"}}, licensor=Licensor.SERVER_CDM)

    assert e.value.error_code is APIErrorCode.INVALID_PARAMETERS
    assert e.value.message == "No loaded DRM plugin with a dl flag has the id 'example'"
    assert "ctx" not in served


@pytest.mark.parametrize(
    ("loaded", "licensor", "loads"),
    [
        ({"example": EXAMPLE}, Licensor.SERVER_CDM, ["example"]),
        ({}, Licensor.SERVER_CDM, []),
        ({"example": EXAMPLE}, Licensor.NO_DEVICE, ["example"]),
        ({"example": EXAMPLE}, Licensor.CLIENT_DEVICE, []),
    ],
)
def test_the_server_loads_no_widevine_or_playready_device_for_a_sole_plugin_service(
    monkeypatch: pytest.MonkeyPatch, served: dict[str, Any], loaded: dict, licensor: Licensor, loads: list[str]
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", loaded)
    monkeypatch.setattr(handlers.Services, "load", lambda tag: SimpleNamespace(SOLE_DRM="example"))

    launch_session("EXAMPLE", "t", {"cdm_type": "widevine"}, licensor=licensor)

    assert served["loads"] == loads


def test_the_service_list_names_the_sole_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes, "SERVICE_DETAILS", {})
    sole = {"EXAMPLE": "example", "OTHER": None}
    monkeypatch.setattr(routes.Services, "load", lambda tag: type(tag, (Service,), {"SOLE_DRM": sole[tag]}))

    assert routes.service_details("EXAMPLE")["sole_drm"] == "example"
    assert "sole_drm" not in routes.service_details("OTHER")


def test_a_plugin_device_of_the_session_leaves_the_server_device_order_to_the_tracks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": {"widevine": "wv_a", "playready": "pr_b"}})
    track = SimpleNamespace(drm=[type("PlayReady", (), {})()])
    candidates = partial(server_keys.server_drm_candidates, "EXAMPLE", KeyPolicy({}), "example", [track])

    assert candidates("example") == candidates(None) == ["playready", "widevine"]
    assert candidates("widevine") == ["widevine", "playready"]


@pytest.mark.parametrize(("default", "builds"), [("EXAMPLE_DEFAULT", ["EXAMPLE_DEFAULT"]), (None, [])])
def test_the_server_builds_only_the_plugin_device_for_a_plugin_session(
    monkeypatch: pytest.MonkeyPatch, default: str | None, builds: list[str]
) -> None:
    built: list[str] = []
    monkeypatch.setattr(plugins, "PLUGINS", {"example": dataclasses.replace(FLAGGED, default_device=default)})
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": "wv_device"})
    monkeypatch.setattr(handlers, "device_system", lambda name, *a: "widevine" if name.startswith("wv_") else "example")
    monkeypatch.setattr(loader, "find_device", lambda name, *a, **k: name == default and object())
    monkeypatch.setattr(cdm_mod, "load_cdm", lambda name, **_: built.append(name) or SimpleNamespace(name=name))

    handlers.load_full_cdm("EXAMPLE", None, "example")

    assert built == builds


SERVICE_LICENSED = dataclasses.replace(FLAGGED, licensing="service")


@pytest.mark.parametrize("flag", [True, False], ids=["flag", "sole_drm"])
def test_cdm_only_of_a_plugin_run_with_no_device_leaves_the_licence_to_the_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flag: bool
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {"example": SERVICE_LICENSED})
    svc = cdm_only_client(monkeypatch, tmp_path, None, {"server_cdm": True}, "example", flag)
    try:
        svc.authenticate()
        assert "server_cdm" not in svc.posts[0]
        assert svc.posts[0]["cdm_type"] == "example"
        assert svc.posts[0].get("dl_params", {}).get("plugin_drm") == ("example" if flag else None)
        assert svc.key_arrival is KeyArrival.SERVER
    finally:
        svc.close()


@pytest.mark.parametrize(
    ("plugin", "created", "posts"),
    [(SERVICE_LICENSED, {"server_cdm": False, "server_vault": True}, 1), (FLAGGED, {"server_cdm": True}, 0)],
    ids=["no_server_cdm", "plugin_needs_a_device"],
)
def test_cdm_only_of_a_plugin_run_with_no_device_stops_when_the_server_cdm_cannot_license_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, plugin: plugins.DrmPlugin, created: dict, posts: int
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {"example": plugin})
    svc = cdm_only_client(monkeypatch, tmp_path, None, created, "example", True)
    try:
        with pytest.raises(click.ClickException, match=NO_DEVICE):
            svc.authenticate()
        assert len(svc.posts) == posts
    finally:
        svc.close()


def test_cdm_only_of_a_plugin_run_with_its_device_still_declines_the_server_cdm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {"example": FLAGGED})
    device = ExampleDevice(tmp_path / "device.exd")
    svc = cdm_only_client(monkeypatch, tmp_path, device, {"server_cdm": False, "server_vault": True}, "example", True)
    try:
        svc.authenticate()
        assert (svc.posts[0]["server_cdm"], svc.posts[0]["cdm_type"]) == (False, "example")
        assert (svc.key_arrival, svc.licensing.server_vault) == (KeyArrival.CALLBACK, False)
    finally:
        svc.close()
