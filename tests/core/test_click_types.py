"""Tests for SubtitleCodecChoice, notably the ``original`` keep-source sentinel that
services set via the ``sub_format`` override (must not be rejected as an invalid codec)."""

from __future__ import annotations

import click
import pytest

from unshackle.core.titles.title import wanted_selects
from unshackle.core.tracks.subtitle import Subtitle
from unshackle.core.tracks.video import Video
from unshackle.core.utils.click_types import (
    QUALITY_LIST,
    SAMPLE_RANGE,
    SLOW_DELAY_RANGE,
    VIDEO_CODEC_LIST,
    LanguageRange,
    SeasonRange,
    SubtitleCodecChoice,
)

choice = SubtitleCodecChoice(Subtitle.Codec)


@pytest.mark.parametrize("value", ["original", "ORIGINAL", "Original"])
def test_original_is_kept_as_sentinel(value):
    assert choice.convert(value) == "original"


@pytest.mark.parametrize(
    "value,expected",
    [
        ("srt", Subtitle.Codec.SubRip),
        ("ass", Subtitle.Codec.SubStationAlphav4),
        ("vtt", Subtitle.Codec.WebVTT),
        ("WVTT", Subtitle.Codec.fVTT),
    ],
)
def test_codecs_still_map(value, expected):
    assert choice.convert(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        (1080, [1080]),
        ([720, 1080], [1080, 720]),
        ("1080p", [1080]),
        ("720,1080", [1080, 720]),
    ],
)
def test_quality_list_accepts_yaml_native_values(value, expected):
    assert QUALITY_LIST.convert(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        (True, (60, 120)),
        (False, None),
        ("20-40", (20, 40)),
        ("5-3600", (5, 3600)),
        ((25, 30), (25, 30)),
    ],
)
def test_slow_delay_range_accepts(value, expected):
    assert SLOW_DELAY_RANGE.convert(value, None, None) == expected


@pytest.mark.parametrize("value", ["5-3601", [3601, 3601]])
def test_slow_refuses_a_delay_over_an_hour(value: str | list[int]) -> None:
    with pytest.raises(click.BadParameter, match=r"^Maximum delay must be at most 3600 seconds, got 3601$"):
        SLOW_DELAY_RANGE.convert(value, None, None)


def test_a_sample_window_takes_18_digits() -> None:
    assert SAMPLE_RANGE.convert(f"5-{'9' * 18}", None, None) == (5, int("9" * 18))


@pytest.mark.parametrize("range_type", [SLOW_DELAY_RANGE, SAMPLE_RANGE], ids=["slow", "sample"])
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(f"5-{'9' * 19}", id="19-digits"),
        pytest.param(f"{'9' * 5000}-5", id="5000-digits"),
        pytest.param("20-40\n", id="newline"),
    ],
)
def test_a_range_refuses_a_long_number_or_a_newline(range_type: click.ParamType, value: str) -> None:
    with pytest.raises(click.BadParameter, match="is not a valid"):
        range_type.convert(value, None, None)


def parse(*tokens: str) -> list[str]:
    return SeasonRange().parse_tokens(*tokens)


@pytest.mark.parametrize(
    "tokens,keys",
    [
        (("S69",), ["69x0+"]),
        (("S28E893-S30",), ["28x893+", "29x0+", "30x0+"]),
        (("S28E893-S30E2",), ["28x893+", "29x0+", "30x0", "30x1", "30x2"]),
        (("S28E1000-S28E1002",), ["28x1000", "28x1001", "28x1002"]),
    ],
)
def test_a_season_with_no_upper_episode_gives_an_open_key(tokens, keys):
    assert sorted(parse(*tokens)) == sorted(keys)


def test_multi_token_range_is_unchanged():
    assert sorted(parse("S02E01", "S02E03-S02E05")) == ["2x1", "2x3", "2x4", "2x5"]


@pytest.mark.parametrize(
    "tokens,keys",
    [
        (("S01-S02", "-S02E01"), ["1x0+", "2x0+", "!2x1"]),
        (("S03", "-S03E05-S03"), ["3x0+", "!3x5+"]),
        (("S01", "-S01E01.2"), ["1x0+", "!1x1.2"]),
        (("S01", "S01", "1x0+"), ["1x0+"]),
    ],
)
def test_an_exclusion_becomes_a_negative_key(tokens, keys):
    assert parse(*tokens) == keys


def test_part_range_within_one_episode():
    assert sorted(parse("S01E01.1-S01E01.3")) == ["1x1.1", "1x1.2", "1x1.3"]


@pytest.mark.parametrize(
    "tokens,season,number,extra,selected",
    [
        (("S01E01.1-S01E01.3", "S01E02", "-S01E01"), 1, 1, ("1x1.2",), False),
        (("S01E01.1-S01E01.3", "S01E02", "-S01E01"), 1, 2, (), True),
        (("S01", "S01E01", "-S01E01"), 1, 1, (), False),
        (("S03E02-S03", "-S03"), 3, 4, (), False),
        (("S01E01-S01E03", "-S01E02-S01"), 1, 1, (), True),
        (("S01E01-S01E03", "-S01E02-S01"), 1, 2, (), False),
        (("2026-08-01:2026-08-03", "-2026-08-02"), 9, 9, ("2026-08-02",), False),
        (("2026-08-01:2026-08-03", "-2026-08-02"), 9, 9, ("2026-08-03",), True),
    ],
)
def test_a_negative_key_wins(tokens, season, number, extra, selected):
    assert wanted_selects(parse(*tokens), season, number, *extra) is selected


@pytest.mark.parametrize(
    "token",
    [
        "S01E01.0",  # parts count from 1
        "S01E01.1-S01E02.2",  # a part range cannot cross episodes
        "S01-S01E01.2",  # a part on only one side
        "S01E01.3-S01E01.1",  # reversed part range
        "S01E01.200",  # above MAX_PART
    ],
)
def test_bad_part_tokens_fail(token):
    with pytest.raises(click.UsageError):
        parse(token)


def test_date_range_crosses_a_month():
    assert sorted(parse("2026-01-30:2026-02-02")) == ["2026-01-30", "2026-01-31", "2026-02-01", "2026-02-02"]


def test_dates_mix_with_season_episode_tokens():
    assert sorted(parse("S01E01", "2026-08-11")) == ["1x1", "2026-08-11"]


@pytest.mark.parametrize(
    "tokens",
    [
        "S01,-S01E05",
        "S28E893-S30E2,-S29E04.2",
        "S01,2026-08-11",
        "2026-08-01:2026-08-03,-2026-08-02",
        "S1E1-S1E10000",
        f"S{'9' * 18}E{'9' * 18}",
    ],
)
def test_parsed_keys_pass_through_convert(tokens):
    keys = SeasonRange().convert(tokens)
    assert sorted(SeasonRange().convert(keys)) == sorted(keys)


@pytest.mark.parametrize("token", ["!1x1\n", "2026-08-01\n", "S01\n", "S01\n-S02", "!1x1\u0660"])
def test_a_token_with_a_newline_or_a_key_with_a_foreign_digit_is_refused(token):
    with pytest.raises(click.BadParameter, match="^Invalid token"):
        SeasonRange().convert(["S01", token])


def test_spaces_around_list_items_are_dropped():
    assert SeasonRange().convert(" S01E01 ,\t-S01E02 ; S03 ") == ["1x1", "!1x2", "3x0+"]
    assert SeasonRange().convert("S01, -S01E01\n") == ["1x0+", "!1x1"]
    assert LanguageRange().convert(" en , -es;fr ") == ["en", "-es", "fr"]


@pytest.mark.parametrize(
    "tokens",
    [
        ["S1E1-S1E10000"],
        ["S1-S10000"],
        ["S1-S3E9997"],
        ["S1E1-S1E5000", "-S1E1-S1E5000"],
        ["S1E1-S1E9998", "2026-08-01", "S1E1.1"],
    ],
)
def test_a_call_at_the_entry_cap_parses(tokens):
    assert len(parse(*tokens)) == SeasonRange.MAX_ENTRIES


@pytest.mark.parametrize(
    "tokens",
    [
        ["S1E1-S1E20000"],
        ["S1-S20000"],
        ["-S1E1-S1E20000"],
        ["S1-S3E9998"],
        ["S1E1-S1E6000", "S2E1-S2E6000"],
        ["S1E1-S1E10000", "S2"],
        ["S1E1-S1E10000", "S2E1.1-S2E1.2"],
        ["S1E1-S1E10000", "2026-08-01"],
        ["S1E1-S1E10000", "2x1"],
    ],
)
def test_a_call_over_the_entry_cap_fails(tokens):
    with pytest.raises(click.BadParameter, match=r"^Invalid range, [^\n]*more than 10000 entries$"):
        parse(*tokens)


@pytest.mark.parametrize("token", ["S{}", "S1E{}", "S1E1.{}", "{}", "{}x1", "!1x{}"])
def test_a_number_too_long_for_int_is_a_bad_parameter(token):
    with pytest.raises(click.BadParameter):
        parse(token.format("9" * 5000))


def test_comma_separated_dates_convert():
    assert sorted(SeasonRange().convert("2026-08-11, 2026-08-12")) == ["2026-08-11", "2026-08-12"]


@pytest.mark.parametrize(
    "token",
    [
        "2026-13-01",  # not a real month
        "2026-02-30",  # not a real day
        "2026-08-03:2026-08-01",  # reversed range
        "2020-01-01:2026-01-01",  # over MAX_DATE_SPAN
    ],
)
def test_bad_date_tokens_fail(token):
    with pytest.raises(click.UsageError):
        parse(token)


@pytest.mark.parametrize("value", ["avc,,hevc", ["avc", "", "hevc"], " avc , hevc "])
def test_empty_video_codec_tokens_are_skipped(value):
    """A None in the list reaches track filtering and crashes it, so blanks must drop out."""
    assert VIDEO_CODEC_LIST.convert(value) == [Video.Codec.AVC, Video.Codec.HEVC]
