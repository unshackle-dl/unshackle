"""archive list, archive remove and env clear on the completion archive."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from unshackle.commands import archive as archive_command
from unshackle.commands.archive import archive
from unshackle.commands.env import env
from unshackle.core.config import config
from unshackle.core.download_archive import ARCHIVE_DIR, ArchiveEntry, DownloadArchive

pytestmark = pytest.mark.unit

NAMED = ArchiveEntry("EXAMPLE", "example-1", 1080, "SDR", "H.264", "Example S01E01 Pilot")


@pytest.fixture(autouse=True)
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config.directories, "cache", tmp_path / "cache")
    monkeypatch.setattr(config.directories, "temp", tmp_path / "temp")
    monkeypatch.setattr(archive_command.Services, "get_tag", lambda value: {"ex": "EXAMPLE"}.get(value, value))
    return tmp_path / "cache"


def run(command: Any, *args: str) -> Result:
    return CliRunner().invoke(command, args)


def test_env_clear_cache_keeps_only_the_archive(cache: Path, caplog: pytest.LogCaptureFixture) -> None:
    DownloadArchive(cache).record([NAMED])
    (cache / "EXAMPLE").mkdir()
    (cache / "EXAMPLE" / "tokens.json").write_text("{}")
    (cache / "api_history.jsonl").write_text("{}")
    with caplog.at_level("INFO"):
        assert run(env, "clear", "cache").exit_code == 0
    assert [entry.name for entry in cache.iterdir()] == [ARCHIVE_DIR]
    assert DownloadArchive(cache).contains([NAMED])
    assert "Deleted 2 files" in caplog.messages


@pytest.mark.parametrize(("args", "folder"), [(("temp",), "temp"), (("cache", "ex"), "cache/EXAMPLE")])
def test_env_clear_of_another_folder_has_no_exception(tmp_path: Path, args: tuple[str, ...], folder: str) -> None:
    path = tmp_path / folder / ARCHIVE_DIR
    path.mkdir(parents=True)
    (path / "cli.jsonl").write_text("{}")
    assert run(env, "clear", *args).exit_code == 0
    assert not list((tmp_path / folder).iterdir())


def test_list_shows_each_title_with_its_variants(cache: Path) -> None:
    DownloadArchive(cache).record(
        [
            ArchiveEntry("EXAMPLE", "example-1", 2160, "DV", "H.265"),
            NAMED,
            ArchiveEntry("OTHER", 42, 720, "SDR", "H.264"),
        ]
    )
    lines = [line.strip() for line in run(archive, "list").output.splitlines()]
    assert lines == [
        "Example S01E01 Pilot  2160p DV H.265, 1080p SDR H.264",
        "EXAMPLE example-1",
        "",
        "720p SDR H.264",
        "OTHER 42",
        "",
    ]


@pytest.mark.parametrize("service", ["OTHER", "other"])
def test_list_filters_by_a_service_that_is_not_installed(cache: Path, service: str) -> None:
    DownloadArchive(cache).record([NAMED, ArchiveEntry("OTHER", 42, 720, "SDR", "H.264")])
    output = run(archive, "list", service).output
    assert "OTHER 42" in output and "EXAMPLE" not in output


def test_list_prints_hostile_text_as_text_and_a_long_id_on_one_line(cache: Path) -> None:
    long_id = "a1b2-" * 60
    DownloadArchive(cache).record(
        [ArchiveEntry("EXAMPLE", f"{long_id}\x1b[2K", 720, "SDR", "H.264", "[red]Ex\x1b[31mample\n[/]")]
    )
    output = run(archive, "list").output
    assert f"EXAMPLE {long_id}[2K\n" in output
    assert "[red]Ex[31mample[/]" in output
    assert run(archive, "remove", "EXAMPLE", f"{long_id}[2K").exit_code == 0


def test_list_of_an_empty_archive_is_one_line(cache: Path) -> None:
    result = run(archive, "list")
    assert result.exit_code == 0
    assert result.output.strip() == "No receipts in the completion archive"
    assert not cache.exists()


def test_list_of_a_service_without_receipts_names_the_service(cache: Path) -> None:
    DownloadArchive(cache).record([NAMED])
    result = run(archive, "list", "OTHER")
    assert result.exit_code == 0
    assert result.output.strip() == "No receipts of OTHER in the completion archive"


@pytest.mark.parametrize("args", [("list",), ("remove", "EXAMPLE", "example-1")])
def test_a_locked_archive_is_one_error_line(cache: Path, monkeypatch: pytest.MonkeyPatch, args: tuple) -> None:
    holder = DownloadArchive(cache)
    holder.record([NAMED])

    def impatient(path: Path) -> DownloadArchive:
        other = DownloadArchive(path)
        other.lock.timeout = 0
        return other

    monkeypatch.setattr(archive_command, "DownloadArchive", impatient)
    with holder.lock:
        result = run(archive, *args)
    assert result.exit_code == 1
    assert "Could not use the completion archive" in result.output
    assert holder.contains([NAMED])


@pytest.mark.parametrize("service", ["EXAMPLE", "example", "ex"])
def test_remove_deletes_every_variant_of_one_title(cache: Path, caplog: pytest.LogCaptureFixture, service: str) -> None:
    other = [
        ArchiveEntry("EXAMPLE", "example-2", 1080, "SDR", "H.264"),
        ArchiveEntry("OTHER", "example-1", 1080, "SDR", "H.264"),
    ]
    DownloadArchive(cache).record([NAMED, ArchiveEntry("EXAMPLE", "example-1", 720, "SDR", "H.264"), *other])
    with caplog.at_level("INFO"):
        assert run(archive, "remove", service, "example-1").exit_code == 0
    assert "Removed 2 receipts of example-1" in caplog.messages
    assert DownloadArchive(cache).entries() == other


def test_remove_matches_an_integer_id_and_an_id_with_a_leading_dash(cache: Path) -> None:
    DownloadArchive(cache).record(
        [ArchiveEntry("OTHER", 42, 720, "SDR", "H.264"), ArchiveEntry("OTHER", "-a1", 720, "SDR", "H.264")]
    )
    assert run(archive, "remove", "other", "42").exit_code == 0
    assert run(archive, "remove", "other", "--", "-a1").exit_code == 0
    assert DownloadArchive(cache).entries() == []


def test_list_and_remove_tell_two_ids_with_a_long_common_start_apart(cache: Path) -> None:
    first, second = (ArchiveEntry("OTHER", "a" * 2000 + end, 720, "SDR", "H.264") for end in "bc")
    DownloadArchive(cache).record([first, second])
    output = run(archive, "list").output
    assert f"OTHER {first.title_id}\n" in output and f"OTHER {second.title_id}\n" in output
    assert run(archive, "remove", "OTHER", str(first.title_id)).exit_code == 0
    assert DownloadArchive(cache).entries() == [second]


def test_remove_without_a_match_fails_and_writes_nothing(cache: Path) -> None:
    receipts = DownloadArchive(cache)
    receipts.record([NAMED])
    before = receipts.path.read_bytes()
    result = run(archive, "remove", "EXAMPLE", "b")
    assert result.exit_code == 1
    assert "No receipt of b on EXAMPLE" in result.output
    assert receipts.path.read_bytes() == before


def test_the_archives_of_api_keys_stay_out(cache: Path) -> None:
    scoped = DownloadArchive(cache, "api-" + "a" * 64)
    scoped.record([NAMED])
    assert "EXAMPLE" not in run(archive, "list").output
    assert run(archive, "remove", "EXAMPLE", "example-1").exit_code == 1
    assert scoped.contains([NAMED])
