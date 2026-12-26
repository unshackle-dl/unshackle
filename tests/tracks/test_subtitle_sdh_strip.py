"""``strip_hearing_impaired`` fallback path (``tracks/subtitle.py``).

Pins the filter-subs fallback's warn-and-continue branch: an invalid subtitle file must
log a warning and return, not crash (it previously raised AttributeError via a
nonexistent ``self.log``).
"""

from __future__ import annotations

import logging
import sys

import pytest
import subby
import subtitle_filter

from unshackle.commands.dl import strip_or_drop
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.tracks import Tracks
from unshackle.core.tracks.subtitle import Subtitle

SRT_SAMPLE = """1
00:00:01,000 --> 00:00:02,000
Hello
"""


@pytest.fixture()
def srt_track(tmp_path):
    path = tmp_path / "sub.srt"
    path.write_text(SRT_SAMPLE, encoding="utf-8")
    sub = Subtitle(url="https://example.test/x", language="en", codec=Subtitle.Codec.SubRip)
    sub.path = path
    return sub


def test_invalid_subtitle_warns_and_continues(srt_track, monkeypatch, caplog):
    monkeypatch.setattr(binaries, "SubtitleEdit", None)
    monkeypatch.setattr(config, "subtitle", {"sdh_method": "auto"}, raising=False)

    def broken(*args, **kwargs):
        raise RuntimeError("subby unavailable")

    monkeypatch.setattr(subby, "CommonIssuesFixer", broken)

    def invalid(path):
        raise OSError(f"{path} is not valid subtitle file")

    monkeypatch.setattr(subtitle_filter, "Subtitles", invalid)

    with caplog.at_level("WARNING", logger="Subtitle"):
        srt_track.strip_hearing_impaired()

    assert any("Failed to strip SDH" in r.message for r in caplog.records)


def test_other_oserror_still_raises(srt_track, monkeypatch):
    monkeypatch.setattr(binaries, "SubtitleEdit", None)
    monkeypatch.setattr(config, "subtitle", {"sdh_method": "auto"}, raising=False)

    def broken(*args, **kwargs):
        raise RuntimeError("subby unavailable")

    monkeypatch.setattr(subby, "CommonIssuesFixer", broken)

    def denied(path):
        raise PermissionError("permission denied")

    monkeypatch.setattr(subtitle_filter, "Subtitles", denied)

    with pytest.raises(PermissionError):
        srt_track.strip_hearing_impaired()


SDH_VTT = """WEBVTT

00:00:01.000 --> 00:00:02.000
He said: run.

00:00:03.000 --> 00:00:04.000
Dr. Smith: Note: it works.

00:00:05.000 --> 00:00:06.000
{\\an8}[THUNDER]

00:00:07.000 --> 00:00:08.000
MEET ME AT 10:00

00:00:09.000 --> 00:00:10.000
[MUSIC PLAYING]
"""


def cue_texts(sub: Subtitle) -> list[str]:
    assert sub.path is not None
    return [block.split("\n", 2)[2] for block in sub.path.read_text(encoding="utf-8").strip().split("\n\n")]


@pytest.fixture()
def vtt_track(tmp_path, monkeypatch):
    monkeypatch.setattr(binaries, "SubtitleEdit", None)
    monkeypatch.setattr(config, "subtitle", {"sdh_method": "auto"}, raising=False)
    path = tmp_path / "sub.vtt"
    path.write_text(SDH_VTT, encoding="utf-8")
    sub = Subtitle(url="https://example.test/x", language="en", codec=Subtitle.Codec.WebVTT)
    sub.path = path
    return sub


SDH_TTML = (
    '<tt xmlns="http://www.w3.org/ns/ttml" xml:lang="en"><body><div>'
    + "".join(
        f'<p begin="00:00:{2 * i + 1:02}.000" end="00:00:{2 * i + 2:02}.000">{text}</p>'
        for i, text in enumerate(
            ["He said: run.", "Dr. Smith: Note: it works.", "[THUNDER]", "MEET ME AT 10:00", "[MUSIC PLAYING]"]
        )
    )
    + "</div></body></tt>"
)


@pytest.mark.parametrize("method", ["auto", "subby"])
@pytest.mark.parametrize(
    "codec, text",
    [(Subtitle.Codec.WebVTT, SDH_VTT), (Subtitle.Codec.TimedTextMarkupLang, SDH_TTML)],
    ids=["vtt", "ttml"],
)
def test_subby_strips_a_non_srt_track_and_keeps_the_dialogue(vtt_track, monkeypatch, method, codec, text):
    monkeypatch.setattr(config, "subtitle", {"sdh_method": method}, raising=False)
    vtt_track.codec = codec
    vtt_track.path.write_text(text, encoding="utf-8")

    vtt_track.strip_hearing_impaired()

    assert vtt_track.codec == Subtitle.Codec.SubRip
    assert cue_texts(vtt_track) == ["He said: run.", "Dr. Smith: Note: it works.", "MEET ME AT 10:00"]


def test_auto_falls_back_to_filter_subs_when_subby_fails(vtt_track, monkeypatch):
    calls = []

    def broken(*args, **kwargs):
        calls.append(args)
        raise RuntimeError("subby unavailable")

    monkeypatch.setattr(subby, "SDHStripper", broken)
    vtt_track.path.write_text(
        "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n[MUSIC]\n\n00:00:03.000 --> 00:00:04.000\nPlain line.\n",
        encoding="utf-8",
    )
    vtt_track.strip_hearing_impaired()
    assert (len(calls), cue_texts(vtt_track)) == (1, ["Plain line."])


@pytest.mark.parametrize("track", ["srt_track", "vtt_track"])
def test_a_subby_that_cannot_be_imported_stops_the_strip(track, monkeypatch, request):
    sub = request.getfixturevalue(track)
    monkeypatch.setattr(binaries, "SubtitleEdit", None)
    monkeypatch.setattr(config, "subtitle", {"sdh_method": "auto"}, raising=False)

    def broken(self):
        raise ImportError("subby")

    monkeypatch.setattr(Subtitle, "strip_with_subby", broken)
    with pytest.raises(ImportError, match="subby"):
        sub.strip_hearing_impaired()


def test_a_subby_that_cannot_be_imported_keeps_the_subtitle(srt_track, monkeypatch):
    monkeypatch.setattr(binaries, "SubtitleEdit", None)
    monkeypatch.setattr(config, "subtitle", {"sdh_method": "auto"}, raising=False)
    monkeypatch.setitem(sys.modules, "subby", None)
    tracks = Tracks([srt_track])

    with pytest.raises(ImportError, match="subby"):
        strip_or_drop(tracks, [srt_track], logging.getLogger("test"))
    assert tracks.subtitles == [srt_track]
    assert srt_track.path.exists()
