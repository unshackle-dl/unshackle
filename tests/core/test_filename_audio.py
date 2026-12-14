"""The filename_audio config key: which audio track names the file."""

from __future__ import annotations

import types
from pathlib import Path

import pytest

from tests.core.test_atmos_naming import TITLES
from unshackle.core.config import Config, config
from unshackle.core.tracks import Audio


def track(language: str, fmt: str, layout: str, joc: bool) -> types.SimpleNamespace:
    """A MediaInfo audio track with only the attributes the context builder reads."""
    return types.SimpleNamespace(
        language=language,
        format=fmt,
        channel_layout=layout,
        channellayout_original=None,
        format_additionalfeatures="JOC" if joc else None,
        joc=None,
    )


def dub_first(fmt: str = "E-AC-3", joc: bool = True) -> types.SimpleNamespace:
    """A file with a 2.0 dub first and the 5.1 original-language track second."""
    return types.SimpleNamespace(
        video_tracks=[],
        audio_tracks=[track("pl", fmt, "L R", False), track("en", fmt, "L R C LFE Ls Rs", joc)],
    )


def ac4(language: str, atmos: bool) -> Audio:
    extra = {"atmos": True} if atmos else None
    return Audio(
        id_=f"ac4-{language}-{atmos}", url="https://x/a", codec=Audio.Codec.AC4, language=language, extra=extra
    )


def audio_names(context: dict) -> tuple[str, str, str, str]:
    return context["audio"], context["audio_channels"], context["audio_full"], context["atmos"]


@pytest.mark.parametrize("kind", TITLES)
@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("original", ("DDP", "5.1", "DDP5.1", "Atmos")),
        ("first", ("DDP", "2.0", "DDP2.0", "")),
    ],
)
def test_the_mode_picks_the_track_that_names_the_file(monkeypatch, kind, mode, expected):
    monkeypatch.setattr(config, "filename_audio", mode)
    assert audio_names(TITLES[kind]().build_template_context(dub_first())) == expected


@pytest.mark.parametrize(("mode", "atmos"), [("original", "Atmos"), ("first", "")])
def test_first_reads_audio_atmos_of_the_first_track_only(monkeypatch, mode, atmos):
    """AC-4 shows no JOC in MediaInfo, so Atmos comes from the title track that leads the file."""
    monkeypatch.setattr(config, "filename_audio", mode)
    title = TITLES["movie"]()
    title.tracks.add([ac4("pl", atmos=False), ac4("en", atmos=True)])
    assert title.build_template_context(dub_first("AC-4", joc=False))["atmos"] == atmos


def test_first_takes_the_first_title_track_when_two_share_codec_and_language(monkeypatch):
    monkeypatch.setattr(config, "filename_audio", "first")
    title = TITLES["movie"]()
    title.tracks.add([ac4("pl", atmos=False), ac4("pl", atmos=True)])
    media_info = types.SimpleNamespace(
        video_tracks=[], audio_tracks=[track("pl", "AC-4", "L R", False), track("pl", "AC-4", "L R C LFE Ls Rs", False)]
    )
    assert title.build_template_context(media_info)["atmos"] == ""


def test_first_keeps_atmos_of_a_one_track_file_without_a_language_tag(monkeypatch, tmp_path: Path):
    """A file of one track is matched by its path, so its own language tag does not matter."""
    monkeypatch.setattr(config, "filename_audio", "first")
    title = TITLES["movie"]()
    atmos = ac4("en", atmos=True)
    atmos.path = tmp_path / "en.mp4"
    title.tracks.add(atmos)
    media_info = types.SimpleNamespace(
        general_tracks=[types.SimpleNamespace(complete_name=str(atmos.path))],
        video_tracks=[],
        audio_tracks=[track("und", "AC-4", "L R C LFE Ls Rs", False)],
    )
    assert title.build_template_context(media_info)["atmos"] == "Atmos"


def test_first_names_atmos_when_the_first_track_has_it(monkeypatch):
    monkeypatch.setattr(config, "filename_audio", "first")
    media_info = types.SimpleNamespace(
        video_tracks=[], audio_tracks=[track("pl", "E-AC-3", "L R C LFE Ls Rs", True), track("en", "AAC", "L R", False)]
    )
    assert audio_names(TITLES["movie"]().build_template_context(media_info)) == ("DDP", "5.1", "DDP5.1", "Atmos")


@pytest.mark.parametrize(("value", "read"), [("First", "first"), (None, "original")])
def test_config_reads_the_key_as_lowercase_text(value, read):
    assert Config(filename_audio=value).filename_audio == read


def test_an_unknown_value_names_the_file_as_original(monkeypatch):
    monkeypatch.setattr(config, "filename_audio", "frist")
    assert audio_names(TITLES["movie"]().build_template_context(dub_first())) == ("DDP", "5.1", "DDP5.1", "Atmos")
