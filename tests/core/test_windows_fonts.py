"""get_windows_fonts reads the fonts installed for all users and for the current user."""

from __future__ import annotations

import logging
import sys
import types
from pathlib import Path

import pytest

from tests.core.test_unix_fonts import STYLES, attach, attached, build_font, contents, faces, save_font
from unshackle.core import utilities

HKLM, HKCU = "HKLM", "HKCU"


class Key(list):
    def __enter__(self) -> Key:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


@pytest.fixture
def registry(monkeypatch, tmp_path):
    """Install a fake winreg whose hives are the returned dict, with the machine font folder in tmp_path."""
    hives: dict[str, list[tuple[str, object]]] = {}

    def open_key(hive: str, *_: object) -> Key:
        if hive not in hives:
            raise FileNotFoundError(hive)
        return Key(hives[hive])

    winreg = types.SimpleNamespace(
        HKEY_LOCAL_MACHINE=HKLM,
        HKEY_CURRENT_USER=HKCU,
        KEY_READ=0,
        OpenKey=open_key,
        QueryInfoKey=lambda key: (0, len(key), 0),
        EnumValue=lambda key, n: (*key[n], 1),
    )
    monkeypatch.setitem(sys.modules, "winreg", winreg)
    monkeypatch.setattr(sys, "platform", "win32")
    (tmp_path / "machine").mkdir()
    monkeypatch.setattr(utilities, "WINDOWS_FONTS_DIR", tmp_path / "machine")
    return hives


@pytest.fixture
def unread(monkeypatch):
    """Read no face from a font file."""
    monkeypatch.setattr(utilities, "extract_font_faces", lambda path: [])


def font(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return path


def test_per_user_fonts_are_found(registry, unread, tmp_path):
    machine = font(tmp_path / "machine/arial.ttf")
    user = font(tmp_path / "user/MyFont-Bold.ttf")
    registry[HKLM] = [("Arial (TrueType)", "arial.ttf")]
    registry[HKCU] = [("My Font Bold (TrueType)", str(user)), ("Arial (TrueType)", str(user))]

    fonts = utilities.get_windows_fonts()
    assert fonts == {"Arial": {0: machine}, "My Font Bold": {0: user}}
    assert utilities.find_font_with_fallbacks("my font bold", fonts) == "My Font Bold"
    assert utilities.find_font_with_fallbacks("My Font", fonts) is None


def test_a_font_is_found_by_the_family_name_in_its_file(registry, tmp_path, monkeypatch):
    user = font(tmp_path / "user/My Font - Bold.ttf")
    registry[HKCU] = [("MyFont-Bold (TrueType)", str(user))]
    monkeypatch.setattr(utilities, "extract_font_faces", lambda path: [(["My Font"], [], 1, 700)])

    fonts = utilities.get_windows_fonts()
    assert fonts == {"My Font": {1: user}, "MyFont-Bold": {0: user}}
    assert utilities.find_font_with_fallbacks("My Font", fonts) == "My Font"


@pytest.fixture
def system(registry, tmp_path, monkeypatch):
    """The real get_system_fonts over the fake registry, with the custom font folder in tmp_path."""
    monkeypatch.setattr("unshackle.core.config.config.directories.fonts", tmp_path / "custom", raising=False)
    utilities.get_system_fonts.cache_clear()
    yield registry
    utilities.get_system_fonts.cache_clear()


def test_a_registered_family_attaches_each_of_its_four_faces(system, tmp_path, caplog):
    machine = {
        style: save_font(tmp_path / f"machine/ExampleSans{style}.ttf", "Example Sans", style) for style in STYLES
    }
    user = tmp_path / "user/ExampleSansBook.ttf"
    user.parent.mkdir()
    build_font("Example Sans", style="Book").save(user)
    serif = save_font(tmp_path / "user/ExampleSerif-Bold.ttf", "Example Serif", "Bold")
    system[HKLM] = [
        ("Example Sans (TrueType)", machine["Regular"].name),
        *((f"Example Sans {style} (TrueType)", machine[style].name) for style in STYLES if style != "Regular"),
    ]
    system[HKCU] = [("Example Sans Book (TrueType)", str(user)), ("ExampleSerifPL-Bold (TrueType)", str(serif))]

    with caplog.at_level(logging.INFO, logger="test-dl"):
        count, missing, added = attach(*faces("Example Sans", *STYLES), "ExampleSerifPL-Bold")

    assert (count, missing) == (5, [])
    assert attached(added) == contents([*machine.values(), serif])
    assert "fallback" not in caplog.text
