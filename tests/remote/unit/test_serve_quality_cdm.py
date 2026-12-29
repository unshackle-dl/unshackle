"""A quality-keyed ``cdm`` entry gives a remote session one server device, by the tallest height its client asked for.

Each test creates the remote session with a request body, then compares the device the service got with the device
the licence route loads for that session. A device name starts with the short form of its DRM system.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest

import unshackle.core.cdm as cdm_mod
from tests.drm_plugins import EXAMPLE as PLUGIN
from unshackle.commands.serve import _prepare_serve
from unshackle.core import plugins
from unshackle.core.api import handlers, key_policy, server_keys, session_store
from unshackle.core.api.errors import APIError
from unshackle.core.api.key_policy import KeyPolicy
from unshackle.core.api.session_store import get_session_store
from unshackle.core.cdm.detect import cdm_system, cdm_type_stub
from unshackle.core.config import config
from unshackle.core.drm import PlayReady, Widevine
from unshackle.core.drm.cenc import drm_stub
from unshackle.core.remote_protocol import APIErrorCode, Licensor
from unshackle.core.tracks import Tracks, Video
from unshackle.core.tracks.track import Track

pytestmark = pytest.mark.unit

KID = "161219ec3df64e0eadbb3827c0ccc46d"
SYSTEMS = {"wv": "widevine", "pr": "playready", "ex": "example"}
TIERS = {"<=1080": "wv_a", ">1080": "wv_b", "default": "wv_a"}
DUAL = {"widevine": "wv_b", "playready": "pr_b"}
MIXED = {"<=1080": "wv_a", ">1080": "pr_b", "default": "wv_a"}


def load_device(name: str, **_: Any) -> SimpleNamespace:
    device = cdm_type_stub(SYSTEMS[name[:2]])
    device.name = name
    return device


class EXAMPLE:
    """A service with one track that carries both DRM systems. ``lend`` runs it on the server's device."""

    LICENSE_FIRST = False
    lend = False
    session = SimpleNamespace(headers={}, cookies=[])

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.ctx = ctx
        self.log = logging.getLogger("EXAMPLE")
        self.cdm = ctx.obj.cdm.lend_server_device() if self.lend else ctx.obj.cdm

    @staticmethod
    @click.command()
    @click.argument("title")
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> EXAMPLE:
        return EXAMPLE(ctx, title)

    def authenticate(self, cookies: Any, credential: Any) -> None: ...

    def fairplay_bridge(self) -> None: ...

    def get_chapters(self, title: Any) -> list:
        return []

    def get_tracks(self, title: Any) -> Tracks:
        return Tracks(
            [
                Video(
                    id_="vid",
                    url="https://example.test/video.mp4",
                    language="en",
                    descriptor=Track.Descriptor.URL,
                    codec=Video.Codec.HEVC,
                    height=1080,
                    drm=[drm_stub("widevine", [KID]), drm_stub("playready", [KID])],
                )
            ]
        )


@pytest.fixture(autouse=True)
def licensed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """Serve EXAMPLE with named stand-ins for the devices, and record each device that makes a licence."""
    made: list[str] = []

    def licence(drm: Any, cdm: Any, **_: Any) -> None:
        made.append(cdm.name)
        drm.content_keys = dict.fromkeys(drm.kids, "11" * 16)

    for module in (handlers, server_keys):
        monkeypatch.setattr(module, "device_system", lambda name, _: SYSTEMS.get(name[:2]))
    monkeypatch.setitem(cdm_mod.__dict__, "load_cdm", load_device)
    for drm in (Widevine, PlayReady):
        monkeypatch.setattr(drm, "get_content_keys", licence)
    monkeypatch.setattr(handlers, "validate_service", lambda service, request=None: service)
    monkeypatch.setattr(handlers, "resolve_handler_proxy", lambda *a: (None, []))
    monkeypatch.setattr(handlers.Services, "load", lambda tag: EXAMPLE)
    monkeypatch.setattr(key_policy, "load_service_config", lambda tag: {})
    monkeypatch.setattr(config, "serve", {})
    monkeypatch.setattr(config, "key_vaults", [])
    monkeypatch.setattr(config.directories, "cache", tmp_path)
    monkeypatch.setattr(session_store, "session_store", session_store.SessionStore())
    return made


@pytest.fixture(autouse=True)
async def logins_end(licensed: list[str]) -> AsyncIterator[None]:
    """A login task that a test leaves pending logs "Task was destroyed" into a later test."""
    yield
    await get_session_store().close()


async def create(**body: Any) -> Any:
    """The session entry of a session create with ``body``, with its client's channel attached and one title."""
    body = {"service": "EXAMPLE", "title_id": "t1", "session_id": str(uuid.uuid4()), **body}
    reply = json.loads((await handlers.session_create_handler(body)).text or "")
    entry = get_session_store().peek(reply["session_id"])
    assert entry is not None
    entry.presence.attached()
    entry.input_bridge.login_status = handlers.AuthStatus.AUTHENTICATED
    entry.title_map = {"t1": "EXAMPLE title"}
    return entry


async def tracks_and_licence(entry: Any) -> str:
    """The ``server_cdm_type`` of the tracks reply, after a batch and a single licence of the track."""
    tracks = json.loads((await handlers.session_tracks_handler({"title_id": "t1"}, entry.session_id)).text or "")
    system = tracks["server_cdm_type"]
    for named in ({"track_ids": ["vid"]}, {"track_id": "vid"}):
        body = {"mode": "server_cdm", "drm_type": system, **named}
        reply = json.loads((await handlers.session_license_handler(body, entry.session_id)).text or "")
        assert reply["drm_type"] == system
    return system


async def used_device(licensed: list[str], **body: Any) -> str:
    """The one device of the service and of both licences; the tracks reply names its DRM system."""
    entry = await create(**body)
    system = await tracks_and_licence(entry)
    await get_session_store().delete(entry.session_id)
    device = entry.service_instance.cdm.name
    assert (system, licensed) == (SYSTEMS[device[:2]], [device, device])
    return device


async def created(**body: Any) -> Any:
    """The session entry of a session create with ``body``, already deleted from the store."""
    entry = await create(**body)
    await get_session_store().delete(entry.session_id)
    return entry


@pytest.mark.parametrize(
    ("cdm", "quality", "device"),
    [
        pytest.param({"EXAMPLE": TIERS}, [1080], "wv_a", id="1080"),
        pytest.param({"EXAMPLE": TIERS}, [2160], "wv_b", id="2160"),
        pytest.param({"EXAMPLE": TIERS}, [1080, 2160], "wv_b", id="the tallest of two"),
        pytest.param({"EXAMPLE": TIERS}, [], "wv_a", id="no quality"),
        pytest.param({"EXAMPLE": MIXED}, [1080], "wv_a", id="two systems, 1080"),
        pytest.param({"EXAMPLE": MIXED}, [2160], "pr_b", id="two systems, 2160"),
        pytest.param({"EXAMPLE": MIXED}, [], "wv_a", id="two systems, no quality"),
        pytest.param({"EXAMPLE": {">1080": DUAL}}, [2160], "wv_b", id="a tier with a device per system"),
        pytest.param({"EXAMPLE": {**DUAL, ">1080": "pr_c"}}, [2160], "pr_c", id="a tier beside a device per system"),
        pytest.param({"EXAMPLE": {"<=720": "wv_b", "default": "wv_a"}}, [1080], "wv_a", id="no tier for the height"),
        pytest.param({"EXAMPLE": {">1080": "wv_b"}, "default": "wv_a"}, [], "wv_a", id="no quality, cdm.default"),
        pytest.param({"EXAMPLE": {"<=720": "wv_c"}, "default": TIERS}, [2160], "wv_b", id="a tier of cdm.default"),
        pytest.param({"EXAMPLE": {"default": "wv_a"}}, [2160], "wv_a", id="no quality key"),
        pytest.param({"EXAMPLE": "wv_a"}, [2160], "wv_a", id="a device name"),
        pytest.param({"EXAMPLE": {"<=1080p": "wv_b", **TIERS}}, [2160], "wv_a", id="a malformed quality key"),
    ],
)
async def test_the_service_and_the_licence_route_use_the_device_of_the_height(
    monkeypatch: pytest.MonkeyPatch, licensed: list[str], cdm: dict, quality: list[int], device: str
) -> None:
    monkeypatch.setattr(config, "cdm", cdm)

    assert await used_device(licensed, quality=quality) == device


@pytest.mark.parametrize("purpose", [handlers.LIST, handlers.SEARCH])
def test_a_list_and_a_search_ignore_the_height(monkeypatch: pytest.MonkeyPatch, purpose: Any) -> None:
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": TIERS})
    monkeypatch.setattr(handlers, "server_login_material", lambda *a: (None, None))

    launched = handlers.launch_served(purpose, {"quality": [2160], "service_params": {}}, "EXAMPLE", "t1", None)

    assert launched.service.cdm.name == "wv_a"


async def test_the_licence_stays_on_the_device_of_the_height_after_a_reload(
    monkeypatch: pytest.MonkeyPatch, licensed: list[str]
) -> None:
    """The session pins the height, not the device: an API key with no entry of its own follows the server's new map."""
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": TIERS})
    entry = await create(quality=[2160])
    config.cdm = {"EXAMPLE": {"<=1080": "wv_c", ">1080": "wv_d"}}

    await tracks_and_licence(entry)
    await get_session_store().delete(entry.session_id)

    assert licensed == ["wv_d", "wv_d"]


async def test_a_device_that_does_not_load_leaves_a_stub_of_its_system(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(name: str, **_: Any) -> None:
        raise ValueError("no such file")

    monkeypatch.setitem(cdm_mod.__dict__, "load_cdm", broken)
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": MIXED})

    assert cdm_system((await created(quality=[2160])).service_instance.cdm) == "playready"


async def test_the_cap_still_keeps_the_server_device_off_a_taller_height(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": TIERS})
    policy = KeyPolicy({"server_cdm": True, "server_cdm_max_height": 1080})
    monkeypatch.setattr(handlers, "request_policy", lambda request: policy)

    assert (await created(quality=[2160], cdm_type="widevine")).licensing.licensor is Licensor.CLIENT_DEVICE
    with pytest.raises(APIError) as refusal:
        await created(quality=[2160])
    assert refusal.value.error_code is APIErrorCode.SERVER_CDM_CAPPED


async def test_a_lent_server_device_is_the_device_of_the_height(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": TIERS})
    monkeypatch.setattr(EXAMPLE, "lend", True)

    entry = await created(quality=[2160], cdm_type="widevine", server_cdm=False)

    assert entry.licensing.licensor is Licensor.LENT_DEVICE
    assert entry.service_instance.cdm.name == "wv_b"


@pytest.mark.parametrize(
    ("entry", "system", "device"),
    [
        ({**TIERS, "example": "ex_entry"}, "example", "ex_entry"),
        ({">1080": "ex_tier", "example": "ex_entry"}, "example", "ex_tier"),
        (TIERS, "example", "ex_default"),
        ({**TIERS, "playready": "pr_entry"}, "playready", "pr_entry"),
        ({**TIERS, "playready": "pr_entry"}, "widevine", "wv_b"),
    ],
    ids=["plugin key", "plugin tier", "plugin default", "other system key", "system of the tier"],
)
async def test_the_service_gets_a_device_of_another_system_from_the_whole_entry(
    monkeypatch: pytest.MonkeyPatch, entry: dict, system: str, device: str
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {"example": dataclasses.replace(PLUGIN, default_device="ex_default")})
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": entry})

    session = await created(quality=[2160])

    assert session.service_instance.ctx.obj.cdm_for(system).name == device


def test_serve_warns_about_a_malformed_quality_key_when_it_loads_the_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    for folder in ("wvds", "prds"):
        monkeypatch.setattr(config.directories, folder, tmp_path)
    fresh = SimpleNamespace(cdm={"EXAMPLE": {"<=1080p": "wv_b"}, "OTHER": TIERS})

    _prepare_serve({}, True, fresh)

    assert [r.levelname for r in caplog.records if "quality keys of cdm." in r.getMessage()] == ["WARNING"]
    assert "cdm.EXAMPLE" in caplog.text
