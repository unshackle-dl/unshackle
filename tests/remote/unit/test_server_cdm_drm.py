"""server_cdm_drm: an API key's server licensing of a service, narrowed to DRM plugins that license through the service.

The remote session goes to the client's own device. The server still licenses the key tags of the named plugins, after
its vaults and under the Licence cap, and the client learns their key formats from the session create reply.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.core.key_resolver import MemoryVault, resolver, vaults_of
from tests.core.test_claimed_key_tag import INITS, KEY, PLAIN, claimed, server  # noqa: F401
from tests.core.test_hls_service_drm_keys import KID
from tests.drm_plugins import EXAMPLE as DEVICE_PLUGIN
from tests.drm_plugins import xor
from tests.remote.key_source import one_title, remote_keys
from tests.remote.sessions import session_entry
from tests.remote.unit.test_remote_claimed_keys import (  # noqa: F401
    BATCH,
    SHOWN,
    download,
    hls_video,
    server_post,
    service_of,
    shared_decrypter,
    shown,
)
from unshackle.core import plugins
from unshackle.core.api import handlers, job_admission
from unshackle.core.api.errors import APIError
from unshackle.core.api.key_policy import KeyPolicy
from unshackle.core.drm import key_resolution
from unshackle.core.remote_protocol import APIErrorCode, LicensingMode, Licensor
from unshackle.core.services import Services
from unshackle.core.title_source import KeyArrival

pytestmark = pytest.mark.unit

SERVED = frozenset({"com.example.claimed"})
NARROWED = {"server_cdm": ["EXAMPLE"], "server_cdm_drm": {"example": ["CLAIMED"]}}


@pytest.fixture
def carries(monkeypatch: pytest.MonkeyPatch) -> None:
    """EXAMPLE has the licence callback of the CLAIMED plugin."""
    monkeypatch.setattr(Services, "load", lambda tag: service_of([]))


def test_a_narrowed_key_gives_the_client_device_the_session_and_the_server_licenses_the_claimed_track(
    server: Any,  # noqa: F811
    shown: None,  # noqa: F811
    carries: None,
) -> None:
    mode = handlers.session_licensing(KeyPolicy(NARROWED), "EXAMPLE", {"cdm_type": "playready"})
    calls: list = []
    entry = session_entry(service_instance=service_of(calls), tracks={"vid": hls_video(server)}, licensing=mode)

    reply = json.loads(handlers.license_response(BATCH, entry, "sess", None).text)

    assert mode.client_device and mode.vault_only and mode.served == SERVED
    assert reply["keys"] == {"vid": {KID.hex: KEY}} and reply["drm_types"] == {"vid": "FairPlay"} and len(calls) == 1


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        (LicensingMode(Licensor.CLIENT_DEVICE, 1080, True, SERVED), "server_cdm_max_height"),
        (LicensingMode(Licensor.CLIENT_DEVICE, None, True), "client_device"),
    ],
    ids=["above-the-cap", "not-served"],
)
def test_a_client_device_session_refuses_a_claimed_track_it_does_not_serve(
    server: Any,  # noqa: F811
    shown: None,  # noqa: F811
    mode: LicensingMode,
    reason: str,
) -> None:
    calls: list = []
    entry = session_entry(service_instance=service_of(calls), tracks={"vid": hls_video(server)}, licensing=mode)

    reply = json.loads(handlers.license_response(BATCH, entry, "sess", None).text)

    assert reply["keys"] == {} and reply["capped_tracks"]["vid"]["reason"] == reason and calls == []


@pytest.mark.parametrize(
    ("data", "mode"),
    [
        ({"cdm_type": "playready", "quality": [2160]}, LicensingMode(Licensor.CLIENT_DEVICE, 1080, True, SERVED)),
        ({"cdm_type": "playready", "server_cdm": False}, LicensingMode(Licensor.CLIENT_DEVICE, 1080, True, SERVED)),
        ({}, LicensingMode(Licensor.NO_DEVICE, 1080)),
    ],
    ids=["capped-quality", "declined", "no-device"],
)
def test_session_create_gives_a_narrowed_key_no_server_cdm_session(
    shown: None,  # noqa: F811
    carries: None,
    data: dict,
    mode: LicensingMode,
) -> None:
    policy = KeyPolicy({**NARROWED, "server_cdm_max_height": 1080})
    assert handlers.session_licensing(policy, "EXAMPLE", data) == mode


def test_a_service_without_the_licence_callback_of_the_plugin_serves_nothing(
    shown: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Services, "load", lambda tag: SimpleNamespace())

    mode = handlers.session_licensing(KeyPolicy(NARROWED), "EXAMPLE", {"cdm_type": "playready"})

    assert mode == LicensingMode(Licensor.CLIENT_DEVICE, None, True)


def test_the_client_reads_the_served_key_formats_back_and_a_lent_device_serves_none() -> None:
    mode = LicensingMode(Licensor.CLIENT_DEVICE, None, True, SERVED)

    assert mode.created_fields()["server_keyformats"] == sorted(SERVED)
    assert LicensingMode.from_created({"session_id": "s", **mode.created_fields()}) == mode
    assert LicensingMode.from_created({"server_keyformats": sorted(SERVED)}).served == frozenset()
    assert mode.lent() == LicensingMode(Licensor.LENT_DEVICE, None, True)


@pytest.mark.parametrize("licensor", [Licensor.SERVER_CDM, Licensor.CLIENT_DEVICE, Licensor.NO_DEVICE])
def test_only_a_client_device_session_with_the_server_vault_serves_key_tags(licensor: Licensor) -> None:
    with pytest.raises(ValueError, match="has no server licence of a key tag"):
        LicensingMode(licensor, served=SERVED)


@pytest.mark.parametrize(
    ("entry", "served"),
    [
        (NARROWED, SERVED),
        ({"server_cdm": True, "server_cdm_drm": {"EXAMPLE": []}}, frozenset()),
        ({"server_cdm": ["EXAMPLE"]}, None),
        ({"server_cdm": ["OTHER"], "server_cdm_drm": {"EXAMPLE": ["claimed"]}}, None),
    ],
    ids=["narrowed", "nothing-served", "unset", "no-grant"],
)
def test_the_policy_gives_the_key_formats_of_the_named_plugins(
    shown: None,  # noqa: F811
    entry: dict,
    served: frozenset | None,
) -> None:
    assert KeyPolicy(entry).served_keyformats("EXAMPLE") == served


@pytest.mark.parametrize(
    ("setting", "problem"),
    [
        (["claimed"], "server_cdm_drm must be a mapping of service tag to a list of DRM plugin ids"),
        ({"EXAMPLE": "claimed"}, "server_cdm_drm must be a mapping of service tag to a list of DRM plugin ids"),
        ({"OTHER": ["claimed"]}, "server_cdm_drm.OTHER: the key has no server_cdm grant for OTHER"),
        ({"EXAMPLE": ["playready"]}, "server_cdm_drm.EXAMPLE: no DRM plugin 'playready' that licenses through"),
        ({"EXAMPLE": ["unknown"]}, "server_cdm_drm.EXAMPLE: no DRM plugin 'unknown' that licenses through"),
        ({"EXAMPLE": ["example"]}, "server_cdm_drm.EXAMPLE: no DRM plugin 'example' that licenses through"),
    ],
)
def test_the_entry_check_refuses_a_setting_that_cannot_narrow_the_grant(
    shown: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    setting: Any,
    problem: str,
) -> None:
    monkeypatch.setitem(plugins.PLUGINS, DEVICE_PLUGIN.id, DEVICE_PLUGIN)
    entry = {"server_cdm": ["EXAMPLE"], "server_cdm_drm": setting}
    assert problem in (KeyPolicy(entry).entry_error("serve.users.u") or "")


def test_the_entry_check_takes_a_narrowed_grant(shown: None) -> None:  # noqa: F811
    assert KeyPolicy(NARROWED).entry_error("serve.users.u") is None


def test_a_download_job_of_a_narrowed_service_is_refused(
    shown: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(handlers, "request_policy", lambda request=None: KeyPolicy(NARROWED))

    with pytest.raises(APIError, match="server_cdm_drm limits to DRM plugins for EXAMPLE") as e:
        job_admission.enforce_download_gates({"service": "EXAMPLE", "quality": [1080]})

    assert e.value.error_code is APIErrorCode.FORBIDDEN


def test_a_client_device_session_downloads_a_served_claimed_track_with_the_keys_of_the_server(
    server: Any,  # noqa: F811
    shown: None,  # noqa: F811
    shared_decrypter: list,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The client's own device has the session; the batch of the server vault read also brings the served key."""
    decrypted = xor(INITS["a.mp4"], bytes.fromhex(KEY)) + b"".join(PLAIN)
    monkeypatch.setattr(key_resolution, "ffmpeg_decodes", lambda path, **kw: path.read_bytes() == decrypted)
    calls: list = []
    mode = LicensingMode(Licensor.CLIENT_DEVICE, None, True, SERVED)
    entry = session_entry(service_instance=service_of(calls), tracks={"vid": hls_video(server)}, licensing=mode)
    remote = remote_keys(server_cdm_type="widevine", local_cdm=object())
    remote.licensing = mode
    remote.client = SimpleNamespace(post=server_post(entry, plugin=SHOWN))
    remote.session_call = lambda call: call("sess")
    remote.server_track_id = str
    remote.log = logging.getLogger("test")
    monkeypatch.setattr(plugins, "PLUGINS", {})
    track = hls_video(server)
    vault = MemoryVault()
    keys = resolver(vaults_of(vault))
    keys.source = remote

    keys.take_server_keys(one_title(track))  # type: ignore[arg-type]

    assert remote.key_arrival is KeyArrival.CALLBACK and len(calls) == 1
    assert download(track, keys, tmp_path, monkeypatch) == decrypted
    assert shared_decrypter == [({KID: KEY}, "FairPlay")] and len(calls) == 1 and vault.added == {KID: KEY}
