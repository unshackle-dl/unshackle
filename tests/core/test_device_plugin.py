"""A plugin that adds only a device file format: its devices are of a built-in DRM system on each path that picks one."""

from __future__ import annotations

import dataclasses
import logging
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest
from Crypto.PublicKey import RSA
from pywidevine.cdm import Cdm as WidevineCdm
from pywidevine.device import DeviceTypes
from pywidevine.license_protocol_pb2 import ClientIdentification

from tests.drm_plugins import EXAMPLE
from unshackle.commands.dl import dl
from unshackle.core import plugins
from unshackle.core.api import handlers, server_keys
from unshackle.core.api.key_policy import KeyPolicy, _identity_error
from unshackle.core.cdm import loader
from unshackle.core.cdm.choice import cdm_entry_names_device, choose_cdm, drm_system
from unshackle.core.cdm.detect import cdm_system, is_playready_cdm
from unshackle.core.config import config
from unshackle.core.drm.custom import CustomDRM
from unshackle.core.plugins import DevicePlugin, load_folder
from unshackle.core.remote_service import session_plugins
from unshackle.core.tracks import Video

pytestmark = pytest.mark.unit

private_key = cache(lambda: RSA.generate(1024))


class FormatCdm(WidevineCdm):
    """The CDM of the test format: a subclass of the installed Widevine CDM, with no mark of its plugin."""

    def __init__(self, path: Path) -> None:
        super().__init__(DeviceTypes.CHROME, 1234, 3, ClientIdentification(type="KEYBOX"), private_key())
        self.path = path


@pytest.fixture
def devices(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The EXAMPLE DRM plugin and a device plugin with the bundled device EXAMPLE_V9, and no operator device files."""
    bundled = tmp_path / "bundled"
    for folder in (bundled, tmp_path / "wvds", tmp_path / "prds"):
        folder.mkdir()
    (bundled / "EXAMPLE_V9.exw").write_bytes(b"bundled")
    (bundled / "README.md").write_text("no device", encoding="utf-8")
    fmt = DevicePlugin("example_v9", "widevine", ".exw", FormatCdm, lambda: bundled)  # type: ignore[arg-type]
    monkeypatch.setattr(plugins, "PLUGINS", {EXAMPLE.id: EXAMPLE, fmt.id: fmt})
    monkeypatch.setattr(config, "remote_cdm", [], raising=False)
    monkeypatch.setattr(config, "cdm", {}, raising=False)
    monkeypatch.setattr(config.directories, "wvds", tmp_path / "wvds")
    monkeypatch.setattr(config.directories, "prds", tmp_path / "prds")
    return tmp_path


ENTRIES: dict[str, Any] = {
    "bare name": "EXAMPLE_V9",
    "widevine key": {"widevine": "EXAMPLE_V9"},
    "default key": {"default": "EXAMPLE_V9"},
    "plugin id key": {"example_v9": "EXAMPLE_V9"},
}


@pytest.mark.parametrize("entry", [*ENTRIES.values(), {"tv": "EXAMPLE_V9"}], ids=[*ENTRIES, "client kind"])
def test_the_server_uses_the_device_as_one_of_its_built_in_system(
    monkeypatch: pytest.MonkeyPatch, devices: Path, entry: Any
) -> None:
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": entry})
    track = SimpleNamespace(drm=[type("Widevine", (), {})()])

    for cdm_type in (None, "widevine"):
        cdm = handlers.load_full_cdm("EXAMPLE", None, cdm_type, cdm_client="tv")
        assert isinstance(cdm, FormatCdm) and cdm_system(cdm) == "widevine"
    assert is_playready_cdm(handlers.load_full_cdm("EXAMPLE", None, "playready", cdm_client="tv")) == (
        not isinstance(entry, dict) or not {"widevine", "example_v9"} & set(entry)
    )
    assert server_keys.server_drm_candidates("EXAMPLE", KeyPolicy({}), "widevine", [track], None, "tv") == ["widevine"]
    assert _identity_error("users.k", {"cdm": {"EXAMPLE": entry}}, config) is None


def test_an_api_key_cannot_name_the_device_under_the_other_system(devices: Path) -> None:
    (devices / "prds" / "PR.prd").write_bytes(b"")
    both = {"example_v9": "EXAMPLE_V9", "playready": "PR"}

    assert _identity_error("users.k", {"cdm": {"EXAMPLE": both}}, config) is None
    assert _identity_error("users.k", {"cdm": {"EXAMPLE": {"example_v9": "PR"}}}, config) == (
        "users.k.cdm.EXAMPLE: no widevine device named 'PR'"
    )
    assert _identity_error("users.k", {"cdm": {"EXAMPLE": {"playready": "EXAMPLE_V9"}}}, config) == (
        "users.k.cdm.EXAMPLE: no playready device named 'EXAMPLE_V9'"
    )


@pytest.mark.parametrize("entry", ENTRIES.values(), ids=ENTRIES)
def test_dl_licenses_a_widevine_track_with_the_device(
    monkeypatch: pytest.MonkeyPatch, devices: Path, entry: Any
) -> None:
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": entry})
    cmd = dl.__new__(dl)
    cmd.vaults, cmd.service, cmd.profile, cmd.title_source = None, "EXAMPLE", None, None

    assert isinstance(cmd.get_cdm("EXAMPLE"), FormatCdm)
    assert isinstance(cmd.cdm_for("widevine"), FormatCdm)


def test_the_plugin_id_as_a_key_is_the_built_in_system_and_no_client_kind(devices: Path) -> None:
    choice = choose_cdm({"EXAMPLE": {"example_v9": "EXAMPLE_V9", "playready": "pr_dev"}}, "EXAMPLE")

    assert (choice.device, choice.systems, choice.both, choice.clients) == (
        "EXAMPLE_V9",
        ("widevine", "playready"),
        True,
        (),
    )
    assert choose_cdm({"EXAMPLE": {"widevine": "wv_dev", "example_v9": "EXAMPLE_V9"}}, "EXAMPLE").device == "wv_dev"
    assert choose_cdm({"EXAMPLE": {"widevine": "", "example_v9": "EXAMPLE_V9"}}, "EXAMPLE").device == "EXAMPLE_V9"
    assert cdm_entry_names_device({"example_v9": "EXAMPLE_V9"}) is True


def test_an_operator_file_comes_first_and_a_wvd_file_keeps_the_built_in_loader(devices: Path) -> None:
    def found() -> tuple[Any, bool]:
        device = loader.find_device("EXAMPLE_V9")
        assert device is not None and device.system == "widevine"
        return device.source, device.load is None

    order = [found()]
    for path in ("prds/EXAMPLE_V9.exw", "wvds/EXAMPLE_V9.exw", "wvds/EXAMPLE_V9.wvd"):
        (devices / path).write_bytes(b"operator")
        order.append(found())

    assert order == [
        (devices / "bundled/EXAMPLE_V9.exw", False),
        (devices / "prds/EXAMPLE_V9.exw", False),
        (devices / "wvds/EXAMPLE_V9.exw", False),
        (devices / "wvds/EXAMPLE_V9.wvd", True),
    ]
    with pytest.raises(ValueError, match="EXAMPLE_V9.wvd is an invalid or corrupt Widevine Device file"):
        loader.load_cdm("EXAMPLE_V9")


def test_a_playready_format_loads_and_a_cdm_of_the_other_system_is_refused(
    monkeypatch: pytest.MonkeyPatch, devices: Path
) -> None:
    fmt = DevicePlugin("example_v9", "playready", ".exw", lambda path: SimpleNamespace(is_playready=True))
    (devices / "prds" / "EXAMPLE_PR.exw").write_bytes(b"")
    monkeypatch.setattr(plugins, "PLUGINS", {fmt.id: fmt})
    assert loader.device_system("EXAMPLE_PR") == "playready" and is_playready_cdm(loader.load_cdm("EXAMPLE_PR"))

    monkeypatch.setattr(plugins, "PLUGINS", {fmt.id: dataclasses.replace(fmt, load_device=FormatCdm)})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="^The plugin of EXAMPLE_PR built no playready CDM$"):
        loader.load_cdm("EXAMPLE_PR")


def test_no_track_carries_the_plugin_as_its_drm(devices: Path) -> None:
    track = Video(url="https://example.test/v.m3u8", language="en")
    track.drm_preference = "example_v9"

    assert track.drm_preference is None
    assert plugins.get("example_v9") is None and list(plugins.plugins()) == ["example"]
    assert drm_system("example_v9") is None
    assert list(session_plugins(None)) == ["example"]
    with pytest.raises(click.ClickException, match="^No DRM plugin 'example_v9' is installed$"):
        CustomDRM("example_v9")


FACTS = 'id="example_v9", system="widevine", device_suffix=".exw", load_device=lambda path: path'


@pytest.mark.parametrize(
    ("call", "reason"),
    [
        (f"DevicePlugin({FACTS}, licensing='local')", "TypeError"),
        (f"DrmPlugin({FACTS}, label='EXAMPLE', licensing='local', media='cenc', mode='segment')", "TypeError"),
        (f"DevicePlugin({FACTS.replace('widevine', 'example')})", "Bad DRM system 'example' of device plugin"),
        (f"DevicePlugin({FACTS.replace('.exw', '')})", "'example_v9' needs both device_suffix and load_device"),
        (f"DevicePlugin({FACTS.replace('lambda path: path', 'None')})", "needs both device_suffix and load_device"),
        (f"DevicePlugin({FACTS.replace('example_v9', 'Bad-Id')})", "Bad device plugin id 'Bad-Id'"),
        (f"DevicePlugin({FACTS.replace('example_v9', 'widevine')})", "Bad DRM plugin id 'widevine'"),
    ],
    ids=[
        "drm fact on a device",
        "system on a drm",
        "unknown system",
        "no suffix",
        "no loader",
        "bad id",
        "built-in id",
    ],
)
def test_a_plugin_that_mixes_the_two_forms_or_names_no_known_system_is_refused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, call: str, reason: str
) -> None:
    (tmp_path / "example_pkg").mkdir()
    (tmp_path / "example_pkg" / "__init__.py").write_text(
        f"from unshackle.core.plugins import DevicePlugin, DrmPlugin\n\nPLUGIN = {call}\n", encoding="utf-8"
    )

    with caplog.at_level(logging.WARNING):
        assert load_folder(tmp_path) == {}

    assert len(caplog.messages) == 1 and "\n" not in caplog.messages[0]
    assert caplog.messages[0].startswith("DRM plugin example_pkg failed to load: ") and reason in caplog.messages[0]


def cdm_check() -> tuple[str, str]:
    found = next(check for check in handlers.run_health_checks() if check["id"] == "cdm")
    return found["status"], found["detail"]


def test_the_health_check_counts_the_plugin_device_files(monkeypatch: pytest.MonkeyPatch, devices: Path) -> None:
    monkeypatch.setattr("unshackle.commands.env.get_dependencies", list)
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": "EXAMPLE_V9"})

    assert cdm_check() == ("ok", "1 Widevine, 0 PlayReady")
    for path in ("prds/EXAMPLE_V9.exw", "wvds/OTHER_V9.exw", "wvds/EXAMPLE.wvd", "wvds/EXAMPLE.exd"):
        (devices / path).write_bytes(b"operator")
    assert cdm_check() == ("ok", "3 Widevine, 0 PlayReady, 1 plugin")

    monkeypatch.setattr(plugins, "PLUGINS", {EXAMPLE.id: EXAMPLE})
    (devices / "wvds/EXAMPLE.wvd").unlink()
    assert cdm_check() == ("warn", "0 Widevine, 0 PlayReady, 1 plugin")
    monkeypatch.setattr(config.directories, "wvds", devices / "missing")
    assert cdm_check() == ("fail", "no .wvd, .prd or plugin device files found")
