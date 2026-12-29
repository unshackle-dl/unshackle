"""Pins the SIGHUP config reload: a valid file swaps the users in, a bad or restart-only file leaves the old one."""

from __future__ import annotations

import asyncio
import importlib
import logging
from pathlib import Path

import pytest
import yaml
from aiohttp import web

from unshackle.commands import serve as serve_cmd
from unshackle.core import config as config_module
from unshackle.core.api.download_manager import DownloadQueueManager
from unshackle.core.api.events import bus
from unshackle.core.api.handlers import dashboard_authentication
from unshackle.core.api.routes import setup_routes
from unshackle.core.config import config

pytestmark = pytest.mark.unit

LOG = logging.getLogger("serve")
requests_downloader = importlib.import_module("unshackle.core.downloaders.requests")


@pytest.fixture
def running(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[web.Application, Path]:
    """An app serving the key ``old`` with one open CDM session, and a writable config path."""
    wvds = tmp_path / "wvds"
    prds = tmp_path / "prds"
    wvds.mkdir()
    prds.mkdir()
    (wvds / "dev.wvd").write_bytes(b"x")
    # a valid reload replaces every config section, so put each one back for the next test
    for name, value in list(vars(config).items()):
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(config.directories, "wvds", wvds)
    monkeypatch.setattr(config.directories, "prds", prds)
    monkeypatch.setattr(config, "serve", {"api_secret": "api", "users": {"old": {"devices": ["dev"]}}})
    path = tmp_path / "unshackle.yaml"
    monkeypatch.setattr(config_module, "config_path", path)

    app = web.Application()
    app["config"] = {"users": {"old": {"devices": ["dev"]}, "api": {"devices": ["dev"]}}, "devices": {}}
    app["cdms"] = {("old", "dev"): object()}
    return app, path


def _write(path: Path, **serve: object) -> None:
    path.write_text(yaml.safe_dump({"serve": {"api_secret": "api", **serve}}), encoding="utf8")


def _reload(app: web.Application) -> bool:
    return serve_cmd.reload_config(app, no_key=False, serve_widevine=True, serve_playready=True)


def test_valid_reload_swaps_the_accepted_keys(running: tuple[web.Application, Path]) -> None:
    app, path = running
    _write(path, users={"new": {"devices": ["dev"]}})

    assert _reload(app) is True
    assert set(app["config"]["users"]) == {"new", "api"}
    assert app["config"]["devices"] == {"dev": path.parent / "wvds" / "dev.wvd"}
    assert config.serve["users"] == {"new": {"devices": ["dev"]}}
    assert ("old", "dev") in app["cdms"]


def test_invalid_file_keeps_the_running_config(running: tuple[web.Application, Path]) -> None:
    app, path = running
    _write(path, users={"new": {"devices": ["dev"], "tier": "gold"}})

    assert _reload(app) is False
    assert set(app["config"]["users"]) == {"old", "api"}
    assert config.serve["users"] == {"old": {"devices": ["dev"]}}


def test_config_check_that_exits_is_rejected_not_fatal(
    running: tuple[web.Application, Path], caplog: pytest.LogCaptureFixture
) -> None:
    app, path = running
    path.write_text(yaml.safe_dump({"filename_replacements": {"&": None}}), encoding="utf8")

    with caplog.at_level(logging.ERROR, logger=LOG.name):
        assert _reload(app) is False
    assert [r.getMessage() for r in caplog.records if r.name == LOG.name] == [
        "Config reload rejected, keeping the running config: filename_replacements must map text to text, not {'&': None}"
    ]
    assert set(app["config"]["users"]) == {"old", "api"}
    assert config.serve["users"] == {"old": {"devices": ["dev"]}}


def test_restart_only_change_is_reported_not_applied(
    running: tuple[web.Application, Path], caplog: pytest.LogCaptureFixture
) -> None:
    app, path = running
    _write(path, users={"new": {"devices": ["dev"]}}, remote_only=True)

    with caplog.at_level(logging.WARNING, logger=LOG.name):
        assert _reload(app) is False
    assert "restart" in caplog.text and "remote_only" in caplog.text
    assert set(app["config"]["users"]) == {"old", "api"}


async def test_reload_that_drops_the_dashboard_key_closes_its_routes(
    running: tuple[web.Application, Path], aiohttp_client
) -> None:
    app, path = running
    config.serve["dashboard"] = {"key": "dash"}
    app.middlewares.append(dashboard_authentication)
    app["debug_api"] = False
    setup_routes(app, remote_only=True, dashboard=True)
    client = await aiohttp_client(app)
    assert (await client.get("/api/dashboard/status", headers={"X-Secret-Key": "dash"})).status == 200
    stream = await client.get("/api/dashboard/events", headers={"X-Secret-Key": "dash"})
    assert b"event: stats" in await stream.content.readuntil(b"\n\n")

    _write(path, users={"old": {"devices": ["dev"]}})
    assert _reload(app) is True
    assert (await client.get("/api/dashboard/status")).status == 404
    assert (await client.get("/api/dashboard/status", headers={"X-Secret-Key": "dash"})).status == 404
    bus.publish("job", {"after": "reload"})
    assert b"after" not in await asyncio.wait_for(stream.content.read(), 2)


def test_reload_with_a_limit_changes_the_job_share_only(running: tuple[web.Application, Path]) -> None:
    app, path = running
    _write(path, users={"old": {"devices": ["dev"]}}, global_speed_limit="6M")

    assert _reload(app) is True
    assert DownloadQueueManager(max_concurrent_downloads=2).worker_speed_limit() == 3_000_000
    assert requests_downloader.speed_limiter is None


@pytest.mark.parametrize("key", ["max_concurrent_downloads", "job_retention_hours"])
@pytest.mark.parametrize("value", [0, -1, True, "3", 1.5, None])
def test_job_settings_must_be_whole_numbers_of_1_or_more(
    running: tuple[web.Application, Path], caplog: pytest.LogCaptureFixture, key: str, value: object
) -> None:
    app, path = running
    _write(path, users={"new": {"devices": ["dev"]}}, **{key: value})

    with caplog.at_level(logging.ERROR, logger=LOG.name):
        assert _reload(app) is False
    assert [r.getMessage() for r in caplog.records if r.name == LOG.name] == [
        f"Config reload rejected, keeping the running config: serve.{key} must be a whole number of 1 or more, not {value!r}"
    ]
    assert set(app["config"]["users"]) == {"old", "api"}


def test_a_new_job_count_needs_a_restart_and_a_new_retention_does_not(
    running: tuple[web.Application, Path], caplog: pytest.LogCaptureFixture
) -> None:
    app, path = running
    manager = DownloadQueueManager()
    _write(path, users={"old": {"devices": ["dev"]}}, max_concurrent_downloads=3)
    with caplog.at_level(logging.WARNING, logger=LOG.name):
        assert _reload(app) is False
    assert "Config reload skipped, restart to apply: max_concurrent_downloads" in caplog.messages

    _write(path, users={"old": {"devices": ["dev"]}}, max_concurrent_downloads=2, job_retention_hours=48)
    assert _reload(app) is True
    assert manager.job_retention_hours == 48
