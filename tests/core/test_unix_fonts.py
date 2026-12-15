"""The Linux and macOS font scan finds every family of a font collection, and a collection attaches as a font."""

from __future__ import annotations

import logging
import types
from pathlib import Path

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTCollection

from unshackle.commands import dl as dl_module
from unshackle.commands.dl import dl
from unshackle.core import utilities
from unshackle.core.tracks.attachment import Attachment


def build_font(family: str, weight: int = 400) -> FontBuilder:
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder([".notdef"])
    builder.setupCharacterMap({})
    builder.setupGlyf({".notdef": TTGlyphPen(None).glyph()})
    builder.setupHorizontalMetrics({".notdef": (500, 0)})
    builder.setupHorizontalHeader()
    builder.setupNameTable({"familyName": family, "styleName": "Regular"})
    builder.setupOS2(usWeightClass=weight)
    builder.setupPost()
    return builder


def build_collection(path: Path, *families: str, weight: int = 400) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    collection = TTCollection()
    collection.fonts = [build_font(family, weight).font for family in families]
    collection.save(path)
    return path


def test_scan_finds_every_family_of_a_collection(tmp_path: Path) -> None:
    collection = build_collection(tmp_path / "cjk/Example-Regular.ttc", "Example CJK JP", "Example CJK SC")
    single = tmp_path / "Single.ttf"
    build_font("Single Font").save(single)

    fonts: dict[str, Path] = {}
    utilities.scan_font_directory(tmp_path, fonts)

    assert fonts == {"Example CJK JP": collection, "Example CJK SC": collection, "Single Font": single}


def test_a_collection_attaches_as_a_truetype_font(tmp_path: Path) -> None:
    collection = build_collection(tmp_path / "Example.ttc", "Example CJK JP")

    assert Attachment(path=collection).mime_type == "application/x-truetype-font"


def test_scan_prefers_the_regular_face_of_a_family(tmp_path: Path) -> None:
    build_collection(tmp_path / "a/Example-Bold.ttc", "Example CJK JP", weight=700)
    build_collection(tmp_path / "b/Example-Thin.ttc", "Example CJK JP", weight=100)
    regular = build_collection(tmp_path / "c/Example-Regular.ttc", "Example CJK JP")

    fonts: dict[str, Path] = {}
    utilities.scan_font_directory(tmp_path, fonts)

    assert fonts == {"Example CJK JP": regular}


def test_a_ttc_in_the_custom_font_folder_is_found(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("unshackle.core.config.config.directories.fonts", tmp_path, raising=False)
    collection = build_collection(tmp_path / "Example CJK SC/Example.ttc", "Example CJK SC")

    assert dl.find_custom_font(None, "Example CJK SC") == collection  # type: ignore[arg-type]


def test_two_families_of_one_collection_attach_it_once_with_no_fallback_line(tmp_path: Path, monkeypatch, caplog):
    collection = build_collection(tmp_path / "Example.ttc", "Example CJK JP", "Example CJK SC")
    monkeypatch.setattr("unshackle.core.config.config.directories.temp", tmp_path, raising=False)
    monkeypatch.setattr(
        dl_module, "get_system_fonts", lambda: {"Example CJK JP": collection, "Example CJK SC": collection}
    )
    added: list[Attachment] = []
    title = types.SimpleNamespace(tracks=types.SimpleNamespace(add=added.append))
    runner = types.SimpleNamespace(log=logging.getLogger("test-dl"), find_custom_font=lambda name: None)
    runner.prepare_temp_font = lambda *args: dl.prepare_temp_font(runner, *args)  # type: ignore[arg-type]

    with caplog.at_level(logging.INFO, logger="test-dl"):
        count, missing = dl.attach_subtitle_fonts(runner, ["Example CJK SC", "Example CJK JP"], title)  # type: ignore[arg-type]

    assert (count, missing, len(added)) == (1, [], 1)
    assert "fallback" not in caplog.text
