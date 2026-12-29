"""Run track selection through the real dl.result() loop, for what the run does with a skip.

A fake service hands in-memory tracks to the loop, and the run stops at the first
title that reaches ``Tracks.tree``, the step right after selection. What a selection keeps
is tested through TrackSelection in test_track_selection; these tests cover the run:
when a skip stops it, what it reports, and how it settles the post-script groups.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from unshackle.commands.dl import dl
from unshackle.core import binaries
from unshackle.core.api.job_channel import JobProgress, apply_progress
from unshackle.core.constants import DOWNLOAD_LICENCE_ONLY
from unshackle.core.dl_options import DEFAULT_DOWNLOAD_PARAMS
from unshackle.core.title_source import TitleSource
from unshackle.core.titles import Episode, Series
from unshackle.core.tracks import Audio, Subtitle, Tracks, Video
from unshackle.core.vaults import Vaults


class Selected(BaseException):
    """Carries the kept track ids out of the loop."""

    def __init__(self, tracks: Tracks) -> None:
        self.ids = {
            "video": [t.id for t in tracks.videos],
            "audio": [t.id for t in tracks.audio],
            "subs": [t.id for t in tracks.subtitles],
        }


class Harness(dl):
    vaults = Vaults()

    def __getattr__(self, name: str) -> None:
        # every optional dl attribute (tmdb ids, cdm, vaults, ...) reads as unset
        return None


class FakeService(TitleSource):
    """One episode per entry; ``ad`` adds a descriptive track, ``forced`` a forced subtitle, ``ko`` Korean audio."""

    def __init__(self, episodes: dict[int, dict[str, bool]]) -> None:
        self.episodes = episodes
        self.session = None
        self.ctx = None

    def authenticate(self, cookies: Any = None, credential: Any = None) -> None:
        pass

    def get_titles(self) -> Series:
        return Series(
            Episode(id_=f"show-s01-e{n:03}", service=FakeService, title="Show", season=1, number=n, language="en")
            for n in self.episodes
        )

    def get_tracks(self, title: Episode) -> Tracks:
        kinds = self.episodes[title.number]
        tracks = Tracks()
        tracks.add(Video(id_="v", url="https://x/v", language="en", codec=Video.Codec.AVC, range_=Video.Range.SDR))
        tracks.add(Audio(id_="a", url="https://x/a", language="en", codec=Audio.Codec.AAC, bitrate=128_000))
        if kinds.get("ad"):
            tracks.add(
                Audio(id_="ad", url="https://x/ad", language="en", codec=Audio.Codec.AAC, bitrate=1, descriptive=True)
            )
        if kinds.get("ko"):
            tracks.add(Audio(id_="ko", url="https://x/ko", language="ko", codec=Audio.Codec.AAC, bitrate=128_000))
        tracks.add(Subtitle(id_="s", url="https://x/s", language="en", codec=Subtitle.Codec.WebVTT))
        if kinds.get("forced"):
            tracks.add(Subtitle(id_="sf", url="https://x/sf", language="en", codec=Subtitle.Codec.WebVTT, forced=True))
        return tracks

    def get_chapters(self, title: Episode) -> list:
        return []

    def __getattr__(self, name: str) -> Any:
        if name.startswith(("on_", "get_")):
            # the event hooks (on_track_downloaded, ...) and the DRM callbacks a run past selection probes
            return lambda *a, **k: None
        raise AttributeError(name)


def stub_hybrid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a hybrid run start without dovi_tool, and load the service's tracks with no probes."""
    monkeypatch.setattr(binaries, "DoviTool", Path("/unused/dovi_tool"), raising=False)
    monkeypatch.setattr(
        "unshackle.commands.dl.load_tracks",
        lambda service, title, **_: setattr(title, "tracks", service.get_tracks(title)),
    )


def run(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    episodes: dict,
    service: FakeService | None = None,
    to_end: bool = False,
    download: Any = None,
    log_level: int = logging.WARNING,
    **flags: Any,
) -> Any:
    """Return the Selected ids, the exit code, or None for a run that completes; to_end runs past selection.

    A run to the end downloads nothing unless ``download`` stands in for ``download_tracks_in_passes``.
    """
    if not to_end:
        monkeypatch.setattr(Tracks, "tree", lambda self, *a, **k: (_ for _ in ()).throw(Selected(self)))
    else:
        monkeypatch.setattr("unshackle.commands.dl.download_tracks_in_passes", download or (lambda *a, **k: None))
    monkeypatch.setattr("unshackle.core.providers.search_metadata", lambda *a, **k: None)
    cmd = Harness.__new__(Harness)
    cmd.log = logging.getLogger("test_kind_only")
    cmd.service = "FAKE"
    cmd.completed_files = []
    cmd.skipped_titles = []
    cmd.skipped_subtitles = []
    kwargs: dict[str, Any] = {}
    for name, param in inspect.signature(dl.result).parameters.items():
        if name in DEFAULT_DOWNLOAD_PARAMS:
            kwargs[name] = DEFAULT_DOWNLOAD_PARAMS[name]
        elif name not in ("self", "service"):
            kwargs[name] = None if param.default is inspect.Parameter.empty else param.default
    kwargs.update(quality=[], vcodec=[], acodec=[], range_=[], wanted=[], cdm_only=None, downloads=1)
    kwargs.update(flags)
    caplog.set_level(log_level, logger="test_kind_only")
    service = service or FakeService(episodes)
    try:
        cmd.result(service, **kwargs)
    except Selected as sel:
        return sel.ids
    except SystemExit as exc:
        return exc.code
    finally:
        DOWNLOAD_LICENCE_ONLY.clear()
    return None


class CountedKeys(list[str]):
    """Parsed keys that count each read of the whole list."""

    reads = 0

    def __iter__(self) -> Iterator[str]:
        self.reads += 1
        return super().__iter__()


def test_the_run_does_not_read_the_wanted_keys_for_each_title(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    keys = CountedKeys(["1x40", "2x0+"])
    assert run(monkeypatch, caplog, {n: {} for n in range(1, 41)}, wanted=keys) is not None
    assert keys.reads <= 2


def test_a_single_title_with_no_ad_track_exits(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert run(monkeypatch, caplog, {1: {}}, audio_description_only=True) == 1
    assert "Skipping" not in caplog.text


def test_fso_downloads_a_title_with_no_forced_track(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    no_subs = {"video": ["v"], "audio": ["a"], "subs": []}
    assert run(monkeypatch, caplog, {1: {}}, forced_subs_only=True) == no_subs
    sink: list[dict] = []
    assert (
        run(monkeypatch, caplog, {1: {}, 2: {"forced": True}}, forced_subs_only=True, progress_sink=sink.append)
        == no_subs
    )
    assert "Skipping" not in caplog.text
    assert not any("skipped_titles" in event for event in sink)


def test_a_multi_title_run_skips_the_title_and_continues(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ids = run(monkeypatch, caplog, {1: {}, 2: {"ad": True}}, audio_description_only=True)
    assert ids["audio"] == ["ad"]
    assert "Skipping Show S01E01" in caplog.text


def test_a_required_language_miss_stops_the_run_by_default(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sink: list[dict] = []
    assert run(monkeypatch, caplog, {1: {}, 2: {"ko": True}}, require_audio=["ko"], progress_sink=sink.append) == 1
    assert "Skipping" not in caplog.text
    assert "Show S01E01: Required audio language(s) not found: ko" in caplog.text
    assert not any("skipped_titles" in event for event in sink)


def test_skip_missing_skips_the_title_and_reports_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sink: list[dict] = []
    ids = run(
        monkeypatch,
        caplog,
        {1: {}, 2: {"ko": True}},
        require_audio=["ko"],
        skip_missing=True,
        progress_sink=sink.append,
    )
    assert ids == {"video": ["v"], "audio": ["a"], "subs": ["s"]}
    assert "Skipping Show S01E01: Required audio language(s) not found: ko" in caplog.text
    assert {"skipped_titles": [{"title": "Show S01E01", "reason": "Required audio language(s) not found: ko"}]} in sink
    state = JobProgress()
    for event in sink:
        apply_progress(state, event)
    assert state.title == "Show"


def test_skip_missing_still_fails_a_run_that_skips_every_title(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert run(monkeypatch, caplog, {1: {}, 2: {}}, require_audio=["ko"], skip_missing=True) == 1
    assert "Skipped all 2 titles" in caplog.text
    assert run(monkeypatch, caplog, {1: {}}, require_audio=["ko"], skip_missing=True) == 1


JA_EN = {"orig": "ja", "audio": ["ja", "en"]}
FR = {"orig": "ja", "audio": ["fr"]}
EVERY = {"orig": "ja", "audio": ["ja", "ko", "en"]}
ORIG_KO_EN = ["orig", "ko", "en"]


def test_a_partly_skipped_run_completes_and_lists_the_skips(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    episodes = {1: {}, 2: {"ko": True}}
    assert run(monkeypatch, caplog, episodes, to_end=True, a_lang=["ko"], skip_missing=True, skip_dl=True) is None
    assert "Skipped 1 of 2 titles: Show S01E01" in caplog.text


class Muxed(BaseException):
    """Stops the run at the first mux."""


def test_a_failed_hybrid_muxes_the_ranges_it_falls_back_to(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The mux step must see the fallback ranges, or it runs the hybrid step on an SDR title."""

    def hybrid_step(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the hybrid step ran for a title that fell back to SDR")

    def mux(*args: Any, **kwargs: Any) -> None:
        raise Muxed()

    stub_hybrid(monkeypatch)
    monkeypatch.setattr("unshackle.core.mux_step.hybrid_plan", hybrid_step)
    monkeypatch.setattr(Tracks, "mux", mux)
    ranges = [Video.Range.HYBRID, Video.Range.SDR]
    with pytest.raises(Muxed):
        run(monkeypatch, caplog, {1: {}}, to_end=True, video_only=True, range_=ranges, best_available=True)
    assert "continuing with SDR" in caplog.text
