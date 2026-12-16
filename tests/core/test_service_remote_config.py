"""``services.<TAG>.dl`` ``remote``, ``server`` and ``local_proxy`` route a service without ``--remote``. Explicit CLI values win."""

from __future__ import annotations

from typing import Any, cast

import click
import pytest

from unshackle.commands import search as search_module
from unshackle.commands.dl import dl
from unshackle.commands.search import search
from unshackle.core.config import config
from unshackle.core.services import Services


def make_ctx(
    command: click.Command, args: list[str] | None = None, default_map: dict[str, Any] | None = None
) -> click.Context:
    """Parse the group options of a real ``Services`` command, without running its callback."""
    return command.make_context(
        command.name or "dl", [*(args or []), "EXAMPLE", "title"], default_map=default_map or {}
    )


def group(ctx: click.Context) -> Services:
    return cast(Services, ctx.command)


@pytest.fixture
def routed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str | None]]:
    """Record the path get_command takes and the server it passes, without loading a service or calling a server."""
    calls: list[tuple[str, str | None]] = []

    def remote(name: str, server_name: str | None) -> click.Command:
        calls.append(("remote", server_name))
        return click.Command(name)

    def local(tag: str) -> Any:
        calls.append(("local", None))
        return type("FakeService", (), {"cli": click.Command(tag)})

    monkeypatch.setattr(Services, "make_remote_command", staticmethod(remote))
    monkeypatch.setattr(Services, "load", staticmethod(local))
    return calls


@pytest.mark.parametrize("command", [dl.cli, search])
def test_service_remote_routes_to_remote_command(
    monkeypatch: pytest.MonkeyPatch, routed: list[tuple[str, str | None]], command: click.Command
) -> None:
    """The typed name matches the config key in any case, as a service only the server has keeps the typed case."""
    monkeypatch.setattr(config, "services", {"EXAMPLE": {"dl": {"remote": True, "server": "box", "local_proxy": True}}})
    ctx = make_ctx(command)
    group(ctx).resolve_command(ctx, ["example", "title"])
    assert routed == [("remote", "box")]
    assert ctx.params["remote"] is True
    assert ctx.params["server"] == "box"
    assert ctx.params["local_proxy"] is True


@pytest.mark.parametrize(
    ("services", "args", "default_map", "expected"),
    [
        ({"OTHER": {"dl": {"remote": True}}}, [], None, ("local", None)),
        ({"EXAMPLE": {"dl": {"remote": True, "server": "box"}}}, ["--server", "other"], None, ("remote", "other")),
        ({"EXAMPLE": {"dl": {"remote": False}}}, [], {"remote": True}, ("local", None)),
        ({"EXAMPLE": {"dl": {"remote": "false"}}}, [], None, ("local", None)),
        ({"EXAMPLE": {"dl": {"remote": True}}}, ["--local"], {"remote": True}, ("local", None)),
    ],
    ids=["other-service", "cli-server-wins", "service-false-beats-global", "quoted-false-is-cast", "cli-local-wins"],
)
def test_routing_precedence(
    monkeypatch: pytest.MonkeyPatch,
    routed: list,
    services: dict,
    args: list[str],
    default_map: dict[str, Any] | None,
    expected: tuple[str, str | None],
) -> None:
    monkeypatch.setattr(config, "services", services)
    ctx = make_ctx(dl.cli, args, default_map)
    group(ctx).get_command(ctx, "EXAMPLE")
    assert routed == [expected]


@pytest.mark.parametrize("key", ["remote", "local_proxy"])
def test_invalid_value_names_the_config_key(monkeypatch: pytest.MonkeyPatch, routed: list, key: str) -> None:
    monkeypatch.setattr(config, "services", {"EXAMPLE": {"dl": {key: "maybe"}}})
    ctx = make_ctx(dl.cli)
    with pytest.raises(click.ClickException, match=rf"services\.EXAMPLE\.dl\.{key}"):
        group(ctx).get_command(ctx, "EXAMPLE")


def test_import_ignores_service_remote(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "services", {"EXAMPLE": {"dl": {"remote": True, "local_proxy": True}}})
    monkeypatch.setattr(Services, "make_import_command", staticmethod(lambda tag, ctx: click.Command(tag)))
    ctx = make_ctx(dl.cli, ["--import", "export.json"], {"remote": True, "server": "other"})
    group(ctx).resolve_command(ctx, ["EXAMPLE", "title"])
    assert ctx.params["remote"] is False
    assert ctx.params["server"] is None
    assert ctx.params["local_proxy"] is False


class Launched(Exception):
    """Stops the search callback at launch, after the checks that read the routing."""


@pytest.mark.parametrize(
    ("services", "args", "expected"),
    [
        ({"EXAMPLE": {"dl": {"remote": True, "local_proxy": True}}}, [], (True, True)),
        ({"EXAMPLE": {"dl": {"remote": True, "local_proxy": True}}}, ["--local"], (False, False)),
        ({"EXAMPLE": {"dl": {"local_proxy": True}}}, [], (False, False)),
    ],
    ids=["remote", "cli-local-wins", "no-remote"],
)
def test_search_reads_the_service_local_proxy(
    monkeypatch: pytest.MonkeyPatch, routed: list, services: dict, args: list[str], expected: tuple[bool, bool]
) -> None:
    """A config ``local_proxy`` reaches a remote search and turns off on a local one."""
    seen: dict[str, Any] = {}

    def launch(ctx: click.Context, *_: Any) -> None:
        seen.update(ctx.params)
        raise Launched

    monkeypatch.setattr(config, "services", services)
    monkeypatch.setattr(search_module, "launch", launch)
    monkeypatch.setattr(search_module, "load_service_config", lambda *_, **__: {})
    monkeypatch.setattr(search_module, "load_proxy_providers", lambda: [])
    with pytest.raises(Launched):
        search.main([*args, "EXAMPLE", "q"], prog_name="search", standalone_mode=False)
    assert (seen["remote"], seen["local_proxy"]) == expected
    assert routed == [("remote" if expected[0] else "local", None)]


def test_search_refuses_no_proxy_with_the_service_local_proxy(monkeypatch: pytest.MonkeyPatch, routed: list) -> None:
    monkeypatch.setattr(config, "services", {"EXAMPLE": {"dl": {"remote": True, "local_proxy": True}}})
    with pytest.raises(click.UsageError, match=r"with --no-proxy\.$"):
        search.main(["--no-proxy", "EXAMPLE", "q"], prog_name="search", standalone_mode=False)
