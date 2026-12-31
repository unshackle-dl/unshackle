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
from tests.core.test_claimed_key_tag import CLAIMED
from tests.core.test_run_plan import relay_list
from tests.drm_plugins import EXAMPLE, FLAGGED, OTHER, ExampleDevice
from tests.remote.sessions import launch_session
from tests.remote.unit.test_server_vault_push import NO_DEVICE, cdm_only_client
from unshackle.commands.dl import dl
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


def test_a_served_session_never_takes_the_plugin_from_a_config_block_of_the_server(
    monkeypatch: pytest.MonkeyPatch, served: dict[str, Any]
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {"example": FLAGGED})
    monkeypatch.setattr(config, "serve", {"example": True})
    monkeypatch.setattr(config, "services", {"EXAMPLE": {"dl": {"example": True}}})

    launch_session("EXAMPLE", "t", {"cdm_type": "widevine"}, licensor=Licensor.SERVER_CDM)

    assert served["ctx"].params["plugin_drm"] is None
    assert served["loads"] == [None]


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


@pytest.mark.parametrize("sole", [None, "example"], ids=["declared", "sole_drm"])
def test_the_service_list_gives_the_dl_flag_of_each_declared_plugin_the_server_loads_with_one(
    monkeypatch: pytest.MonkeyPatch, sole: str | None
) -> None:
    monkeypatch.setattr(routes, "SERVICE_DETAILS", {})
    monkeypatch.setattr(
        plugins, "PLUGINS", {"example": dataclasses.replace(EXAMPLE, dl_flag="other-word"), "other": OTHER}
    )
    declared = {"EXAMPLE": () if sole else ("example", "other", "absent"), "OTHER": ("other",)}
    monkeypatch.setattr(
        routes.Services,
        "load",
        lambda tag: type(
            tag, (Service,), {"PLUGIN_DRMS": declared[tag], "SOLE_DRM": sole if tag == "EXAMPLE" else None}
        ),
    )

    assert routes.service_details("EXAMPLE")["plugin_flags"] == {"other-word": "example"}
    assert routes.without_help(routes.service_details("EXAMPLE"))["plugin_flags"] == {"other-word": "example"}
    assert "plugin_flags" not in routes.service_details("OTHER")


def test_the_service_list_gives_the_drm_type_of_each_declared_plugin_that_has_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(routes, "SERVICE_DETAILS", {})
    monkeypatch.setattr(
        plugins, "PLUGINS", {"claimed": dataclasses.replace(CLAIMED, drm_type="FairPlay"), "other": OTHER}
    )
    declared = {"EXAMPLE": ("claimed", "other", "absent"), "OTHER": ("other",)}
    monkeypatch.setattr(routes.Services, "load", lambda tag: type(tag, (Service,), {"PLUGIN_DRMS": declared[tag]}))

    assert routes.service_details("EXAMPLE")["plugin_drm_types"] == {"claimed": "FairPlay"}
    assert routes.without_help(routes.service_details("EXAMPLE"))["plugin_drm_types"] == {"claimed": "FairPlay"}
    assert "plugin_drm_types" not in routes.service_details("OTHER")


@pytest.fixture
def server_list(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> list[str | None]:
    """A client with no plugin, and the remote list of the param (EXAMPLE with the flag ``other-word``); the fetches."""
    listed = getattr(request, "param", [{"tag": "EXAMPLE", "plugin_flags": {"other-word": "example"}}])
    fetched: list[str | None] = []

    def fetch(server: str | None) -> list[dict] | None:
        fetched.append(server)
        if isinstance(listed, Exception):
            raise listed
        return listed

    monkeypatch.setattr(plugins, "PLUGINS", {})
    monkeypatch.setattr(routes.Services, "fetch_remote_services", staticmethod(fetch))
    return fetched


def remote_parse(args: list[str]) -> click.Context:
    return dl.cli.make_context("dl", args)


@pytest.mark.parametrize("client", [{}, {"example": EXAMPLE}], ids=["no_plugin", "unflagged_plugin"])
def test_a_remote_client_takes_the_dl_flag_that_its_server_lists_for_the_service(
    monkeypatch: pytest.MonkeyPatch, server_list: list[str | None], client: dict
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", client)

    ctx = remote_parse(["--remote", "--other-word", "EXAMPLE", "t"])

    assert ctx.params["plugin_drm"] == "example"
    assert ctx.get_parameter_source("plugin_drm") == click.core.ParameterSource.COMMANDLINE
    assert session_request(ctx.params, {})["dl_params"]["plugin_drm"] == "example"
    assert server_list == [None]


def test_the_off_switch_of_a_local_plugin_leaves_a_flag_that_only_the_server_lists(
    monkeypatch: pytest.MonkeyPatch, server_list: list[str | None]
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {"other": dataclasses.replace(OTHER, dl_flag="other")})

    assert remote_parse(["--remote", "--no-other", "--other-word", "EXAMPLE", "t"]).params["plugin_drm"] == "example"


def test_a_service_routed_remote_by_its_config_takes_the_flag_with_no_remote_typed(
    monkeypatch: pytest.MonkeyPatch, server_list: list[str | None]
) -> None:
    monkeypatch.setattr(config, "services", {"EXAMPLE": {"dl": {"remote": True}}})

    assert remote_parse(["--other-word", "EXAMPLE", "t"]).params["plugin_drm"] == "example"


@pytest.mark.parametrize(
    ("args", "option", "fetches"),
    [
        (["--remote", "--qualty", "1080", "EXAMPLE", "t"], "--qualty", [None]),
        (["--remote", "--unlisted", "EXAMPLE", "t"], "--unlisted", [None]),
        (["--remote", "--other-word", "OTHER", "t"], "--other-word", [None]),
        (["--remote", "--other-word", "--help", "EXAMPLE", "t"], "--other-word", []),
        (["--other-word", "EXAMPLE", "t"], "--other-word", []),
        (["--remote", "--other-word", "--typo", "EXAMPLE", "t"], "--typo", []),
    ],
    ids=["value_option_typo", "unlisted_word", "unlisted_service", "help", "local_run", "second_unknown_option"],
)
def test_a_word_that_the_remote_server_does_not_list_for_the_run_stays_an_unknown_option(
    server_list: list[str | None], args: list[str], option: str, fetches: list[None]
) -> None:
    with pytest.raises(click.NoSuchOption) as e:
        remote_parse(args)

    assert e.value.option_name == option
    assert server_list == fetches


@pytest.mark.parametrize(
    "server_list",
    [
        None,
        [{"tag": "EXAMPLE", "plugin_flags": ["other-word"]}],
        [{"tag": "EXAMPLE", "plugin_flags": {"other-word": 5}}],
    ],
    ids=["unreachable", "flags_not_a_mapping", "id_not_text"],
    indirect=True,
)
def test_an_unreachable_or_malformed_remote_list_leaves_the_unknown_option(server_list: list[str | None]) -> None:
    with pytest.raises(click.NoSuchOption, match="--other-word"):
        remote_parse(["--remote", "--other-word", "EXAMPLE", "t"])


@pytest.mark.parametrize("server_list", [click.ClickException("rejected")], ids=["refused"], indirect=True)
def test_a_refused_remote_list_stops_the_parse_with_its_own_error(server_list: list[str | None]) -> None:
    with pytest.raises(click.ClickException, match="^rejected$") as e:
        remote_parse(["--remote", "--other-word", "EXAMPLE", "t"])

    assert not isinstance(e.value, click.NoSuchOption)


@pytest.fixture
def relayed(monkeypatch: pytest.MonkeyPatch) -> None:
    """No plugin on this machine, and a remote server ``box`` that lists the plugin ``example`` for EXAMPLE."""
    relay_list(monkeypatch, [{"tag": "EXAMPLE", "plugin_flags": {"other-word": "example"}}])


@pytest.mark.usefixtures("relayed")
def test_a_relay_gives_its_remote_service_the_plugin_that_the_remote_server_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import unshackle.core.remote_service as remote_service

    seen: dict[str, Any] = {}
    monkeypatch.setattr(handlers, "resolve_handler_proxy", lambda *a: (None, []))
    monkeypatch.setattr(remote_service, "make_remote_service", lambda ctx, *a, **k: seen.update(ctx.parent.params))
    data = {"remote": "box", "service": "EXAMPLE", "dl_params": {"plugin_drm": "example"}}

    handlers.relay_service(data, "box", None, "t")

    assert seen["plugin_drm"] == "example"
    with pytest.raises(APIError, match="^No DRM plugin with the id 'typo'") as e:
        handlers.relay_service({**data, "dl_params": {"plugin_drm": "typo"}}, "box", None, "t")
    assert e.value.error_code is APIErrorCode.INVALID_PARAMETERS


@pytest.mark.usefixtures("relayed")
def test_the_worker_of_a_relayed_job_plans_the_plugin_that_the_remote_server_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import unshackle.commands.dl as dl_module
    from unshackle.core.api import download_manager

    class Built(Exception):
        pass

    class FakeDl:
        cli = dl.cli

        def __init__(self, ctx: click.Context, **kwargs: object) -> None:
            raise Built(ctx.params)

    monkeypatch.setattr(dl_module, "dl", FakeDl)
    with pytest.raises(Built) as e:
        download_manager.perform_download("job-1", "EXAMPLE", "t1", {"remote": "box", "plugin_drm": "example"})

    assert (e.value.args[0]["plugin_drm"], e.value.args[0]["server"]) == ("example", "box")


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
