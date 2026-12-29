"""Unit tests for multi-part episode support across the REST/API layer.

Covers serialize_title's conditional `part` key, the list-tracks wanted filter
routing through Episode.matches_wanted, the discrete season/episode/part request
fields, and SeasonRange.convert passing already-parsed wanted keys through.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from tests.lang_selection.test_kind_only_selection import CountedKeys
from unshackle.core.api import handlers
from unshackle.core.api.errors import APIError
from unshackle.core.titles.episode import Episode
from unshackle.core.utils.click_types import SEASON_RANGE
from unshackle.core.wire import build_title, serialize_title

pytestmark = pytest.mark.unit


class _FakeSvc:
    pass


def ep(season: int = 1, number: int = 1, part: int | None = None, **overrides: Any) -> Episode:
    base: dict[str, Any] = dict(
        id_=f"ep-{season}-{number}-{part or 0}",
        service=_FakeSvc,
        title="My Show",
        season=season,
        number=number,
        name="Pilot",
        year=2024,
        language=None,
    )
    base.update(overrides)
    return Episode(part=part, **base)


class _FakeTracks:
    videos: list[Any] = []
    audio: list[Any] = []
    subtitles: list[Any] = []


class _FakeService:
    def __init__(self, titles: list[Episode]) -> None:
        self._titles = titles

    def get_titles(self) -> list[Episode]:
        return self._titles

    def get_tracks(self, title: Episode) -> _FakeTracks:
        return _FakeTracks()


def run_list_tracks(monkeypatch: pytest.MonkeyPatch, titles: list[Episode], **data: Any) -> dict[str, Any]:
    """Drive list_tracks_handler end to end with the service layer stubbed out."""
    monkeypatch.setattr(handlers, "validate_service", lambda tag, request=None: "FAKE")
    monkeypatch.setattr(handlers, "launch_served", lambda *a, **kw: handlers.Launched(_FakeService(titles), None, None))
    payload = {"service": "FAKE", "title_id": "t1", **data}
    try:
        response = asyncio.run(handlers.list_tracks_handler(payload))
    except APIError as e:
        # routes.py turns this into the HTTP error body; keep the fields the tests assert on
        return {"status": e.http_status, "error_code": e.error_code, "details": e.details}
    return json.loads(response.body)


def selected(result: dict[str, Any]) -> list[str]:
    """Selection-syntax keys of whatever the handler returned, single or multi."""
    entries = result["episodes"] if "episodes" in result else [{"title": result["title"]}]
    keys = []
    for entry in entries:
        t = entry["title"]
        suffix = f".{t['part']}" if "part" in t else ""
        keys.append(f"{t['season']}x{t['number']}{suffix}")
    return keys


def test_partless_episode_json_has_no_part_key() -> None:
    d = serialize_title(ep(part=None), None)
    assert "part" not in d
    assert list(d.keys()) == [
        "type",
        "name",
        "id",
        "language",
        "description",
        "date",
        "cover_url",
        "year",
        "series_title",
        "season",
        "number",
    ]
    assert d["name"] == "Pilot"


def test_part_stays_out_of_the_name_field() -> None:
    """`name` is a reconstruction input for build_title, not a display string."""
    assert serialize_title(ep(part=2), None)["name"] == "Pilot"
    assert serialize_title(ep(part=3, name=None), None)["name"] == "Episode 01"


def test_remote_build_title_round_trip() -> None:
    rebuilt = build_title(serialize_title(ep(1, 4, 2), None), "FAKE", "fallback-id")
    assert (rebuilt.season, rebuilt.number, rebuilt.part, rebuilt.name) == (1, 4, 2, "Pilot")

    partless = build_title(serialize_title(ep(1, 4, None), None), "FAKE", "fallback-id")
    assert partless.part is None


@pytest.fixture
def split_titles() -> list[Episode]:
    """E1 split into three parts, E2 unsplit."""
    return [ep(1, 1, 1), ep(1, 1, 2), ep(1, 1, 3), ep(1, 2, None)]


def test_the_title_filter_logs_no_line_per_title(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG", logger="api")
    result = run_list_tracks(monkeypatch, [ep(number=n) for n in range(1, 51)], wanted="1x7")
    assert selected(result) == ["1x7"]
    assert [record.getMessage() for record in caplog.records if record.name == "api"] == [
        "Filtering 50 titles with 1 wanted episodes",
        "Found 1 matching titles",
    ]


def test_rest_bare_episode_key_selects_every_part(monkeypatch, split_titles) -> None:
    result = run_list_tracks(monkeypatch, split_titles, wanted="S01E01")
    assert selected(result) == ["1x1.1", "1x1.2", "1x1.3"]


def test_rest_part_key_selects_exactly_one(monkeypatch, split_titles) -> None:
    result = run_list_tracks(monkeypatch, split_titles, wanted="S01E01.2")
    assert selected(result) == ["1x1.2"]


def test_a_long_series_does_not_read_the_wanted_keys_for_each_title(monkeypatch) -> None:
    keys = CountedKeys(SEASON_RANGE.convert("S2E7,S1000-S2000"))
    monkeypatch.setattr(handlers.SEASON_RANGE, "convert", lambda value: keys)
    titles = [ep(1 + i // 25, 1 + i % 25) for i in range(1000)]
    result = run_list_tracks(monkeypatch, titles, wanted="S2E7,S1000-S2000")
    assert selected(result) == ["2x7"]
    assert keys.reads <= 2


def test_rest_negative_part_key_excludes_only_that_part(monkeypatch, split_titles) -> None:
    result = run_list_tracks(monkeypatch, split_titles, wanted=["S01", "-S01E01.2"])
    assert selected(result) == ["1x1.1", "1x1.3", "1x2"]


def test_rest_partless_episode_unchanged(monkeypatch, split_titles) -> None:
    result = run_list_tracks(monkeypatch, split_titles, wanted="S01E02")
    assert selected(result) == ["1x2"]
    assert "part" not in result["title"]


def test_rest_part_of_unsplit_episode_selects_nothing(monkeypatch, split_titles) -> None:
    result = run_list_tracks(monkeypatch, split_titles, wanted="S01E02.1")
    assert result["status"] == 404


def test_discrete_fields_without_part_select_every_part(monkeypatch, split_titles) -> None:
    result = run_list_tracks(monkeypatch, split_titles, season=1, episode=1)
    assert selected(result) == ["1x1.1", "1x1.2", "1x1.3"]


def test_discrete_fields_with_part_select_one(monkeypatch, split_titles) -> None:
    result = run_list_tracks(monkeypatch, split_titles, season=1, episode=1, part=3)
    assert selected(result) == ["1x1.3"]


def test_discrete_no_match_error_reports_the_part_qualified_key(monkeypatch, split_titles) -> None:
    result = run_list_tracks(monkeypatch, split_titles, season=1, episode=1, part=9)
    assert result["status"] == 404
    assert result["details"]["wanted"] == "1x1.9"


@pytest.mark.parametrize("episode", ["5+", "x+"])
def test_discrete_fields_refuse_a_non_number(monkeypatch, split_titles, episode) -> None:
    result = run_list_tracks(monkeypatch, split_titles, season=1, episode=episode)
    assert result["status"] == 400


def test_discrete_partless_error_key_unchanged(monkeypatch, split_titles) -> None:
    result = run_list_tracks(monkeypatch, split_titles, season=9, episode=9)
    assert result["details"]["wanted"] == "9x9"


def test_rest_multi_episode_order_is_stable_across_parts(monkeypatch) -> None:
    titles = [ep(1, 2, None), ep(1, 1, 3), ep(1, 1, 1), ep(1, 1, 2)]
    result = run_list_tracks(monkeypatch, titles, wanted="S01")
    assert selected(result) == ["1x1.1", "1x1.2", "1x1.3", "1x2"]


@pytest.mark.parametrize("wanted", [["S01E01"], "S01E01", ["s1e1"], "s1e1; S01E01"])
def test_tokens_parse_from_a_list_or_a_separated_string(wanted: Any) -> None:
    assert SEASON_RANGE.convert(wanted) == ["1x1"]


@pytest.mark.parametrize(
    "wanted_tokens",
    [
        ("S01E01",),
        ("S01E01.2",),
        ("S01",),
        ("S01", "-S01E01.2"),
        ("S01", "-S01E01"),
        ("S01E01.1-S01E01.3",),
        ("S01E02",),
        ("S01", "-S01E02"),
        ("S01-S02", "-S01"),
    ],
)
def test_rest_filter_agrees_with_cli_filter(monkeypatch, split_titles, wanted_tokens) -> None:
    from unshackle.core.utils.click_types import SeasonRange

    wanted = SeasonRange().parse_tokens(*wanted_tokens)
    cli_selected = [
        f"{t.season}x{t.number}" + (f".{t.part}" if t.part is not None else "")
        for t in split_titles
        if t.matches_wanted(wanted)
    ]

    result = run_list_tracks(monkeypatch, split_titles, wanted=list(wanted_tokens))
    rest_selected = [] if result.get("status") == 404 else selected(result)

    assert sorted(rest_selected) == sorted(cli_selected)
