"""Tracks.mux with text that mkvmerge reads as the name of an options file or as an option."""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from unshackle.commands.dl import dl
from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.titles import Movie
from unshackle.core.tracks import Attachment, Subtitle, Tracks
from unshackle.core.utils.tags import apply_tags


@pytest.fixture(autouse=True)
def temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr(config.directories, "temp", folder)
    return folder


def make_tracks(folder: Path, **attachment: str) -> Tracks:
    subtitle = Subtitle(url="https://x.example/s", language="en", codec=Subtitle.Codec.SubRip, id_="s")
    subtitle.path = folder / "s.srt"
    subtitle.path.write_text("1\n00:00:01,000 --> 00:00:02,000\nhello\n", "utf8")
    cover = folder / "cover.png"
    cover.write_bytes(b"\x89PNG\r\n\x1a\n")
    return Tracks([subtitle]) + Attachment(cover, **attachment)


def read_back(output: Path) -> list[str]:
    """The title of a muxed file, and the name, MIME type and description of its one attachment."""
    found = json.loads(subprocess.run([str(binaries.MKVToolNix), "-J", str(output)], capture_output=True).stdout)
    [attached] = found["attachments"]
    return [
        found["container"]["properties"]["title"],
        *(attached[key] for key in ("file_name", "content_type", "description")),
    ]


def mux_with_options(monkeypatch: pytest.MonkeyPatch, tracks: Tracks, title: str) -> tuple[list[str], list[str]]:
    """The mkvmerge command and the content of its options file, which the mux deletes after the run."""
    seen: list[tuple[list[str], list[str]]] = []

    class Stop(Exception):
        pass

    def fake_popen(args: list[str], **_: Any) -> None:
        seen.append((args, json.loads(Path(args[1].removeprefix("@")).read_text("utf8"))))
        raise Stop

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(binaries, "MKVToolNix", Path("mkvmerge"))
    with pytest.raises(Stop):
        tracks.mux(title, delete=False)
    return seen[0]


@pytest.mark.parametrize(
    ("title", "attachment", "option", "value"),
    [
        ("@nofile é", {}, "--title", "@nofile é"),
        ("Title", {"description": "@d"}, "--attachment-description", "@d"),
        ("Title", {"mime_type": "@m"}, "--attachment-mime-type", "@m"),
        ("Title", {"name": "@n"}, "--attachment-name", "@n"),
    ],
)
def test_text_with_a_leading_at_goes_through_an_options_file(
    temp: Path, monkeypatch: pytest.MonkeyPatch, title: str, attachment: dict[str, str], option: str, value: str
) -> None:
    command, options = mux_with_options(monkeypatch, make_tracks(temp, **attachment), title)

    options_file = Path(command[1].removeprefix("@"))
    assert command == ["mkvmerge", f"@{options_file}"]
    assert options_file.parent == temp and options_file.suffix == ".json" and not options_file.exists()
    assert options[0] == "--no-date" and options[-1] == "--gui-mode"
    assert options[options.index(option) + 1] == value


def test_other_text_keeps_the_plain_command_line(temp: Path, mux_args: Callable[..., list[str]]) -> None:
    command = mux_args(make_tracks(temp, description="a @ b"), title="A @title")

    assert command[:2] == ["mkvmerge", "--no-date"]
    assert command[command.index("--title") + 1] == "A @title"


def test_a_relative_output_with_a_leading_at_reaches_the_tools_as_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    commands: list[list[Any]] = []

    def fake_run(args: list[Any], **_: Any) -> subprocess.CompletedProcess[str]:
        commands.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(binaries, "MKVToolNix", Path("mkvmerge"))
    monkeypatch.setattr(binaries, "Mkvpropedit", Path("mkvpropedit"))
    command = dl.__new__(dl)
    command.log = logging.getLogger("dl")
    movie = Movie(id_="movie-0001", service=type("EXAMPLE", (), {}), name="@Movie", year=2024)
    media_info: Any = SimpleNamespace(general_tracks=[SimpleNamespace(duration=600_000)])

    (tmp_path / "@Show").mkdir()

    command.write_sample(Path("@Movie.mkv"), movie, media_info)
    command.write_sample(Path("@Show/@Movie.mkv"), movie, media_info)
    apply_tags(Path("@Movie.mkv"), {"TMDB": "1"})

    commands = [[str(arg) for arg in args] for args in commands]
    assert not [arg for args in commands for arg in args if arg.startswith("@")]
    assert commands[0][-1] == commands[2][1] == str(tmp_path / "@Movie.mkv")
    assert Path(commands[1][3]).parent == tmp_path / "@Show" / "Sample"


option_forms = pytest.mark.parametrize(
    ("text", "written"),
    [
        ("--gui-mode", " --gui-mode"),
        ("-q", " -q"),
        ("--help", " --help"),
        ("-?", " -?"),
        ("-2", "-2"),
        ("---", "---"),
        ("--gui-mode a", "--gui-mode a"),
        (" --gui-mode", " --gui-mode"),
    ],
)


@option_forms
def test_a_value_cannot_be_an_option(temp: Path, mux_args: Callable[..., list[str]], text: str, written: str) -> None:
    command = mux_args(make_tracks(temp, name=text, mime_type=text, description=text), title=text)

    for option in ("--title", "--attachment-name", "--attachment-mime-type", "--attachment-description"):
        assert command[command.index(option) + 1] == written


@pytest.mark.skipif(not binaries.MKVToolNix, reason="needs mkvmerge")
@option_forms
def test_mkvmerge_writes_a_value_with_the_form_of_an_option(temp: Path, text: str, written: str) -> None:
    tracks = make_tracks(temp, name=text, mime_type=text, description=text)

    output, returncode, errors = tracks.mux(text, delete=False)

    assert (returncode, errors) == (0, [])
    assert read_back(output) == [written] * 4


@pytest.mark.skipif(not binaries.MKVToolNix, reason="needs mkvmerge")
def test_mkvmerge_writes_the_text_as_it_is(temp: Path) -> None:
    tracks = make_tracks(temp, name="@name", mime_type="@type/x", description="@description")

    output, returncode, errors = tracks.mux("@nofile é", delete=False)

    assert (returncode, errors) == (0, [])
    assert read_back(output) == ["@nofile é", "@name", "@type/x", "@description"]
    assert not list(temp.glob("*.json"))
