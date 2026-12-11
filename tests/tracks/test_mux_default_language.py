from __future__ import annotations

import logging
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.tracks import Audio, Subtitle, Tracks
from unshackle.core.tracks import tracks as tracks_module
from unshackle.core.tracks.tracks import MP4_AUDIO_GROUP, MP4_SUBTITLE_GROUP


@pytest.mark.parametrize(
    ("languages", "preferred", "expected"),
    [
        (["en-GB", "en-US"], "en-US", 1),
        # matched against every track at once, so the string-equal tag wins over a bare en
        (["en", "en-US"], "en-US", 1),
        (["en-GB", "fr"], "en-US", None),
        (["fr", "en-GB"], "en", 1),
        (["en-US"], None, None),
    ],
)
def test_first_match_index(languages: list[str], preferred: str | None, expected: int | None) -> None:
    tracks = [
        Audio(id_=f"a{i}", url=f"https://x/{i}", language=lang, codec=Audio.Codec.AAC, bitrate=1)
        for i, lang in enumerate(languages)
    ]
    assert Tracks.first_match_index(tracks, preferred) == expected


def subtitle(index: int, language: str, kind: str) -> Subtitle:
    return Subtitle(
        id_=f"s{index}",
        url=f"https://x.example/{index}",
        language=language,
        codec=Subtitle.Codec.WebVTT,
        forced=kind == "forced",
        sdh=kind == "sdh",
        cc=kind == "cc",
    )


@pytest.mark.parametrize(
    ("language", "types", "expected"),
    [
        ("pl", [], 0),
        ("pl", ["normal", "sdh", "forced"], 1),
        ("pl", ["forced"], 0),
        ("en", ["sdh", "normal"], 3),
        ("pl", ["sdh"], 0),
        ("fr", ["normal"], None),
        (None, ["normal"], 1),
        (None, ["sdh", "normal"], 3),
        (None, [], None),
    ],
)
def test_default_subtitle_index(language: str | None, types: list[str], expected: int | None) -> None:
    kinds = [("pl", "forced"), ("pl", "normal"), ("en", "normal"), ("en", "sdh")]
    subtitles = [subtitle(i, lang, kind) for i, (lang, kind) in enumerate(kinds)]
    assert Tracks.default_subtitle_index(subtitles, language, types) == expected


def downloaded_tracks(tmp_path: Path, audio: list[tuple[str, bool]], subtitles: list[tuple[str, str]]) -> Tracks:
    tracks = Tracks()
    for i, (lang, original) in enumerate(audio):
        track = Audio(id_=f"a{i}", url=f"https://x.example/a{i}", language=lang, is_original_lang=original)
        tracks.add(track)
    for i, (lang, kind) in enumerate(subtitles):
        tracks.add(subtitle(i, lang, kind))
    for track in tracks:
        track.path = tmp_path / f"{track.id}.bin"
        track.path.write_bytes(b"\x00")
    return tracks


def subtitle_defaults(args: list[str], count: int) -> list[str]:
    return [args[i + 1] for i, arg in enumerate(args) if arg == "--default-track"][-count:]


def test_mux_reads_default_subtitle_type(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mux_args: Callable[..., list[str]],
) -> None:
    monkeypatch.setattr(config, "muxing", {"default_subtitle_type": ["full", "CC", "Normal"]})
    tracks = downloaded_tracks(tmp_path, [("en", True)], [("pl", "forced"), ("pl", "normal"), ("en", "sdh")])

    with caplog.at_level(logging.WARNING):
        args = mux_args(tracks)

    assert subtitle_defaults(args, 3) == ["0:False", "0:False", "0:True"]
    assert "'full' is not a subtitle type" in caplog.text


def test_the_hearing_impaired_flag_marks_sdh_and_cc(tmp_path: Path, mux_args: Callable[..., list[str]]) -> None:
    tracks = downloaded_tracks(tmp_path, [("en", True)], [("en", "normal"), ("en", "sdh"), ("en", "cc")])
    args = mux_args(tracks)

    assert [args[i + 1] for i, arg in enumerate(args) if arg == "--hearing-impaired-flag"] == [
        "0:False",
        "0:True",
        "0:True",
    ]


def test_the_forced_default_follows_the_default_audio(tmp_path: Path, mux_args: Callable[..., list[str]]) -> None:
    tracks = downloaded_tracks(tmp_path, [("en", False), ("pl", True)], [("en", "forced"), ("pl", "forced")])

    assert subtitle_defaults(mux_args(tracks), 2) == ["0:False", "0:True"]


@pytest.mark.parametrize("mp4", [False, True])
def test_a_subtitle_with_no_text_is_left_out_of_the_mux(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mux_args: Callable[..., list[str]],
    mp4: bool,
) -> None:
    monkeypatch.setattr(config, "muxing", {})
    tracks = mp4_tracks(tmp_path, [("en", "normal"), ("fr", "normal"), ("de", "normal")])
    tracks.subtitles[0].path.write_text("", encoding="utf-8")
    tracks.subtitles[1].path.write_bytes(b"\xef\xbb\xbf\n\n")

    with caplog.at_level(logging.WARNING):
        args = mp4_mux_args(tracks, tmp_path, monkeypatch, mux_args) if mp4 else mux_args(tracks)

    assert [arg.split(".srt")[0] + ".srt" for arg in args if ".srt" in arg] == [str(tracks.subtitles[2].path)]
    assert "Subtitle English has no text, leaving it out of the mux" in caplog.text
    assert "Subtitle French has no text, leaving it out of the mux" in caplog.text


def mp4_tracks(tmp_path: Path, subtitles: list[tuple[str, str]], audio: list[tuple[str, bool]] | None = None) -> Tracks:
    tracks = downloaded_tracks(tmp_path, audio or [("en", True)], subtitles)
    for i, st in enumerate(tracks.subtitles):
        st.path = tmp_path / f"s{i}.srt"
        st.path.write_text(f"1\n00:00:00,000 --> 00:00:01,000\nline {i}\n\n", encoding="utf-8")
    return tracks


def mp4_mux_args(
    tracks: Tracks,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mux_args: Callable[..., list[str]],
    suffix: str = ".srt",
) -> list[str]:
    monkeypatch.setattr(binaries, "MP4Box", Path("MP4Box"))
    monkeypatch.setattr(tracks_module, "has_mp4_only_audio_entry", lambda path: True)
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    return [arg for arg in mux_args(tracks, output_path=tmp_path / "out.mp4") if f"{suffix}:" in arg]


@pytest.mark.parametrize(
    ("audio", "preferred", "enabled"),
    [
        ([("en", False), ("pl", True), ("de", True)], None, [False, True, False]),
        ([("en", False), ("pl", True), ("de", True)], "de", [False, False, True]),
        ([("en", False), ("pl", False)], None, [True, False]),
    ],
)
def test_an_mp4_mux_groups_the_audio_and_enables_only_the_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mux_args: Callable[..., list[str]],
    audio: list[tuple[str, bool]],
    preferred: str | None,
    enabled: list[bool],
) -> None:
    monkeypatch.setattr(config, "muxing", {"default_language": {"audio": preferred}})
    tracks = mp4_tracks(tmp_path, [], audio)

    adds = mp4_mux_args(tracks, tmp_path, monkeypatch, mux_args, suffix=".bin")

    assert len(adds) == len(audio)
    assert all(f":group={MP4_AUDIO_GROUP}:" in add for add in adds)
    assert [":tkhd=enable," in add for add in adds] == enabled


@pytest.mark.parametrize(
    ("types", "enabled"),
    [
        (["sdh"], [False, False, True]),
        (["normal"], [False, True, False]),
        ([], [False, False, False]),
    ],
)
def test_an_mp4_mux_groups_the_subtitles_and_enables_only_the_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mux_args: Callable[..., list[str]],
    types: list[str],
    enabled: list[bool],
) -> None:
    monkeypatch.setattr(config, "muxing", {"default_subtitle_type": types})
    tracks = mp4_tracks(tmp_path, [("pl", "forced"), ("en", "normal"), ("en", "sdh")])

    adds = mp4_mux_args(tracks, tmp_path, monkeypatch, mux_args)

    assert len(adds) == 3
    assert all(f":group={MP4_SUBTITLE_GROUP}:" in add for add in adds)
    assert [":tkhd=enable," in add for add in adds] == enabled


def test_an_mp4_mux_enables_the_forced_track_of_the_default_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mux_args: Callable[..., list[str]]
) -> None:
    monkeypatch.setattr(config, "muxing", {})
    tracks = mp4_tracks(tmp_path, [("pl", "forced"), ("en", "normal"), ("en", "forced")])

    adds = mp4_mux_args(tracks, tmp_path, monkeypatch, mux_args)

    assert [":tkhd=enable," in add for add in adds] == [False, False, True]


def test_an_mp4_mux_picks_the_default_from_the_subtitles_it_keeps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mux_args: Callable[..., list[str]]
) -> None:
    monkeypatch.setattr(config, "muxing", {"default_subtitle_type": ["normal", "sdh"]})
    tracks = mp4_tracks(tmp_path, [("en", "normal"), ("en", "sdh")])
    ass = tracks.subtitles[0]
    ass.path = ass.path.rename(ass.path.with_suffix(".ass"))

    adds = mp4_mux_args(tracks, tmp_path, monkeypatch, mux_args)

    assert len(adds) == 1
    assert ":tkhd=enable," in adds[0]


def stream_defaults(path: Path, kind: str) -> list[int]:
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", kind, "-show_entries", "stream_disposition=default"]
        + ["-of", "csv=p=0", str(path)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return [int(line) for line in probe.stdout.split()]


@pytest.mark.skipif(
    binaries.MP4Box is None or not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="requires MP4Box, ffmpeg and ffprobe",
)
@pytest.mark.parametrize(("types", "defaults"), [(["sdh"], [0, 0, 1]), ([], [0, 0, 0])])
def test_mp4box_writes_the_default_flag_on_the_chosen_tracks_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, types: list[str], defaults: list[int]
) -> None:
    monkeypatch.setattr(config, "muxing", {"default_subtitle_type": types, "default_language": {"audio": "pl"}})
    monkeypatch.setattr(config, "sample", None)
    monkeypatch.setattr(config.directories, "temp", tmp_path)
    monkeypatch.setattr(tracks_module, "has_mp4_only_audio_entry", lambda path: True)
    tracks = mp4_tracks(tmp_path, [("de", "forced"), ("en", "normal"), ("en", "sdh")], [("en", True), ("pl", False)])
    for audio in tracks.audio:
        audio.path = tmp_path / f"{audio.id}.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1", "-c:a", "aac", str(audio.path)],
            check=True,
        )

    output, returncode, errors = tracks.mux("Title", delete=False, output_path=tmp_path / "out.mp4")

    assert returncode == 0, errors
    assert stream_defaults(output, "a") == [0, 1]
    assert stream_defaults(output, "s") == defaults
