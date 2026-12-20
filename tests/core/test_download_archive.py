"""Service-independent completion archive matching and persistence."""

import json
import os
from dataclasses import replace

import pytest

from unshackle.core.download_archive import PARTIAL_MODES, ArchiveEntry, DownloadArchive, archive_entries
from unshackle.core.titles import Episode, Movie
from unshackle.core.tracks import Tracks, Video


class EXAMPLE:
    pass


def episode(height=720, **video_options):
    title = Episode(id_="example-episode-1", service=EXAMPLE, title="Example", season=1, number=1)
    title.tracks = Tracks(
        Video(
            id_="video",
            url="https://example.invalid/video",
            language="en",
            height=height,
            width=height * 16 // 9 if height else None,
            codec=Video.Codec.AVC,
            range_=Video.Range.SDR,
            **video_options,
        )
    )
    return title


def test_exact_resolved_variant_not_requested_quality(tmp_path):
    archive = DownloadArchive(tmp_path)
    entries = archive_entries("EXAMPLE", episode(), {})
    assert not archive.contains(entries)
    archive.record(entries)
    assert DownloadArchive(tmp_path).contains(archive_entries("EXAMPLE", episode(), {}))
    for change in (
        {"quality": 1080},
        {"range": "DV"},
        {"codec": "H.265"},
        {"service": "EXAMPLE2"},
        {"title_id": "other-id"},
    ):
        assert not archive.contains([replace(entries[0], **change)])
    # A lower explicit request is also a distinct variant.
    assert not archive.contains([replace(entries[0], quality=480)])


def test_all_variants_must_be_recorded(tmp_path):
    archive = DownloadArchive(tmp_path)
    entries = archive_entries("EXAMPLE", episode(), {})
    higher = replace(entries[0], quality=1080)
    archive.record(entries)
    assert not archive.contains([*entries, higher])
    archive.record([higher])
    assert archive.contains([*entries, higher])


@pytest.mark.parametrize("mode", PARTIAL_MODES)
def test_partial_and_non_download_modes_never_check_or_record(mode):
    assert archive_entries("EXAMPLE", episode(), {mode: True}) == []


def test_unknown_video_metadata_never_matches():
    assert archive_entries("EXAMPLE", episode(height=None), {}) == []
    title = episode()
    for attribute in ("codec", "range"):
        old = getattr(title.tracks.videos[0], attribute)
        setattr(title.tracks.videos[0], attribute, None)
        assert archive_entries("EXAMPLE", title, {}) == []
        setattr(title.tracks.videos[0], attribute, old)
    title.id = {"unsupported": "id"}
    assert archive_entries("EXAMPLE", title, {}) == []


def test_scopes_and_typed_ids_do_not_cross(tmp_path):
    cli = DownloadArchive(tmp_path)
    first = DownloadArchive(tmp_path, "api-" + "a" * 64)
    second = DownloadArchive(tmp_path, "api-" + "b" * 64)
    entries = [ArchiveEntry("EXAMPLE", 1234, 720, "SDR", "H.264")]
    first.record(entries)
    assert first.contains(entries)
    assert not second.contains(entries)
    assert not cli.contains(entries)
    assert not first.contains([replace(entries[0], title_id="1234")])
    for scope in ("../cli", "api-unowned", "api-../../cli", "/tmp/receipt"):
        with pytest.raises(ValueError):
            DownloadArchive(tmp_path, scope)


def test_history_and_file_deletion_have_no_effect(tmp_path):
    archive = DownloadArchive(tmp_path)
    entries = archive_entries("EXAMPLE", episode(), {})
    output = tmp_path / "output.mkv"
    history = tmp_path / "api_history.jsonl"
    output.touch()
    history.touch()
    archive.record(entries)
    output.unlink()
    history.unlink()
    assert DownloadArchive(tmp_path).contains(entries)
    text = archive.path.read_text()
    assert "output.mkv" not in text and "api_history" not in text


def test_existing_reader_observes_another_writer(tmp_path):
    archive = DownloadArchive(tmp_path)
    first = ArchiveEntry("EXAMPLE", "episode-1", 720, "SDR", "H.264")
    second = replace(first, title_id="episode-2")
    archive.record([first])
    assert archive.contains([first])
    assert not archive.contains([second])
    DownloadArchive(tmp_path).record([second])
    assert archive.contains([first, second])


OLD_ROW = b'{"version": 1, "service": "EXAMPLE", "title_id": "example-episode-1", "quality": 720, "range": "SDR", "codec": "H.264"}\n'


def test_the_title_name_is_stored_but_does_not_take_part_in_a_match(tmp_path):
    archive = DownloadArchive(tmp_path)
    (entry,) = archive_entries("EXAMPLE", episode(), {})
    archive.record([entry])
    assert [receipt.name for receipt in archive.entries()] == ["Example S01E01"]
    for other in (replace(entry, name="Renamed"), replace(entry, name=None)):
        assert other == entry and hash(other) == hash(entry)
        assert DownloadArchive(tmp_path).contains([other])


def test_the_name_of_a_movie_has_its_year():
    movie = Movie(id_="example-movie-1", service=EXAMPLE, name="Example", year=2020)
    movie.tracks = episode().tracks
    assert archive_entries("EXAMPLE", movie, {})[0].name == "Example (2020)"


def test_a_receipt_without_a_name_matches_and_is_not_written_twice(tmp_path):
    archive = DownloadArchive(tmp_path)
    archive.path.parent.mkdir()
    archive.path.write_bytes(OLD_ROW)
    entries = archive_entries("EXAMPLE", episode(), {})
    assert archive.contains(entries)
    archive.record(entries)
    assert archive.path.read_bytes() == OLD_ROW
    assert archive.entries() == entries
    assert archive.remove("EXAMPLE", "example-episode-1") == 1


def test_remove_keeps_every_other_line_byte_for_byte(tmp_path):
    archive = DownloadArchive(tmp_path)
    archive.path.parent.mkdir()
    unknown = [
        b"\n",
        OLD_ROW.replace(b": 1,", b": 2,"),
        OLD_ROW.replace(b'"SDR"', b"[]"),
        OLD_ROW.replace(b"}", b', "extra": 1}'),
        b"\xff\xfe corrupt\r\n",
        b"[1]\n",
        b"[" * 100_000 + b"\n",
        b'{"version": 1, "service": "EXAM',
    ]
    archive.path.write_bytes(b"".join([*unknown[:3], OLD_ROW, *unknown[3:]]))
    assert len(archive.entries()) == 1
    assert archive.remove("EXAMPLE", "example-episode-1") == 1
    assert archive.path.read_bytes() == b"".join(unknown)
    assert archive.remove("EXAMPLE", "example-episode-1") == 0
    entries = archive_entries("EXAMPLE", episode(), {})
    archive.record(entries)
    assert DownloadArchive(tmp_path).contains(entries)


def test_an_open_archive_sees_a_removal_and_records_again(tmp_path):
    archive = DownloadArchive(tmp_path)
    entries = archive_entries("EXAMPLE", episode(), {})
    archive.record(entries)
    assert archive.contains(entries)
    assert DownloadArchive(tmp_path).remove("EXAMPLE", "example-episode-1") == 1
    assert not archive.contains(entries)
    archive.record(entries)
    assert DownloadArchive(tmp_path).contains(entries)


def test_a_failed_rewrite_leaves_the_archive_whole(tmp_path, monkeypatch):
    archive = DownloadArchive(tmp_path)
    archive.record(archive_entries("EXAMPLE", episode(), {}))
    before = archive.path.read_bytes()

    def fail(*args):
        assert archive.lock.is_locked
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="disk full"):
        archive.remove("EXAMPLE", "example-episode-1")
    assert archive.path.read_bytes() == before


@pytest.mark.skipif(os.name == "nt", reason="symlink creation needs privileges on Windows")
def test_remove_keeps_a_symlinked_archive_and_its_mode(tmp_path):
    archive = DownloadArchive(tmp_path / "cache")
    synced = tmp_path / "synced.jsonl"
    synced.write_bytes(OLD_ROW)
    synced.chmod(0o600)
    archive.path.parent.mkdir(parents=True)
    archive.path.symlink_to(synced)
    assert archive.remove("EXAMPLE", "example-episode-1") == 1
    assert archive.path.is_symlink()
    assert synced.read_bytes() == b"" and synced.stat().st_mode & 0o777 == 0o600


def test_a_receipt_row_keeps_version_1(tmp_path):
    archive = DownloadArchive(tmp_path)
    archive.record(archive_entries("EXAMPLE", episode(), {}))
    assert json.loads(archive.path.read_text()) == {
        **json.loads(OLD_ROW),
        "name": "Example S01E01",
    }
