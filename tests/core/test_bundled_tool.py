"""The binary that a plugin package bundles: the platform pick, the folder and zip forms, the SHA-256 pin and the cache."""

from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from unshackle.core import plugins
from unshackle.core.config import config

PLAT = "linux-x86_64"
PICK = plugins.bundle_platform  # the real pick: the autouse fixture replaces it in each test
NAME = "other.example"


@pytest.fixture(autouse=True)
def fresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Each test imports its own ``other.example`` package, on this platform folder, with its own cache folder."""
    monkeypatch.setattr(plugins, "bundle_platform", lambda: PLAT)
    monkeypatch.setattr(config.directories, "cache", tmp_path / "cache")
    for module in ("other", NAME):
        monkeypatch.delitem(sys.modules, module, raising=False)
    plugins.bundled_tool.cache_clear()
    yield
    for module in ("other", NAME):
        sys.modules.pop(module, None)
    plugins.bundled_tool.cache_clear()


def pinned(body: bytes) -> dict:
    return {"platforms": {PLAT: {"sha256": hashlib.sha256(body).hexdigest()}}}


def package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    zip_: bool = False,
    pins: object = None,
) -> Path:
    """An importable package ``other.example`` with ``body`` as its tool, not executable, pinned to ``body`` unless ``pins``
    gives the whole of ``binaries.json``."""
    root = tmp_path / "src" / "other" / "example"
    (root / "bin" / PLAT).mkdir(parents=True)
    (root / "__init__.py").write_text("", encoding="utf-8")
    (root.parent / "__init__.py").write_text("", encoding="utf-8")
    exe = root / "bin" / PLAT / "tool"
    exe.write_bytes(body)
    exe.chmod(0o644)
    if pins is None:
        pins = pinned(body)
    (root / "binaries.json").write_text(pins if isinstance(pins, str) else json.dumps(pins), encoding="utf-8")
    src = root.parents[1]
    if zip_:
        target = tmp_path / "plugin.zip"
        with zipfile.ZipFile(target, "w") as z:
            for path in src.rglob("*"):
                z.write(path, path.relative_to(src).as_posix())
        monkeypatch.syspath_prepend(str(target))
    else:
        monkeypatch.syspath_prepend(str(src))
    return exe


@pytest.mark.parametrize(
    ("os_name", "cpu", "expected"),
    [
        ("linux", "x86_64", "linux-x86_64"),
        ("linux", "aarch64", "linux-aarch64"),
        ("linux", "arm64", "linux-aarch64"),
        ("darwin", "arm64", "macos-arm64"),
        ("win32", "AMD64", "windows-x86_64"),
        ("darwin", "x86_64", None),
        ("win32", "ARM64", None),
    ],
)
def test_the_platform_pick(os_name: str, cpu: str, expected: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugins, "sys", SimpleNamespace(platform=os_name))
    monkeypatch.setattr(plugins, "platform", SimpleNamespace(machine=lambda: cpu))

    assert PICK() == expected


@pytest.mark.parametrize("plat", [None, "linux-aarch64"], ids=["no-platform-match", "no-bin-folder"])
def test_no_bundled_binary_for_this_machine_gives_none_at_debug_level(
    plat: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    package(tmp_path, monkeypatch, b"tool")
    monkeypatch.setattr(plugins, "bundle_platform", lambda: plat)

    with caplog.at_level("DEBUG", logger="plugins"):
        assert plugins.bundled_tool(NAME, "tool") is None

    assert [r.levelname for r in caplog.records] == ["DEBUG"] and not (tmp_path / "cache").exists()


def test_the_folder_form_runs_its_binary_in_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = package(tmp_path, monkeypatch, b"tool")

    found = plugins.bundled_tool(NAME, "tool")

    assert found == exe and not (tmp_path / "cache").exists()
    assert sys.platform == "win32" or found.stat().st_mode & 0o111


def test_the_zip_form_extracts_its_binary_once_and_reuses_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package(tmp_path, monkeypatch, b"tool", zip_=True)

    first = plugins.bundled_tool(NAME, "tool")
    assert first is not None
    written = first.stat().st_mtime_ns
    plugins.bundled_tool.cache_clear()
    second = plugins.bundled_tool(NAME, "tool")

    pin16 = hashlib.sha256(b"tool").hexdigest()[:16]
    assert second == first == tmp_path / "cache" / "example" / pin16 / "tool"
    assert (
        first.read_bytes() == b"tool"
        and first.stat().st_mtime_ns == written
        and list(first.parent.iterdir()) == [first]
    )
    assert sys.platform == "win32" or first.stat().st_mode & 0o111


def test_one_lookup_in_a_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = package(tmp_path, monkeypatch, b"tool")
    first = plugins.bundled_tool(NAME, "tool")
    exe.write_bytes(b"changed")

    assert plugins.bundled_tool(NAME, "tool") == first == exe


@pytest.mark.parametrize("zip_", [False, True], ids=["folder", "zip"])
def test_a_binary_that_does_not_match_its_pin_never_runs(
    zip_: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    exe = package(tmp_path, monkeypatch, b"tool", zip_=zip_, pins=pinned(b"other"))

    with caplog.at_level("DEBUG", logger="plugins"):
        assert plugins.bundled_tool(NAME, "tool") is None

    assert [(r.levelname, r.getMessage().count("\n")) for r in caplog.records] == [("WARNING", 0)]
    assert not (tmp_path / "cache").exists() and (zip_ or not exe.stat().st_mode & 0o111)


def test_a_cached_copy_that_does_not_match_its_pin_is_extracted_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package(tmp_path, monkeypatch, b"tool", zip_=True)
    cached = plugins.bundled_tool(NAME, "tool")
    assert cached is not None
    cached.write_bytes(b"damaged")
    plugins.bundled_tool.cache_clear()

    assert plugins.bundled_tool(NAME, "tool") == cached and cached.read_bytes() == b"tool"


def test_a_copy_that_another_process_holds_is_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package(tmp_path, monkeypatch, b"tool", zip_=True)
    replace = Path.replace

    def held(self: Path, target: Path) -> Path:
        other = self.with_name("other.part")
        other.write_bytes(b"tool")
        replace(other, target)
        raise PermissionError("the target is in use")

    monkeypatch.setattr(Path, "replace", held)

    found = plugins.bundled_tool(NAME, "tool")

    assert found is not None and found.read_bytes() == b"tool" and [p.name for p in found.parent.iterdir()] == ["tool"]


@pytest.mark.parametrize("pins", ["{", {"platforms": {}}], ids=["bad-json", "no-pin"])
def test_a_bad_pin_file_gives_none_at_debug_level(
    pins: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    package(tmp_path, monkeypatch, b"tool", pins=pins)

    with caplog.at_level("DEBUG", logger="plugins"):
        assert plugins.bundled_tool(NAME, "tool") is None

    assert [r.levelname for r in caplog.records] == ["DEBUG"]


def test_a_binary_that_cannot_be_extracted_gives_none_at_debug_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    package(tmp_path, monkeypatch, b"tool", zip_=True)
    (tmp_path / "cache").write_bytes(b"a file where the cache folder goes")

    with caplog.at_level("DEBUG", logger="plugins"):
        assert plugins.bundled_tool(NAME, "tool") is None

    assert [r.levelname for r in caplog.records] == ["DEBUG"]
