"""The adaptive workers option goes from ``dl`` through each track download to the job of boltcutter."""

from __future__ import annotations

from functools import partial
from typing import Any

import pytest
import requests

from tests.core.test_rolling_merge_hls_ism import make_track, no_cancel, no_ffprobe, server  # noqa: F401
from tests.lang_selection import test_kind_only_selection as harness
from unshackle.core.config import config
from unshackle.core.downloaders import helper
from unshackle.core.tracks.track import Track


@pytest.mark.parametrize(("flags", "adaptive"), [({}, True), ({"adaptive_workers": False}, False)])
def test_dl_gives_the_option_to_each_track_download_and_the_ceiling_to_the_downloader(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, flags: dict[str, Any], adaptive: bool
) -> None:
    """The title has a video, an audio and a subtitle track, whose class has a download of its own."""
    handed: list[bool] = []
    ceilings: list[int | None] = []
    monkeypatch.setattr(Track, "download", lambda self, *a, **k: handed.append(k["adaptive_workers"]))
    monkeypatch.setattr("unshackle.commands.dl.set_worker_ceiling", ceilings.append)

    def download_all(tracks: Any, workers: int, run_one: Any, **_: Any) -> None:
        for i, track in enumerate(tracks):
            run_one(track, i)

    harness.run(
        monkeypatch, caplog, {1: {}}, to_end=True, no_mux=True, download=download_all, max_adaptive_workers=24, **flags
    )

    assert handed == [adaptive] * 3
    assert ceilings == [24]


@pytest.mark.parametrize("adaptive", [True, False])
@pytest.mark.parametrize(
    ("kind", "merges"), [("dash", True), ("dash", False), ("url", False)], ids=["engine-merge", "segments", "url"]
)
def test_a_track_download_gives_the_option_to_boltcutter(
    server: Any,  # noqa: F811
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    merges: bool,
    adaptive: bool,
) -> None:
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    monkeypatch.setattr(config, "merge_segments", merges)
    jobs: list[dict[str, Any]] = []
    build_job = helper.build_job

    def recorded(*args: Any, **kwargs: Any) -> dict[str, Any]:
        jobs.append(build_job(*args, **kwargs))
        return jobs[-1]

    monkeypatch.setattr(helper, "build_job", recorded)
    make_track(server, kind, encrypted=False).download(
        requests.Session(), partial(lambda *a, **k: None), progress=partial(lambda **k: None), adaptive_workers=adaptive
    )

    assert [(job["adaptive"], bool(job.get("merge"))) for job in jobs] == [(adaptive, merges)]
