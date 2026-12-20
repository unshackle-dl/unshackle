"""Tests for multi-part episodes: Episode.part, its naming, sorting and -w matching."""

from __future__ import annotations

import random
import re
from datetime import date

import pytest

from unshackle.core.config import config
from unshackle.core.titles.episode import Episode, Series
from unshackle.core.titles.title import WantedKeys
from unshackle.core.utils.click_types import SeasonRange


class DummyService:
    pass


class StubMediaInfo:
    """Minimal MediaInfo stand-in: the template context only reads track lists."""

    video_tracks: list = []
    audio_tracks: list = []


def make_episode(**overrides) -> Episode:
    kwargs = dict(
        id_="ep-0001",
        service=DummyService,
        title="The Show",
        season=1,
        number=1,
        name="The Reckoning",
    )
    kwargs.update(overrides)
    return Episode(**kwargs)


@pytest.fixture
def reset_template():
    saved = (config.output_template, config.folder_templates, config.folder_template, config.tag)
    config.output_template = {"series": "{title}.{season_episode}.{quality?}.{source}-{tag}"}
    config.folder_templates = {}
    config.folder_template = ""
    config.tag = "GROUP"
    yield config
    config.output_template, config.folder_templates, config.folder_template, config.tag = saved


def test_digit_string_part_coerces():
    assert make_episode(part="2").part == 2


@pytest.mark.parametrize("bad", [0, -1])
def test_non_positive_part_rejected(bad):
    with pytest.raises(ValueError):
        make_episode(part=bad)


def test_non_int_part_rejected():
    with pytest.raises(TypeError):
        make_episode(part="x")


def test_str_tells_dated_parts_apart():
    # dated content renders the air date instead of SxxExx, so without the suffix both
    # parts print the same string while their filenames differ
    assert str(make_episode(part=2, air_date="2024-05-06")) == "The Show 2024.05.06.2 The Reckoning"
    assert str(make_episode(air_date="2024-05-06")) == "The Show 2024.05.06 The Reckoning"


def test_series_sorts_parts_within_their_episode():
    series = Series(
        [
            make_episode(number=2),
            make_episode(number=1, part=2),
            make_episode(number=1),
            make_episode(number=1, part=1),
        ]
    )
    assert [(e.number, e.part) for e in series] == [(1, None), (1, 1), (1, 2), (2, None)]


def test_filename_is_unchanged_without_a_part(reset_template):
    assert make_episode().get_filename(StubMediaInfo()) == "The.Show.S01E01.DummyService-GROUP"


def test_dotted_template_folds_the_part_after_the_episode(reset_template):
    name = make_episode(part=2).get_filename(StubMediaInfo())
    assert name == "The.Show.S01E01.Part.2.DummyService-GROUP"
    assert name.endswith("-GROUP")  # group tag stays last


def test_spaced_template_uses_spaces(reset_template):
    reset_template.output_template = {"series": "{title} {season_episode} {quality?} {source}-{tag}"}
    assert make_episode(part=2).get_filename(StubMediaInfo()) == "The Show S01E01 Part 2 DummyService-GROUP"


def test_template_context_leaves_the_season_token_alone(reset_template):
    ctx = make_episode(part=2).build_template_context(StubMediaInfo())
    assert ctx["season"] == "S01"
    assert ctx["episode"] == "E01.Part.2"
    assert ctx["season_episode"] == "S01E01.Part.2"
    assert ctx["part"] == 2


def test_parts_share_one_season_folder(reset_template):
    # {season_episode} in a folder template would otherwise carry the part into the path
    reset_template.folder_template = "{title}/{season_episode}"
    folders = {make_episode(part=p).get_filename(StubMediaInfo(), folder=True) for p in (1, 2)}
    assert folders == {"The.Show/S01E01"}


# the worked key scheme from the design: (token, part-less E1 selected, E1 part 2 selected)
MATCH_TABLE = [
    (("S01",), True, True),
    (("S01E01",), True, True),
    (("S01E01.2",), False, True),
    (("S01E01.1-S01E01.3",), False, True),
    (("S01", "-S01E01.2"), True, False),
    (("S01", "-S01E01"), False, False),
    (("S01E02",), False, False),
]


@pytest.mark.parametrize("tokens,wants_plain,wants_part2", MATCH_TABLE)
def test_matches_wanted_table(tokens, wants_plain, wants_part2):
    wanted = SeasonRange().parse_tokens(*tokens)
    assert make_episode().matches_wanted(wanted) is wants_plain
    assert make_episode(part=2).matches_wanted(wanted) is wants_part2


OPEN_RANGE_TABLE = [
    ("S28E1000-S69", 28, 1000, None, True),
    ("S28E1000-S69", 28, 1500, None, True),
    ("S28E1000-S69", 28, 999, None, False),
    ("S28E893-S69", 28, 1100, None, True),
    ("S28E893-S69", 69, 5000, None, True),
    ("S28E893-S69", 70, 1, None, False),
    ("S28E893-S30E5", 29, 2000, None, True),
    ("S28E893-S30E5", 30, 5, None, True),
    ("S28E893-S30E5", 30, 6, None, False),
    ("S01", 1, 1500, 2, True),
    ("S01,-S01E05", 1, 5, None, False),
    ("S01,-S01E05", 1, 5, 2, False),
    ("S01,-S01E05", 1, 4, None, True),
    ("S01,-S01E05", 1, 1500, None, True),
    ("S01-S05,-S03", 3, 1, None, False),
    ("S01-S05,-S03", 3, 1500, None, False),
    ("S01-S05,-S03", 4, 1500, None, True),
    ("S01,-S01E10-S01", 1, 9, None, True),
    ("S01,-S01E10-S01", 1, 1500, None, False),
    ("S01,-S01E01.2", 1, 1, 2, False),
    ("S01,-S01E01.2", 1, 1, 1, True),
]


@pytest.mark.parametrize("tokens,season,number,part,selected", OPEN_RANGE_TABLE)
def test_an_open_range_selects_every_episode_number(tokens, season, number, part, selected):
    """An open season selects episode 1000 and up, through convert as on the CLI and again on parsed keys."""
    wanted = SeasonRange().convert(tokens)
    episode = make_episode(season=season, number=number, part=part)
    assert episode.matches_wanted(wanted) is selected
    assert episode.matches_wanted(SeasonRange().convert(wanted)) is selected


def scan_every_key(wanted, episode) -> bool:
    """The rule of matches_wanted, with a read of each wanted key."""
    keys = [f"{episode.season}x{episode.number}"]
    if episode.part is not None:
        keys.append(f"{keys[0]}.{episode.part}")
    if episode.air_date is not None:
        keys.append(episode.air_date.isoformat())
    marks = {
        m[1]
        for m in (re.fullmatch(r"(!?)(\d+)x(\d+)\+", key) for key in wanted)
        if m and int(m[2]) == episode.season and int(m[3]) <= episode.number
    }
    if "!" in marks or any(f"!{key}" in wanted for key in keys):
        return False
    return "" in marks or any(key in wanted for key in keys)


def test_a_match_agrees_with_a_scan_of_every_key():
    rng = random.Random(0)
    episodes = [
        make_episode(season=season, number=number, part=part, air_date=air_date)
        for season in range(4)
        for number in (0, 1, 2, 3, 1500)
        for part in (None, 1, 2)
        for air_date in (None, date(2026, 8, 1), date(2026, 8, 2))
    ]
    answers = set()
    for _ in range(1000):
        wanted = [
            rng.choice(["", "", "!"])
            + rng.choice(
                [f"{rng.randrange(4)}x{rng.randrange(4)}{end}" for end in ("", "+", ".1", ".2")] + ["2026-08-01"]
            )
            for _ in range(rng.randrange(7))
        ]
        for episode in rng.sample(episodes, 10):
            answer = scan_every_key(wanted, episode)
            answers.add(answer)
            assert episode.matches_wanted(wanted) is answer, (wanted, episode.season, episode.number, episode.part)
            assert episode.matches_wanted(WantedKeys(wanted)) is answer
    assert answers == {True, False}


def test_a_match_does_not_read_every_key(monkeypatch):
    wanted = WantedKeys(["1x2+", "!1x5"])
    monkeypatch.setattr(WantedKeys, "__iter__", lambda self: pytest.fail("read every key"))
    assert make_episode(number=3).matches_wanted(wanted) is True
    assert make_episode(number=5).matches_wanted(wanted) is False


def test_a_part_exclusion_leaves_the_other_parts_alone():
    wanted = SeasonRange().parse_tokens("S01", "-S01E01.2")
    assert make_episode(part=1).matches_wanted(wanted) is True
    assert make_episode(part=3).matches_wanted(wanted) is True
