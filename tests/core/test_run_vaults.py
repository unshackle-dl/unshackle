"""load_run_vaults: a dl run connects its remote key vaults in the background."""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import click
import pytest
from click.testing import CliRunner

from tests.commands.test_dl_exit_code import run_dl
from tests.core.test_commands_lazy import fresh_python
from tests.core.test_config_vaults import sqlite
from unshackle.core import vaults as vaults_module
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED, DownloadCancelled
from unshackle.core.vaults import Vaults, load_run_vaults

WAIT = 30


class RemoteVault:
    """A vault whose connect ends when ``gate`` lets it, then fails with ``error`` if it has one."""

    local = False

    def __init__(self, name: str, gate: Event | Barrier | None = None, error: str = "") -> None:
        self.name = name
        if gate:
            gate.wait(WAIT)
        if error:
            raise ConnectionError(error)


@pytest.fixture(autouse=True)
def remote_type(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setitem(vaults_module.MODULES, "Remote", RemoteVault)
    DOWNLOAD_CANCELLED.clear()
    yield
    DOWNLOAD_CANCELLED.clear()


@pytest.fixture
def gate() -> Iterator[Event]:
    """The connect of a slow vault, opened at teardown so no loader outlives its test."""
    gate = Event()
    yield gate
    gate.set()


def load(monkeypatch: pytest.MonkeyPatch, *configs: dict[str, Any]) -> Vaults:
    monkeypatch.setattr(config, "key_vaults", list(configs))
    return load_run_vaults("EXAMPLE", critical={"sqlite"})


def remote(name: str, **kwargs: Any) -> dict[str, Any]:
    return {"type": "Remote", "name": name, **kwargs}


def load_lines(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str]]:
    return [(r.levelname, r.getMessage()) for r in caplog.records if r.name == vaults_module.load_log.name]


def test_a_reader_waits_for_the_whole_load_and_sees_the_config_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, gate: Event
) -> None:
    vaults = load(monkeypatch, remote("slow", gate=gate), sqlite(tmp_path), remote("fast"))

    with ThreadPoolExecutor(3) as pool:
        reads = [
            pool.submit(lambda: [v.name for v in vaults]),
            pool.submit(lambda: [v.name for v in vaults.vaults]),
            pool.submit(lambda: len(vaults)),
        ]
        assert not vaults.loaded.is_set()
        assert not any(read.done() for read in reads)
        gate.set()
        assert [read.result(WAIT) for read in reads] == [["slow", "local", "fast"], ["slow", "local", "fast"], 3]


def test_the_remote_vaults_connect_at_the_same_time(monkeypatch: pytest.MonkeyPatch) -> None:
    both = Barrier(2)

    vaults = load(monkeypatch, remote("one", gate=both), remote("two", gate=both))

    assert [v.name for v in vaults] == ["one", "two"]


def test_a_critical_vault_that_fails_stops_the_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        load(monkeypatch, {"type": "SQLite", "name": "local"})


def test_the_result_is_logged_once_with_no_reader(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, gate: Event
) -> None:
    caplog.set_level(logging.INFO)
    vaults = load(
        monkeypatch, remote("dead", gate=gate, error="refused"), remote("up"), remote("gone", error="no host")
    )
    assert load_lines(caplog) == []

    gate.set()
    assert vaults.loaded.wait(WAIT)
    assert len(vaults) == 1

    assert load_lines(caplog) == [
        ("WARNING", "Failed to load 2 vault(s): dead, gone"),
        ("INFO", "Loaded 1/3 Vaults: up"),
    ]


def test_a_load_that_ends_after_the_set_up_holds_its_result_until_the_first_read(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, gate: Event
) -> None:
    caplog.set_level(logging.DEBUG)
    vaults = load(monkeypatch, remote("dead", gate=gate, error="refused"), remote("up"))
    vaults.setup_over = True

    gate.set()
    assert vaults.loaded.wait(WAIT)
    assert load_lines(caplog) == [("WARNING", "Failed to load 1 vault(s): dead")]

    assert [v.name for v in vaults.vaults] == ["up"]
    assert len(vaults) == 1
    assert load_lines(caplog) == [("WARNING", "Failed to load 1 vault(s): dead"), ("INFO", "Loaded 1/2 Vaults: up")]


def test_readers_at_the_same_time_log_the_held_result_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, gate: Event
) -> None:
    caplog.set_level(logging.INFO)
    vaults = load(monkeypatch, remote("slow", gate=gate))
    vaults.setup_over = True

    with ThreadPoolExecutor(4) as pool:
        reads = [pool.submit(len, vaults) for _ in range(4)]
        assert not any(read.done() for read in reads)
        gate.set()
        assert [read.result(WAIT) for read in reads] == [1] * 4

    assert load_lines(caplog) == [("INFO", "Loaded 1/1 Vaults: slow")]


@pytest.mark.usefixtures("example_service")
def test_the_dl_set_up_ends_before_the_service_runs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runs: list[Vaults] = []
    seen: list[bool] = []

    def connect(service: str, critical: set[str]) -> Vaults:
        runs.append(load_run_vaults(service, critical))
        seen.append(runs[0].setup_over)
        return runs[0]

    monkeypatch.setattr("unshackle.commands.dl.load_run_vaults", connect)

    result = run_dl(monkeypatch, tmp_path, None, "--list", authenticate=lambda *a, **k: seen.append(runs[0].setup_over))

    assert result.exit_code == 0
    assert seen == [False, True]


def test_a_cancelled_wait_keeps_the_held_result_for_the_next_reader(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    vaults = Vaults("EXAMPLE")
    vaults.held = "Loaded 0/1 Vaults"
    vaults.loaded.clear()
    DOWNLOAD_CANCELLED.set()

    with pytest.raises(DownloadCancelled):
        vaults.wait_loaded(cancellable=True)
    assert load_lines(caplog) == []

    vaults.loaded.set()
    assert len(vaults) == 0
    assert load_lines(caplog) == [("INFO", "Loaded 0/1 Vaults")]


def test_a_cancel_ends_the_wait_for_a_dead_vault(monkeypatch: pytest.MonkeyPatch, gate: Event) -> None:
    vaults = load(monkeypatch, remote("dead", gate=gate))
    DOWNLOAD_CANCELLED.set()

    with pytest.raises(DownloadCancelled):
        vaults.get_key("0" * 32)


def test_a_cancel_loses_no_vault_write_during_the_load(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    kid = UUID(int=1)
    vaults = load(monkeypatch, sqlite(tmp_path))
    polls = iter([False])
    monkeypatch.setattr(vaults, "loaded", SimpleNamespace(wait=lambda timeout: next(polls, True)))
    DOWNLOAD_CANCELLED.set()

    vaults.licensed({kid: "ab" * 16})
    vaults.wait_writes()

    assert vaults.vaults[0].get_key(kid, "EXAMPLE") == "ab" * 16


def test_a_loader_that_crashes_leaves_the_other_vaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class Panic(BaseException):
        pass

    def crash(**_: Any) -> None:
        raise Panic

    monkeypatch.setitem(vaults_module.MODULES, "Crash", crash)

    vaults = load(monkeypatch, {"type": "Crash", "name": "bad"}, sqlite(tmp_path))

    assert [v.name for v in vaults] == ["local"]
    assert "Failed to load 1 vault(s): bad" in caplog.text


@pytest.mark.usefixtures("example_service")
def test_a_list_run_ends_while_a_vault_still_connects(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, gate: Event
) -> None:
    runs: list[Vaults] = []

    def connect(service: str, critical: set[str]) -> Vaults:
        monkeypatch.setattr(config, "key_vaults", [remote("slow", gate=gate)])
        runs.append(load_run_vaults(service, critical))
        return runs[0]

    monkeypatch.setattr("unshackle.commands.dl.load_run_vaults", connect)

    assert run_dl(monkeypatch, tmp_path, None, "--list").exit_code == 0
    assert not runs[0].loaded.is_set()


def test_a_run_that_ends_first_does_not_wait_for_a_dead_vault() -> None:
    script = """
import threading
from unshackle.core import vaults
from unshackle.core.config import config

vaults.MODULES["Dead"] = lambda **kwargs: threading.Event().wait()
config.key_vaults = [{"type": "Dead", "name": "dead"}]
print(vaults.load_run_vaults("EXAMPLE", critical={"sqlite"}).loaded.is_set())
"""
    run = fresh_python(script)

    assert (run.returncode, run.stdout.split()) == (0, ["False"])


@pytest.mark.usefixtures("example_service")
def test_a_help_run_loads_no_vault_cdm_or_proxy_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    from unshackle.commands import dl as dl_module

    loads: list[str] = []
    monkeypatch.setattr(dl_module.config, "output_template", {"movies": "{title}"})
    monkeypatch.setattr(dl_module, "load_run_vaults", lambda *a, **k: loads.append("vaults"))
    monkeypatch.setattr(dl_module, "load_proxy_providers", lambda: loads.append("proxies"))
    monkeypatch.setattr(dl_module.dl, "load_run_cdm", lambda self: loads.append("cdm"))
    args = ["EXAMPLE", "--help"]
    monkeypatch.setattr(sys, "argv", ["unshackle", "dl", *args])

    result = CliRunner().invoke(dl_module.dl.cli, args)

    assert result.exit_code == 0
    assert "Usage" in result.output
    assert loads == []


@pytest.mark.usefixtures("example_service")
def test_the_title_menu_opens_after_the_load(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from unshackle.commands import dl as dl_module
    from unshackle.core.titles import Movie, Movies

    def two_titles(service: Any, *_: Any, **__: Any) -> None:
        movies = [Movie(id_=f"movie-{n}", service=type(service), name=f"Title {n}", year=2020) for n in (1, 2)]
        monkeypatch.setattr(type(service), "get_titles", lambda self: Movies(movies))

    events: list[str] = []
    monkeypatch.setattr(Vaults, "wait_loaded", lambda self, **_: events.append("wait"))
    monkeypatch.setattr(dl_module, "select_multiple", lambda *a, **k: events.append("menu"))

    run_dl(monkeypatch, tmp_path, None, "--select-titles", "--no-cache", authenticate=two_titles)

    assert events == ["wait", "menu"]


def test_a_job_keeps_the_warning_of_a_vault_that_fails_during_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, gate: Event, capsys: pytest.CaptureFixture[str]
) -> None:
    """The run's own stderr is captured, and only the stderr of the job worker reaches the job."""
    import unshackle.commands.dl as dl_module
    from unshackle.core.api import download_manager, handlers
    from unshackle.core.run_plan import RunOutcome
    from unshackle.core.services import Services

    class FakeDl:
        cli = dl_module.dl.cli

        def __init__(self, ctx: click.Context, **kwargs: object) -> None:
            self.vaults = load(monkeypatch, remote("dead", gate=gate, error="refused"))

        def result(self, **kwargs: object) -> RunOutcome:
            gate.set()
            assert self.vaults.loaded.wait(WAIT)
            return RunOutcome([], [], None)

    monkeypatch.setattr(dl_module, "dl", FakeDl)
    monkeypatch.setattr(Services, "get_path", staticmethod(lambda tag: tmp_path))
    monkeypatch.setattr(Services, "load", staticmethod(lambda tag: object))
    monkeypatch.setattr(handlers, "instantiate_service", lambda *a, **k: object())

    download_manager.perform_download("job-1", "EXAMPLE", "t1", {})

    assert "Failed to load 1 vault(s): dead" in capsys.readouterr().err
