"""A run that licenses with a DRM plugin, by its dl flag or by the service's SOLE_DRM, loads no Widevine or PlayReady device first."""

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
from tests.drm_plugins import OTHER
from unshackle.commands.dl import dl, normalize_dl_config
from unshackle.core import plugins
from unshackle.core.cdm import loader
from unshackle.core.config import config
from unshackle.core.drm import Widevine
from unshackle.core.drm.key_resolution import ContentKeyResolver
from unshackle.core.plugins import load_folder
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.run_plan import api_plan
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


@pytest.fixture
def sole(monkeypatch: pytest.MonkeyPatch, builds: list[str]) -> list[str]:
    """``builds``, with the EXAMPLE service declaring the EXAMPLE plugin as the DRM of all its tracks."""
    monkeypatch.setattr(Services.load("EXAMPLE"), "PLUGIN_DRMS", ())
    monkeypatch.setattr(Services.load("EXAMPLE"), "SOLE_DRM", "example")
    return builds


def sole_run(**params: Any) -> dl:
    """dl of the EXAMPLE service with no plugin flag."""
    return flagged_run(plugin_drm=None, **params)


def test_the_run_of_a_service_with_one_plugin_drm_builds_no_widevine_or_playready_device(
    sole: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="download"):
        run = sole_run()

    assert sole == ["EXAMPLE_DEFAULT"], "the run of a service with one plugin DRM builds the configured device first"
    assert run.plugin_drm == "example"
    assert [r.message for r in caplog.records if r.message.startswith("Loaded")] == [
        "Loaded EXAMPLE CDM: EXAMPLE_DEFAULT"
    ]


def test_a_sole_plugin_with_no_device_logs_that_it_licenses(
    sole: list[str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {"example": dataclasses.replace(EXAMPLE, default_device=None)})

    with caplog.at_level(logging.INFO, logger="download"):
        run = sole_run()

    assert sole == []
    assert run.cdm is None
    assert "Licensing with the EXAMPLE DRM plugin" in caplog.text


@pytest.mark.parametrize("failures", [{}, {"example": "ImportError: broken"}])
def test_a_sole_plugin_that_is_not_loaded_builds_no_device(
    sole: list[str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failures: dict[str, str]
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {})
    monkeypatch.setattr(plugins, "FAILURES", failures)

    with caplog.at_level(logging.INFO, logger="download"):
        run = sole_run()

    assert sole == []
    assert run.cdm is None
    assert not [r.message for r in caplog.records if r.message.startswith(("Loaded", "Licensing"))]


def test_the_title_device_pick_of_a_sole_plugin_run_builds_no_other_device(
    sole: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": {"tv": "EXAMPLE_TV", "web": "wv_web", ">=1080": "wv_hd"}})
    run = sole_run()
    run.title_source = SimpleNamespace(cdm_client="web", cdm_clients=("tv", "web"))

    run.follow_cdm_client()
    run.preselect_cdm([SimpleNamespace(height=2160)])

    assert sole == ["EXAMPLE_DEFAULT"]
    assert run.cdm.device_name == "EXAMPLE_DEFAULT"


def test_all_drm_on_a_sole_plugin_run_is_ignored_with_one_line(
    sole: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="download"):
        sole_run(all_drm=True)

    assert [r.message for r in caplog.records] == ["--all-drm is ignored: EXAMPLE licenses with one DRM plugin only"]
    assert sole == ["EXAMPLE_DEFAULT"]


def test_an_import_of_a_sole_plugin_service_builds_no_device(sole: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {})

    assert sole_run(import_file="export.json").plugin_drm == "example"
    assert sole == []


def test_an_import_of_a_service_that_fails_to_load_still_starts(
    sole: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from unshackle.commands import dl as dl_module

    monkeypatch.setattr(dl_module, "ensure_loaded", lambda tag: None)

    assert sole_run(import_file="export.json").plugin_drm is None


@pytest.mark.parametrize(("listed", "expected"), [({"sole_drm": "example"}, []), ({}, ["wv_device"])])
def test_a_remote_client_takes_the_sole_plugin_from_the_server_list(
    sole: list[str], monkeypatch: pytest.MonkeyPatch, listed: dict[str, str], expected: list[str]
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {})
    monkeypatch.setattr(Services, "fetch_remote_services", lambda server: [{"tag": "EXAMPLE", **listed}])

    sole_run(remote=True)

    assert sole == expected


def test_a_remote_client_whose_service_list_fails_loads_as_before(
    sole: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(server: str | None) -> list:
        raise click.ClickException("Multiple remote services configured")

    monkeypatch.setattr(Services, "fetch_remote_services", refused)

    assert sole_run(remote=True).plugin_drm is None
    assert sole == ["wv_device"]


def test_a_rest_job_of_a_sole_plugin_service_builds_no_widevine_or_playready_device(sole: list[str]) -> None:
    ctx = api_plan({"cdm_only": True, "no_proxy": True}).context(dl.cli, "EXAMPLE")

    dl(ctx=ctx, **ctx.params)

    assert sole == ["EXAMPLE_DEFAULT"]


def test_the_service_takes_its_sole_plugin_unless_a_flag_of_a_listed_plugin_overrides_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {"example": FLAGGED, "other": dataclasses.replace(OTHER, dl_flag="other")})

    class Sole(Service):
        SOLE_DRM = "example"
        get_titles = get_tracks = get_chapters = print

    def made(cls: type[Service], flag: str | None) -> str | None:
        return cls.__new__(
            cls, SimpleNamespace(parent=SimpleNamespace(params={"plugin_drm": flag}), obj=None)
        ).plugin_drm

    assert made(Sole, None) == made(Sole, "example") == "example"
    with pytest.raises(click.ClickException, match="^Sole cannot license with the OTHER DRM plugin$"):
        made(Sole, "other")
    assert made(type("Listed", (Sole,), {"PLUGIN_DRMS": ("other",)}), "other") == "other"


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
    assert "Licensing with the EXAMPLE DRM plugin" in caplog.text


def test_the_plugin_device_follows_the_client_kind_and_no_other_device_loads(
    builds: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "cdm", {"EXAMPLE": {"tv": "EXAMPLE_TV", "web": "wv_web"}})
    run = flagged_run()
    run.title_source = SimpleNamespace(cdm_client="web", cdm_clients=("tv", "web"))

    run.follow_cdm_client()

    assert builds == ["EXAMPLE_DEFAULT"]
    assert run.cdm.device_name == "EXAMPLE_DEFAULT"


RUNS = pytest.mark.parametrize(("setup", "run_of"), [("builds", flagged_run), ("sole", sole_run)])


@RUNS
def test_a_widevine_track_of_the_run_loads_its_device_at_the_licence_step(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    setup: str,
    run_of: Any,
) -> None:
    builds = request.getfixturevalue(setup)
    run = run_of()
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


@RUNS
def test_a_cdm_device_of_its_own_system_serves_only_that_system(
    request: pytest.FixtureRequest, setup: str, run_of: Any
) -> None:
    """``--cdm`` names a Widevine device: the run still licenses with the plugin's own device."""
    builds = request.getfixturevalue(setup)
    run = run_of(cdm_name="wv_named")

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


def cli_run(monkeypatch: pytest.MonkeyPatch, args: list[str], dl_config: dict[str, Any]) -> tuple[list[Any], str]:
    """The plugin DRM of a ``dl <args> EXAMPLE t`` run through the click command, stopped at its device load.

    ``dl_config`` is the ``services.EXAMPLE.dl`` block. It also gives the output of the run.
    """
    monkeypatch.setitem(config.services, "EXAMPLE", {"dl": dl_config})
    seen: list[Any] = []

    def stop(self: dl) -> None:
        seen.append(self.plugin_drm)
        raise click.ClickException("stopped")

    monkeypatch.setattr(dl, "load_run_cdm", stop)
    result = CliRunner().invoke(dl.cli, ["--cdm-only", "--no-proxy", *args, "EXAMPLE", "t"])
    return seen, result.output


@pytest.fixture
def two_flags(monkeypatch: pytest.MonkeyPatch, flagged: None) -> None:
    """``flagged``, and the OTHER plugin with the dl flag ``--other``, which the EXAMPLE service also declares."""
    monkeypatch.setattr(plugins, "PLUGINS", {"example": FLAGGED, "other": dataclasses.replace(OTHER, dl_flag="other")})
    monkeypatch.setattr(Services.load("EXAMPLE"), "PLUGIN_DRMS", ("example", "other"))


@pytest.mark.usefixtures("two_flags")
@pytest.mark.parametrize(
    ("args", "expected"),
    [([], "example"), (["--no-example"], None), (["--other"], "other")],
    ids=["config", "no", "flag"],
)
def test_a_plugin_flag_word_in_the_service_dl_config_acts_as_its_flag_unless_the_command_line_chooses(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, args: list[str], expected: str | None
) -> None:
    with caplog.at_level(logging.WARNING):
        seen, _ = cli_run(monkeypatch, args, {"example": True})

    assert seen == [expected]
    assert not caplog.records


@pytest.mark.usefixtures("two_flags")
@pytest.mark.parametrize(
    ("dl_config", "warnings"),
    [
        ({"example": False}, []),
        ({"example": None}, []),
        ({"example": "yes"}, ["Failed to apply service dl override 'example'='yes': expected true or false"]),
        ({"example": True, "other": True}, ["Ignoring service dl overrides 'example', 'other': one DRM plugin only"]),
        ({"typo": True}, ["Ignoring unknown dl option 'typo' in service config"]),
    ],
    ids=["false", "null", "not_a_bool", "two_words", "unknown_word"],
)
def test_a_plugin_flag_word_that_is_not_true_alone_sets_no_plugin(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, dl_config: dict, warnings: list[str]
) -> None:
    with caplog.at_level(logging.WARNING):
        seen, _ = cli_run(monkeypatch, [], dl_config)

    assert seen == [None]
    assert [r.message for r in caplog.records] == warnings


def test_shell_completion_applies_no_plugin_flag_word(
    flagged: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setitem(config.services, "EXAMPLE", {"dl": {"example": "yes"}})
    ctx = dl.cli.make_context("dl", ["EXAMPLE", "t"], resilient_parsing=True)

    with caplog.at_level(logging.WARNING):
        dl.cli.resolve_command(ctx, ["EXAMPLE", "t"])

    assert ctx.params["plugin_drm"] is None
    assert not caplog.records


def test_a_plugin_flag_word_in_the_config_of_a_service_without_its_licence_path_is_refused(
    builds: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Services.load("EXAMPLE"), "PLUGIN_DRMS", ())

    seen, output = cli_run(monkeypatch, [], {"example": True})

    assert "EXAMPLE cannot license with the EXAMPLE DRM plugin" in output
    assert seen == [] and builds == []


@pytest.mark.parametrize(("args", "expected"), [([], "example"), (["--no-other-word"], None)], ids=["config", "no"])
def test_a_remote_client_takes_a_flag_word_of_its_config_that_the_server_lists_for_the_service(
    flagged: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    args: list[str],
    expected: str | None,
) -> None:
    monkeypatch.setattr(plugins, "PLUGINS", {})
    listed = [{"tag": "EXAMPLE", "plugin_flags": {"other-word": "example"}}]
    monkeypatch.setattr(Services, "fetch_remote_services", lambda server: listed)

    with caplog.at_level(logging.WARNING):
        seen, output = cli_run(monkeypatch, ["--remote", *args], {"other-word": True})

    assert seen == [expected], output
    assert not caplog.records


def test_a_rest_job_never_takes_the_plugin_from_the_service_dl_config(
    builds: list[str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setitem(config.services, "EXAMPLE", {"dl": {"example": True}})
    ctx = api_plan({"cdm_only": True, "no_proxy": True}).context(dl.cli, "EXAMPLE")

    with caplog.at_level(logging.WARNING):
        run = dl(ctx=ctx, **ctx.params)

    assert run.plugin_drm is None
    assert builds == ["wv_device"]
    assert not caplog.records


def help_text() -> str:
    result = CliRunner().invoke(dl.cli, ["--help"], terminal_width=200)
    assert result.exit_code == 0, result.output
    return result.output


def test_the_flag_exists_only_while_its_plugin_is_loaded(monkeypatch: pytest.MonkeyPatch, flagged: None) -> None:
    text = help_text()
    assert "--example" in text and "Use EXAMPLE." in text
    assert "--no-example" in text and "Ignore the plugin flag word" in text
    assert dl.cli.make_context("dl", ["--example", "EXAMPLE", "t"]).params["plugin_drm"] == "example"

    monkeypatch.setattr(plugins, "PLUGINS", {"example": EXAMPLE})
    assert "-example" not in help_text()
    for option in ("--example", "--no-example"):
        with pytest.raises(click.NoSuchOption, match=option):
            dl.cli.make_context("dl", [option, "EXAMPLE", "t"])


def test_the_flag_leaves_a_service_option_of_the_same_word_to_the_service(flagged: None) -> None:
    after = dl.cli.make_context("dl", ["EXAMPLE", "--example", "t"])
    both = dl.cli.make_context("dl", ["--example", "EXAMPLE", "--example", "t"])

    assert after.params["plugin_drm"] is None and after.args == ["--example", "t"]
    assert both.params["plugin_drm"] == "example" and both.args == ["--example", "t"]


@pytest.mark.parametrize(
    ("word", "clash"),
    [
        ("cdm", "cdm"),
        ("list", "list"),
        ("help", "help"),
        ("early", "early"),
        ("subs", "no-subs"),
        ("no-early", "no-early"),
    ],
)
def test_a_plugin_whose_flag_dl_has_is_refused_at_load(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, word: str, clash: str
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
    assert plugins.FAILURES == {"example": f"ValueError: dl already has the option --{clash}"}
    assert [r.message for r in caplog.records] == [
        f"DRM plugin example failed to load: ValueError('dl already has the option --{clash}')"
    ]


@pytest.mark.parametrize("word", ["Example", "-x", "two words", ""])
def test_a_bad_flag_word_is_refused(word: str) -> None:
    with pytest.raises(ValueError, match="Bad dl flag"):
        dataclasses.replace(EXAMPLE, dl_flag=word)
