"""dl --remote <TAG> -h ends with the dl block built from the options the server lists."""

from __future__ import annotations

import json
import sys
from typing import Any

import click
import pytest
from click.testing import CliRunner

from unshackle.core.api import routes
from unshackle.core.constants import context_settings
from unshackle.core.service import Service
from unshackle.core.services import Services


class EXAMPLE(Service):
    """Example service."""

    @staticmethod
    @click.command(name="EXAMPLE")
    @click.argument("title", type=str)
    @click.option("--movie", is_flag=True, default=False)
    @click.option("--loud/--quiet", default=True)
    @click.option("--device", type=click.Choice(["android_tv", "web"]))
    @click.option("--region", multiple=True)
    @click.pass_context
    def cli(ctx: click.Context, **kwargs: Any) -> None:
        pass


def test_remote_dl_help_ends_with_the_block(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Services, "load", staticmethod(lambda tag: EXAMPLE))
    monkeypatch.setattr(routes, "SERVICE_DETAILS", {})
    listing = json.loads(json.dumps(routes.service_details("EXAMPLE")))
    monkeypatch.setattr(Services, "fetch_remote_services", staticmethod(lambda server: [listing]))
    monkeypatch.setattr(Services, "get_tag", staticmethod(lambda name: name))
    args = ["--remote", "EXAMPLE", "-h"]
    monkeypatch.setattr(sys, "argv", ["unshackle", "dl", *args])

    group = Services(name="dl", params=[click.Option(["--remote"], is_flag=True)], context_settings=context_settings)
    result = CliRunner().invoke(group, args, prog_name="dl", terminal_width=120)

    assert result.exit_code == 0, result.output
    assert [line.strip() for line in click.unstyle(result.output).rstrip().splitlines()[-7:]] == [
        "unshackle.yaml:",
        "dl:",
        "EXAMPLE:",
        "movie: true|false",
        "loud: true|false",
        "device: android_tv|web",
        "region: [<text>]",
    ]
