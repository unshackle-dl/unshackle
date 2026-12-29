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
from fontTools.pens.t2CharStringPen import T2CharStringPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTCollection, TTFont

from unshackle.commands.dl import dl
from unshackle.core import utilities
from unshackle.core.tracks.attachment import Attachment

STYLES = {"Regular": (400, 0), "Bold": (700, 1), "Italic": (400, 2), "Bold Italic": (700, 3)}


def build_font(
    family: str,
    weight: int = 400,
    style: str = "Regular",
    mac_style: int = 0,
    text: str = "",
    cff: bool = False,
    fea: str = "",
) -> FontBuilder:
    """A font with a box glyph for .notdef, the space and each character of the text, and the features of fea."""
    glyphs = {ord(char): f"uni{ord(char):04X}" for char in sorted(set(text) | {" "})}
    order = [".notdef", *glyphs.values(), *(f"{name}.init" for name in glyphs.values() if f"{name}.init" in fea)]
    builder = FontBuilder(1000, isTTF=not cff)
    builder.setupGlyphOrder(order)
    builder.setupCharacterMap(glyphs)
    outlines = {}
    for name in order:
        pen = T2CharStringPen(500, None) if cff else TTGlyphPen(None)
        pen.moveTo((50, 0))
        pen.lineTo((50, 500))
        pen.lineTo((450, 500))
        pen.lineTo((450, 0))
        pen.closePath()
        outlines[name] = pen.getCharString() if cff else pen.glyph()
    if cff:
        builder.setupCFF(f"{family}-{style}".replace(" ", ""), {"FullName": family}, outlines, {})
    else:
        builder.setupGlyf(outlines)
    builder.setupHorizontalMetrics({name: (500, 0) for name in order})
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
    if fea:
        builder.addOpenTypeFeatures(fea)
    return builder


def save_font(
    path: Path, family: str, style: str = "Regular", weight: int | None = None, text: str = "", fea: str = ""
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    default_weight, mac_style = STYLES[style]
    build_font(family, default_weight if weight is None else weight, style, mac_style, text, fea=fea).save(path)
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


def attach(*fonts: str | tuple[str, bool, bool], text: str = "") -> tuple[int, list[str], list[Attachment]]:
    """Attach the fonts through dl; a bare name asks for the regular face, and each face draws the text."""
    return attach_faces([((font, False, False) if isinstance(font, str) else font, set(text)) for font in fonts])


def attach_faces(faces: list[tuple[tuple[str, bool, bool], set[str]]]) -> tuple[int, list[str], list[Attachment]]:
    """Attach the (name, bold, italic) faces with their characters through dl."""
    added: list[Attachment] = []
    title = types.SimpleNamespace(tracks=types.SimpleNamespace(add=added.append))
    runner = dl.__new__(dl)
    runner.log = logging.getLogger("test-dl")
    count, missing = runner.attach_subtitle_fonts(faces, title)  # type: ignore[arg-type]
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
    assert utilities.suggest_font_packages(["Tahoma", "Example Missing"]) == {}


@pytest.mark.parametrize(
    ("missing", "package", "provides"),
    [
        (["Adobe Arabic"], "fonts-noto fonts-noto-core", ["Noto Sans Arabic"]),
        (["Noto Sans KR"], "fonts-noto-cjk", ["Noto Sans CJK KR"]),
        (["arial unicode ms"], "fonts-noto-cjk", ["Noto Sans CJK SC"]),
    ],
)
def test_a_missing_script_font_suggests_the_packages_of_its_covering_fonts(missing, package, provides):
    assert utilities.suggest_font_packages(missing)[package] == provides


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


LATIN = "Hi, 12."
ARABIC = "العربي"
HAN = "中文"


def names(path: Path) -> dict[int, set[str]]:
    found: dict[int, set[str]] = {}
    for record in TTFont(path)["name"].names:
        found.setdefault(record.nameID, set()).add(record.toUnicode())
    return found


def cmap(path: Path) -> set[str]:
    return set(map(chr, TTFont(path).getBestCmap()))


INIT = "languagesystem DFLT dflt; languagesystem arab dflt; feature init { sub uni0639 by uni0639.init; } init;"


@pytest.fixture
def covering(fonts, tmp_path, monkeypatch):
    """Two covering families of made-up names, with a little of each other's text, and a temp folder."""
    monkeypatch.setattr(utilities, "COVERING_FONTS", ("Example Latin", "Example Arabic", "Example CJK SC"))
    monkeypatch.setattr("unshackle.core.config.config.directories.temp", tmp_path / "temp")
    return {
        "latin": save_font(fonts / "latin.ttf", "Example Latin", text=LATIN + ARABIC[0]),
        "arabic": save_font(fonts / "arabic.ttf", "Example Arabic", text=ARABIC + "1", fea=INIT),
        "arabic bold": save_font(fonts / "arabic-bold.ttf", "Example Arabic", "Bold", text=ARABIC + "1"),
    }


def test_a_missing_script_font_attaches_renamed_subsets_of_the_fonts_that_cover_its_text(covering, tmp_path, caplog):
    sources = contents(list(covering.values()))

    with caplog.at_level(logging.INFO, logger="test-dl"):
        count, missing, added = attach("Adobe Arabic", text=LATIN + ARABIC)

    assert (count, missing) == (2, [])
    latin, arabic = (attachment.path for attachment in added)
    assert cmap(latin) == set(LATIN + ARABIC[0])
    assert cmap(arabic) == set(ARABIC[1:] + " ")
    for path in (latin, arabic):
        assert path.parent == tmp_path / "temp"
        assert names(path)[1] == {"Adobe Arabic"} and names(path)[2] == {"Regular"}
        assert not any("Example" in name for found in names(path).values() for name in found)
    assert names(latin)[6] != names(arabic)[6]
    assert contents(list(covering.values())) == sources
    assert [r.message for r in caplog.records] == [
        "Using subsets of 'Example Latin', 'Example Arabic' as fallback for 'Adobe Arabic'"
    ]


def test_a_subset_keeps_the_layout_features_and_attaches_as_a_truetype_font(covering):
    count, missing, added = attach("Adobe Arabic", text=ARABIC)

    font = TTFont(added[-1].path)
    gsub = font["GSUB"].table
    (mapping,) = (table.mapping for lookup in gsub.LookupList.Lookup for table in lookup.SubTable)
    assert [record.FeatureTag for record in gsub.FeatureList.FeatureRecord] == ["init"]
    assert mapping[font.getBestCmap()[0x639]] not in font.getBestCmap().values()
    assert added[-1].mime_type == "application/x-truetype-font"


def test_a_bold_face_takes_the_bold_file_of_a_covering_family(covering):
    count, missing, added = attach(("Adobe Arabic", True, False), text=ARABIC[1:])

    assert (count, missing) == (1, [])
    font = TTFont(added[0].path)
    assert font["head"].macStyle & 3 == 1
    assert names(added[0].path)[4] == {"Adobe Arabic Bold"} and names(added[0].path)[2] == {"Bold"}


def test_the_text_of_every_face_of_a_name_is_covered_once(covering):
    count, missing, added = attach_faces(
        [(("Adobe Arabic", False, False), set(LATIN)), (("adobe arabic", False, False), set(ARABIC[1:]))]
    )

    assert (count, missing) == (2, [])
    assert cmap(added[0].path) | cmap(added[1].path) == set(LATIN + ARABIC[1:])


def test_a_cff_collection_gives_a_renamed_opentype_subset_of_its_matching_face(covering, fonts):
    collection = TTCollection()
    collection.fonts = [
        build_font("Example CJK JP", text="日", cff=True).font,
        build_font("Example CJK SC", text=HAN, cff=True).font,
    ]
    collection.save(fonts / "cjk.ttc")

    count, missing, added = attach("Arial Unicode MS", text=HAN)

    assert (count, missing) == (1, [])
    assert added[0].path.suffix == ".otf" and added[0].mime_type == "application/vnd.ms-opentype"
    assert cmap(added[0].path) == set(HAN + " ")
    top = TTFont(added[0].path)["CFF "].cff
    assert "Example" not in top.fontNames[0] and top.topDictIndex[0].FamilyName == "Arial Unicode MS"


@pytest.mark.parametrize(("name", "text"), [("Adobe Arabic", "אב"), ("Example Missing", ARABIC)])
def test_a_name_outside_the_table_or_with_no_covering_font_stays_missing(covering, tmp_path, name, text):
    assert attach(name, text=text) == (0, [name], [])
    assert not (tmp_path / "temp").exists() or not any((tmp_path / "temp").iterdir())


def test_a_font_that_cannot_be_subset_is_skipped_with_a_warning(covering, monkeypatch, caplog):
    def broken(*args):
        raise ValueError("bad table")

    monkeypatch.setattr(utilities, "save_renamed_subset", broken)

    with caplog.at_level(logging.WARNING):
        assert attach("Adobe Arabic", text=ARABIC) == (0, ["Adobe Arabic"], [])
    assert f"Font file {covering['latin']} could not be subset: bad table" in caplog.text


def test_a_subset_is_deleted_with_its_attachment(covering):
    count, missing, added = attach("Adobe Arabic", text=ARABIC)

    for attachment in added:
        path = attachment.path
        attachment.delete()
        assert not path.exists()
    assert all(path.exists() for path in covering.values())


def test_a_subset_keeps_the_characters_that_a_shaper_splits_a_character_into(tmp_path, monkeypatch):
    monkeypatch.setattr(utilities, "COVERING_FONTS", ("Example Thai",))
    path = save_font(tmp_path / "thai.ttf", "Example Thai", text="\u0e08\u0e33\u0e4d\u0e32")

    made, uncovered = utilities.subset_covering_fonts(
        "Noto Sans Thai", {0}, "\u0e08\u0e33", utilities.index_fonts([path]), tmp_path
    )

    assert not uncovered
    assert cmap(made["Example Thai"][0]) == set(" \u0e08\u0e32\u0e33\u0e4d")


def test_a_subset_of_a_variable_font_is_its_regular_instance(tmp_path, monkeypatch):
    monkeypatch.setattr(utilities, "COVERING_FONTS", ("Example Variable",))
    builder = build_font("Example Variable", text=ARABIC)
    builder.setupFvar(
        [("wght", 100, 100, 900, "Weight")],
        [{"location": {"wght": 100}, "stylename": "Thin"}, {"location": {"wght": 900}, "stylename": "Black"}],
    )
    builder.setupGvar({})
    builder.setupStat([{"tag": "wght", "name": "Weight", "values": [{"value": 400, "name": "Regular"}]}])
    path = tmp_path / "variable.ttf"
    builder.save(path)

    made, uncovered = utilities.subset_covering_fonts(
        "Adobe Arabic", {0}, ARABIC, utilities.index_fonts([path]), tmp_path
    )

    font = TTFont(made["Example Variable"][0])
    assert font["name"].getDebugName(1) == "Adobe Arabic"
    assert "fvar" not in font and font["OS/2"].usWeightClass == 400
    assert cmap(made["Example Variable"][0]) == set(ARABIC + " ")


def test_text_that_no_installed_font_draws_keeps_the_name_missing_beside_the_subsets(covering, caplog):
    with caplog.at_level(logging.WARNING, logger="test-dl"):
        count, missing, added = attach("Adobe Arabic", text=LATIN + "\ufeff\u05d0\u05d1")

    assert (count, missing) == (1, ["Adobe Arabic"])
    assert names(added[0].path)[1] == {"Adobe Arabic"}
    assert [r.message for r in caplog.records] == ["No installed font draws 2 characters of font 'Adobe Arabic'"]


def test_the_families_of_a_script_font_come_before_the_other_covering_fonts(covering, monkeypatch, caplog):
    monkeypatch.setitem(utilities.SCRIPT_FONTS, "adobe arabic", ["Example Arabic"])

    with caplog.at_level(logging.INFO, logger="test-dl"):
        count, missing, added = attach("Adobe Arabic", text=LATIN + ARABIC)

    assert (count, missing) == (2, [])
    assert cmap(added[0].path) == set(ARABIC + "1 ")
    assert cmap(added[1].path) == set(LATIN) - {"1"}
    assert [r.message for r in caplog.records] == [
        "Using subsets of 'Example Arabic', 'Example Latin' as fallback for 'Adobe Arabic'"
    ]
