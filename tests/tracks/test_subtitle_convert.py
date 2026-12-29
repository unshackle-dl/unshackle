"""Tests for the data-driven subtitle conversion registry (``tracks/subtitle_convert.py``).

Covers three things the refactor must guarantee:
- the capability matrix resolves the right backend chain per (source, target) and env
  (SubtitleEdit present or not),
- ``conversion_method`` pins a backend but still falls back (pin-then-fallback),
- styled SubStation (ASS/SSA) is never auto-downconverted to SRT unless explicitly forced.

Backends pysubs2/subby/pycaption are hard deps so the conversion paths run in CI without
SubtitleEdit; SubtitleEdit availability is simulated by patching ``binaries.SubtitleEdit``.
"""

from __future__ import annotations

import pathlib
import re
import struct
import sys
import warnings
from io import BytesIO

import pycaption
import pytest
from bs4 import XMLParsedAsHTMLWarning
from pymp4.parser import MP4

from unshackle.core import binaries
from unshackle.core.manifests.ism_init import box, full_box
from unshackle.core.tracks import subtitle_convert as sc
from unshackle.core.tracks.subtitle import Subtitle, cue_boxes, segment_boxes
from unshackle.core.tracks.track import Track
from unshackle.core.utilities import PYMP4_LOCK

Codec = Subtitle.Codec

VTT_SAMPLE = """WEBVTT

1
00:00:01.000 --> 00:00:02.000
Hello

2
00:00:03.000 --> 00:00:04.000
World
"""

ASS_SAMPLE = """[Script Info]
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,1,2,10,10,18,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{\\i1}Hello{\\i0}
Dialogue: 0,0:00:03.00,0:00:04.00,Default,,0,0,0,,World
"""


LAYERED_ASS_SAMPLE = ASS_SAMPLE.replace(
    "Dialogue: 0,0:00:01.00", "Dialogue: 1,0:00:05.00,0:00:06.00,Default,,0,0,0,,Sign\nDialogue: 0,0:00:01.00"
)

# Read before the autouse fixture below hides it.
INSTALLED_SUBTITLEEDIT = binaries.SubtitleEdit


@pytest.fixture(autouse=True)
def no_subtitleedit(monkeypatch):
    """Default every test to a SubtitleEdit-less environment with no subtitle config; tests opt in when needed."""
    monkeypatch.setattr(binaries, "SubtitleEdit", None)
    monkeypatch.setattr("unshackle.core.config.config.subtitle", {}, raising=False)


def make_sub(tmp_path, name: str, text: str, codec: Codec) -> Subtitle:
    path = tmp_path / name
    path.write_text(text, encoding="utf8")
    sub = Subtitle(url="https://example.test/x", language="en", codec=codec)
    sub.path = path
    return sub


def cue_count(path) -> int:
    return len(re.findall(r"-->", path.read_text("utf8")))


def test_resolve_ass_to_srt_only_pysubs2_without_subtitleedit():
    # subby and pycaption cannot read ASS, so only pysubs2 remains.
    chain = [b.name for b in sc.resolve_backends(Codec.SubStationAlphav4, Codec.SubRip)]
    assert chain == ["pysubs2"]


def test_styled_ass_to_ttml_vtt_prefers_pysubs2_over_subtitleedit(monkeypatch):
    # Measured: SE flattens ASS inline styling to TTML/VTT; pysubs2 keeps i/b/u.
    monkeypatch.setattr(binaries, "SubtitleEdit", "/usr/bin/seconv")
    for target in (Codec.TimedTextMarkupLang, Codec.WebVTT):
        chain = [b.name for b in sc.resolve_backends(Codec.SubStationAlphav4, target)]
        assert chain[0] == "pysubs2", f"expected pysubs2 first for ASS->{target.name}, got {chain}"
        assert "subtitleedit" in chain  # still a fallback
    # ASS->SRT keeps SE first (only backend that keeps colour there).
    chain = [b.name for b in sc.resolve_backends(Codec.SubStationAlphav4, Codec.SubRip)]
    assert chain[0] == "subtitleedit"


def test_pin_then_fallback_orders_pin_first():
    chain = [b.name for b in sc.resolve_backends(Codec.WebVTT, Codec.SubRip, pin="pysubs2")]
    assert chain[0] == "pysubs2"
    assert "subby" in chain  # fallbacks remain after the pin


def test_pin_unavailable_falls_back_to_ranked_chain():
    # subtitleedit pinned but not installed -> just the ranked available backends.
    chain = [b.name for b in sc.resolve_backends(Codec.WebVTT, Codec.SubRip, pin="subtitleedit")]
    assert chain == ["subby", "pysubs2", "pycaption"]


def test_fallback_runs_when_first_backend_fails(tmp_path, monkeypatch):

    def boom(self, source, src, target, out):
        raise RuntimeError("backend exploded")

    # WebVTT->SRT chain is [subby, pysubs2, pycaption]; kill subby, expect pysubs2 to finish.
    monkeypatch.setattr(sc.SubbyBackend, "convert", boom)
    sub = make_sub(tmp_path, "x.vtt", VTT_SAMPLE, Codec.WebVTT)
    out = sub.convert(Codec.SubRip, forced=True)
    assert sub.codec == Codec.SubRip
    assert cue_count(out) == 2


def test_a_library_that_cannot_be_imported_stops_the_conversion(tmp_path, monkeypatch):
    sub = make_sub(tmp_path, "x.vtt", VTT_SAMPLE, Codec.WebVTT)
    monkeypatch.setitem(sys.modules, "subby", None)
    with pytest.raises(ImportError, match="subby"):
        sub.convert(Codec.SubRip)


def test_no_backend_for_unsupported_target_raises(tmp_path):
    sub = make_sub(tmp_path, "x.ass", ASS_SAMPLE, Codec.SubStationAlphav4)
    with pytest.raises(NotImplementedError):
        sub.convert(Codec.fVTT, forced=True)  # no backend writes segmented fVTT


def test_ass_to_srt_kept_as_is_when_not_forced(tmp_path, monkeypatch):
    sub = make_sub(tmp_path, "x.ass", ASS_SAMPLE, Codec.SubStationAlphav4)
    out = sub.convert(Codec.SubRip, forced=False)
    assert sub.codec == Codec.SubStationAlphav4  # unchanged
    assert out == sub.path
    assert out.suffix == ".ass"


def test_ass_to_srt_converts_when_forced(tmp_path, monkeypatch):
    sub = make_sub(tmp_path, "x.ass", ASS_SAMPLE, Codec.SubStationAlphav4)
    out = sub.convert(Codec.SubRip, forced=True)
    assert sub.codec == Codec.SubRip
    assert out.suffix == ".srt"
    assert cue_count(out) == 2
    assert "{\\" not in out.read_text("utf8")  # override tags stripped


@pytest.mark.parametrize("target", [Codec.SubRip, Codec.WebVTT])
@pytest.mark.parametrize("backend", ["pysubs2", "subtitleedit"])
def test_layered_ass_converts_in_start_time_order(tmp_path, monkeypatch, backend, target):
    if backend == "subtitleedit":
        if not INSTALLED_SUBTITLEEDIT:
            pytest.skip("SubtitleEdit is not installed")
        monkeypatch.setattr(binaries, "SubtitleEdit", INSTALLED_SUBTITLEEDIT)
    monkeypatch.setattr("unshackle.core.config.config.subtitle", {"conversion_method": backend}, raising=False)
    sub = make_sub(tmp_path, "x.ass", LAYERED_ASS_SAMPLE, Codec.SubStationAlphav4)
    out = sub.convert(target, forced=True)
    starts = re.findall(r"(\d+:\d\d:\d\d[.,]\d{3}) -->", out.read_text("utf-8-sig"))
    assert len(starts) == 3
    assert starts == sorted(starts)
    assert [p.name for p in tmp_path.iterdir()] == [out.name]  # sorted copy removed


def test_ass_to_ssa_keeps_file_order(tmp_path, monkeypatch):
    sub = make_sub(tmp_path, "x.ass", LAYERED_ASS_SAMPLE, Codec.SubStationAlphav4)
    out = sub.convert(Codec.SubStationAlpha, forced=True)
    text = out.read_text("utf8")
    assert text.index("Sign") < text.index("Hello")


SCC_SAMPLE = """Scenarist_SCC V1.0

00:00:00;00	9420 9152 9723 5bc2 4f43 49ce c120 c445 20c2 c152 434f 5d80 9420 942c 942f

00:00:04;15	942c

00:01:48;06	9420 9152 91b3 54e5 2067 7573 f461 2c20 c2ec 616e e361 2046 ecef f2bf

00:01:51;20	9420 942c 942f

00:01:55;20	942c
"""


@pytest.mark.parametrize(
    "sub_format, expected",
    [
        (None, Codec.SubRip),
        ("original", Codec.SubRip),
        (Codec.SubRip, Codec.SubRip),
        (Codec.WebVTT, Codec.WebVTT),
        (Codec.SubStationAlphav4, Codec.SubRip),
    ],
)
def test_scc_converts_to_the_requested_format_or_srt(tmp_path, monkeypatch, sub_format, expected):
    from unshackle.commands.dl import convert_scc

    sub = make_sub(tmp_path, "x.scc", SCC_SAMPLE, Codec.SCC)
    assert convert_scc(sub, sub_format) == expected
    assert sub.codec == expected
    assert cue_count(sub.path) == 2
    assert "¿Te gusta, Blanca Flor?" in sub.path.read_text("utf8")


def test_scc_with_a_bad_timecode_is_a_syntax_error():
    with pytest.raises(SyntaxError):
        Subtitle.parse(b"Scenarist_SCC V1.0\n\n00:00:xx;00\t9420 942f\n", Codec.SCC)


FONT_ASS = r"""[Script Info]
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, Bold, Italic, Alignment, MarginV, Encoding
Style: Default,Example Sans,24,&H00FFFFFF,0,0,2,18,1
Style: Sign,@Example Serif,20,&H00FFFFFF,-1,0,8,10,1
Style: Note,Example Mono,20,&H00FFFFFF,0,1,8,10,1
Style: Unused,Example Unused,20,&H00FFFFFF,0,0,8,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Comment: 0,0:00:00.00,0:00:01.00,Unused,,0,0,0,,{\fnExample Comment}not drawn
Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{\bord2\blur1\be1\iclip(0,0,1,1)}plain, with a comma
Dialogue: 0,0:00:03.00,0:00:04.00,*Sign,,0,0,0,,{\fs20\fnExample Hand\frz5}a sign
Dialogue: 0,0:00:05.00,0:00:06.00,Default,,0,0,0,,{\rNote}x{\r}y{\fn example hand }z \fnExample Text
"""

F, T = False, True


def test_used_fonts_are_the_fonts_that_dialogue_lines_ask_for():
    assert Subtitle.used_fonts(FONT_ASS).keys() == {
        ("Example Sans", F, F),
        ("Example Serif", T, F),
        ("Example Hand", T, F),
        ("Example Mono", F, T),
        ("example hand", F, F),
        ("example hand", F, T),
    }


def test_each_font_gets_the_characters_of_its_lines_outside_the_override_blocks():
    fonts = Subtitle.used_fonts(
        FONT_ASS + "Dialogue: 0,0:00:07.00,0:00:08.00,Sign,,0,0,0,,{\\fnExample Other}a\\hb\\Nc\n"
    )

    assert fonts[("Example Sans", F, F)] == set("plain, with a comma") | set("xyz \\fnExample Text")
    assert fonts[("Example Hand", T, F)] == set("a sign")
    assert fonts[("Example Other", T, F)] == {"a", "b", "c", "\xa0"}
    assert fonts[("Example Mono", F, T)] == set("xyz \\fnExample Text")


@pytest.mark.parametrize("tag", [r"\b1", r"\b700", r"\b0"])
def test_a_bold_tag_opens_both_bold_values_of_its_line_only(tag):
    ass = FONT_ASS + f"Dialogue: 0,0:00:07.00,0:00:08.00,Note,,0,0,0,,{{{tag}}}x\n"

    fonts = Subtitle.used_fonts(ass).keys()

    assert {(b, i) for n, b, i in fonts if n == "Example Mono"} == {(F, T), (T, T)}
    assert {(b, i) for n, b, i in fonts if n == "Example Sans"} == {(F, F)}


def test_an_italic_tag_opens_both_italic_values_of_its_line_and_its_fn_fonts():
    ass = FONT_ASS + "Dialogue: 0,0:00:07.00,0:00:08.00,Sign,,0,0,0,,{\\i1\\fnExample Other}x\n"

    fonts = Subtitle.used_fonts(ass).keys()

    assert {(b, i) for n, b, i in fonts if n == "Example Serif"} == {(T, F), (T, T)}
    assert {(b, i) for n, b, i in fonts if n == "Example Other"} == {(T, F), (T, T)}


@pytest.mark.parametrize(
    "style", ["Missing", "sign", "NOTE", "Default,,0,0,0,,{\\rMissing}x\nDialogue: 0,0:00:07.00,0:00:08.00,Default"]
)
def test_a_style_that_is_not_an_exact_name_keeps_every_declared_style(style):
    fonts = Subtitle.used_fonts(FONT_ASS + f"Dialogue: 0,0:00:07.00,0:00:08.00,{style},,0,0,0,,x\n").keys()

    assert ("Example Unused", F, F) in fonts
    assert ("Example Serif", T, F) in fonts
    assert ("Arial", F, F) not in fonts


def test_an_unknown_style_without_a_default_style_keeps_the_builtin_arial():
    ass = FONT_ASS.replace("Style: Default,", "Style: Main,") + "Dialogue: 0,0:00:07.00,0:00:08.00,Missing,,0,0,0,,x\n"

    assert {("Arial", F, F), ("Example Sans", F, F), ("Example Unused", F, F)} <= Subtitle.used_fonts(ass).keys()


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        (r"{\t(\fnExample Hand)}", {("Example Hand", F, F)}),
        (r"{\ fnExample Hand}", {("Example Hand", F, F)}),
        (r"{\fnExample Hand (Narrow)}", {("Example Hand (Narrow)", F, F)}),
        (r"{\fn0}", set()),
        (r"{\ b1}", {("Example Sans", T, F)}),
    ],
)
def test_override_tags_are_read_as_libass_reads_them(block, expected):
    ass = FONT_ASS.split("Comment:")[0] + f"Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{block}x\n"

    assert Subtitle.used_fonts(ass).keys() - {("Example Sans", F, F)} == expected


def test_an_unknown_section_header_keeps_the_section_before_it():
    ass = FONT_ASS + "[Aegisub Extradata]\nData: 1,x,y\nDialogue: 0,0:00:07.00,0:00:08.00,Note,,0,0,0,,x\n"
    ass = ass.replace("[Events]", "[Events] ;comment")

    assert ("Example Mono", F, T) in Subtitle.used_fonts(ass).keys()


def test_ssa_v4_columns_come_from_the_format_line_of_each_section():
    ssa = (
        "[V4 Styles]\n"
        "Format: Name, Fontsize, Fontname, Italic, Bold\n"
        "Style: Main,28,Example Sans,-1,0\n"
        "Style: Heavy,28,Example Heavy,0,600\n"
        "\n"
        "[Events]\n"
        "Format: Marked, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
        "Dialogue: Marked=0,0:00:01.00,0:00:02.00,Main,,0,0,0,,one\n"
        "Dialogue: Marked=0,0:00:03.00,0:00:04.00,Heavy,,0,0,0,,two\n"
    )

    assert Subtitle.used_fonts(ssa).keys() == {("Example Sans", F, T), ("Example Heavy", F, F), ("Example Heavy", T, F)}


def test_a_file_without_format_lines_uses_the_default_columns():
    ass = (
        "[V4+ Styles]\n"
        "Style: Default,Example Sans,20,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0\n"
        "[Events]\n"
        "Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,x\n"
    )

    assert Subtitle.used_fonts(ass).keys() == {("Example Sans", T, F)}


CJK_RTL_VTT = """WEBVTT

1
00:00:01.000 --> 00:00:02.000
مرحبا بالعالم

2
00:00:03.000 --> 00:00:04.000
안녕하세요

3
00:00:05.000 --> 00:00:06.000
你好世界
"""


@pytest.mark.parametrize(
    "pattern",
    [r"[؀-ۿ]", r"[가-힣]", r"[一-鿿]"],  # Arabic, Hangul, CJK
)
def test_non_latin_scripts_survive_vtt_to_srt(tmp_path, monkeypatch, pattern):
    sub = make_sub(tmp_path, "x.vtt", CJK_RTL_VTT, Codec.WebVTT)
    out = sub.convert(Codec.SubRip, forced=True)
    text = out.read_text("utf8")
    assert cue_count(out) == 3
    assert re.search(pattern, text)  # script survived the round-trip, no mojibake


SDH_SRT = """1
00:00:01,000 --> 00:00:02,000
[door creaks]

2
00:00:03,000 --> 00:00:04,000
Hello there.

3
00:00:05,000 --> 00:00:06,000
♪ upbeat music ♪
"""


SDH_ASS = """[Script Info]
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,1,2,10,10,18,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,[door creaks]
Dialogue: 0,0:00:03.00,0:00:04.00,Default,,0,0,0,,Hello there.
"""


def test_sdh_stripping_ass_without_subtitleedit_content_matches_codec(tmp_path, monkeypatch):
    # Regression: SDH-strip fallback must actually convert ASS->SRT so the file content and the
    # relabeled codec stay in sync (previously it mislabeled codec=SubRip over unchanged ASS bytes).
    # sdh_method="auto" + SubtitleEdit absent -> convert_before_strip fallback.
    monkeypatch.setattr("unshackle.core.config.config.subtitle", {"sdh_method": "auto"}, raising=False)
    sub = make_sub(tmp_path, "x.ass", SDH_ASS, Codec.SubStationAlphav4)
    sub.strip_hearing_impaired()

    assert sub.codec == Codec.SubRip  # relabeled to SRT...
    assert sub.path.suffix == ".srt"
    text = sub.path.read_text("utf8")
    assert "[Script Info]" not in text and "Dialogue:" not in text  # ...and content is real SRT, not ASS
    assert "-->" in text  # SRT cue timing present
    assert "Hello there." in text  # real dialogue kept
    assert "door creaks" not in text  # bracketed effect removed


# Segmented fVTT (wvtt) / fTTML (stpp) ship from DASH/HLS as fragmented MP4. The
# downloader concatenates init + media segments into one file; parse() reads the MP4 boxes directly.

FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def test_ttml_parse_keeps_cue_text_that_looks_like_a_prefix_or_a_negative_size():
    ttml = (
        '<tt:tt xmlns:tt="http://www.w3.org/ns/ttml" xmlns:tts="http://www.w3.org/ns/ttml#styling" xml:lang="en">'
        '<tt:head><tt:layout><tt:region xml:id="r1" tts:origin = "-5% 80%" tts:extent="100% 20%"/></tt:layout>'
        "</tt:head><tt:body><tt:div>"
        '<tt:p begin="00:00:01.000" end="00:00:02.000" region="r1">Matt: Scott: hello</tt:p>'
        '<tt:p tt:begin="00:00:03.000" tt:end="00:00:04.000" region="r1">It fell -10% today</tt:p>'
        "</tt:div></tt:body></tt:tt>"
    )
    captions = Subtitle.parse(ttml.encode(), Subtitle.Codec.TimedTextMarkupLang).get_captions("en")
    assert [c.get_text() for c in captions] == ["Matt: Scott: hello", "It fell -10% today"]
    assert str(captions[0].layout_info.origin) == "<Point (0%, 80%)>"


def cue_times(captions) -> list[tuple[float, float, str]]:
    return [(c.start / 1000, c.end / 1000, c.get_text()) for c in captions]


def caption_total(caption_set) -> int:
    return sum(len(caption_set.get_captions(lang)) for lang in caption_set.get_languages())


def build_stpp_mp4(*ttml_fragments: str) -> bytes:
    """A minimal stpp-style MP4: ftyp + one mdat per TTML fragment (what fTTML.parse reads)."""
    data = box(b"ftyp", b"isom" + struct.pack(">I", 0) + b"isomiso6")
    for frag in ttml_fragments:
        data += box(b"mdat", frag.encode("utf8"))
    return data


def test_segmented_fvtt_parses_and_converts(tmp_path, monkeypatch):
    data = (FIXTURES / "segmented.wvtt.mp4").read_bytes()

    caption_set = Subtitle.parse(data, Codec.fVTT)
    assert caption_total(caption_set) == 2

    seg = tmp_path / "seg.wvtt"
    seg.write_bytes(data)
    sub = Subtitle(url="https://example.test/x", language="en", codec=Codec.fVTT)
    sub.path = seg
    # download() converts fVTT -> WebVTT (not "forced") with pycaption.
    out = sub.convert(Codec.WebVTT)
    assert sub.codec == Codec.WebVTT
    assert cue_count(out) == 2


def with_mdhd_timescale(data: bytes, timescale: int) -> bytes:
    """The fixture with its version-0 mdhd timescale replaced; sample times stay in the same units."""
    at = data.index(b"mdhd") + 16
    return data[:at] + struct.pack(">I", timescale) + data[at + 4 :]


@pytest.mark.parametrize("timescale", [1000, 2000, 90000])
def test_segmented_fvtt_cue_times_follow_the_media_timescale(timescale):
    data = (FIXTURES / "segmented.wvtt.mp4").read_bytes()
    assert with_mdhd_timescale(data, 1000) == data  # the helper's offset hits the fixture's timescale

    captions, _ = Subtitle.merge_segmented_wvtt(with_mdhd_timescale(data, timescale))

    # the fixture's cues span 1000-2000 and 3000-4000 media units
    times = [t for c in captions for t in (c.start, c.end)]
    assert times == pytest.approx([t * 1_000_000 / timescale for t in (1000, 2000, 3000, 4000)])


def test_segmented_fttml_joins_a_cue_split_at_a_segment_boundary():
    data = build_stpp_mp4(
        ttml_fragment(("00:00:01.000", "00:00:02.000", "Carried")),
        ttml_fragment(("00:00:02.000", "00:00:03.500", "Carried"), ("00:00:03.500", "00:00:04.000", "Next")),
    )

    captions = Subtitle.parse(data, Codec.fTTML).get_captions("en")

    assert [(c.start / 1e6, c.end / 1e6, c.get_text()) for c in captions] == [
        (1.0, 3.5, "Carried"),
        (3.5, 4.0, "Next"),
    ]


def downloaded_subtitle(tmp_path, monkeypatch, codec, data: bytes, descriptor: Track.Descriptor, track_data: dict):
    """A Subtitle whose base download is a no-op, so download() runs only the post-processing on data."""
    monkeypatch.setattr(Track, "download", lambda *args, **kwargs: None)
    sub = Subtitle(url="https://example.test/x", language="en", codec=codec, descriptor=descriptor, data=track_data)
    sub.path = tmp_path / f"seg.{codec.extension}"
    sub.path.write_bytes(data)
    return sub


def dash_subtitle(tmp_path, monkeypatch, codec, data: bytes, template: str):
    from lxml import etree

    track_data = {
        "dash": {
            "adaptation_set": etree.fromstring(f"<AdaptationSet>{template}</AdaptationSet>"),
            "representation": etree.fromstring("<Representation/>"),
            "segment_durations": [],
        }
    }
    return downloaded_subtitle(tmp_path, monkeypatch, codec, data, Track.Descriptor.DASH, track_data)


STPP_CUE = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<tt xmlns="http://www.w3.org/ns/ttml" xmlns:ttp="http://www.w3.org/ns/ttml#parameter"'
    ' ttp:timeBase="media" xml:lang="en"><body><div>'
    '<p begin="00:06:02.000" end="00:06:02.839">Line</p>'
    "</div></body></tt>"
)


@pytest.mark.parametrize(
    "template, offset, times",
    [
        (
            '<SegmentTemplate timescale="90000" presentationTimeOffset="180000">'
            '<SegmentTimeline><S t="180000" d="540000" r="10"/></SegmentTimeline></SegmentTemplate>',
            (2000, 6000),
            (360_000_000, 360_839_000),
        ),
        # cues already on presentation time stay where they are
        (
            '<SegmentTemplate timescale="1000" presentationTimeOffset="3600000" duration="6000"/>',
            (3_600_000, 6000),
            (362_000_000, 362_839_000),
        ),
    ],
)
def test_dash_fttml_cues_lose_the_presentation_time_offset(tmp_path, monkeypatch, template, offset, times):
    sub = dash_subtitle(tmp_path, monkeypatch, Codec.fTTML, build_stpp_mp4(STPP_CUE), template)
    assert sub.dash_offset_ms() == offset

    sub.download(None, None)  # type: ignore[arg-type]

    assert sub.codec == Codec.TimedTextMarkupLang
    (caption,) = Subtitle.parse(sub.path.read_bytes(), Codec.TimedTextMarkupLang).get_captions("en")
    assert (caption.start, caption.end) == times


@pytest.mark.parametrize("method", ["subby", "pycaption"])
@pytest.mark.parametrize(
    "mdhd_timescale, pto, cues",
    [
        (1000, 1000, ("00:00:00.000 --> 00:00:01.000", "00:00:02.000 --> 00:00:03.000")),
        (2000, 500, ("00:00:00.000 --> 00:00:00.500", "00:00:01.000 --> 00:00:01.500")),
    ],
)
def test_dash_fvtt_cues_lose_the_presentation_time_offset(tmp_path, monkeypatch, method, mdhd_timescale, pto, cues):
    template = f'<SegmentTemplate timescale="1000" presentationTimeOffset="{pto}" duration="2000"/>'
    data = with_mdhd_timescale((FIXTURES / "segmented.wvtt.mp4").read_bytes(), mdhd_timescale)
    sub = dash_subtitle(tmp_path, monkeypatch, Codec.fVTT, data, template)
    monkeypatch.setattr("unshackle.core.config.config.subtitle", {"conversion_method": method}, raising=False)

    sub.download(None, None)  # type: ignore[arg-type]

    assert sub.codec == Codec.WebVTT
    text = sub.path.read_text("utf8")
    assert all(cue in text for cue in cues)


def ttml_fragment(*cues: tuple[str, ...]) -> str:
    body = "".join(f'<p begin="{cue[0]}" end="{cue[1]}">{cue[2] if len(cue) > 2 else "Line"}</p>' for cue in cues)
    return f'<tt xmlns="http://www.w3.org/ns/ttml" xml:lang="en"><body><div>{body}</div></body></tt>'


def test_dash_fttml_with_no_cues_converts(tmp_path, monkeypatch):
    template = '<SegmentTemplate timescale="1000" presentationTimeOffset="2000" duration="6000"/>'
    sub = dash_subtitle(tmp_path, monkeypatch, Codec.fTTML, build_stpp_mp4(ttml_fragment()), template)

    sub.download(None, None)  # type: ignore[arg-type]

    assert sub.codec == Codec.TimedTextMarkupLang


@pytest.mark.parametrize(
    "fragments, expected",
    [
        # timed from each fragment's start, as Smooth Streaming packagers write it
        (
            [
                ttml_fragment(),
                ttml_fragment(("00:00:06.000", "00:00:07.000")),
                ttml_fragment(("00:00:00.500", "00:00:01.000")),
            ],
            [(14.0, 15.0), (16.5, 17.0)],
        ),
        # already on the stream timeline
        (
            [
                ttml_fragment(),
                ttml_fragment(("00:00:14.000", "00:00:15.000")),
                ttml_fragment(("00:00:16.500", "00:00:17.000")),
            ],
            [(14.0, 15.0), (16.5, 17.0)],
        ),
        # one cue carried across a fragment boundary comes out whole
        (
            [
                ttml_fragment(),
                ttml_fragment(("00:00:07.000", "00:00:08.000")),
                ttml_fragment(("00:00:00.000", "00:00:01.000")),
            ],
            [(15.0, 17.0)],
        ),
    ],
)
def test_ism_fttml_cues_land_on_the_stream_timeline(tmp_path, monkeypatch, fragments, expected):
    times = [0, 80_000_000, 160_000_000]
    track_data = {"ism": {"segment_times": times, "fragment_times": times, "timescale": 10_000_000}}
    sub = downloaded_subtitle(
        tmp_path, monkeypatch, Codec.fTTML, build_stpp_mp4(*fragments), Track.Descriptor.ISM, track_data
    )

    sub.download(None, None)  # type: ignore[arg-type]

    assert sub.codec == Codec.TimedTextMarkupLang
    captions = Subtitle.parse(sub.path.read_bytes(), Codec.TimedTextMarkupLang).get_captions("en")
    assert [(c.start / 1e6, c.end / 1e6) for c in captions] == expected


def test_fttml_with_viewport_units_converts(tmp_path, monkeypatch):
    """TTML2 ``vw``/``vh`` and ``rw``/``rh`` sizes, which pycaption rejects, still parse and convert.

    Only the size attributes pycaption parses are rewritten: a negative one becomes 0, while an ``rh``
    font size and the same units in cue text stay as they are.
    """
    frag = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<tt xmlns="http://www.w3.org/ns/ttml" xmlns:tts="http://www.w3.org/ns/ttml#styling"'
        ' xmlns:ttp="http://www.w3.org/ns/ttml#parameter" xml:lang="ja" ttp:version="2">'
        '<head><styling><style xml:id="s1" tts:fontSize="5.33rh"/></styling><layout>'
        '<region xml:id="bottom" tts:extent="80vw 15vh" tts:position="center bottom 10vh"/>'
        '<region xml:id="side" tts:extent="15rw 80rh" tts:position="right 10vw center" tts:writingMode="tbrl"/>'
        "<region xml:id='edge' tts:origin='-5vw 80vh' tts:extent='90vw 10vh' tts:padding='1vh 2vw'/>"
        "</layout></head>"
        '<body region="bottom"><div>'
        '<p begin="00:00:01.000" end="00:00:02.000" style="s1">Speed 10vw</p>'
        '<p begin="00:00:03.000" end="00:00:04.000" region="side">Line 2</p>'
        '<p begin="00:00:05.000" end="00:00:06.000" region="edge">Line 3</p>'
        "</div></body></tt>"
    )
    # The fTTML merge keeps no style sheet, so the font size is checked on a plain TTML read.
    styled = pycaption.DFXPWriter().write(Subtitle.parse(frag.encode(), Codec.TimedTextMarkupLang))
    assert 'tts:fontSize="5.33rh"' in styled

    seg = tmp_path / "seg.stpp"
    seg.write_bytes(build_stpp_mp4(frag))
    sub = Subtitle(url="https://example.test/x", language="ja", codec=Codec.fTTML)
    sub.path = seg

    sub.convert(Codec.TimedTextMarkupLang)
    out = sub.convert(Codec.SubRip, forced=True)
    assert cue_count(out) == 3
    assert "Speed 10vw" in out.read_text("utf8")


TTML_DECLARATION = '<?xml version="1.0" encoding="UTF-8"?>'
TTML_CUE = ttml_fragment(("00:00:01.000", "00:00:02.000"))


@pytest.mark.parametrize(
    ("data", "codec", "cues"),
    [
        pytest.param((TTML_DECLARATION + TTML_CUE).encode(), Codec.TimedTextMarkupLang, 1, id="plain"),
        pytest.param((TTML_DECLARATION + TTML_CUE).encode("utf-8-sig"), Codec.TimedTextMarkupLang, 1, id="bom"),
        pytest.param(
            (TTML_DECLARATION + TTML_CUE).encode("utf-8-sig") + b"\xff", Codec.TimedTextMarkupLang, 1, id="bom-bad-byte"
        ),
        pytest.param((TTML_DECLARATION.upper() + TTML_CUE).encode(), Codec.TimedTextMarkupLang, 1, id="uppercase"),
        pytest.param(f"\r\n {TTML_DECLARATION}{TTML_CUE}".encode(), Codec.TimedTextMarkupLang, 1, id="whitespace"),
        pytest.param(
            f'{TTML_DECLARATION}<tt xmlns="http://www.w3.org/ns/ttml"/>'.encode(),
            Codec.TimedTextMarkupLang,
            0,
            id="self-closing-root",
        ),
        pytest.param(
            build_stpp_mp4(TTML_DECLARATION + TTML_CUE, f"{TTML_DECLARATION}<tt/>"), Codec.fTTML, 1, id="fttml"
        ),
    ],
)
def test_ttml_parse_raises_no_bs4_warning(data, codec, cues):
    with warnings.catch_warnings():
        warnings.simplefilter("error", XMLParsedAsHTMLWarning)
        assert caption_total(Subtitle.parse(data, codec)) == cues


def build_wvtt_mp4(samples: list[tuple[int, int, list[str]]], base_time: int = 0, sizes: str = "trun") -> bytes:
    """The fixture's init (timescale 1000) and one fragment; a sample is (duration, composition offset, cue texts).

    sizes puts the sample sizes in the trun, as the tfhd default ("tfhd"), nowhere ("none"), or one byte short ("short").
    """
    fixture = (FIXTURES / "segmented.wvtt.mp4").read_bytes()
    payloads = [
        b"".join(box(b"vttc", box(b"payl", t.encode())) for t in texts) or box(b"vtte", b"") for *_, texts in samples
    ]
    lengths = [len(p) - (sizes == "short" and i == 0) for i, p in enumerate(payloads)]
    in_trun = sizes in ("trun", "short")
    entries = b"".join(
        struct.pack(">III", d, n, cto) if in_trun else struct.pack(">II", d, cto)
        for (d, cto, _), n in zip(samples, lengths, strict=True)
    )
    trun = full_box(b"trun", 0, 0xB01 if in_trun else 0x901, struct.pack(">Ii", len(samples), 0) + entries)
    tfhd = (
        full_box(b"tfhd", 0, 0x020010, struct.pack(">II", 1, lengths[0]))
        if sizes == "tfhd"
        else full_box(b"tfhd", 0, 0x020000, struct.pack(">I", 1))
    )
    traf = tfhd + full_box(b"tfdt", 0, 0, struct.pack(">I", base_time)) + trun
    moof = box(b"moof", full_box(b"mfhd", 0, 0, struct.pack(">I", 1)) + box(b"traf", traf))
    return fixture[: fixture.index(b"styp") - 4] + moof + box(b"mdat", b"".join(payloads))


@pytest.mark.parametrize(
    "samples, base_time, cues",
    [
        pytest.param(
            [(1000, 0, ["A", "B"]), (1000, 0, ["C"])],
            0,
            [(0, 1000, "A"), (0, 1000, "B"), (1000, 2000, "C")],
            id="two-cues-in-one-sample",
        ),
        pytest.param(
            [(1000, 100, ["A"]), (1000, 100, ["B"]), (1000, 100, ["C"])],
            1000,
            [(1100, 2100, "A"), (2100, 3100, "B"), (3100, 4100, "C")],
            id="composition-offsets",
        ),
        pytest.param(
            [(500, 0, []), (1000, 0, ["A"]), (1000, 0, ["B", "C"])],
            0,
            [(500, 1500, "A"), (1500, 2500, "B"), (1500, 2500, "C")],
            id="empty-sample-first",
        ),
        pytest.param(
            [(1000, 0, ["A"]), (1000, 0, ["A", "B"]), (1000, 0, ["A"])],
            0,
            [(0, 3000, "A"), (1000, 2000, "B")],
            id="cue-across-samples",
        ),
    ],
)
def test_segmented_fvtt_reads_every_cue_of_a_sample_at_its_own_time(samples, base_time, cues):
    captions, _ = Subtitle.merge_segmented_wvtt(build_wvtt_mp4(samples, base_time))

    assert cue_times(captions) == cues


@pytest.mark.parametrize("sizes", ["tfhd", "none", "short"])
def test_segmented_fvtt_without_trun_sizes_reads_one_cue_per_sample(sizes):
    data = build_wvtt_mp4([(1000, 0, ["A"]), (1000, 0, ["B"])], sizes=sizes)

    captions, _ = Subtitle.merge_segmented_wvtt(data)

    assert cue_times(captions) == [(0, 1000, "A"), (1000, 2000, "B")]


def u32(*values: int) -> bytes:
    return struct.pack(f">{len(values)}I", *values)


def wvtt_init(mdhd: bytes, trex: tuple[int, int] = (0, 0)) -> bytes:
    """An fVTT init segment; trex is the default sample duration and size."""
    entry = box(b"wvtt", bytes(6) + b"\x00\x01" + box(b"vttC", b"WEBVTT"))
    minf = box(b"minf", box(b"stbl", full_box(b"stsd", 0, 0, u32(1) + entry)))
    mvex = box(b"mvex", full_box(b"trex", 0, 0, u32(1, 1, *trex, 0)))
    return box(b"moov", box(b"trak", box(b"mdia", mdhd + minf)) + mvex)


def wvtt_fragment(texts: str, trun: bytes, tfhd: bytes | None = None, tfdt: bytes | None = None) -> bytes:
    """A segment with one cue of CUE_SIZE bytes for each letter of texts."""
    tfhd = tfhd or full_box(b"tfhd", 0, 0x020000, u32(1))
    tfdt = tfdt or full_box(b"tfdt", 0, 0, u32(0))
    moof = box(b"moof", full_box(b"mfhd", 0, 0, u32(1)) + box(b"traf", tfhd + tfdt + trun))
    mdat = box(b"mdat", b"".join(box(b"vttc", box(b"payl", text.encode())) for text in texts))
    return box(b"styp", b"msdh" + u32(0)) + moof + mdat


def pymp4_boxes(data: bytes) -> list[tuple]:
    """What segment_boxes gives, read with pymp4."""

    def flatten(boxes):
        for found in boxes:
            yield from flatten(found.get("children") or [])
            yield found

    with PYMP4_LOCK:
        boxes = MP4.parse_stream(BytesIO(data))
    fields = {
        b"mdhd": lambda b: (b.timescale, b.language),
        b"stsd": lambda b: [entry.format for entry in b.entries],
        b"trex": lambda b: (b.default_sample_duration, b.default_sample_size),
        b"tfhd": lambda b: (b.default_sample_duration or 0, b.default_sample_size or 0),
        b"tfdt": lambda b: b.baseMediaDecodeTime,
        b"trun": lambda b: [
            (s.sample_duration or 0, s.sample_size or 0, s.sample_composition_time_offsets or 0) for s in b.sample_info
        ],
        b"mdat": lambda b: b.data,
    }
    return [(b.type, fields[b.type](b)) for b in flatten(boxes) if b.type in fields]


MDHD = full_box(b"mdhd", 0, 0, u32(1, 2, 1000, 3) + b"\x15\xc7\x00\x00")
MDHD_64 = full_box(b"mdhd", 1, 0, struct.pack(">QQIQ", 1, 2, 90000, 3) + b"\x15\xc7\x00\x00")
CUE_SIZE = 17
PLAIN_TRUN = full_box(b"trun", 0, 0x300, u32(1, 1000, CUE_SIZE))


@pytest.mark.parametrize(
    "init, fragment, cues",
    [
        pytest.param(
            wvtt_init(MDHD_64),
            wvtt_fragment("A", full_box(b"trun", 0, 0x300, u32(1, 90000, CUE_SIZE))),
            [(0, 1000, "A")],
            id="mdhd-version-1",
        ),
        pytest.param(
            wvtt_init(MDHD, trex=(3000, 2 * CUE_SIZE)),
            wvtt_fragment("ABCD", full_box(b"trun", 0, 0, u32(2))),
            [(0, 3000, "A"), (0, 3000, "B"), (3000, 6000, "C"), (3000, 6000, "D")],
            id="trex-defaults",
        ),
        pytest.param(
            wvtt_init(MDHD, trex=(3000, 1)),
            wvtt_fragment(
                "ABCD",
                full_box(b"trun", 0, 0x805, u32(2, 100, 0, 10, 20)),
                full_box(b"tfhd", 0, 0x3B, struct.pack(">IQIIII", 1, 77, 1, 2000, 2 * CUE_SIZE, 0)),
            ),
            [(10, 2010, "A"), (10, 2010, "B"), (2020, 4020, "C"), (2020, 4020, "D")],
            id="tfhd-defaults-after-every-optional-field",
        ),
        pytest.param(
            wvtt_init(MDHD, trex=(3000, CUE_SIZE)),
            wvtt_fragment("A", full_box(b"trun", 0, 0, u32(1)), full_box(b"tfhd", 0, 0x18, u32(1, 0, 0))),
            [(0, 3000, "A")],
            id="zero-in-tfhd-takes-trex",
        ),
        pytest.param(
            wvtt_init(MDHD, trex=(0, 5)),
            wvtt_fragment("A", full_box(b"trun", 0, 0, u32(1)), full_box(b"tfhd", 0, 0x10, u32(1, CUE_SIZE))),
            [(0, 0, "A")],
            id="tfhd-with-a-size-only",
        ),
        pytest.param(
            wvtt_init(MDHD),
            wvtt_fragment(
                "AB",
                full_box(b"trun", 1, 0xF01, u32(2, 100, 1000, CUE_SIZE, 7, 0xFFFFFF9C, 500, CUE_SIZE, 7, 50)),
                tfdt=full_box(b"tfdt", 1, 0, struct.pack(">Q", 2**32)),
            ),
            [(2**32 - 100, 2**32 + 900, "A"), (2**32 + 1050, 2**32 + 1550, "B")],
            id="trun-version-1-and-64-bit-decode-time",
        ),
        pytest.param(
            wvtt_init(MDHD),
            wvtt_fragment("A", full_box(b"trun", 0, 0xB00, u32(1, 1000, CUE_SIZE, 0x80000000))),
            [(2**31, 2**31 + 1000, "A")],
            id="trun-version-0-offset-is-unsigned",
        ),
    ],
)
def test_segmented_fvtt_reads_the_box_fields_as_pymp4_does(init, fragment, cues):
    captions, language = Subtitle.merge_segmented_wvtt(init + fragment)

    assert cue_times(captions) == cues
    assert language == "eng"
    assert [found for found in segment_boxes(init + fragment) if found[0] != b"styp"] == pymp4_boxes(init + fragment)


def test_a_cut_fvtt_file_keeps_the_cues_of_its_whole_segments():
    init = wvtt_init(MDHD)
    segments = [
        wvtt_fragment(text, PLAIN_TRUN, tfdt=full_box(b"tfdt", 0, 0, u32(index * 1000)))
        for index, text in enumerate("ABC")
    ]
    data = init + b"".join(segments)

    for cut in range(len(data) + 1):
        captions, _ = Subtitle.merge_segmented_wvtt(data[:cut])
        whole = max(cut - len(init), 0) // len(segments[0])
        assert [text for *_, text in cue_times(captions)] == list("ABC")[:whole], cut


@pytest.mark.parametrize(
    "tail",
    [
        b"junk",
        b"<html>not found</html>",
        bytes(40),
        b"\x00\x00\x00\x01mdat",
        b"\x00\x00\x00\x01mdat\x00\x00",
        b"\x00\x00\x00\x07mdat",
        full_box(b"trun", 0, 0x300, u32(9, 1000)),
    ],
    ids=["text", "html", "zeros", "64-bit-header-cut", "64-bit-size-cut", "size-below-the-header", "trun-too-short"],
)
def test_segmented_fvtt_ignores_bytes_after_the_last_segment_that_are_not_a_box(tail):
    captions, _ = Subtitle.merge_segmented_wvtt(wvtt_init(MDHD) + wvtt_fragment("A", PLAIN_TRUN) + tail)

    assert cue_times(captions) == [(0, 1000, "A")]


@pytest.mark.parametrize(
    "header", [u32(0) + b"mdat", u32(1) + b"mdat" + struct.pack(">Q", 16 + CUE_SIZE)], ids=["open", "64-bit"]
)
def test_segmented_fvtt_reads_an_mdat_with_an_open_or_a_64_bit_size(header):
    fragment = wvtt_fragment("A", PLAIN_TRUN).replace(u32(8 + CUE_SIZE) + b"mdat", header)

    captions, _ = Subtitle.merge_segmented_wvtt(wvtt_init(MDHD) + fragment)

    assert cue_times(captions) == [(0, 1000, "A")]


def test_a_cue_that_is_not_utf8_drops_the_rest_of_its_sample_only():
    texts = [b"A", b"\xff", b"C", b"D"]
    payload = b"".join(box(b"vttc", box(b"payl", text)) for text in texts)
    trun = full_box(b"trun", 0, 0x300, u32(2, 1000, 3 * CUE_SIZE, 1000, CUE_SIZE))
    fragment = wvtt_fragment("ABCD", trun)
    data = wvtt_init(MDHD) + fragment[: -len(payload)] + payload

    captions, _ = Subtitle.merge_segmented_wvtt(data)

    assert cue_times(captions) == [(0, 1000, "A"), (1000, 2000, "D")]


def test_segmented_fvtt_keeps_the_position_of_each_cue():
    cues = [box(b"sttg", b"line:10%") + box(b"payl", b"A"), box(b"payl", b"B") + box(b"sttg", b"align:start")]
    payload = b"".join(box(b"vttc", cue) for cue in [*cues, box(b"payl", b"C")])
    fragment = wvtt_fragment("", full_box(b"trun", 0, 0x300, u32(1, 1000, len(payload))))[:-8] + box(b"mdat", payload)

    captions, _ = Subtitle.merge_segmented_wvtt(wvtt_init(MDHD) + fragment)

    positions = [caption.layout_info and caption.layout_info.webvtt_positioning for caption in captions]
    assert [text for *_, text in cue_times(captions)] == ["A", "B", "C"]
    assert positions == ["line:10%", "align:start", None]


def test_segmented_fvtt_without_a_wvtt_sample_entry_is_an_error():
    init = wvtt_init(MDHD).replace(b"wvtt", b"stpp")

    with pytest.raises(ValueError, match="The WVTT box was not found"):
        Subtitle.merge_segmented_wvtt(init + wvtt_fragment("A", PLAIN_TRUN))


def test_a_payload_outside_a_cue_box_is_not_a_cue():
    assert cue_boxes(box(b"vttx", box(b"payl", b"note")) + box(b"vtte", b"")) == [[], []]


def test_sample_data_that_ends_in_a_cut_box_keeps_the_cues_before_it():
    assert cue_boxes(box(b"vttc", box(b"payl", b"A")) + u32(1) + b"vttc") == [[(b"payl", "A")]]


def test_mdat_payloads_gives_the_whole_fragments_of_a_cut_file():
    data = build_stpp_mp4("one", "two")

    assert Subtitle.mdat_payloads(data) == [b"one", b"two"]
    assert Subtitle.mdat_payloads(data[:-1]) == [b"one"]


def test_segmented_fvtt_download_keeps_overlapping_cues(tmp_path, monkeypatch):
    data = build_wvtt_mp4([(1000, 0, ["A", "B"]), (1000, 0, ["C"])])
    sub = dash_subtitle(tmp_path, monkeypatch, Codec.fVTT, data, '<SegmentTemplate timescale="1000" duration="2000"/>')

    sub.download(None, None)  # type: ignore[arg-type]

    assert sub.path.read_text("utf8") == "WEBVTT\n\n00:00.000 --> 00:01.000\nA\nB\n\n00:01.000 --> 00:02.000\nC\n"


def ttml_with(params: str, *cues: str) -> bytes:
    """A TTML document with ttp parameters on the root and the given p elements in one div."""
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<tt xmlns="http://www.w3.org/ns/ttml" xmlns:ttp="http://www.w3.org/ns/ttml#parameter" xml:lang="en" {params}>'
        f"<body><div>{''.join(cues)}</div></body></tt>"
    ).encode()


@pytest.mark.parametrize(
    "params, begin, end, times",
    [
        pytest.param('ttp:tickRate="10000000"', "15000000t", "25000000t", (1500, 2500), id="ticks"),
        pytest.param('ttp:frameRate="25"', "50t", "75t", (2000, 3000), id="ticks-default-to-frames"),
        pytest.param('ttp:frameRate="25" ttp:subFrameRate="2"', "100t", "150t", (2000, 3000), id="ticks-subframes"),
        pytest.param("", "3t", "4.5t", (3000, 4500), id="ticks-default-one-per-second"),
        pytest.param('ttp:frameRate="24"', "00:00:01:23", "00:00:03:00", (1958, 3000), id="clock-frames"),
        pytest.param('ttp:frameRate="25"', "50f", "75f", (2000, 3000), id="frames"),
        pytest.param(
            'ttp:frameRate="30" ttp:frameRateMultiplier="1000 1001"', "00:00:01:29", "60f", (1968, 2002), id="ntsc"
        ),
        pytest.param(
            'ttp:frameRate="24" ttp:subFrameRate="2"', "00:00:01:12.1", "00:00:02:00.1", (1521, 2021), id="sub-frames"
        ),
        pytest.param("", "00:00:01.12345", "00:00:02.5", (1123, 2500), id="long-fraction"),
        pytest.param("", "00:00:01:15", "2.5s", (1500, 2500), id="frames-default-30"),
    ],
)
def test_ttml_time_expressions_follow_the_timing_parameters(params, begin, end, times):
    data = ttml_with(params, f'<p begin="{begin}" end="{end}">At {begin}: 50f and 3t</p>')

    (caption,) = Subtitle.parse(data, Codec.TimedTextMarkupLang).get_captions("en")

    assert (caption.start / 1000, caption.end / 1000, caption.get_text()) == (*times, f"At {begin}: 50f and 3t")


def test_ttml_times_add_the_begin_of_each_parent():
    data = (
        b'<tt xmlns="http://www.w3.org/ns/ttml" xml:lang="en"><body begin="10s"><div begin="5s">'
        b'<p begin="1s" end="2s">One</p><p begin="3s" dur="1s">Two</p><p begin="00:00:04" end="5s"><span begin="9s">'
        b"Three</span></p></div></body></tt>"
    )

    captions = Subtitle.parse(data, Codec.TimedTextMarkupLang).get_captions("en")

    assert cue_times(captions) == [
        (16000, 17000, "One"),
        (18000, 19000, "Two"),
        (19000, 20000, "Three"),
    ]


@pytest.mark.parametrize(
    "params, markup",
    [
        pytest.param('ttp:tickRate="1000"', '<p begin="1s" end="2s">a<br>b</p>', id="unclosed-br"),
        pytest.param(
            'ttp:tickRate="1000"', '<!-- <div begin="100s"> --><p begin="1s" end="2s">a</p>', id="tag-in-comment"
        ),
        pytest.param('xmlns:p="http://www.w3.org/ns/ttml#parameter" p:tickRate="1000"', "", id="other-prefix"),
    ],
)
def test_ttml_markup_outside_the_timing_moves_no_cue(params, markup):
    data = ttml_with(params, markup, '<p begin="3000t" end="4000t">Later</p>')

    captions = Subtitle.parse(data, Codec.TimedTextMarkupLang).get_captions("en")

    assert (captions[-1].start / 1000, captions[-1].end / 1000, captions[-1].get_text()) == (3000, 4000, "Later")


def test_fttml_with_tick_times_downloads_and_converts_to_srt(tmp_path, monkeypatch):
    frag = ttml_with('ttp:tickRate="10000000"', '<p begin="15000000t" end="25000000t">Ticked</p>').decode()
    sub = dash_subtitle(
        tmp_path, monkeypatch, Codec.fTTML, build_stpp_mp4(frag), '<SegmentTemplate timescale="1000" duration="6000"/>'
    )

    sub.download(None, None)  # type: ignore[arg-type]
    out = sub.convert(Codec.SubRip, forced=True)

    assert out.read_text("utf8").strip() == "1\n00:00:01,500 --> 00:00:02,500\nTicked"


STYLED_TTML = (
    '<tt xmlns="http://www.w3.org/ns/ttml" xmlns:tts="http://www.w3.org/ns/ttml#styling" '
    'xmlns:ttp="http://www.w3.org/ns/ttml#parameter" xml:lang="en" ttp:tickRate="10000000">'
    '<head><layout><region xml:id="top" tts:origin="10% 5%" tts:extent="80% 15%"/>'
    '<region xml:id="bottom" tts:origin="10% 80%" tts:extent="80% 15%"/></layout></head><body><div>'
    '<p begin="10000000t" end="20000000t" region="top">Top line</p>'
    '<p begin="30000000t" end="40000000t" region="bottom"><span tts:fontStyle="italic">Italic line</span></p>'
    "</div></body></tt>"
)

POSITIONED_VTT = """WEBVTT

00:00:01.000 --> 00:00:02.000 line:0
Top zero

00:00:03.000 --> 00:00:04.000 line:10%
Top ten

00:00:05.000 --> 00:00:06.000
<i>Bottom</i> <b>bo</b> <u>un</u> <ruby>漢<rt>かん</rt></ruby>字
"""


def dialogues(path) -> list[str]:
    return re.findall(r"(?m)^Dialogue: (.*)$", path.read_text("utf8"))


def test_ttml_to_webvtt_keeps_italics_and_the_top_region(tmp_path, monkeypatch):
    clock_ttml = STYLED_TTML.replace('ttp:tickRate="10000000"', "").replace("0000000t", "s")
    sub = make_sub(tmp_path, "x.ttml", clock_ttml, Codec.TimedTextMarkupLang)

    out = sub.convert(Codec.WebVTT, forced=True).read_text("utf8")

    assert re.findall(r"--> \S+ (.*)\n(.*)", out) == [
        ("align:start position:10% line:5% size:80%", "Top line"),
        ("align:start size:80%", "<i>Italic line</i>"),
    ]


@pytest.mark.parametrize("target", [Codec.SubStationAlphav4, Codec.SubStationAlpha])
def test_ttml_to_substation_keeps_italics_the_top_region_and_tick_times(tmp_path, monkeypatch, target):
    sub = make_sub(tmp_path, "x.ttml", STYLED_TTML, Codec.TimedTextMarkupLang)

    out = sub.convert(target, forced=True)

    assert [
        d.split(",", 1)[1].replace(",*Default,NTP,0000,0000,0000,", ",Default,,0,0,0,") for d in dialogues(out)
    ] == [
        "0:00:01.00,0:00:02.00,Default,,0,0,0,,{\\an8}Top line",
        "0:00:03.00,0:00:04.00,Default,,0,0,0,,{\\i1}Italic line{\\i0}",
    ]
    assert sorted(p.name for p in tmp_path.iterdir()) == [f"x.{target.value.lower()}"]


def test_webvtt_to_ass_keeps_top_cues_italics_and_ruby_reading(tmp_path, monkeypatch):
    sub = make_sub(tmp_path, "x.vtt", POSITIONED_VTT, Codec.WebVTT)

    out = sub.convert(Codec.SubStationAlphav4, forced=True)

    assert dialogues(out) == [
        "0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{\\an8}Top zero",
        "0,0:00:03.00,0:00:04.00,Default,,0,0,0,,{\\an8}Top ten",
        "0,0:00:05.00,0:00:06.00,Default,,0,0,0,,{\\i1}Bottom{\\i0} {\\b1}bo{\\b0} {\\u1}un{\\u0} 漢(かん)字",
    ]


def test_subtitleedit_webvtt_to_ass_puts_every_cue_on_layer_0(tmp_path, monkeypatch):
    """SubtitleEdit gives each WebVTT cue its own layer, so overlapping cues draw over each other."""
    monkeypatch.setattr(binaries, "SubtitleEdit", "/usr/bin/seconv")

    def fake_seconv(name, args, *_, **__):
        (tmp_path / "x.ass").write_text(
            "\ufeff[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\an8}One\n"
            "Dialogue: 1,0:00:02.00,0:00:04.00,Default,,0,0,0,,Two\n"
            "Dialogue: 12,0:00:05.00,0:00:06.00,Default,,0,0,0,,Dialogue: 3,\n",
            encoding="utf8",
        )

    monkeypatch.setattr(sc, "run_tool", fake_seconv)
    sub = make_sub(tmp_path, "x.vtt", POSITIONED_VTT, Codec.WebVTT)

    out = sub.convert(Codec.SubStationAlphav4, forced=True)

    assert dialogues(out) == [
        "0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\an8}One",
        "0,0:00:02.00,0:00:04.00,Default,,0,0,0,,Two",
        "0,0:00:05.00,0:00:06.00,Default,,0,0,0,,Dialogue: 3,",
    ]
    assert out.read_text("utf8").startswith("\ufeff[Events]")


@pytest.mark.skipif(not INSTALLED_SUBTITLEEDIT, reason="SubtitleEdit is not installed")
def test_installed_subtitleedit_webvtt_to_ass_puts_every_cue_on_layer_0(tmp_path, monkeypatch):
    monkeypatch.setattr(binaries, "SubtitleEdit", INSTALLED_SUBTITLEEDIT)
    sub = make_sub(tmp_path, "x.vtt", POSITIONED_VTT, Codec.WebVTT)

    out = sub.convert(Codec.SubStationAlphav4, forced=True)

    assert [d.split(",")[0] for d in dialogues(out)] == ["0", "0", "0"]


def test_ttml_parse_keeps_the_cues_of_every_div():
    data = (
        b'<tt xmlns="http://www.w3.org/ns/ttml" xml:lang="en"><body>'
        b'<div><p begin="00:00:01.000" end="00:00:02.000">One</p></div>'
        b'<div begin="10s"><p begin="00:00:01.000" end="00:00:02.000">Two</p>'
        b'<div xml:lang="fr"><p begin="00:00:03.000" end="00:00:04.000">Trois</p>'
        b'<div><p begin="00:00:05.000" end="00:00:06.000">Quatre</p></div></div></div>'
        b"</body></tt>"
    )

    caption_set = Subtitle.parse(data, Codec.TimedTextMarkupLang)

    assert cue_times(caption_set.get_captions("en")) == [(1000, 2000, "One"), (11000, 12000, "Two")]
    assert cue_times(caption_set.get_captions("fr")) == [(13000, 14000, "Trois"), (15000, 16000, "Quatre")]


def test_ttml_cue_at_the_bottom_of_a_tall_bottom_aligned_region_stays_at_the_bottom(tmp_path, monkeypatch):
    ttml = STYLED_TTML.replace(
        'tts:origin="10% 80%" tts:extent="80% 15%"',
        'tts:origin="10% 10%" tts:extent="80% 80%" tts:displayAlign="after"',
    )
    sub = make_sub(tmp_path, "x.ttml", ttml, Codec.TimedTextMarkupLang)

    out = sub.convert(Codec.SubStationAlphav4, forced=True)

    assert [d.rsplit(",", 1)[1] for d in dialogues(out)] == ["{\\an8}Top line", "{\\i1}Italic line{\\i0}"]


def test_ttml_to_srt_keeps_italics_and_the_top_region(tmp_path, monkeypatch):
    sub = make_sub(tmp_path, "x.ttml", STYLED_TTML, Codec.TimedTextMarkupLang)

    out = sub.convert(Codec.SubRip, forced=True).read_text("utf8")

    assert re.findall(r"--> .*\n(.*)", out) == ["{\\an8}Top line", "<i>Italic line</i>"]


def test_webvtt_to_ass_keeps_angle_brackets_and_a_top_and_a_bottom_cue_of_one_time(tmp_path, monkeypatch):
    vtt = (
        "WEBVTT\n\n00:00:01.000 --> 00:00:02.000 line:0\nSign\n\n"
        "00:00:01.000 --> 00:00:02.000\nDialogue\n\n00:00:03.000 --> 00:00:04.000\na &lt; b and c &gt; d\n"
    )
    sub = make_sub(tmp_path, "x.vtt", vtt, Codec.WebVTT)

    out = sub.convert(Codec.SubStationAlphav4, forced=True)

    assert sorted(d.rsplit(",", 1)[1] for d in dialogues(out)) == ["Dialogue", "a < b and c > d", "{\\an8}Sign"]


def test_ttml_cues_of_parallel_divs_come_out_in_time_order():
    data = (
        b'<tt xmlns="http://www.w3.org/ns/ttml" xml:lang="en"><body>'
        b'<div><p begin="1s" end="2s">One</p><p begin="5s" end="6s">Three</p></div>'
        b'<div><p begin="3s" end="4s">Two</p></div>'
        b"</body></tt>"
    )

    captions = Subtitle.parse(data, Codec.TimedTextMarkupLang).get_captions("en")

    assert [c.get_text() for c in captions] == ["One", "Two", "Three"]
