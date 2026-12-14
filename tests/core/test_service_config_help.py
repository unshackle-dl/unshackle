"""dl <TAG> -h ends with the unshackle.yaml dl block of the service's options; search -h does not."""

from __future__ import annotations

import sys
from typing import Any

import click
import pytest
from click.testing import CliRunner

from unshackle.core import services
from unshackle.core.constants import context_settings
from unshackle.core.services import Services, config_help

pytestmark = pytest.mark.unit

BLOCK = """unshackle.yaml:
  dl:
    EXAMPLE:
      movie: true|false
      loud: true|false
      device: android_tv|web
      region: [<text>]
      lang: [en|fr]
      limit: <integer>"""


def make_service(epilog: str | None = None) -> Any:
    """A new service class per call, as get_command sets the epilog on the shared command."""

    class EXAMPLE:
        @staticmethod
        @click.command(name="EXAMPLE", epilog=epilog)
        @click.argument("title", type=str)
        @click.option("-m", "--movie", is_flag=True, default=False)
        @click.option("--loud/--quiet", default=True)
        @click.option("-d", "--device", type=click.Choice(["android_tv", "web"]))
        @click.option("--region", multiple=True)
        @click.option("--lang", type=click.Choice(["en", "fr"]), multiple=True)
        @click.option("--limit", type=int)
        @click.option("--secret", hidden=True)
        def cli(**kwargs: Any) -> None:
            pass

    return EXAMPLE


def test_the_block_names_each_visible_option_with_its_values() -> None:
    assert str(config_help("EXAMPLE", make_service().cli)) == BLOCK


def test_the_block_takes_the_option_panel_styles() -> None:
    import rich_click.rich_click as styles

    block = config_help("EXAMPLE", make_service().cli)
    assert block is not None
    assert block.style == ""
    spans = {block.plain[s.start : s.end]: s.style for s in block.spans}
    assert spans["unshackle.yaml"] == styles.STYLE_OPTIONS_PANEL_TITLE_STYLE
    assert spans["dl"] == styles.STYLE_OPTION
    assert spans["true"] == styles.STYLE_METAVAR
    assert spans["|"] == styles.STYLE_METAVAR_SEPARATOR


def test_a_service_with_no_options_gets_no_block() -> None:
    assert config_help("EXAMPLE", click.Command("EXAMPLE", params=[click.Argument(["title"])])) is None


def patch_services(monkeypatch: pytest.MonkeyPatch, argv: list[str], service: Any) -> None:
    monkeypatch.setattr(sys, "argv", ["unshackle", *argv])
    monkeypatch.setattr(Services, "get_tag", staticmethod(lambda name: name.upper()))
    monkeypatch.setattr(Services, "load", staticmethod(lambda tag: service))
    monkeypatch.setattr(services, "ensure_loaded", lambda tag: service)
    monkeypatch.setattr(services, "check_load_errors", lambda tag=None: None)


def run(group_name: str, service: Any, monkeypatch: pytest.MonkeyPatch, name: str = "EXAMPLE") -> str:
    args = [name, "-h"]
    patch_services(monkeypatch, [group_name, *args], service)
    group = Services(name=group_name, context_settings=context_settings)
    result = CliRunner().invoke(group, args, prog_name=group_name, terminal_width=120)
    assert result.exit_code == 0, result.output
    return click.unstyle(result.output)


def test_dl_help_ends_with_the_block_in_line_with_the_help_text(monkeypatch: pytest.MonkeyPatch) -> None:
    lines = run("dl", make_service(), monkeypatch).rstrip().splitlines()[-9:]
    assert [line.rstrip() for line in lines] == [f"     {line}" for line in BLOCK.splitlines()]


def test_the_block_names_the_service_as_typed(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "    example:" in run("dl", make_service(), monkeypatch, name="example")


def test_search_help_has_no_block(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "unshackle.yaml" not in run("search", make_service(), monkeypatch)


def test_a_service_epilog_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    output = run("dl", make_service(epilog="Own epilog."), monkeypatch)
    assert "Own epilog." in output and "unshackle.yaml" not in output


def test_a_run_without_help_sets_no_epilog(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_services(monkeypatch, ["dl", "EXAMPLE", "an-id"], make_service())
    group = Services(name="dl")
    assert group.get_command(click.Context(group, info_name="dl"), "EXAMPLE").epilog is None
