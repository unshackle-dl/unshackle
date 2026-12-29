"""Run regional language requests through the real dl.result() selection loop."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from langcodes import Language

from tests.lang_selection import test_kind_only_selection as harness
from unshackle.commands.dl import add_stripped_copies
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.console import console
from unshackle.core.mux_step import hybrid_plan
from unshackle.core.titles import Album, Episode, Song
from unshackle.core.tracks import Audio, Subtitle, Tracks, Video


class RegionalService(harness.FakeService):
    """One episode in `title_lang`, with one video, one audio track per entry of `audio` and the given subtitles."""

    def __init__(self, title_lang: str, audio: list[str], subs: list[tuple[str, str]]) -> None:
        super().__init__({1: {}})
        self.title_lang, self.audio, self.subs = title_lang, audio, subs

    def get_titles_cached(self) -> Any:
        title = super().get_titles_cached()
        for episode in title:
            episode.language = Language.get(self.title_lang)
        return title

    def get_tracks(self, title: Episode) -> Tracks:
        tracks = Tracks()
        lang = self.audio[0].split(":")[0]
        tracks.add(Video(id_="v", url="https://x/v", language=lang, codec=Video.Codec.AVC, range_=Video.Range.SDR))
        for entry in self.audio:
            # "es-ES:EC3" gives the track a codec other than AAC
            lang, _, codec = entry.partition(":")
            tracks.add(
                Audio(id_=entry, url=f"https://x/{entry}", language=lang, codec=Audio.Codec[codec or "AAC"], bitrate=1)
            )
        for lang, kind in self.subs:
            sdh, cc, forced = kind == "sdh", kind == "cc", kind == "forced"
            sub_id = f"{lang}{'-' + kind if kind else ''}"
            tracks.add(
                Subtitle(
                    id_=sub_id,
                    url=f"https://x/{sub_id}",
                    language=lang,
                    codec=Subtitle.Codec.WebVTT,
                    sdh=sdh,
                    cc=cc,
                    forced=forced,
                )
            )
        return tracks


def run(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    service: RegionalService,
    **flags: Any,
) -> Any:
    return harness.run(monkeypatch, caplog, {1: {}}, service=service, **flags)


def test_orig_takes_another_region_of_the_title_language(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ids = run(monkeypatch, caplog, RegionalService("en-US", ["en-GB", "fr-FR"], []))
    assert ids["audio"] == ["en-GB"]
    assert ids["video"] == ["v"]


def test_a_regional_sdh_track_is_stripped_when_only_a_sibling_is_plain(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = RegionalService("en-US", ["en-US"], [("en-US", "sdh"), ("en-GB", "")])
    ids = run(monkeypatch, caplog, service, s_lang=["en-US"])
    assert sorted(ids["subs"]) == ["en-US-sdh", "en-US-sdh_stripped"]


class SelectedSubtitles(harness.Selected):
    """Also carries the kind and the file text of each kept subtitle."""

    def __init__(self, tracks: Tracks) -> None:
        super().__init__(tracks)
        self.ids["kinds"] = {s.id: s.kind for s in tracks.subtitles}
        self.ids["texts"] = {s.id: s.path.read_text("utf8") for s in tracks.subtitles if s.path}


def run_to_repack(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    service: RegionalService,
    write: Any = None,
    **flags: Any,
) -> dict:
    """Run up to the repack before the mux and return the SelectedSubtitles ids; `write` fills the downloaded tracks."""
    downloaded: list[Tracks] = []
    status = console.status

    def stop_at_repack(message: Any, *args: Any, **kwargs: Any) -> Any:
        if str(message).startswith("Repackaging"):
            raise SelectedSubtitles(downloaded[-1])
        return status(message, *args, **kwargs)

    def download(tracks: Tracks, *args: Any, **kwargs: Any) -> None:
        downloaded.append(tracks)
        if write:
            write(tracks)

    monkeypatch.setattr(console, "status", stop_at_repack)
    monkeypatch.setattr(harness, "Selected", SelectedSubtitles)
    return harness.run(monkeypatch, caplog, {1: {}}, service=service, to_end=True, download=download, **flags)


def run_to_mux(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    value: Any,
    service: RegionalService,
    **flags: Any,
) -> tuple[dict, list[str]]:
    """Run with subtitle.strip_sdh set to `value` up to the repack before the mux.

    Return the kept subtitles and the ids the strip ran on.
    """
    stripped: list[str] = []
    monkeypatch.setitem(config.subtitle, "strip_sdh", value)
    monkeypatch.setattr(Subtitle, "strip_hearing_impaired", lambda self: stripped.append(self.id))
    ids = run_to_repack(monkeypatch, caplog, service, **flags)
    return ids["kinds"], sorted(stripped)


STRIP_SUBS = [("en", "sdh"), ("fr", ""), ("fr", "sdh"), ("de", "cc"), ("it", "sdh"), ("it", "cc"), ("es", "forced")]


@pytest.mark.parametrize(
    ("value", "kinds", "stripped"),
    [
        (
            "replace",
            {"de-cc": "normal", "en-sdh": "normal", "es-forced": "forced", "fr": "normal", "it-sdh": "normal"},
            ["de-cc", "en-sdh", "it-sdh"],
        ),
        (
            True,
            {
                "de-cc": "sdh",
                "de-cc_stripped": "normal",
                "en-sdh": "sdh",
                "en-sdh_stripped": "normal",
                "es-forced": "forced",
                "fr": "normal",
                "fr-sdh": "sdh",
                "it-cc": "sdh",
                "it-sdh": "sdh",
                "it-sdh_stripped": "normal",
            },
            ["de-cc_stripped", "en-sdh_stripped", "it-sdh_stripped"],
        ),
        (
            False,
            {
                "de-cc": "sdh",
                "en-sdh": "sdh",
                "es-forced": "forced",
                "fr": "normal",
                "fr-sdh": "sdh",
                "it-cc": "sdh",
                "it-sdh": "sdh",
            },
            [],
        ),
    ],
)
def test_strip_sdh_keeps_the_subtitles_its_value_names(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, value: Any, kinds: dict, stripped: list
) -> None:
    service = RegionalService("en", ["ja"], STRIP_SUBS)
    assert run_to_mux(monkeypatch, caplog, value, service, lang=["ja"], forced_subs=True) == (kinds, stripped)


def test_true_copies_the_sdh_track_before_a_cc_track_of_its_language(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = RegionalService("en", ["ja"], [("it", "cc"), ("it", "sdh")])
    kinds, stripped = run_to_mux(monkeypatch, caplog, True, service, lang=["ja"])
    assert (kinds, stripped) == ({"it-cc": "sdh", "it-sdh": "sdh", "it-sdh_stripped": "normal"}, ["it-sdh_stripped"])


SDH_VTT = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n[MUSIC]\n\n00:00:03.000 --> 00:00:04.000\nHe said: run.\n"


def write_sdh_vtt(tmp_path: Path) -> Any:
    """Return a stand-in download that writes SDH_VTT to a file of each subtitle."""

    def write(tracks: Tracks) -> None:
        for subtitle in tracks.subtitles:
            subtitle.path = tmp_path / f"{subtitle.id}.vtt"
            subtitle.path.write_text(SDH_VTT, "utf8")

    return write


@pytest.mark.parametrize(("output_mode", "flags"), [("mux", {"no_mux": True}), ("sidecar", {})])
def test_true_strips_the_copy_and_keeps_the_text_of_the_original(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    output_mode: str,
    flags: dict,
) -> None:
    monkeypatch.setattr(binaries, "SubtitleEdit", None)
    monkeypatch.setitem(config.subtitle, "strip_sdh", True)
    monkeypatch.setitem(config.subtitle, "sdh_method", "auto")
    monkeypatch.setitem(config.subtitle, "output_mode", output_mode)
    service = RegionalService("en", ["ja"], [("en", "sdh")])
    ids = run_to_repack(monkeypatch, caplog, service, write_sdh_vtt(tmp_path), lang=["ja"], **flags)
    assert ids["texts"] == {"en-sdh": SDH_VTT, "en-sdh_stripped": "1\n00:00:03,000 --> 00:00:04,000\nHe said: run.\n\n"}


def test_a_stripped_copy_of_a_downloaded_subtitle_gets_its_own_file(tmp_path: Path) -> None:
    cc = Subtitle(id_="cc", url="https://x/cc", language="en", codec=Subtitle.Codec.SubRip, cc=True)
    cc.path = tmp_path / "cc.srt"
    cc.path.write_text("[MUSIC]")
    tracks = Tracks(cc)
    add_stripped_copies(tracks, [cc])
    plain = tracks.subtitles[1]
    assert (plain.id, plain.kind, plain.path) == ("cc_stripped", "normal", tmp_path / "cc_stripped.srt")
    assert plain.path.read_text() == cc.path.read_text()


@pytest.mark.parametrize("value", ["yes", None])
def test_a_bad_strip_sdh_value_warns_and_strips_as_true(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, value: Any
) -> None:
    service = RegionalService("en", ["ja"], [("en", "sdh")])
    kinds, stripped = run_to_mux(monkeypatch, caplog, value, service, lang=["ja"])
    assert (kinds, stripped) == ({"en-sdh": "sdh", "en-sdh_stripped": "normal"}, ["en-sdh_stripped"])
    assert f"subtitle.strip_sdh {value!r} is not true, false or replace, using true" in caplog.text


def test_replace_keeps_the_sdh_track_of_a_region_with_no_plain_track(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = RegionalService("en-US", ["en-US"], [("en-US", "sdh"), ("en-GB", "")])
    kinds, stripped = run_to_mux(monkeypatch, caplog, "replace", service, s_lang=["en-US"])
    assert (kinds, stripped) == ({"en-US-sdh": "normal"}, ["en-US-sdh"])


def extract_cc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Make ccextractor give an SRT file of one SDH cue."""

    def ccextractor(self: Video, track_id: str, language: Language, **_: Any) -> Subtitle:
        cc = Subtitle(id_=track_id, url="https://x/cc", language=language, codec=Subtitle.Codec.SubRip)
        cc.path = tmp_path / f"{track_id}.srt"
        cc.path.write_text("1\n00:00:01,000 --> 00:00:02,000\n[MUSIC]\n")
        return cc

    monkeypatch.setattr(Video, "ccextractor", ccextractor)


class CaptionedService(RegionalService):
    """A RegionalService whose video carries English closed captions."""

    def get_tracks(self, title: Episode) -> Tracks:
        tracks = super().get_tracks(title)
        tracks.videos[0].closed_captions = [{"language": "en"}]
        return tracks


@pytest.mark.parametrize(
    ("value", "subs", "kinds", "stripped"),
    [
        ("replace", [("en", "")], {"en": "normal"}, []),
        ("replace", [("fr", "")], {"fr": "normal", "ccextractor-v": "normal"}, ["ccextractor-v"]),
        (True, [("en", "")], {"en": "normal", "ccextractor-v": "sdh"}, []),
        (
            True,
            [("fr", "")],
            {"fr": "normal", "ccextractor-v": "sdh", "ccextractor-v_stripped": "normal"},
            ["ccextractor-v_stripped"],
        ),
        (False, [("fr", "")], {"fr": "normal", "ccextractor-v": "sdh"}, []),
    ],
)
def test_extracted_closed_captions_follow_strip_sdh(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    value: Any,
    subs: list,
    kinds: dict,
    stripped: list,
) -> None:
    extract_cc(monkeypatch, tmp_path)
    service = CaptionedService("en", ["ja"], subs)
    assert run_to_mux(monkeypatch, caplog, value, service, lang=["ja"]) == (kinds, stripped)


@pytest.mark.parametrize(
    ("value", "kinds", "left_out"),
    [
        (True, {"fr": "normal", "ccextractor-v": "sdh"}, "ccextractor-v_stripped"),
        ("replace", {"fr": "normal"}, "ccextractor-v"),
    ],
)
def test_a_failed_strip_of_extracted_closed_captions_is_reported_as_a_strip_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    value: Any,
    kinds: dict,
    left_out: str,
) -> None:
    def fail(self: Subtitle) -> None:
        raise OSError("subby failed")

    extract_cc(monkeypatch, tmp_path)
    monkeypatch.setitem(config.subtitle, "strip_sdh", value)
    monkeypatch.setattr(Subtitle, "strip_hearing_impaired", fail)
    ids = run_to_repack(monkeypatch, caplog, CaptionedService("en", ["ja"], [("fr", "")]), lang=["ja"])
    assert ids["kinds"] == kinds
    assert f"Could not strip SDH from {left_out}, leaving it out: subby failed" in caplog.text
    assert "ccextractor executable was not found" not in caplog.text


@pytest.mark.parametrize(
    ("value", "kinds", "left_out"), [(True, {"en-sdh": "sdh"}, "en-sdh_stripped"), ("replace", {}, "en-sdh")]
)
def test_a_failed_strip_leaves_the_subtitle_out(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    value: Any,
    kinds: dict,
    left_out: str,
) -> None:
    def fail(self: Subtitle) -> None:
        raise RuntimeError("SubtitleEdit failed\nstderr detail")

    monkeypatch.setitem(config.subtitle, "strip_sdh", value)
    monkeypatch.setattr(Subtitle, "strip_hearing_impaired", fail)
    service = RegionalService("en", ["ja"], [("en", "sdh")])
    ids = run_to_repack(monkeypatch, caplog, service, write_sdh_vtt(tmp_path), lang=["ja"])
    assert ids["kinds"] == kinds
    assert f"Could not strip SDH from {left_out}, leaving it out: SubtitleEdit failed\n" in caplog.text
    assert not (tmp_path / f"{left_out}.vtt").exists()


def test_each_output_goes_to_its_final_path_with_its_own_sidecar_files(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    finals = [tmp_path / "Show.mkv", tmp_path / "Show.FLAC.mkv"]
    subtitles = [tmp_path / "Show.en.srt", tmp_path / "Show.FLAC.en.srt"]

    def mux_title(*args: Any, **kwargs: Any) -> tuple:
        muxed = [tmp_path / "muxed.1.mkv", tmp_path / "muxed.2.mkv"]
        for path in [*muxed, *subtitles]:
            path.write_bytes(path.name.encode())
        return list(zip(muxed, finals, strict=True)), {muxed[0]: subtitles[:1], muxed[1]: subtitles[1:]}

    contexts: list[dict[str, str]] = []

    def dispatch(event: str, mode: str, context: dict[str, str], overrides: Any = ()) -> None:
        if mode == "file":
            contexts.append(context)

    monkeypatch.setattr("unshackle.commands.dl.mux_title", mux_title)
    monkeypatch.setattr("unshackle.commands.dl.dispatch", dispatch)
    monkeypatch.setattr(config.directories, "downloads", tmp_path / "downloads")
    monkeypatch.setitem(config.subtitle, "output_mode", "sidecar")
    progress: list[dict] = []
    write = write_sdh_vtt(tmp_path)
    service = RegionalService("en", ["ja"], [("en", "")])
    harness.run(
        monkeypatch,
        caplog,
        {1: {}},
        service=service,
        to_end=True,
        download=lambda tracks, *a, **k: write(tracks),
        progress_sink=progress.append,
        lang=["ja"],
    )
    files = [e["output_files"] for e in progress if "output_files" in e][-1]
    assert files == [str(path) for path in (finals[0], subtitles[0], finals[1], subtitles[1])]
    assert [path.read_bytes() for path in finals] == [b"muxed.1.mkv", b"muxed.2.mkv"]
    assert [(c["filepath"], c["sidecars"]) for c in contexts] == [
        (str(final), str(subtitle)) for final, subtitle in zip(finals, subtitles, strict=True)
    ]


class Sidecars(BaseException):
    """Carries the ids of the subtitles the sidecar writer gets out of the run."""


def test_sidecar_output_writes_the_extracted_closed_captions(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    def mux_title(*args: Any, write_sidecars: Any, **kwargs: Any) -> None:
        raise Sidecars([s.id for s in write_sidecars.args[0]])

    extract_cc(monkeypatch, tmp_path)
    monkeypatch.setattr("unshackle.commands.dl.mux_title", mux_title)
    monkeypatch.setattr(Subtitle, "strip_hearing_impaired", lambda self: None)
    monkeypatch.setitem(config.subtitle, "strip_sdh", True)
    monkeypatch.setitem(config.subtitle, "output_mode", "sidecar")
    write = write_sdh_vtt(tmp_path)
    service = CaptionedService("en", ["ja"], [("fr", "")])
    with pytest.raises(Sidecars) as sidecars:
        harness.run(
            monkeypatch,
            caplog,
            {1: {}},
            service=service,
            to_end=True,
            download=lambda tracks, *a, **k: write(tracks),
            lang=["ja"],
        )
    assert sidecars.value.args[0] == ["fr", "ccextractor-v", "ccextractor-v_stripped"]


class UnsafeIds(CaptionedService):
    """A CaptionedService whose track ids are paths out of the temp folder."""

    def get_tracks(self, title: Episode) -> Tracks:
        tracks = super().get_tracks(title)
        for track in tracks:
            track.id = f"{track.id}/../../../outside"
        return tracks


def test_the_run_keeps_the_subtitle_files_of_an_unsafe_id_in_temp(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    temp = tmp_path / "a" / "b" / "temp"
    paths: list[Path] = []

    def ccextractor(self: Video, out_path: Path, **_: Any) -> None:
        paths.append(out_path)

    def mux_title(*args: Any, write_sidecars: Any, **kwargs: Any) -> None:
        paths.extend(write_sidecars.keywords["original_paths"].values())
        raise Sidecars

    def download(tracks: Tracks, *args: Any, **kwargs: Any) -> None:
        tracks.subtitles[0].path = tmp_path / "s.vtt"
        tracks.subtitles[0].path.write_text(SDH_VTT, "utf8")

    monkeypatch.setattr(Video, "ccextractor", ccextractor)
    monkeypatch.setattr("unshackle.commands.dl.mux_title", mux_title)
    monkeypatch.setattr(config.directories, "temp", temp)
    monkeypatch.setitem(config.subtitle, "output_mode", "sidecar")
    monkeypatch.setitem(config.subtitle, "sidecar_format", "original")
    service = UnsafeIds("en", ["ja"], [("fr", "")])
    with pytest.raises(Sidecars):
        harness.run(monkeypatch, caplog, {1: {}}, service=service, to_end=True, download=download, lang=["ja"])
    assert [path.parent.parent for path in paths] == [temp, temp]


class SongService(RegionalService):
    """One song with timed lyrics under a suffix that a server set after the song was made."""

    def get_titles_cached(self) -> Any:
        song = Song("song-0001", harness.FakeService, "Name", "Artist", "Album", 1, synced_lyrics="[00:01.00]Line")
        song.lyrics_suffix = ".flac"
        return Album([song])


def test_a_song_with_a_bad_lyrics_suffix_keeps_its_audio_and_completes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    def download(tracks: Tracks, *args: Any, **kwargs: Any) -> None:
        tracks.audio[0].path = tmp_path / "a.flac"
        tracks.audio[0].path.write_bytes(b"audio")

    monkeypatch.setattr("unshackle.commands.dl.remux_music_tracks", lambda *a: None)
    monkeypatch.setattr("unshackle.commands.dl.tags.tag_file", lambda *a, **k: None)
    monkeypatch.setattr(config.directories, "downloads", tmp_path / "downloads")
    progress: list[dict] = []
    service = SongService("en", ["en"], [])
    harness.run(
        monkeypatch,
        caplog,
        {1: {}},
        service=service,
        to_end=True,
        download=download,
        progress_sink=progress.append,
        lang=["en"],
    )
    [saved] = [e["output_files"] for e in progress if "output_files" in e][-1]
    assert Path(saved).read_bytes() == b"audio"
    assert "'.flac' is not a lyrics suffix" in caplog.text


def test_a_post_script_that_removes_the_folder_leaves_the_next_file_of_the_song(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    """Two audio files of one song get two names, and each reaches its folder."""

    def download(tracks: Tracks, *args: Any, **kwargs: Any) -> None:
        for track in tracks.audio:
            track.path = tmp_path / f"{track.id}.flac"
            track.path.write_bytes(track.id.encode())

    taken: dict[str, bytes] = {}

    def dispatch(event: str, mode: str, context: dict[str, str], overrides: Any = ()) -> None:
        if mode == "file":
            path = Path(context["filepath"])
            taken[path.name] = path.read_bytes()
            path.unlink()
            path.parent.rmdir()

    monkeypatch.setattr("unshackle.commands.dl.remux_music_tracks", lambda *a: None)
    monkeypatch.setattr("unshackle.commands.dl.tags.tag_file", lambda *a, **k: None)
    monkeypatch.setattr("unshackle.commands.dl.dispatch", dispatch)
    monkeypatch.setattr(config.directories, "downloads", tmp_path / "downloads")
    monkeypatch.setattr(config, "output_template", {"songs": "{title}"})
    service = SongService("en", ["en", "fr"], [])
    harness.run(
        monkeypatch, caplog, {1: {}}, service=service, to_end=True, download=download, lang=["en", "fr"], no_lyrics=True
    )
    assert taken == {"Name.flac": b"en", "Name.2.flac": b"fr"}


def test_a_forced_track_does_not_hide_the_plain_track_a_region_means(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = RegionalService("ko", ["ko"], [("es", ""), ("es-ES", "forced"), ("fr", "")])
    assert run(monkeypatch, caplog, service, s_lang=["es-ES"])["subs"] == ["es"]


@pytest.mark.parametrize(
    ("subs", "flags", "expected"),
    [
        # -fs keeps a forced track that -sl names, even when no plain track has its language
        ([("en", "forced")], {"s_lang": ["en"], "forced_subs": True}, ["en-forced"]),
        ([("es", ""), ("es-ES", "forced")], {"s_lang": ["es-ES"], "forced_subs": True}, ["es", "es-ES-forced"]),
        # an SDH track cannot take the plain variant's place, and joins it as the same variant
        ([("en-US", ""), ("en", "sdh")], {"s_lang": ["en"]}, ["en-US", "en-sdh"]),
        ([("en-US", ""), ("en", "cc")], {"s_lang": ["en"]}, ["en-US", "en-cc"]),
        # -fsl matches across every forced track, so the result does not depend on -sl
        ([("es-ES", "forced"), ("es-419", "forced")], {"forced_s_lang": ["es"]}, ["es-ES-forced"]),
        (
            [("fr", ""), ("es-ES", "forced"), ("es-419", "forced")],
            {"s_lang": ["fr"], "forced_s_lang": ["es"]},
            ["es-ES-forced", "fr"],
        ),
        # -sl orig resolves to the title language
        ([("en-GB", ""), ("en-US", "")], {"s_lang": ["orig"]}, ["en-GB"]),
    ],
)
def test_subtitle_selection(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, subs: list, flags: dict, expected: list
) -> None:
    ids = run(monkeypatch, caplog, RegionalService("en-GB", ["ja"], subs), lang=["ja"], **flags)
    assert sorted(ids["subs"]) == expected


def test_a_forced_only_language_without_fs_is_reported_missing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = RegionalService("en", ["ja"], [("en", ""), ("es-419", ""), ("es-ES", "forced")])
    ids = run(monkeypatch, caplog, service, lang=["ja"], s_lang=["en", "es-ES"])
    assert "es-ES not found in subtitle tracks, continuing with: en" in caplog.text
    assert ids["subs"] == ["en"]


def test_a_missing_subtitle_language_continues_without_subtitles(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = RegionalService("en", ["ja"], [("en", "")])
    ids = run(monkeypatch, caplog, service, lang=["ja"], s_lang=["fr"])
    assert "fr not found in subtitle tracks, continuing without subtitles" in caplog.text
    assert ids["subs"] == []


def test_a_missing_orig_subtitle_is_reported_as_orig(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = RegionalService("ja", ["ja"], [("en", "")])
    ids = run(monkeypatch, caplog, service, s_lang=["orig", "en"])
    assert "orig not found in subtitle tracks, continuing with: en" in caplog.text
    assert ids["subs"] == ["en"]


def test_require_subs_fails_on_a_forced_track_that_is_dropped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = RegionalService("ja", ["ja"], [("en", "forced")])
    assert run(monkeypatch, caplog, service, require_subs=["en"]) == 1


def test_require_subs_counts_a_forced_track_that_fs_keeps(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = RegionalService("ja", ["ja"], [("en", "forced")])
    assert run(monkeypatch, caplog, service, require_subs=["en"], forced_subs=True)["subs"] == ["en-forced"]


def test_an_exclusion_removes_every_regional_form(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = RegionalService("ja", ["ja", "es-419", "es-ES"], [])
    assert run(monkeypatch, caplog, service, a_lang=["all", "-es"])["audio"] == ["ja"]


def test_the_meant_variant_does_not_depend_on_codec(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = RegionalService("ja", ["ja", "es-ES:EC3", "es-419"], [])
    ids = run(monkeypatch, caplog, service, a_lang=["es"], acodec=[Audio.Codec.AAC, Audio.Codec.EC3])
    assert ids["audio"] == ["es-ES:EC3"]


class RegionalVideoService(RegionalService):
    """A RegionalService whose one video is replaced by `videos`: SDR AVC tracks given as (id, language, height, kbps)."""

    def __init__(self, title_lang: str, videos: list[tuple[Any, ...]]) -> None:
        super().__init__(title_lang, [title_lang], [])
        self.videos = videos

    def get_tracks(self, title: Episode) -> Tracks:
        tracks = super().get_tracks(title)
        tracks.videos = [self.video(*row) for row in self.videos]
        return tracks

    def video(self, *row: Any) -> Video:
        id_, lang, height, kbps = row
        return Video(
            id_=id_,
            url=f"https://x/{id_}",
            language=lang,
            codec=Video.Codec.AVC,
            range_=Video.Range.SDR,
            width=height * 16 // 9,
            height=height,
            bitrate=kbps * 1000,
        )


# en means en-US, and the title has none, so a bare en or orig request takes both regional forms
MIXED = [("au480", "en-AU", 480, 900), ("gb720", "en-GB", 720, 2000)]
SAME_HEIGHT = [("au720", "en-AU", 720, 900), ("gb720", "en-GB", 720, 2000)]


@pytest.mark.parametrize("request_", [{"v_lang": ["en"]}, {}], ids=["vl-en", "orig"])
@pytest.mark.parametrize(
    ("videos", "flags", "expected"),
    [
        (MIXED, {}, "gb720"),
        (MIXED, {"quality": [1], "worst": True, "best_available": True}, "au480"),
        (SAME_HEIGHT, {"quality": [720]}, "gb720"),
        (SAME_HEIGHT, {"quality": [720], "worst": True}, "au720"),
    ],
    ids=["best", "lowest-resolution", "best-at-720", "worst-at-720"],
)
def test_the_regional_forms_of_one_request_rank_as_one_language(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    videos: list,
    flags: dict,
    expected: str,
    request_: dict,
) -> None:
    ids = run(monkeypatch, caplog, RegionalVideoService("en", videos), **request_, **flags)
    assert ids["video"] == [expected]


@pytest.mark.parametrize(
    ("v_lang", "expected"),
    [
        (["en-AU"], ["au480"]),
        (["en-GB", "en-AU"], ["gb720", "au480"]),
        (["en-AU", "en-GB"], ["au480", "gb720"]),
        (["all"], ["gb720", "au480"]),
    ],
)
def test_regional_tags_and_several_video_languages_keep_their_selection(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, v_lang: list, expected: list
) -> None:
    assert run(monkeypatch, caplog, RegionalVideoService("en", MIXED), v_lang=v_lang)["video"] == expected


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ({"v_lang": ["en", "fr"]}, ["gb720", "fr720"]),
        ({"v_lang": ["en", "orig"]}, ["gb720"]),
        ({"v_lang": ["en", "de"], "best_available": True}, ["gb720"]),
    ],
    ids=["two-languages", "orig-is-en", "missing-language-dropped"],
)
def test_each_video_request_gives_one_video_across_its_regional_tags(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, flags: dict, expected: list
) -> None:
    service = RegionalVideoService("en", [*MIXED, ("fr720", "fr-FR", 720, 1500)])
    assert run(monkeypatch, caplog, service, **flags)["video"] == expected


class HdrRegionalService(RegionalVideoService):
    """A RegionalVideoService of HEVC videos given as (id, language, range, width, height, kbps)."""

    def video(self, *row: Any) -> Video:
        id_, lang, range_, width, height, kbps = row
        return Video(
            id_=id_,
            url=f"https://x/{id_}",
            language=lang,
            codec=Video.Codec.HEVC,
            range_=Video.Range[range_],
            width=width,
            height=height,
            bitrate=kbps * 1000,
        )


class SelectedWithStandalone(harness.Selected):
    def __init__(self, tracks: Tracks) -> None:
        super().__init__(tracks)
        self.ids["standalone"] = [t.id for t in tracks.videos if not t.hybrid_base_only]


def run_hdr(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, videos: list, ranges: list, **flags: Any
) -> Any:
    harness.stub_hybrid(monkeypatch)
    monkeypatch.setattr(harness, "Selected", SelectedWithStandalone)
    service = HdrRegionalService("en", videos)
    range_ = [Video.Range[r] for r in ranges]
    return run(monkeypatch, caplog, service, quality=[2160], v_lang=["en"], range_=range_, **flags)


def test_hybrid_takes_the_best_dv_source_of_the_lowest_height_across_regional_tags(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    videos = [
        ("hdr", "en-AU", "HDR10", 3840, 2160, 8000),
        ("dv-au", "en-AU", "DV", 1920, 1080, 2000),
        ("dv-gb", "en-GB", "DV", 1920, 1080, 6000),
    ]
    assert run_hdr(monkeypatch, caplog, videos, ["HYBRID"])["video"] == ["hdr", "dv-gb"]


def test_generated_dv_takes_the_best_base_across_regional_tags(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    videos = [("hdr-au", "en-AU", "HDR10", 3840, 1600, 8000), ("hdr-gb", "en-GB", "HDR10", 3840, 2160, 8000)]
    assert run_hdr(monkeypatch, caplog, videos, ["HDR10"], generate_dv=True)["video"] == ["hdr-gb"]


@pytest.mark.parametrize(
    ("videos", "expected"),
    [
        (
            [
                ("hdr-au", "en-AU", "HDR10", 3840, 1600, 8000),
                ("hdr-gb", "en-GB", "HDR10", 3840, 2160, 8000),
                ("dv", "en-AU", "DV", 1920, 1080, 2000),
            ],
            ["hdr-gb"],
        ),
        (
            [
                ("hdr10p", "en-AU", "HDR10P", 3840, 2160, 8000),
                ("hdr-crop", "en-AU", "HDR10", 3840, 1600, 9000),
                ("dv", "en-AU", "DV", 1920, 1080, 2000),
            ],
            ["hdr10p"],
        ),
    ],
    ids=["regional-tags", "standalone-at-another-height"],
)
def test_a_standalone_range_beside_hybrid_does_not_add_a_hybrid_base(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, videos: list, expected: list
) -> None:
    class Planned(BaseException):
        def __init__(self, videos: list[Video], generate_dv: bool) -> None:
            self.base_ids = [v.id for v in hybrid_plan(videos, generate_dv)[0]]

    def stop_at_plan(videos: list[Video], generate_dv: bool) -> None:
        raise Planned(videos, generate_dv)

    monkeypatch.setattr("unshackle.core.mux_step.hybrid_plan", stop_at_plan)
    monkeypatch.setattr(Video, "normalize_vui", lambda self: None)
    with pytest.raises(Planned) as planned:
        run_hdr(monkeypatch, caplog, videos, ["HYBRID", "HDR10"], to_end=True, video_only=True)
    assert planned.value.base_ids == expected
