"""Commands import on first use: a run pays only for its own command, and a broken one stops only itself."""

from __future__ import annotations

import logging
import re
import subprocess
import sys
from pathlib import Path

import click
import pytest
from click.shell_completion import ShellComplete
from click.testing import CliRunner

from unshackle.core import commands
from unshackle.core.__main__ import main

pytestmark = pytest.mark.unit

BAD = """\
from pathlib import Path

with Path(__file__).with_suffix(".ran").open("a") as f:
    f.write("x")
raise ImportError("boom")
"""

RECORD_COMMAND_FILES = """\
import sys
from pathlib import Path

files = []
sys.addaudithook(lambda event, args: files.append(getattr(args[0], "co_filename", "")) if event == "exec" else None)
from unshackle.core.__main__ import main

main(sys.argv[1:], standalone_mode=False)
print("RAN", *sorted({Path(f).stem for f in files if Path(f).parent.name == "commands"}))
"""

DOWNLOAD_WITHOUT_THE_SERVER = """\
import gzip, sys
from pathlib import Path
from types import SimpleNamespace

import unshackle.commands.dl
from unshackle.core.manifests.segment_pipeline import Engine, inflate_gzip

segment = Path(sys.argv[1])
segment.write_bytes(gzip.compress(b"clear"))
inflate_gzip(segment)
assert segment.read_bytes() == b"clear"
Engine().job(SimpleNamespace(cursor=0, resumes=False), segment)
print("MERGE", *sorted(m for m in sys.modules if m.startswith("unshackle.core.api")))

import unshackle.core.api.compression, unshackle.core.api.sanitize
print("REMOTE", *sorted(m for m in sys.modules if m.startswith("unshackle.core.api.")))
"""

SERVE_LOADS = """\
import sys
import click
from unshackle.core.__main__ import main

main.get_command(click.Context(main), "serve")
print(*(m for m in sys.argv[1:] if m not in sys.modules))
"""

JOB_LOADS = """\
import sys

import unshackle.core.api.download_worker
import unshackle.commands.dl

def loaded():
    return sorted({m.split(".")[0] for m in sys.modules} & set(sys.argv[1:]))


print("START", *loaded())

from pywidevine import Cdm
from unshackle.core.cdm.detect import is_remote_cdm

assert not is_remote_cdm(Cdm.__new__(Cdm))
print("WIDEVINE", *loaded())
"""

GOOD = """\
import click


@click.command()
def good_one():
    click.echo("good ran")
"""


@pytest.fixture
def group(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> commands.Commands:
    """A group of one good command and five that fail to load in different ways."""
    folder = tmp_path / "example_commands"
    folder.mkdir()
    sources = {
        "bad": BAD,
        "exits": "raise SystemExit('gone')\n",
        "good_one": GOOD,
        "nameless": "",
        "none": "none = None\n",
        "plain": "def plain(): pass\n",
    }
    for stem, source in sources.items():
        (folder / f"{stem}.py").write_text(source)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setitem(sys.modules, "example_commands", None)
    monkeypatch.setattr(commands, "COMMANDS", {stem: folder / f"{stem}.py" for stem in sources})
    monkeypatch.setattr(commands, "LOADED", {})
    return commands.Commands(name="unshackle")


def fresh_python(source: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run source in its own process: in this one, other tests have imported every module."""
    return subprocess.run(
        [sys.executable, "-c", source, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


@pytest.mark.parametrize("args", [["util", "--help"], ["tunnel-test", "--help"]])
def test_a_run_imports_only_its_own_command(args: list[str]) -> None:
    run = fresh_python(RECORD_COMMAND_FILES, *args)
    assert run.stdout.splitlines()[-1:] == [f"RAN {args[0].replace('-', '_')}"], run.stderr


def test_dl_and_a_rest_job_load_no_subtitle_or_cdm_library_before_they_need_it() -> None:
    libraries = ["pycaption", "subby", "pysubs2", "subtitle_filter", "pywidevine", "pyplayready"]
    run = fresh_python(JOB_LOADS, *libraries)
    assert run.stdout.splitlines()[-2:] == ["START", "WIDEVINE pywidevine"], run.stderr


def test_core_imports_the_cdm_libraries_by_their_top_package() -> None:
    """In two threads, a first import of a submodule and one of its package wait for each other and one of them fails."""
    submodule = re.compile(r"^\s*(?:from|import) (?:pywidevine|pyplayready)\.(?!license_protocol_pb2)", re.M)
    core = Path(commands.__file__).parent
    assert [f.name for f in core.rglob("*.py") if submodule.search(f.read_text("utf-8"))] == []


def test_a_download_does_not_import_the_rest_server(tmp_path: Path) -> None:
    """Two threads of a remote run import compression and sanitize at once: a package that imports more deadlocks."""
    run = fresh_python(DOWNLOAD_WITHOUT_THE_SERVER, str(tmp_path / "0000.mp4"))
    assert run.stdout.splitlines()[-2:] == [
        "MERGE",
        "REMOTE unshackle.core.api.compression unshackle.core.api.sanitize",
    ], run.stderr


def test_serve_loads_the_request_code_at_start() -> None:
    """An update of the checkout under a running server must not reach a module that a request imports."""
    run = fresh_python(SERVE_LOADS, "unshackle.commands.dl", "unshackle.commands.env", "unshackle.core.remote_service")
    assert (run.returncode, run.stdout.splitlines()[-1:]) == (0, [""]), run.stdout + run.stderr


@pytest.mark.parametrize("name", ["good-one", "good_one"])
def test_a_good_command_runs_beside_broken_ones(group: commands.Commands, name: str) -> None:
    result = CliRunner().invoke(group, [name])
    assert (result.exit_code, result.output) == (0, "good ran\n")


@pytest.mark.parametrize("args", [[], ["--help"], ["-q", "1080", "sub"]])
@pytest.mark.parametrize(
    "name, reason",
    [
        ("bad", "bad: failed to import - ImportError: boom"),
        ("exits", "exits: failed to import - SystemExit: gone"),
        ("nameless", "nameless: no object named 'nameless' found"),
        ("none", "none: 'none' is not a click command"),
        ("plain", "plain: 'plain' is not a click command"),
    ],
)
def test_a_broken_command_gives_one_error_line(
    group: commands.Commands, caplog: pytest.LogCaptureFixture, name: str, reason: str, args: list[str]
) -> None:
    caplog.set_level(logging.DEBUG, logger="commands")
    result = CliRunner().invoke(group, [name, *args], standalone_mode=False)
    assert result.exit_code == 1 and isinstance(result.exception, click.ClickException)
    message = result.exception.format_message()
    assert message.startswith(reason) and "\n" not in message
    assert [str(r.exc_info[1]) for r in caplog.records if r.exc_info] == [message]


def test_an_unknown_command_is_named(group: commands.Commands) -> None:
    result = CliRunner().invoke(group, ["other"])
    assert result.exit_code == 1 and "Unable to find command by the name 'other'" in result.output


def test_group_help_lists_a_broken_command_with_its_error(group: commands.Commands) -> None:
    result = CliRunner().invoke(group, ["--help"])
    assert result.exit_code == 0
    assert all(name in result.output for name in ("bad", "exits", "good-one", "nameless", "none", "plain"))
    assert result.output.count("ImportError: boom") == 1


def test_completion_survives_a_broken_command(group: commands.Commands) -> None:
    complete = ShellComplete(group, {}, "unshackle", "_UNSHACKLE_COMPLETE")
    names = ["bad", "exits", "good-one", "nameless", "none", "plain"]
    assert [item.value for item in complete.get_completions([], "")] == names
    assert complete.get_completions(["bad"], "") == []


def test_a_broken_command_file_runs_once(group: commands.Commands) -> None:
    ctx = click.Context(group)
    group.get_command(ctx, "bad")
    group.get_command(ctx, "bad")
    assert commands.COMMANDS["bad"].with_suffix(".ran").read_text() == "x"


def test_the_cli_help_lists_every_command_file() -> None:
    result = CliRunner().invoke(main, ["--help"])
    names = {path.stem.replace("_", "-") for path in Path(commands.__file__).parents[1].glob("commands/*.py")}
    assert main.list_commands(click.Context(main)) == sorted(names - {"--init--"})
    assert all(f" {name} " in click.unstyle(result.output) for name in names - {"--init--"})
    assert "failed to import" not in result.output


def test_a_library_that_a_command_cannot_import_gives_one_line(monkeypatch: pytest.MonkeyPatch) -> None:
    def run() -> None:
        raise ModuleNotFoundError("No module named 'pywidevine'")

    monkeypatch.setitem(commands.LOADED, "kv", click.Command("kv", callback=run))
    error = CliRunner().invoke(main, ["kv"], standalone_mode=False).exception
    assert isinstance(error, click.ClickException)
    assert error.message == "kv: failed to import - ModuleNotFoundError: No module named 'pywidevine'"
