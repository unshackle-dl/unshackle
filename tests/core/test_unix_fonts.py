"""The font index finds each face of a family and each face by its full name, and attach_subtitle_fonts attaches them."""

from __future__ import annotations

import logging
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


def attach(*names: str) -> tuple[int, list[str], list[Attachment]]:
    added: list[Attachment] = []
    title = types.SimpleNamespace(tracks=types.SimpleNamespace(add=added.append))
    runner = dl.__new__(dl)
    runner.log = logging.getLogger("test-dl")
    count, missing = runner.attach_subtitle_fonts(list(names), title)  # type: ignore[arg-type]
    return count, missing, added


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


def test_a_family_attaches_each_of_its_four_faces(family):
    count, missing, added = attach("Example Sans")

    assert (count, missing) == (4, [])
    assert attached(added) == contents(list(family.values()))


@pytest.mark.parametrize(
    ("name", "styles"),
    [
        ("Example Sans Bold", ["Bold"]),
        ("ExampleSans-BoldItalic", ["Bold Italic"]),
        ("example sans ITALIC", ["Italic"]),
        ("EXAMPLE SANS", list(STYLES)),
    ],
)
def test_a_full_or_postscript_name_attaches_only_its_face(family, name, styles, caplog):
    with caplog.at_level(logging.INFO, logger="test-dl"):
        count, missing, added = attach(name)

    assert (count, missing) == (len(styles), [])
    assert attached(added) == contents([family[style] for style in styles])
    assert "fallback" not in caplog.text


def test_a_prefix_reaches_the_family_before_a_face_and_logs_the_substitute_once(family, caplog):
    with caplog.at_level(logging.INFO, logger="test-dl"):
        count, missing, added = attach("Example")

    assert attached(added) == contents(list(family.values()))
    assert [r.message for r in caplog.records] == ["Using 'Example Sans' as fallback for 'Example'"]


def test_a_face_of_two_requested_names_attaches_once(family):
    count, missing, added = attach("Example Sans", "Example Sans Bold", "Nothing Like It")

    assert (count, missing) == (4, ["Nothing Like It"])
    assert attached(added) == contents(list(family.values()))


def test_a_font_file_gone_after_the_scan_is_skipped_with_a_warning(family, caplog):
    utilities.get_system_fonts()
    family["Bold"].unlink()

    with caplog.at_level(logging.WARNING, logger="test-dl"):
        count, missing, added = attach("Example Sans")

    assert (count, missing) == (3, [])
    assert attached(added) == contents([family[style] for style in ("Regular", "Italic", "Bold Italic")])
    assert len(caplog.records) == 1 and "could not be attached" in caplog.text


@pytest.mark.parametrize("black_first", [True, False])
def test_a_full_name_gives_the_face_nearest_its_weight_in_any_scan_order(tmp_path, black_first):
    black = save_font(tmp_path / "black/Example.ttf", "Example Sans", "Bold", weight=900)
    bold = save_font(tmp_path / "bold/Example.ttf", "Example Sans", "Bold")

    index = utilities.index_fonts([black, bold] if black_first else [bold, black])

    assert index["Example Sans Bold"] == index["ExampleSans-Bold"] == index["Example Sans"] == [bold]


def test_scan_finds_every_family_of_a_collection(fonts):
    collection = build_collection(fonts / "cjk/Example-Regular.ttc", "Example CJK JP", "Example CJK SC")
    single = save_font(fonts / "Single.ttf", "Single Font")

    assert utilities.get_system_fonts() == {
        "Example CJK JP": [collection],
        "Example CJK SC": [collection],
        "Single Font": [single],
        "ExampleCJKJP-Regular": [collection],
        "ExampleCJKSC-Regular": [collection],
        "SingleFont-Regular": [single],
    }


def test_a_collection_attaches_as_a_truetype_font(tmp_path: Path) -> None:
    collection = build_collection(tmp_path / "Example.ttc", "Example CJK JP")

    assert Attachment(path=collection).mime_type == "application/x-truetype-font"


def test_scan_prefers_the_regular_face_of_a_family(fonts):
    build_collection(fonts / "a/Example-Bold.ttc", "Example CJK JP", weight=700)
    build_collection(fonts / "b/Example-Thin.ttc", "Example CJK JP", weight=100)
    regular = build_collection(fonts / "c/Example-Regular.ttc", "Example CJK JP")

    assert utilities.get_system_fonts()["Example CJK JP"] == [regular]


def test_every_file_of_a_custom_font_folder_attaches_in_sorted_order(fonts, tmp_path):
    bold = save_font(tmp_path / "custom/Example Sans/b.ttf", "Example Sans", "Bold")
    regular = save_font(tmp_path / "custom/Example Sans/a.ttf", "Example Sans")
    (tmp_path / "custom/Example Sans/notes.txt").write_text("")
    (tmp_path / "custom/Example Sans/c.ttf").mkdir()

    assert dl.find_custom_font(None, "Example Sans") == [regular, bold]  # type: ignore[arg-type]
    count, missing, added = attach("Example Sans", "Example Sans Bold")
    assert (count, missing) == (2, [])
    assert attached(added) == contents([regular, bold])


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
        (["Tahoma"], "fonts-dejavu fonts-dejavu-core fonts-dejavu-extra", ["DejaVu Sans"]),
    ],
)
def test_a_package_that_gives_the_missing_font_is_suggested(missing, package, provides):
    assert utilities.suggest_font_packages(missing)[package] == provides


def test_no_microsoft_package_for_a_font_it_does_not_give():
    assert "ttf-mscorefonts-installer" not in utilities.suggest_font_packages(["Tahoma", "Arial Unicode MS"])
