"""Discovery lists each services directory once and checks the services of a slow disk side by side."""

from __future__ import annotations

import os
import sys
import threading
from itertools import chain, repeat
from pathlib import Path
from types import SimpleNamespace

import pytest

from unshackle.core import services
from unshackle.core.config import config

pytestmark = pytest.mark.unit


def add_service(root: Path, tag: str) -> Path:
    path = root / tag / "__init__.py"
    path.parent.mkdir(parents=True)
    path.write_text("")
    return path


@pytest.fixture(params=[0.0, float("inf")], ids=["threads", "serial"])
def each_mode(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(services, "SLOW_CHECK_SECONDS", request.param)


def test_only_a_folder_with_an_init_file_is_a_service(tmp_path: Path, each_mode: None) -> None:
    expected = {add_service(tmp_path, tag) for tag in ("EXAMPLE", "OTHER", ".hidden")}
    (tmp_path / ".git").mkdir()
    (tmp_path / "NOINIT").mkdir()
    (tmp_path / "README.md").write_text("")

    found = services.service_paths(tmp_path)
    assert len(found) == 3 and set(found) == expected


@pytest.mark.skipif(sys.platform == "win32", reason="a symlink needs a privilege on Windows")
def test_a_linked_service_is_found_and_a_broken_init_link_still_shows(tmp_path: Path, each_mode: None) -> None:
    """A service whose ``__init__.py`` link is broken must reach the loader, which reports it."""
    target = add_service(tmp_path / "elsewhere", "EXAMPLE").parent
    root = tmp_path / "svc"
    (root / "BROKEN").mkdir(parents=True)
    (root / "BROKEN" / "__init__.py").symlink_to(tmp_path / "gone")
    (root / "LINKED").symlink_to(target)
    (root / "DANGLING").symlink_to(tmp_path / "gone")

    assert {path.parent.name for path in services.service_paths(root)} == {"BROKEN", "LINKED"}


def test_a_directory_that_cannot_be_listed_has_no_services(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("")
    assert services.service_paths(tmp_path / "missing") == []
    assert services.service_paths(tmp_path / "file") == []


def test_the_first_source_wins_and_the_later_one_is_named(
    tmp_path: Path, each_mode: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    kept = add_service(first, "OTHER")
    add_service(second, "OTHER")
    example = add_service(second, "EXAMPLE")
    monkeypatch.setattr(config.directories, "services", [str(first), str(tmp_path / "missing"), str(second)])

    paths, shadowed = services.discover_services()
    assert paths == [example, kept]
    assert len(shadowed) == 1 and shadowed[0].startswith("OTHER: using ")


@pytest.mark.parametrize("serial", range(7))
def test_a_check_that_moves_to_threads_midway_keeps_its_own_path(
    serial: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number in range(6):
        (tmp_path / f"PLAIN{number}").mkdir()
        add_service(tmp_path, f"TAG{number}")
    order = [tmp_path / name / "__init__.py" for name in os.listdir(tmp_path)]
    clock = chain(repeat(0.0, serial + 1), repeat(1e9))
    monkeypatch.setattr(services, "time", SimpleNamespace(perf_counter=clock.__next__))

    assert services.service_paths(tmp_path) == [path for path in order if path.exists()]


def test_a_slow_disk_is_checked_on_several_threads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Discovery has both checks in progress at once, or the barrier breaks."""
    expected = {add_service(tmp_path, tag) for tag in ("EXAMPLE", "OTHER")}
    both = threading.Barrier(2, timeout=10)
    checked: list[str] = []
    lexists = os.path.lexists

    def check(path: str) -> bool:
        checked.append(path)
        both.wait()
        return lexists(path)

    monkeypatch.setattr(services, "SLOW_CHECK_SECONDS", 0.0)
    monkeypatch.setattr(services.os.path, "lexists", check)
    monkeypatch.setattr(config.directories, "services", [str(tmp_path)])
    assert set(services.discover_services()[0]) == expected
    assert len(checked) == 2


def test_a_fast_disk_starts_no_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for tag in ("EXAMPLE", "OTHER"):
        add_service(tmp_path, tag)
    threads: set[int] = set()
    lexists = os.path.lexists

    def check(path: str) -> bool:
        threads.add(threading.get_ident())
        return lexists(path)

    monkeypatch.setattr(services, "SLOW_CHECK_SECONDS", float("inf"))
    monkeypatch.setattr(services.os.path, "lexists", check)
    assert len(services.service_paths(tmp_path)) == 2
    assert threads == {threading.get_ident()}
