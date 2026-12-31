"""The DRM plugin seam: the registry and loader, the facts core reads, the CDM catalogue and the wire and export forms."""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import click
import pytest
from click.testing import CliRunner

from tests.drm_plugins import ExampleDevice
from unshackle.commands.dl import dl
from unshackle.commands.env import env
from unshackle.core import plugins
from unshackle.core.api import handlers
from unshackle.core.cdm import loader
from unshackle.core.cdm.choice import choose_cdm, drm_system
from unshackle.core.cdm.detect import cdm_system
from unshackle.core.config import config
from unshackle.core.drm import ClearKeyCTR, CustomDRM, held_key, own_cipher
from unshackle.core.plugins import DrmPlugin, load_folder
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.services import Services
from unshackle.core.tracks import Video
from unshackle.core.wire import drm_from_dict

pytestmark = pytest.mark.unit

KID = UUID(hex="11111111111111111111111111111111")
SOURCE = """from unshackle.core.plugins import DrmPlugin
from .{module} import decrypt

PLUGIN = DrmPlugin(id="{id}", label="EXAMPLE", licensing="held", media="own", mode="track", decrypt=decrypt)
"""
HELPER = "def decrypt(drm, src, dst):\n    dst.write_bytes(src.read_bytes())\n"


def plugin_folder(folder: Path, name: str, plugin_id: str = "example") -> Path:
    """A folder plugin ``name`` that imports a helper module of its own package."""
    path = folder / name
    path.mkdir(parents=True)
    (path / "__init__.py").write_text(SOURCE.format(module="helper", id=plugin_id), encoding="utf-8")
    (path / "helper.py").write_text(HELPER, encoding="utf-8")
    return path


def plugin_zip(folder: Path, name: str, plugin_id: str = "example") -> Path:
    """The zip form: the package folder ``name`` inside ``name``.zip, as the plugins zip script builds it."""
    path = folder / f"{name}.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(f"{name}/__init__.py", SOURCE.format(module="helper", id=plugin_id))
        z.writestr(f"{name}/helper.py", HELPER)
    return path


@pytest.mark.parametrize("make", [plugin_folder, plugin_zip], ids=["folder", "zip"])
def test_the_registry_loads_a_plugin_and_its_own_modules(tmp_path: Path, make) -> None:
    make(tmp_path, "example_pkg")

    found = load_folder(tmp_path)

    assert list(found) == ["example"] and found["example"].label == "EXAMPLE"
    src, dst = tmp_path / "in.bin", tmp_path / "out.bin"
    src.write_bytes(b"EXAMPLE")
    found["example"].decrypt(None, src, dst)  # type: ignore[arg-type]
    assert dst.read_bytes() == b"EXAMPLE"


def test_a_plugin_that_fails_to_load_gives_one_warning_naming_the_file(tmp_path: Path, caplog) -> None:
    (tmp_path / "broken.zip").write_bytes(b"not a zip")
    (tmp_path / "noplugin").mkdir()
    (tmp_path / "noplugin" / "__init__.py").write_text("", encoding="utf-8")
    plugin_folder(tmp_path, "good")

    with caplog.at_level(logging.WARNING):
        found = load_folder(tmp_path)

    assert list(found) == ["example"]
    assert [m.split(":")[0] for m in caplog.messages] == [
        "DRM plugin broken.zip failed to load",
        "DRM plugin noplugin failed to load",
    ]


def test_a_plugin_that_exits_at_import_gives_one_warning(tmp_path: Path, caplog) -> None:
    (tmp_path / "exits").mkdir()
    (tmp_path / "exits" / "__init__.py").write_text("raise SystemExit(1)", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        assert load_folder(tmp_path) == {}
    assert caplog.messages == ["DRM plugin exits failed to load: SystemExit(1)"]


def test_a_plugin_that_reads_the_registry_while_it_loads_does_not_deadlock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = plugin_folder(tmp_path, "example_pkg")
    (path / "helper.py").write_text(
        HELPER + "from unshackle.core import plugins\nSEEN = plugins.get('example')\n", encoding="utf-8"
    )
    monkeypatch.setattr(plugins, "PLUGINS", None)
    from unshackle.core.config import config

    monkeypatch.setattr(config.directories, "plugins", tmp_path)

    assert plugins.get("example") is not None


def test_a_second_plugin_with_the_same_id_is_skipped(tmp_path: Path, caplog) -> None:
    plugin_folder(tmp_path, "first")
    plugin_zip(tmp_path, "second")

    with caplog.at_level(logging.WARNING):
        found = load_folder(tmp_path)

    assert list(found) == ["example"]
    assert caplog.messages == ["DRM plugin second.zip repeats the id 'example', skipped"]


@pytest.mark.parametrize(
    "facts",
    [{"id": "Bad-Id"}, {"licensing": "remote"}, {"mode": "file"}, {"device_suffix": ".exd"}],
)
def test_a_plugin_with_a_bad_fact_is_refused(facts: dict) -> None:
    base = dict(id="example", label="EXAMPLE", licensing="held", media="own", mode="track")
    with pytest.raises(ValueError):
        DrmPlugin(**{**base, **facts}, decrypt=lambda *a: None)  # type: ignore[arg-type]


@pytest.mark.parametrize("plugin_id", ["widevine", "cenckeys"])
def test_a_plugin_with_a_built_in_id_is_refused(tmp_path: Path, plugin_id: str) -> None:
    with pytest.raises(ValueError, match="Bad DRM plugin id"):
        plugins.load_plugin(plugin_folder(tmp_path, "example_pkg", plugin_id))


def test_a_drm_of_a_plugin_that_is_not_loaded_stops_the_track() -> None:
    with pytest.raises(click.ClickException, match=r"^No DRM plugin 'example' is installed$") as e:
        CustomDRM("example")
    assert e.value.error_code is APIErrorCode.DRM_ERROR  # type: ignore[attr-defined]


def source_plugin(folder: Path, name: str, source: str) -> None:
    (folder / name).mkdir()
    (folder / name / "__init__.py").write_text(source, encoding="utf-8")


@pytest.fixture
def plugin_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """An empty plugin folder that the registry reads on its first lookup, and no tool, vault or proxy to check."""
    monkeypatch.setattr("unshackle.commands.env.get_dependencies", list)
    monkeypatch.setattr(config, "key_vaults", [])
    monkeypatch.setattr(config, "proxy_providers", {})
    monkeypatch.setattr(plugins, "PLUGINS", None)
    monkeypatch.setattr(config.directories, "plugins", tmp_path / "plugins")
    (tmp_path / "plugins").mkdir()
    return tmp_path / "plugins"


def stop_line(plugin_id: str) -> str:
    with pytest.raises(click.ClickException) as e:
        CustomDRM(plugin_id)
    assert e.value.error_code is APIErrorCode.DRM_ERROR  # type: ignore[attr-defined]
    return e.value.message


def test_a_drm_of_a_plugin_that_failed_to_load_stops_with_the_reason_and_no_path(plugin_dir: Path) -> None:
    source_plugin(plugin_dir, "example", "from unshackle.core.plugins import no_such_name\n")

    line = stop_line("example")

    assert line.startswith("DRM plugin 'example' failed to load: ImportError: ") and "no_such_name" in line
    assert not any(text in line for text in ("/", "\\", "plugins.py", "\n"))


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (
            ImportError(r"cannot import name 'x' from 'a.b' (C:\Program Files (x86)\a b\c.py)"),
            "ImportError: cannot import name 'x' from 'a.b'",
        ),
        (FileNotFoundError(2, "No such file", "/srv/my files/a.bin"), "FileNotFoundError: [Errno 2] No such file"),
        (OSError(r"\\host\share\a.dll: cannot open"), "OSError: a.dll: cannot open"),
        (RuntimeError("loading/srv/a failed"), "RuntimeError: a failed"),
        (ValueError("x" * 500), "ValueError: " + "x" * 200),
        (ValueError("first line\n  second line"), "ValueError: first line second line"),
        (SystemExit(1), "SystemExit: 1"),
    ],
    ids=["windows", "spaces", "unc", "glued", "long", "lines", "exit"],
)
def test_the_reason_of_a_failed_plugin_is_one_line_with_no_path(error: BaseException, reason: str) -> None:
    assert plugins.load_reason(error) == reason


def test_the_registry_names_each_plugin_that_did_not_load(plugin_dir: Path) -> None:
    plugin_folder(plugin_dir, "first")
    plugin_zip(plugin_dir, "second")
    (plugin_dir / "broken.zip").write_bytes(b"not a zip")

    failed = plugins.failures()

    assert list(plugins.registry()) == ["example"]
    assert list(failed) == ["broken", "second"] and failed["second"] == "repeats the id 'example'"


@pytest.mark.parametrize("exists", [True, False], ids=["empty", "missing"])
def test_a_plugin_folder_with_no_plugin_gives_no_failure_and_no_output(plugin_dir: Path, exists: bool) -> None:
    if not exists:
        plugin_dir.rmdir()

    assert plugins.failures() == {} and plugins.registry() == {}
    assert "Plugins" not in env_check()
    assert plugin_checks() == {}


def test_a_plugin_folder_that_cannot_be_read_is_a_failure(monkeypatch: pytest.MonkeyPatch, plugin_dir: Path) -> None:
    monkeypatch.setattr(Path, "iterdir", lambda path: os.listdir(path / "missing"))

    assert plugins.registry() == {} and list(plugins.failures()) == ["plugins"]
    assert plugins.failures()["plugins"].startswith("FileNotFoundError: ")


def test_a_second_thread_waits_for_the_end_of_the_first_load(monkeypatch: pytest.MonkeyPatch, plugin_dir: Path) -> None:
    loading, asked, release = threading.Event(), threading.Event(), threading.Event()

    def slow_load(folder: Path) -> dict:
        loading.set()
        assert release.wait(10)
        return {"example": "EXAMPLE"}

    def ask() -> dict:
        asked.set()
        return plugins.registry()

    monkeypatch.setattr(plugins, "load_folder", slow_load)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(plugins.registry)
        assert loading.wait(10)
        second = pool.submit(ask)
        assert asked.wait(10)
        with contextlib.suppress(TimeoutError):
            second.result(0.1)
        release.set()
        assert first.result(10) == second.result(10) == {"example": "EXAMPLE"}


def env_check() -> str:
    result = CliRunner().invoke(env, ["check"])
    assert result.exit_code == 0, result.output
    return result.output


def plugin_checks() -> dict[str, tuple[str, str]]:
    checks = handlers.run_health_checks()
    return {c["id"]: (c["status"], c["detail"]) for c in checks if c["id"].startswith("plugin")}


@pytest.fixture
def mixed_plugins(plugin_dir: Path) -> None:
    """A DRM plugin with a version and a dl flag, one with neither flag, a device plugin, and a flagged plugin that raises."""
    source_plugin(
        plugin_dir,
        "example",
        "from unshackle.core.plugins import DrmPlugin\n"
        'PLUGIN = DrmPlugin("example", "EXAMPLE", "held", "own", "track", print, version="1.2.3", dl_flag="example")\n',
    )
    source_plugin(
        plugin_dir,
        "example_plain",
        "from unshackle.core.plugins import DrmPlugin\n"
        'PLUGIN = DrmPlugin("example_plain", "PLAIN", "held", "own", "track", print, version="2.0")\n',
    )
    source_plugin(
        plugin_dir,
        "example_v9",
        "from unshackle.core.plugins import DevicePlugin\n"
        'PLUGIN = DevicePlugin("example_v9", "widevine", ".exw", print)\n',
    )
    source_plugin(
        plugin_dir,
        "other",
        "from unshackle.core.plugins import DrmPlugin\n"
        'PLUGIN = DrmPlugin("other", "OTHER", "held", "own", "track", print, dl_flag="other")\n'
        "raise RuntimeError('needs [red] API')\n",
    )


def test_env_check_shows_the_version_of_each_plugin_and_the_reason_of_a_failed_one(mixed_plugins: None) -> None:
    rows = {line.split()[0]: line.split()[1:] for line in env_check().split("Plugins")[1].splitlines() if line.split()}

    assert rows["example"] == ["✓", "1.2.3", "--example", "-"] and rows["example_plain"] == ["✓", "2.0", "-", "-"]
    assert rows["example_v9"] == ["✓", "-", "-", "-"]
    assert rows["other"][:6] == ["✗", "-", "-", "RuntimeError:", "needs", "[red]"]


def test_the_health_checks_show_each_plugin_and_warn_of_a_failed_one(mixed_plugins: None) -> None:
    assert plugin_checks() == {
        "plugin:example": ("ok", "1.2.3, dl --example"),
        "plugin:example_plain": ("ok", "2.0"),
        "plugin:example_v9": ("ok", "loaded"),
        "plugin_failure:other": ("warn", "RuntimeError: needs [red] API"),
    }


def test_core_reads_the_facts_of_a_plugin(example_plugins: None) -> None:
    local, held = CustomDRM("example"), CustomDRM("other")
    ctr = ClearKeyCTR(None, bytes(16), b"OggS")

    assert (own_cipher(local), own_cipher(held), own_cipher(ctr)) == (True, True, True)
    assert (held_key(local), held_key(held), held_key(ctr)) == (False, True, False)


def test_a_failed_plugin_decrypt_keeps_the_ciphertext(example_plugins: None, tmp_path: Path) -> None:
    drm = CustomDRM("other")
    path = tmp_path / "track.ts"
    path.write_bytes(b"cipher")

    with pytest.raises(ValueError, match="No OTHER key"):
        drm.decrypt(path)
    assert path.read_bytes() == b"cipher" and sorted(p.name for p in tmp_path.iterdir()) == ["track.ts"]


def test_a_plugin_device_is_an_entry_of_the_cdm_catalogue(example_plugins: None, tmp_path: Path) -> None:
    app_config = SimpleNamespace(remote_cdm=[], directories=SimpleNamespace(wvds=tmp_path, prds=tmp_path / "prds"))
    (tmp_path / "EXAMPLE_DEVICE.exd").write_bytes(b"device")

    device = loader.find_device("EXAMPLE_DEVICE", app_config)
    assert device is not None and (device.system, device.source) == ("example", tmp_path / "EXAMPLE_DEVICE.exd")
    assert loader.find_device("OTHER_DEVICE", app_config) is None

    cdm = loader.load_local_cdm("EXAMPLE_DEVICE", device)
    assert isinstance(cdm, ExampleDevice) and cdm_system(cdm) == "example"


def test_a_plugin_device_licenses_a_plugin_drm(example_plugins: None, tmp_path: Path) -> None:
    device = tmp_path / "EXAMPLE_DEVICE.exd"
    device.write_bytes(bytes(range(16)))
    drm = CustomDRM("example", data={"ticket": KID.hex})

    drm.license(ExampleDevice(device))

    assert (drm.kids, drm.content_keys) == ([KID], {KID: bytes(range(16)).hex()})
    with pytest.raises(click.ClickException, match=r"^The OTHER plugin has no licence$"):
        CustomDRM("other").license(ExampleDevice(device))


def test_the_cdm_choice_names_a_plugin_device_for_its_system(example_plugins: None) -> None:
    cdm = {"EXAMPLE": {"widevine": "EXAMPLE_WVD", "example": "EXAMPLE_DEVICE"}}

    assert drm_system("EXAMPLE") == "example" and drm_system("unknown") is None
    assert choose_cdm(cdm, "EXAMPLE", drm="example", view="licence").device == "EXAMPLE_DEVICE"
    assert choose_cdm(cdm, "EXAMPLE", drm="widevine", view="licence").device == "EXAMPLE_WVD"


def test_a_track_gives_a_plugin_cdm_the_drm_of_its_plugin(example_plugins: None) -> None:
    other, example = CustomDRM("other"), CustomDRM("example")
    track = Video(url="https://example.test/v.m3u8", language="en", drm=[other, example])

    assert track.get_drm_for_cdm(ExampleDevice(Path("EXAMPLE_DEVICE.exd"))) is example
    assert track.get_drm_for_cdm(None) is other


def test_the_export_form_of_a_plugin_drm_round_trips_without_its_keys(example_plugins: None) -> None:
    drm = CustomDRM("other", kids=[KID], display_id="EXAMPLE-1", data={"key": "aa" * 16, "ticket": "server only"})
    drm.content_keys[KID] = "bb" * 16

    form = drm.to_dict()
    assert form == {
        "system": "other",
        "kids": [KID.hex],
        "label": "OTHER",
        "display_id": "EXAMPLE-1",
        "data": {"key": "aa" * 16},
    }
    rebuilt = drm_from_dict(form)
    assert isinstance(rebuilt, CustomDRM)
    assert (rebuilt.plugin is drm.plugin, rebuilt.kids, rebuilt.data, rebuilt.content_keys) == (
        True,
        [KID],
        {"key": "aa" * 16},
        {},
    )


@pytest.fixture
def remote_lists(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """A remote server that lists the dl flag of OTHER for EXAMPLE; the fetches."""
    fetched: list[str | None] = []

    def fetch(server: str | None) -> list[dict]:
        fetched.append(server)
        return [{"tag": "EXAMPLE", "plugin_flags": {"other": "other"}}]

    monkeypatch.setattr(Services, "fetch_remote_services", staticmethod(fetch))
    return fetched


def test_dl_has_the_flag_of_each_loaded_plugin_and_none_of_a_failed_one(
    mixed_plugins: None, remote_lists: list[str | None]
) -> None:
    help_text = CliRunner().invoke(dl.cli, ["--help"], terminal_width=200).output

    assert "--example" in help_text and "--other" not in help_text
    assert dl.cli.make_context("dl", ["--example", "EXAMPLE", "t"]).params["plugin_drm"] == "example"
    with pytest.raises(click.NoSuchOption, match="--other"):
        dl.cli.make_context("dl", ["--other", "EXAMPLE", "t"])
    with pytest.raises(click.NoSuchOption, match="--other"):
        dl.cli.make_context("dl", ["--remote", "--example", "--other", "EXAMPLE", "t"])
    assert remote_lists == []


def test_dl_has_no_plugin_flag_with_no_plugin(
    monkeypatch: pytest.MonkeyPatch, plugin_dir: Path, remote_lists: list[str | None]
) -> None:
    tags: list[str] = []
    monkeypatch.setattr(Services, "get_tag", staticmethod(tags.append))

    with pytest.raises(click.NoSuchOption, match="--example"):
        dl.cli.make_context("dl", ["--example", "EXAMPLE", "t"])
    assert remote_lists == [] and tags == []
