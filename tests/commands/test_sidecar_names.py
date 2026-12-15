"""Sidecar subtitle names: one file per track, with a language tag that media servers read."""

from __future__ import annotations

from pathlib import Path

import pytest

from unshackle.commands.dl import dl
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.tracks import Subtitle

VTT = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nfrom vtt\n"
TTML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<tt xmlns="http://www.w3.org/ns/ttml" xml:lang="en"><body><div>'
    '<p begin="00:00:01.000" end="00:00:02.000">from ttml</p></div></body></tt>'
)


@pytest.fixture(autouse=True)
def temp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config.directories, "temp", tmp_path / "temp")
    monkeypatch.setattr(binaries, "SubtitleEdit", None)


def subtitle(folder: Path, id_: str, language: str, codec: Subtitle.Codec, text: str, **flags: bool) -> Subtitle:
    track = Subtitle(id_=id_, url=f"https://x.example/{id_}", language=language, codec=codec, **flags)
    track.path = folder / f"{id_}.{codec.extension}"
    track.path.write_text(text, "utf8")
    return track


def write(tmp_path: Path, subtitles: list[Subtitle], sidecar_format: str = "srt") -> list[tuple[str, str]]:
    out = tmp_path / "out"
    out.mkdir()
    paths = dl.__new__(dl).output_subtitle_sidecars(subtitles, "Movie.2020", out, sidecar_format)
    assert sorted(paths) == sorted(out.iterdir())
    return [(p.name, p.read_text("utf8")) for p in paths]


def test_two_plain_tracks_of_one_language_keep_both_files(tmp_path: Path) -> None:
    main, notes = "1\n00:00:01,000 --> 00:00:02,000\nmain\n", "1\n00:00:01,000 --> 00:00:02,000\nnotes\n"
    tracks = [
        subtitle(tmp_path, "main", "en", Subtitle.Codec.SubRip, main),
        subtitle(tmp_path, "commentary", "en", Subtitle.Codec.SubRip, notes),
    ]
    tracks[1].name = "Commentary"
    assert write(tmp_path, tracks) == [("Movie.2020.en.srt", main), ("Movie.2020.2.en.srt", notes)]


def test_two_codecs_converted_to_srt_keep_both_files(tmp_path: Path) -> None:
    tracks = [
        subtitle(tmp_path, "vtt", "en", Subtitle.Codec.WebVTT, VTT),
        subtitle(tmp_path, "ttml", "en", Subtitle.Codec.TimedTextMarkupLang, TTML),
    ]
    files = write(tmp_path, tracks)
    assert [name for name, _ in files] == ["Movie.2020.en.srt", "Movie.2020.2.en.srt"]
    assert [("from vtt" in text, "from ttml" in text) for _, text in files] == [(True, False), (False, True)]


def test_the_language_tag_is_the_primary_subtag_unless_a_media_server_reads_the_variant(tmp_path: Path) -> None:
    cases = [
        ("en-US", {}, "Movie.2020.en.srt"),
        ("en-GB", {}, "Movie.2020.2.en.srt"),
        ("en-AU", {}, "Movie.2020.3.en.srt"),
        ("en-US", {"forced": True}, "Movie.2020.en.forced.srt"),
        ("en-GB", {"forced": True}, "Movie.2020.2.en.forced.srt"),
        ("en-US", {"sdh": True}, "Movie.2020.en.sdh.srt"),
        ("es-ES", {}, "Movie.2020.es.srt"),
        ("es-419", {}, "Movie.2020.es-419.srt"),
        ("es-MX", {}, "Movie.2020.es-MX.srt"),
        ("de-DE", {}, "Movie.2020.de.srt"),
        ("pt-BR", {}, "Movie.2020.pt-BR.srt"),
        ("pt-PT", {}, "Movie.2020.pt.srt"),
        ("fr-CA", {}, "Movie.2020.fr-CA.srt"),
        ("zh-Hant-TW", {}, "Movie.2020.zh-Hant.srt"),
        ("zh-TW", {}, "Movie.2020.zh-TW.srt"),
        ("zh-HK", {}, "Movie.2020.zh-HK.srt"),
        ("zh-Hans", {}, "Movie.2020.zh-Hans.srt"),
        ("cmn-Hant", {}, "Movie.2020.2.zh-Hant.srt"),
        ("und", {}, "Movie.2020.und.srt"),
    ]
    tracks = [
        subtitle(tmp_path, f"s{n}", lang, Subtitle.Codec.SubRip, f"s{n}", **flags)
        for n, (lang, flags, _) in enumerate(cases)
    ]
    assert write(tmp_path, tracks) == [(name, f"s{n}") for n, (_, _, name) in enumerate(cases)]
    assert [str(t.language) for t in tracks][:2] == ["en-US", "en-GB"]
