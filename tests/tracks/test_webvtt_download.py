"""Tests for the clean-up of plain WebVTT: the cue merge, ``Subtitle.download`` and ``Subtitle.parse``."""

from __future__ import annotations

import pytest
from lxml import etree

from tests.tracks.test_subtitle_convert import cue_times, downloaded_subtitle
from unshackle.core.config import config
from unshackle.core.tracks.subtitle import Subtitle
from unshackle.core.tracks.track import Track


def vtt(*cues: tuple[str, str]) -> str:
    return "WEBVTT\n\n" + "\n".join(f"{timing}\n{text}\n" for timing, text in cues)


@pytest.mark.parametrize(
    "cues, merged",
    [
        pytest.param(
            [("00:00:01.000 --> 00:00:02.000 line:90%", "a\nb"), ("00:00:01.050 --> 00:00:02.000 line:80%", "high")],
            ("00:00:01.000 --> 00:00:02.000", "high\na\nb"),
            id="50ms",
        ),
        pytest.param(
            [
                ("00:00:01.020 --> 00:00:02.000 line:90%", "low"),
                ("00:00:01.050 --> 00:00:02.000 line:9.5%", "high"),
                ("00:00:00.999 --> 00:00:02.000 line:80%", "middle"),
            ],
            ("00:00:00.999 --> 00:00:02.000", "high\nmiddle\nlow"),
            id="three-cues",
        ),
        pytest.param(
            [("00:59:59.980 --> 01:00:02.000", "low"), ("01:00:00.020 --> 01:00:02.000 line:80%", "high")],
            ("00:59:59.980 --> 01:00:02.000", "high\nlow"),
            id="no-line-position-is-the-bottom",
        ),
        pytest.param(
            [("00:59.980 --> 01:02.000 line:90%", "low"), ("01:00.020 --> 01:02.000 line:80%", "high")],
            ("00:59.980 --> 01:02.000", "high\nlow"),
            id="no-hours",
        ),
        pytest.param(
            [("00:00:01,980 --> 00:00:03,000 line:90%", "low"), ("00:00:02,020 --> 00:00:03,000 line:80%", "high")],
            ("00:00:01,980 --> 00:00:03,000", "high\nlow"),
            id="decimal-comma",
        ),
    ],
)
def test_cues_of_one_subtitle_merge_in_screen_order(cues, merged):
    assert Subtitle.merge_overlapping_webvtt_cues(vtt(*cues)) == vtt(merged)


def test_a_merge_leaves_the_other_cues_and_their_settings():
    apart = [
        ("00:00:05.000 --> 00:00:06.000 align:start", "a"),
        ("00:00:05.051 --> 00:00:06.000 line:10%", "b"),
        ("00:00:05.051 --> 00:00:06.500 line:20%", "c"),
    ]
    pair = [("00:00:01.000 --> 00:00:02.000 line:90%", "low"), ("00:00:01.001 --> 00:00:02.000 line:80%", "high")]

    assert Subtitle.merge_overlapping_webvtt_cues(vtt(*pair, *apart)) == vtt(
        ("00:00:01.000 --> 00:00:02.000", "high\nlow"), *apart
    )


@pytest.mark.parametrize(
    "second",
    [
        pytest.param("00:00:03.051 --> 00:00:04.000", id="51ms-later"),
        pytest.param("00:00:01.000 --> 00:00:04.000", id="much-earlier"),
        pytest.param("00:00:03.000 --> 00:00:04.001", id="other-end"),
    ],
)
def test_a_text_with_no_overlap_comes_back_unchanged(second):
    text = f"WEBVTT\n\n1\n00:00:03.000 --> 00:00:04.000 line:90%\na\n\nNOTE b\n\n2\n{second} line:80%\nc\n"
    assert Subtitle.merge_overlapping_webvtt_cues(text) == text


def downloaded_text(
    tmp_path, monkeypatch, text: str, subtitle_config: dict, descriptor=Track.Descriptor.URL, data: dict | None = None
) -> str:
    """The file that Subtitle.download leaves when the track download wrote text."""
    monkeypatch.setattr(config, "subtitle", subtitle_config)
    sub = downloaded_subtitle(
        tmp_path, monkeypatch, Subtitle.Codec.WebVTT, text.encode("utf8"), descriptor, track_data=data
    )
    sub.download(None, None)
    return sub.path.read_text("utf8")


@pytest.mark.parametrize(
    "subtitle_config, cues",
    [
        pytest.param(
            {},
            [
                ("00:00:00.000 --> 00:00:02.000", "<i>high</i>\nlow"),
                ("00:00:03.000 --> 00:00:04.000", "&nbsp;"),
                ("00:00:05.000 --> 00:00:06.000 align:start", "last"),
            ],
            id="formatting-kept-by-default",
        ),
        pytest.param(
            {"preserve_formatting": False},
            [("00:00.000 --> 00:02.000", "high\nlow"), ("00:05.000 --> 00:06.000", "last")],
            id="formatting-dropped",
        ),
    ],
)
def test_download_cleans_a_webvtt_track(tmp_path, monkeypatch, subtitle_config, cues):
    """A negative start does not stop the merge, and no cue identifier is left."""
    text = (
        "WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:900000,LOCAL:00:00:00.000\n\n"
        "Q0\n-00:00:00.020 --> 00:00:02.000 line:90%\n<c.x>low</c>\n\n"
        "Q1\n00:00:00.030 --> 00:00:02.000 line:80%\n<i.y>high</i>\n\n"
        "Q2\n00:00:03.000 --> 00:00:04.000\n&nbsp;\n\n"
        "Q3\n00:00:05.000 --> 00:00:06.000 align:start\nlast\n"
    )
    assert downloaded_text(tmp_path, monkeypatch, text, subtitle_config) == vtt(*cues)


@pytest.mark.parametrize(
    "timing, kept",
    [
        pytest.param(" 00:05.000 --> 00:06.000 line:10%", ["00:05.000 --> 00:06.000 line:10%"], id="leading-space"),
        pytest.param("\ufeff\u200e\t00:05.000 --> 00:06.000", ["00:05.000 --> 00:06.000"], id="leading-marks-and-tab"),
        pytest.param("-00:01.000 --> 00:06.000", ["00:00:00.000 --> 00:06.000"], id="negative-without-hours"),
        pytest.param("00:00:-1.000 --> 00:06.000", ["00:00:00.000 --> 00:06.000"], id="negative-seconds"),
        pytest.param("00:05.000 --> x", [], id="no-readable-end"),
    ],
)
def test_download_keeps_each_readable_cue_next_to_a_merged_pair(tmp_path, monkeypatch, timing, kept):
    pair = [("00:01.000 --> 00:02.000 line:80%", "a"), ("00:01.001 --> 00:02.000 line:90%", "b")]
    text = "lap 5-10:30.5, 5-00:10:30.5"
    written = downloaded_text(tmp_path, monkeypatch, vtt(*pair, (timing, text)), {})
    assert written == vtt(("00:01.000 --> 00:02.000", "a\nb"), *((line, text) for line in kept))


def test_a_merge_keeps_the_text_after_a_line_of_white_space():
    pair = vtt(("00:01.000 --> 00:02.000", "a"), ("00:01.001 --> 00:02.000", "b"))
    text = pair + "\n00:05.000 --> 00:06.000\n \nc\n \nd\n \n4\n00:07.000 --> 00:08.000\ne\n"
    assert Subtitle.merge_overlapping_webvtt_cues(text) == vtt(
        ("00:01.000 --> 00:02.000", "a\nb"),
        ("00:05.000 --> 00:06.000", " \nc\n \nd"),
        ("00:07.000 --> 00:08.000", "e"),
    )


def test_download_repairs_a_negative_time_of_a_segmented_track(tmp_path, monkeypatch):
    text = vtt(("-00:01.000 --> 00:00:01.000", "a")) + "\n" + vtt(("00:00:02.000 --> 00:00:03.000", "b"))
    data = {"hls": {"segment_durations": [2, 2]}}
    written = downloaded_text(tmp_path, monkeypatch, text, {}, Track.Descriptor.HLS, data)
    assert written == vtt(("00:00:00.000 --> 00:00:01.000", "a"), ("00:00:02.000 --> 00:00:03.000", "b"))


@pytest.mark.parametrize(
    "descriptor, data, offset",
    [
        pytest.param(Track.Descriptor.HLS, {"hls": {"segment_durations": [2, 2]}}, 0, id="hls"),
        pytest.param(
            Track.Descriptor.DASH,
            {
                "dash": {
                    "adaptation_set": etree.fromstring(
                        '<AdaptationSet><SegmentTemplate presentationTimeOffset="10" duration="2"/></AdaptationSet>'
                    ),
                    "representation": etree.fromstring("<Representation/>"),
                    "segment_durations": [2, 2],
                    "timescale": 1,
                }
            },
            10,
            id="dash-with-an-offset",
        ),
    ],
)
def test_download_joins_a_cue_that_two_segments_carry(tmp_path, monkeypatch, descriptor, data, offset):
    start, cut, end = (f"00:00:{offset + second:02}.000" for second in (1, 2, 3))
    text = vtt((f"{start} --> {cut}", "a")) + "\n" + vtt((f"{cut} --> {end}", "a"))
    written = downloaded_text(tmp_path, monkeypatch, text, {}, descriptor, data)
    assert written == vtt(("00:00:01.000 --> 00:00:03.000", "a"))


@pytest.mark.parametrize(
    "text, written",
    [
        pytest.param(
            "WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:0,LOCAL:00:00:00.000\n\nNOTE empty\n",
            "WEBVTT\n\nNOTE empty\n",
            id="no-cues",
        ),
        pytest.param(
            "WEBVTT - title\n\n00:01.000 --> 00:02.000 line:10%\na\n\n00:03.000 --> broken\nb\n",
            vtt(("00:00:01.000 --> 00:00:02.000", "a"), ("00:03.000 --> broken", "b")),
            id="syntax-error",
        ),
        pytest.param(
            " WEBVTT\n\n00:01.000 --> 00:02.000\na\n\n00:03.000 --> broken\nb\n",
            vtt(("00:00:01.000 --> 00:00:02.000", "a"), ("00:03.000 --> broken", "b")),
            id="syntax-error-and-an-indented-header",
        ),
    ],
)
def test_download_keeps_a_text_that_pycaption_cannot_read(tmp_path, monkeypatch, text, written):
    assert downloaded_text(tmp_path, monkeypatch, text, {"preserve_formatting": False}) == written


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("00:00:00.000 --> 00:00:02.000\na\n", id="no-header"),
        pytest.param("WEBVTT\n\n-00:00:01.000 --> 00:00:02.000\na\n", id="negative-start"),
        pytest.param("WEBVTT\n\n00:00.000 --> 00:02.000\na\n", id="no-hours"),
    ],
)
def test_sanitize_webvtt_repairs_the_header_and_the_times(text):
    assert Subtitle.sanitize_webvtt(text) == vtt(("00:00:00.000 --> 00:00:02.000", "a"))


def parsed(text: str) -> list[tuple[float, float, str]]:
    return cue_times(Subtitle.parse(text.encode("utf8"), Subtitle.Codec.WebVTT).get_captions("en-US"))


@pytest.mark.parametrize(
    "timing",
    [
        pytest.param("00:03.000 -->", id="no-end"),
        pytest.param("00:03.000 --> 0", id="zero-end"),
    ],
)
def test_parse_drops_a_cue_with_a_broken_timing_line(timing):
    text = f"WEBVTT\n\n00:01.000 --> 00:02.000\na\n{timing}\nlost\n\n00:06.000 --> 00:07.000\nb\n"
    assert parsed(text) == [(1000, 2000, "a"), (6000, 7000, "b")]


@pytest.mark.parametrize(
    "joint",
    [
        pytest.param("\nWEBVTT\n\n", id="own-line"),
        pytest.param("\n WEBVTT - title\n\n", id="indented-with-a-title"),
        pytest.param("WEBVTT\n\n", id="no-final-newline"),
        pytest.param("\nWEBVTTWEBVTT\n\n", id="after-a-segment-with-only-a-header"),
        pytest.param("\n\ufeffWEBVTT\ufeffWEBVTT\n\n", id="byte-order-marks"),
    ],
)
def test_parse_keeps_a_segment_header_out_of_the_cue_before_it(joint):
    text = f"WEBVTT\n\n00:01.000 --> 00:02.000\na{joint}00:03.000 --> 00:04.000\nb\n"
    assert parsed(text) == [(1000, 2000, "a"), (3000, 4000, "b")]


@pytest.mark.parametrize("text", ["the WEBVTT format", "this is WEBVTT", "(WEBVTT)"])
def test_parse_keeps_the_word_webvtt_in_cue_text(text):
    assert parsed(vtt(("00:01.000 --> 00:02.000", text))) == [(1000, 2000, text)]
