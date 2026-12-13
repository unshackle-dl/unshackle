"""A service-marked audio variant is kept beside the best audio track of its language."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests

from tests.lang_selection.test_track_selection import episode, kept, selection, video
from tests.tracks.test_mux_default_language import downloaded_tracks
from unshackle.core.api.handlers import scrub_track_data
from unshackle.core.config import config
from unshackle.core.tracks import Audio, Tracks
from unshackle.core.wire import apply_tracks_reply, build_title, serialize_tracks_reply


def dd51(id_: str, language: str = "en", name: str | None = None, variant: bool = False, **kwargs: Any) -> Audio:
    """An English DD+ 5.1 track at 640 kb/s, marked as a variant when asked."""
    kwargs = {"codec": Audio.Codec.EC3, "channels": "5.1", "bitrate": 640_000, **kwargs}
    track = Audio(id_=id_, url=f"https://cdn.example/{id_}", language=language, name=name, **kwargs)
    if variant:
        track.data["audio_variant"] = True
    return track


def picked(*tracks: Audio, **flags: Any) -> list[str]:
    flags.setdefault("a_lang", ["en"])
    return kept(selection(**flags).select(episode(video(), *tracks), False))["audio"]


def test_a_marked_variant_is_kept_beside_the_main_track_of_the_same_language_codec_and_bitrate() -> None:
    assert picked(dd51("main"), dd51("family", name="Family", variant=True)) == ["main", "family"]


def test_the_main_track_comes_first_when_a_variant_ranks_above_it() -> None:
    assert picked(dd51("family", name="Family", variant=True, bitrate=768_000), dd51("main")) == ["main", "family"]


def test_an_unmarked_pair_still_yields_one_track() -> None:
    assert picked(dd51("main"), dd51("family", name="Family")) == ["main"]


def test_the_best_marked_track_of_each_name_is_kept() -> None:
    tracks = (
        dd51("main"),
        dd51("c1", name="Commentary", variant=True),
        dd51("c2", name="Commentary", variant=True),
        dd51("score", name="Score", variant=True),
    )
    assert picked(*tracks) == ["main", "c1", "score"]


def test_a_language_with_only_marked_tracks_keeps_the_best_of_each_name() -> None:
    tracks = (dd51("c1", name="Commentary", variant=True), dd51("score", name="Score", variant=True))
    assert picked(*tracks) == ["c1", "score"]


def test_the_filters_before_it_apply_to_marked_tracks() -> None:
    tracks = (dd51("main"), dd51("aac", name="Family", variant=True, codec=Audio.Codec.AAC))
    assert picked(*tracks, acodec=[Audio.Codec.EC3]) == ["main"]
    assert picked(dd51("main"), dd51("fr", "fr", name="Family", variant=True)) == ["main"]


def test_the_mark_reaches_a_remote_client() -> None:
    reply = serialize_tracks_reply(
        episode(),
        Tracks([dd51("family", name="Family", variant=True)]),
        [],
        object(),
        lambda data: scrub_track_data(data, SimpleNamespace(client_auth=False)),
    )
    title = build_title({"type": "movie", "id": "movie-0001"}, "EXAMPLE", "movie-0001")
    assert apply_tracks_reply(reply, title, requests.Session()).audio[0].data == {"audio_variant": True}


def test_only_the_main_track_or_a_lone_variant_gets_the_mkv_default_flag(
    tmp_path: Path, mux_args: Callable[..., list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def defaults(tracks: Tracks) -> list[str]:
        args = mux_args(tracks)
        return [args[i + 1] for i, arg in enumerate(args) if arg == "--default-track"]

    pair = downloaded_tracks(tmp_path, [("en", True), ("en", True)], [])
    pair.audio[1].data["audio_variant"] = True
    assert defaults(pair) == ["0:True", "0:False"]
    first = downloaded_tracks(tmp_path, [("en", True), ("en", True)], [])
    first.audio[0].data["audio_variant"] = True
    assert defaults(first) == ["0:False", "0:True"]
    monkeypatch.setitem(config.muxing, "default_language", {"audio": "en"})
    assert defaults(first) == ["0:False", "0:True"]
    lone = downloaded_tracks(tmp_path, [("en", True)], [])
    lone.audio[0].data["audio_variant"] = True
    assert defaults(lone) == ["0:True"]
