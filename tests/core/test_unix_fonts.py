"""The font index finds each face of a family and each face by its full name, and attach_subtitle_fonts attaches the
faces that a subtitle asks for."""

from __future__ import annotations

import logging
import os
import sys
import types
from pathlib import Path

import pytest
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTCollection

from unshackle.commands.dl import dl
from unshackle.core import utilities
from unshackle.core.tracks.attachment import Attachment

STYLES = {"Regular": (400, 0), "Bold": (700, 1), "Italic": (400, 2), "Bold Italic": (700, 3)}


def build_font(family: str, weight: int = 400, style: str = "Regular", mac_style: int = 0) -> FontBuilder:
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder([".notdef"])
    builder.setupCharacterMap({})
    builder.setupGlyf({".notdef": TTGlyphPen(None).glyph()})
    builder.setupHorizontalMetrics({".notdef": (500, 0)})
    builder.setupHorizontalHeader()
    builder.setupNameTable(
        {
            "familyName": family,
            "styleName": style,
            "fullName": family if style == "Regular" else f"{family} {style}",
            "psName": f"{family}-{style}".replace(" ", ""),
        }
    )
    builder.setupOS2(usWeightClass=weight)
    builder.setupPost()
    builder.updateHead(macStyle=mac_style)
    return builder


def save_font(path: Path, family: str, style: str = "Regular", weight: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    default_weight, mac_style = STYLES[style]
    build_font(family, default_weight if weight is None else weight, style, mac_style).save(path)
    return path


def build_collection(path: Path, *families: str, weight: int = 400) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    collection = TTCollection()
    collection.fonts = [build_font(family, weight).font for family in families]
    collection.save(path)
    return path


@pytest.fixture
def fonts(tmp_path, monkeypatch):
    """Point the real Linux and macOS font scan at the returned folder, with the custom font folder in tmp_path."""
    monkeypatch.setattr(utilities, "UNIX_FONT_DIRS", (str(tmp_path / "fonts"),))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("unshackle.core.config.config.directories.fonts", tmp_path / "custom", raising=False)
    utilities.get_system_fonts.cache_clear()
    yield tmp_path / "fonts"
    utilities.get_system_fonts.cache_clear()


def attach(*fonts: str | tuple[str, bool, bool]) -> tuple[int, list[str], list[Attachment]]:
    """Attach the fonts through dl; a bare name asks for the regular face."""
    added: list[Attachment] = []
    title = types.SimpleNamespace(tracks=types.SimpleNamespace(add=added.append))
    runner = dl.__new__(dl)
    runner.log = logging.getLogger("test-dl")
    wanted = {(font, False, False) if isinstance(font, str) else font for font in fonts}
    count, missing = runner.attach_subtitle_fonts(wanted, title)  # type: ignore[arg-type]
    return count, missing, added


def faces(name: str, *styles: str) -> list[tuple[str, bool, bool]]:
    return [(name, bool(STYLES[style][1] & 1), bool(STYLES[style][1] & 2)) for style in styles]


def contents(paths: list[Path]) -> list[bytes]:
    return sorted(path.read_bytes() for path in paths)


def attached(added: list[Attachment]) -> list[bytes]:
    return contents([attachment.path for attachment in added if attachment.path])


@pytest.fixture
def family(fonts):
    """Example Sans with its four faces in folders of their own under one file name, a thin and a black face beside."""
    save_font(fonts / "black/Example.ttf", "Example Sans", "Bold", weight=900)
    save_font(fonts / "thin/Example.ttf", "Example Sans", weight=100)
    return {style: save_font(fonts / style.replace(" ", "") / "Example.ttf", "Example Sans", style) for style in STYLES}


@pytest.mark.parametrize("styles", [["Regular"], ["Bold Italic"], ["Regular", "Bold"], list(STYLES)])
def test_a_family_attaches_only_the_faces_that_are_asked_for(family, styles):
    count, missing, added = attach(*faces("Example Sans", *styles))

    assert (count, missing) == (len(styles), [])
    assert attached(added) == contents([family[style] for style in styles])


def test_a_family_without_a_wanted_face_attaches_the_faces_it_has(fonts):
    regular = save_font(fonts / "Example-Regular.ttf", "Example Sans")
    italic = save_font(fonts / "Example-Italic.ttf", "Example Sans", "Italic")

    count, missing, added = attach(*faces("Example Sans", "Bold"))

    assert (count, missing) == (2, [])
    assert attached(added) == contents([regular, italic])


@pytest.mark.parametrize(
    ("name", "styles"),
    [
        ("Example Sans Bold", ["Bold"]),
        ("ExampleSans-BoldItalic", ["Bold Italic"]),
        ("example sans ITALIC", ["Italic"]),
    ],
)
def test_a_full_or_postscript_name_attaches_only_its_face(family, name, styles, caplog):
    with caplog.at_level(logging.INFO, logger="test-dl"):
        count, missing, added = attach((name, False, False), (name, False, True))

    assert (count, missing) == (len(styles), [])
    assert attached(added) == contents([family[style] for style in styles])
    assert "fallback" not in caplog.text


def test_a_prefix_of_a_name_is_missing(family, caplog):
    with caplog.at_level(logging.INFO, logger="test-dl"):
        count, missing, added = attach("Example")

    assert (count, missing, added) == (0, ["Example"], [])
    assert "fallback" not in caplog.text


@pytest.mark.parametrize("name", ["Times New ROman", "times new roman", "Times New Roman"])
def test_a_metric_compatible_substitute_is_found_without_regard_to_case_and_logged_once(fonts, name, caplog):
    serif = save_font(fonts / "LiberationSerif-Regular.ttf", "Liberation Serif")

    with caplog.at_level(logging.INFO, logger="test-dl"):
        count, missing, added = attach(*faces(name, "Regular", "Bold"))

    assert (count, missing) == (1, [])
    assert attached(added) == contents([serif])
    assert [r.message for r in caplog.records] == [f"Using 'Liberation Serif' as fallback for '{name}'"]


@pytest.mark.parametrize(("name", "installed"), [("Trebuchet MS", "Ubuntu"), ("Verdana", "DejaVu Sans")])
def test_a_substitute_that_a_player_does_not_use_is_not_attached(fonts, name, installed):
    save_font(fonts / "Other.ttf", installed)

    assert attach(name) == (0, [name], [])


def test_a_face_of_two_requested_names_attaches_once(family):
    count, missing, added = attach(
        "Example Sans", "Example Sans Bold", ("example sans", True, False), "Nothing Like It"
    )

    assert (count, missing) == (2, ["Nothing Like It"])
    assert attached(added) == contents([family["Regular"], family["Bold"]])
    assert {a.name for a in added} == {"Example Sans (Example)"}


def test_a_font_file_gone_after_the_scan_is_skipped_with_a_warning(family, caplog):
    utilities.get_system_fonts()
    family["Bold"].unlink()

    with caplog.at_level(logging.WARNING, logger="test-dl"):
        count, missing, added = attach(*faces("Example Sans", *STYLES))

    assert (count, missing) == (3, [])
    assert attached(added) == contents([family[style] for style in ("Regular", "Italic", "Bold Italic")])
    assert len(caplog.records) == 1 and "could not be attached" in caplog.text


@pytest.mark.parametrize("black_first", [True, False])
def test_a_full_name_gives_the_face_nearest_its_weight_in_any_scan_order(tmp_path, black_first):
    black = save_font(tmp_path / "black/Example.ttf", "Example Sans", "Bold", weight=900)
    bold = save_font(tmp_path / "bold/Example.ttf", "Example Sans", "Bold")

    index = utilities.index_fonts([black, bold] if black_first else [bold, black])

    assert index["Example Sans Bold"] == index["ExampleSans-Bold"] == index["Example Sans"] == {1: bold}


def test_scan_finds_every_family_of_a_collection(fonts):
    collection = build_collection(fonts / "cjk/Example-Regular.ttc", "Example CJK JP", "Example CJK SC")
    single = save_font(fonts / "Single.ttf", "Single Font")

    assert utilities.get_system_fonts() == {
        "Example CJK JP": {0: collection},
        "Example CJK SC": {0: collection},
        "Single Font": {0: single},
        "ExampleCJKJP-Regular": {0: collection},
        "ExampleCJKSC-Regular": {0: collection},
        "SingleFont-Regular": {0: single},
    }


def test_a_collection_attaches_as_a_truetype_font(tmp_path: Path) -> None:
    collection = build_collection(tmp_path / "Example.ttc", "Example CJK JP")

    assert Attachment(path=collection).mime_type == "application/x-truetype-font"


def test_scan_prefers_the_regular_face_of_a_family(fonts):
    build_collection(fonts / "a/Example-Bold.ttc", "Example CJK JP", weight=700)
    build_collection(fonts / "b/Example-Thin.ttc", "Example CJK JP", weight=100)
    regular = build_collection(fonts / "c/Example-Regular.ttc", "Example CJK JP")

    assert utilities.get_system_fonts()["Example CJK JP"] == {0: regular}


def link(path: Path, target: Path) -> None:
    try:
        os.symlink(target, path, target_is_directory=True)
    except OSError as e:
        pytest.skip(f"no symlink: {e}")


def test_scan_follows_a_linked_folder_and_ends_a_link_loop(fonts, tmp_path):
    single = save_font(tmp_path / "windows/Single.ttf", "Single Font")
    fonts.mkdir()
    link(fonts / "windows", tmp_path / "windows")
    link(tmp_path / "windows/loop", fonts)

    assert [path.resolve() for path in utilities.get_system_fonts()["Single Font"].values()] == [single.resolve()]


def test_every_file_of_a_custom_font_folder_attaches_in_sorted_order(fonts, tmp_path):
    bold = save_font(tmp_path / "custom/Example Sans/b.ttf", "Example Sans", "Bold")
    regular = save_font(tmp_path / "custom/Example Sans/a.ttf", "Example Sans")
    (tmp_path / "custom/Example Sans/notes.txt").write_text("")
    (tmp_path / "custom/Example Sans/c.ttf").mkdir()

    assert dl.find_custom_font(None, "Example Sans") == [regular, bold]  # type: ignore[arg-type]
    count, missing, added = attach("Example Sans", "Example Sans Bold")
    assert (count, missing) == (2, [])
    assert attached(added) == contents([regular, bold])


def test_a_custom_font_folder_gives_only_the_faces_that_are_asked_for(fonts, tmp_path):
    folder = {
        style: save_font(tmp_path / f"custom/Example Sans/{style}.ttf", "Example Sans", style) for style in STYLES
    }

    count, missing, added = attach(*faces("Example Sans", "Italic"))

    assert (count, missing) == (1, [])
    assert attached(added) == contents([folder["Italic"]])


def test_a_custom_font_folder_whose_fonts_have_other_names_attaches_every_file(fonts, tmp_path):
    files = [save_font(tmp_path / f"custom/Example Sans/{n}.ttf", f"Other Name {n}") for n in ("a", "b")]

    count, missing, added = attach("Example Sans")

    assert (count, missing) == (2, [])
    assert attached(added) == contents(files)


def test_a_ttc_in_the_custom_font_folder_is_found(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("unshackle.core.config.config.directories.fonts", tmp_path, raising=False)
    collection = build_collection(tmp_path / "Example CJK SC/Example.ttc", "Example CJK SC")

    assert dl.find_custom_font(None, "Example CJK SC") == [collection]  # type: ignore[arg-type]


def test_two_families_of_one_collection_attach_it_once_with_no_fallback_line(fonts, caplog):
    collection = build_collection(fonts / "Example.ttc", "Example CJK JP", "Example CJK SC")

    with caplog.at_level(logging.INFO, logger="test-dl"):
        count, missing, added = attach("Example CJK SC", "Example CJK JP")

    assert (count, missing, len(added)) == (1, [], 1)
    assert attached(added) == contents([collection])
    assert "fallback" not in caplog.text


@pytest.mark.parametrize(
    ("missing", "package", "provides"),
    [
        (["Georgia Bold"], "ttf-mscorefonts-installer", ["Georgia"]),
        (["arial bold italic", "Arial Black"], "ttf-mscorefonts-installer", ["Arial", "Arial Black"]),
        (["Times New ROman"], "fonts-liberation fonts-liberation2", ["Liberation Serif"]),
        (["Calibri"], "fonts-crosextra-carlito", ["Carlito"]),
    ],
)
def test_a_package_that_gives_the_missing_font_is_suggested(missing, package, provides):
    assert utilities.suggest_font_packages(missing)[package] == provides


def test_a_substitute_package_only_for_a_name_that_the_substitute_serves():
    suggestions = utilities.suggest_font_packages(["Arial Bold"])

    assert suggestions == {"ttf-mscorefonts-installer": ["Arial"]}


def test_a_missing_font_folder_is_skipped_without_a_warning(fonts, tmp_path, monkeypatch, caplog):
    single = save_font(fonts / "Single.ttf", "Single Font")
    monkeypatch.setattr(utilities, "UNIX_FONT_DIRS", (str(tmp_path / "absent"), str(fonts)))

    with caplog.at_level(logging.WARNING):
        assert utilities.get_system_fonts()["Single Font"] == {0: single}
    assert caplog.records == []


def test_no_package_for_a_font_that_no_package_gives():
    assert utilities.suggest_font_packages(["Tahoma", "Arial Unicode MS"]) == {}


def suggest(missing: list[str], apt: str | None, monkeypatch, caplog) -> list[str]:
    monkeypatch.setattr("unshackle.commands.dl.shutil.which", lambda name: apt if name == "apt" else None)
    runner = dl.__new__(dl)
    runner.log = logging.getLogger("test-dl")
    with caplog.at_level(logging.INFO, logger="test-dl"):
        runner.suggest_missing_fonts(missing)
    return [r.message for r in caplog.records]


def test_the_apt_command_is_given_where_apt_is(monkeypatch, caplog):
    lines = suggest(["Georgia", "Nothing Like It"], "/usr/bin/apt", monkeypatch, caplog)

    assert "  $ sudo apt install ttf-mscorefonts-installer" in lines


def test_without_apt_one_line_names_the_fonts_that_a_package_gives(monkeypatch, caplog):
    lines = suggest(["Georgia", "Nothing Like It", "Arial"], None, monkeypatch, caplog)

    assert len(lines) == 1 and "apt" not in lines[0]
    assert "Georgia" in lines[0] and "Arial" in lines[0] and "Nothing Like It" not in lines[0]


def test_no_advice_when_no_package_gives_a_missing_font(monkeypatch, caplog):
    assert suggest(["Nothing Like It"], None, monkeypatch, caplog) == []
