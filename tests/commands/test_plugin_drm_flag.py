"""The dl flag of a DRM plugin: a run licenses with the plugin and loads no Widevine or PlayReady device first."""

from __future__ import annotations

import dataclasses
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import click
import pytest
from click.testing import CliRunner
from pywidevine import PSSH

import unshackle.core.cdm as cdm_mod
from tests.core.key_resolver import key_table, stand_in_service, vaults_of
from tests.drm_plugins import EXAMPLE
from tests.drm_plugins import FLAGGED as EXAMPLE_FLAG
from unshackle.commands.dl import dl, normalize_dl_config
from unshackle.core import plugins
from unshackle.core.cdm import loader
from unshackle.core.config import config
from unshackle.core.drm import Widevine
from unshackle.core.drm.key_resolution import ContentKeyResolver
from unshackle.core.plugins import load_folder
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.service import Service
from unshackle.core.services import Services

pytestmark = pytest.mark.unit

KID = UUID(int=1)
FLAGGED = dataclasses.replace(EXAMPLE_FLAG, default_device="EXAMPLE_DEFAULT", dl_flag_help="Use EXAMPLE.")


def device(name: str) -> Any:
    """A built device: a ``wv_`` name is Widevine, an ``EXAMPLE`` name is a device of the EXAMPLE plugin."""
    if name.startswith("wv_"):
        return SimpleNamespace(is_playready=False, system_id=1, name=name)
    return SimpleNamespace(drm_system="example", device_name=name)


@pytest.fixture
def flagged(monkeypatch: pytest.MonkeyPatch, example_service: None) -> None:
    """The EXAMPLE plugin with the dl flag ``--example``, and the EXAMPLE service with a licence path for it."""
    monkeypatch.setattr(plugins, "PLUGINS", {"example": FLAGGED})
    monkeypatch.setattr(Services.load("EXAMPLE"), "PLUGIN_DRMS", ("example",))
    monkeypatch.setattr(config, "services", {})
    monkeypatch.setattr(config, "output_template", {"movies": "{title}"})
    monkeypatch.setattr(dl.cli, "_result_callback", None)


@pytest.fixture
def builds(monkeypatch: pytest.MonkeyPatch, flagged: None) -> list[str]:
    """Each device that ``load_cdm`` builds, by name, with the Widevine device ``wv_device`` configured for EXAMPLE."""
    calls: list[str] = []

    def fake_load_cdm(cdm_name: str, *, service_name: str = "") -> Any:
        calls.append(cdm_name)
        return device(cdm_name)

    monkeypatch.setitem(cdm_mod.__dict__, "load_cdm", fake_load_cdm)
    find = loader.find_device

    def find_device(name: str, app_config: Any = None) -> loader.Device | None:
        if name.startswith("wv_"):
            return loader.Device("widevine", Path(name))
        if name.startswith("EXAMPLE"):
            return loader.Device("example", Path(name))
        return find(name, app_config)

    monkeypatch.setattr(loader, "find_device", find_device)
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": "wv_device"})
    return calls


def flagged_run(**params: Any) -> dl:
    """dl of the EXAMPLE service as the CLI parse or a REST job gives it, with the EXAMPLE plugin flag on."""
    ctx = click.Context(dl.cli)
    ctx.invoked_subcommand = "EXAMPLE"
    ctx.params = {"plugin_drm": "example", "cdm_only": True, "no_proxy": True, **params}
    return dl(ctx, no_proxy=True)


def test_a_plugin_drm_run_builds_no_widevine_or_playready_device(
    builds: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="download"):
        run = flagged_run()

    assert builds == ["EXAMPLE_DEFAULT"]
    assert run.cdm.device_name == "EXAMPLE_DEFAULT"
    assert [r.message for r in caplog.records if r.message.startswith("Loaded")] == [
        "Loaded EXAMPLE CDM: EXAMPLE_DEFAULT"
    ]


def test_a_plugin_with_no_device_runs_with_no_cdm(
    builds: list[str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {"example": dataclasses.replace(FLAGGED, default_device=None)})

    with caplog.at_level(logging.INFO, logger="download"):
        run = flagged_run()

    assert builds == []
    assert run.cdm is None
    assert "Licensing with the EXAMPLE DRM plugin and no CDM" in caplog.text


def test_the_plugin_device_follows_the_client_kind_and_no_other_device_loads(
    builds: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": {"tv": "EXAMPLE_TV", "web": "wv_web"}})
    run = flagged_run()
    run.title_source = SimpleNamespace(cdm_client="web", cdm_clients=("tv", "web"))

    run.follow_cdm_client()

    assert builds == ["EXAMPLE_DEFAULT"]
    assert run.cdm.device_name == "EXAMPLE_DEFAULT"


def test_a_widevine_track_of_the_run_loads_its_device_at_the_licence_step(
    builds: list[str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    run = flagged_run()
    used: list[Any] = []

    def get_content_keys(self: Widevine, cdm: Any, **_: Any) -> None:
        used.append(cdm)
        self.content_keys[KID] = "01" * 16

    monkeypatch.setattr(Widevine, "get_content_keys", get_content_keys)
    ContentKeyResolver.LICENSE_KEY_CACHE.clear()
    keys = ContentKeyResolver(vaults_of(), run, stand_in_service(), "EXAMPLE", cdm_only=True)
    drm = Widevine(pssh=PSSH.new(system_id=PSSH.SystemId.Widevine, key_ids=[KID]), kid=KID)
    assert builds == ["EXAMPLE_DEFAULT"]

    with caplog.at_level(logging.INFO, logger="download"):
        keys.licence_for(SimpleNamespace(drm=[drm], id="v"), None, key_table())(drm, track_kid=None)

    assert builds == ["EXAMPLE_DEFAULT", "wv_device"]
    assert used[0].name == "wv_device"
    assert "Switching to the Widevine CDM" in caplog.text


def test_a_quality_key_of_another_system_does_not_replace_the_plugin_device(
    builds: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": {"example": "EXAMPLE_A", ">=1080": "wv_hd"}})
    run = flagged_run()

    run.preselect_cdm([SimpleNamespace(height=2160)])

    assert builds == ["EXAMPLE_A"]
    assert run.cdm.device_name == "EXAMPLE_A"


def test_an_import_of_a_service_that_is_not_installed_still_starts(builds: list[str]) -> None:
    ctx = click.Context(dl.cli)
    ctx.invoked_subcommand = "NOTINSTALLED"
    ctx.params = {"import_file": "export.json", "cdm_only": True, "no_proxy": True}

    dl(ctx, no_proxy=True)


def test_the_dl_config_never_asks_for_a_plugin() -> None:
    assert normalize_dl_config({"plugin_drm": "example", "range": ["HDR10"]}) == {"range_": ["HDR10"]}


def test_a_cdm_device_of_its_own_system_serves_only_that_system(builds: list[str]) -> None:
    """``--cdm`` names a Widevine device: the plugin flag still licenses with the plugin's own device."""
    run = flagged_run(cdm_name="wv_named")

    assert builds == ["EXAMPLE_DEFAULT"]
    assert run.cdm_for("widevine").name == "wv_named"
    assert builds == ["EXAMPLE_DEFAULT", "wv_named"]


def test_a_service_with_no_licence_path_for_the_plugin_stops_before_it_is_made(
    builds: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Services.load("EXAMPLE"), "PLUGIN_DRMS", ())

    with pytest.raises(click.ClickException, match="^EXAMPLE cannot license with the EXAMPLE DRM plugin$") as e:
        flagged_run()
    assert e.value.error_code is APIErrorCode.INVALID_PARAMETERS  # type: ignore[attr-defined]
    assert builds == []


def test_the_service_reads_the_requested_plugin_and_is_refused_without_a_path() -> None:
    class Declares(Service):
        PLUGIN_DRMS = ("example",)
        get_titles = get_tracks = get_chapters = print

    parent = SimpleNamespace(params={"plugin_drm": "example"})
    ctx = SimpleNamespace(parent=parent, obj=None)
    assert Declares.__new__(Declares, ctx).plugin_drm == "example"
    assert Declares.__new__(Declares, SimpleNamespace(parent=None, obj=None)).plugin_drm is None
    with pytest.raises(click.ClickException, match="cannot license with"):
        Service.__new__(type("Undeclared", (Declares,), {"PLUGIN_DRMS": ()}), ctx)


def help_text() -> str:
    result = CliRunner().invoke(dl.cli, ["--help"], terminal_width=200)
    assert result.exit_code == 0, result.output
    return result.output


def test_the_flag_exists_only_while_its_plugin_is_loaded(monkeypatch: pytest.MonkeyPatch, flagged: None) -> None:
    text = help_text()
    assert "--example" in text and "Use EXAMPLE." in text
    assert dl.cli.make_context("dl", ["--example", "EXAMPLE", "t"]).params["plugin_drm"] == "example"

    monkeypatch.setattr(plugins, "PLUGINS", {"example": EXAMPLE})
    assert "--example" not in help_text()
    with pytest.raises(click.NoSuchOption, match="--example"):
        dl.cli.make_context("dl", ["--example", "EXAMPLE", "t"])


def test_the_flag_leaves_a_service_option_of_the_same_word_to_the_service(flagged: None) -> None:
    after = dl.cli.make_context("dl", ["EXAMPLE", "--example", "t"])
    both = dl.cli.make_context("dl", ["--example", "EXAMPLE", "--example", "t"])

    assert after.params["plugin_drm"] is None and after.args == ["--example", "t"]
    assert both.params["plugin_drm"] == "example" and both.args == ["--example", "t"]


@pytest.mark.parametrize("word", ["cdm", "list", "help", "early"])
def test_a_plugin_whose_flag_dl_has_is_refused_at_load(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, word: str
) -> None:
    for name, flag in (("early", "early"), ("example", word)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "__init__.py").write_text(
            "from unshackle.core.plugins import DrmPlugin\n"
            f'PLUGIN = DrmPlugin("{name}", "{name.upper()}", "held", "own", "track", print, dl_flag="{flag}")\n',
            encoding="utf-8",
        )

    with caplog.at_level(logging.WARNING, logger="plugins"):
        found = load_folder(tmp_path)

    assert list(found) == ["early"]
    assert plugins.FAILURES == {"example": f"ValueError: dl already has the option --{word}"}
    assert [r.message for r in caplog.records] == [
        f"DRM plugin example failed to load: ValueError('dl already has the option --{word}')"
    ]


@pytest.mark.parametrize("word", ["Example", "-x", "two words", ""])
def test_a_bad_flag_word_is_refused(word: str) -> None:
    with pytest.raises(ValueError, match="Bad dl flag"):
        dataclasses.replace(EXAMPLE, dl_flag=word)
