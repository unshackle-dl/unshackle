"""Exercise the real selection, publication and completion loop with an in-memory service."""

import contextlib
import errno
import gc
import inspect
import logging
import sys
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import click
import pytest
import requests

from tests.core.key_resolver import decrypt_with_a_bad_vault_key
from unshackle.commands.dl import dl, with_title_failure
from unshackle.commands.env import clear_directory
from unshackle.core import process_exit
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED, DOWNLOAD_LICENCE_ONLY
from unshackle.core.dl_options import DEFAULT_DOWNLOAD_PARAMS
from unshackle.core.download_archive import DownloadArchive
from unshackle.core.drm import verify
from unshackle.core.run_plan import RunStopped
from unshackle.core.title_source import TitleSource
from unshackle.core.titles import Episode, Series
from unshackle.core.tracks import Audio, Tracks, Video
from unshackle.core.utils.subprocess import ToolFailed, run_tool
from unshackle.core.vaults import Vaults


class EXAMPLE(TitleSource):
    NO_SUBTITLES = True

    def __init__(self, height=720, count=1):
        self.height = height
        self.count = count
        self.session = requests.Session()
        self.ctx = None

    def authenticate(self, *args):
        pass

    def get_titles(self):
        return Series(
            Episode(id_=f"example-episode-{n}", service=EXAMPLE, title="Example", season=1, number=n, language="en")
            for n in range(1, self.count + 1)
        )

    def get_tracks(self, title):
        return Tracks(
            [
                Video(
                    id_=f"v-{title.number}",
                    url="https://example.invalid/video",
                    language="en",
                    codec=Video.Codec.AVC,
                    range_=Video.Range.SDR,
                    height=self.height,
                    width=self.height * 16 // 9,
                    bitrate=1_000_000,
                ),
                Audio(
                    id_=f"a-{title.number}",
                    url="https://example.invalid/audio",
                    language="en",
                    codec=Audio.Codec.AAC,
                    bitrate=128_000,
                ),
            ]
        )

    def get_chapters(self, title):
        return []

    def close(self):
        self.session.close()

    def __getattr__(self, name):
        if name.startswith(("on_", "get_")):
            return lambda *a, **k: None
        raise AttributeError(name)


class Harness(dl):
    vaults = Vaults()

    def __getattr__(self, name):
        return None


def patch_dl(monkeypatch, tmp_path):
    """Cut the config folders, the metadata and the tagging of a dl run off from the machine."""
    import unshackle.commands.dl as module

    monkeypatch.setattr(config.directories, "cache", tmp_path / "cache")
    monkeypatch.setattr(config.directories, "downloads", tmp_path / "downloads")
    monkeypatch.setattr(config.directories, "temp", tmp_path / "temp")
    monkeypatch.setattr(config, "subtitle", {})
    monkeypatch.setattr("unshackle.core.providers.search_metadata", lambda *a, **k: None)
    monkeypatch.setattr(
        module, "load_tracks", lambda service, title, **k: setattr(title, "tracks", service.get_tracks(title))
    )
    monkeypatch.setattr(module.tags, "tag_file", lambda *a, **k: None)
    monkeypatch.setattr(module.MediaInfo, "parse", lambda *a, **k: SimpleNamespace(general_tracks=[]))
    monkeypatch.setattr(
        Episode,
        "get_filename",
        lambda self, *a, folder=False, **k: "Example" if folder else f"Example.S01E{self.number:02}",
    )
    monkeypatch.setattr(module, "dispatch", lambda *a, **k: None)


def run_dl(service, scope="cli", **flags):
    """Run dl.result over ``service`` with the CLI defaults and ``flags``, and return its dl."""
    cmd = Harness.__new__(Harness)
    cmd.log = logging.getLogger("archive-test")
    cmd.service = "EXAMPLE"
    cmd.completed_files = []
    cmd.already_present = []
    cmd.skipped_titles = []
    cmd.skipped_subtitles = []
    cmd.archive_scope = scope
    cmd.archive_cache = None
    kwargs = {}
    for name, param in inspect.signature(dl.result).parameters.items():
        if name in DEFAULT_DOWNLOAD_PARAMS:
            kwargs[name] = DEFAULT_DOWNLOAD_PARAMS[name]
        elif name not in ("self", "service"):
            kwargs[name] = None if param.default is inspect.Parameter.empty else param.default
    kwargs.update(quality=[], vcodec=[], acodec=[], range_=[], wanted=[], cdm_only=None, downloads=1)
    kwargs.update(flags)
    try:
        cmd.result(service, **kwargs)
    finally:
        DOWNLOAD_CANCELLED.clear()
        DOWNLOAD_LICENCE_ONLY.clear()
    return cmd


@pytest.fixture
def run(monkeypatch, tmp_path):
    import unshackle.commands.dl as module

    patch_dl(monkeypatch, tmp_path)
    downloads = []
    muxes = []

    def download(tracks, *a, **k):
        for track in tracks:
            config.directories.temp.mkdir(parents=True, exist_ok=True)
            track.path = config.directories.temp / f"{track.id}.bin"
            track.path.write_bytes(b"test")
            downloads.append(track.id)

    monkeypatch.setattr(module, "download_tracks_in_passes", download)

    def mux(self, *a, **k):
        muxes.append(list(self.videos))
        path = config.directories.temp / f"mux-{len(muxes)}.mkv"
        path.write_bytes(b"test mux")
        return path, 0, []

    monkeypatch.setattr(Tracks, "mux", mux)

    def invoke(height=720, count=1, scope="cli", **flags):
        return run_dl(EXAMPLE(height, count), scope, **{"skip_existing": True, **flags})

    invoke.downloads = downloads
    invoke.muxes = muxes
    return invoke


def test_second_run_skips_and_force_downloads(run):
    first = run()
    assert len(first.completed_files) == 1 and not first.already_present
    count = len(run.downloads)
    progress = []
    second = run(progress_sink=progress.append)
    assert len(run.downloads) == count
    assert not second.completed_files and not second.skipped_titles
    assert second.already_present[0]["reason"] == "already_present"
    assert any(event.get("already_present") for event in progress)
    forced = run(force=True)
    assert len(run.downloads) > count
    assert forced.completed_files and not forced.already_present


@pytest.mark.parametrize("protocol", [None, 6], ids=["missing", "other_protocol"])
def test_a_run_without_a_usable_boltcutter_stops_in_one_line_before_any_download(run, monkeypatch, tmp_path, protocol):
    from unshackle.core.downloaders import helper

    binary = tmp_path / "boltcutter"
    monkeypatch.setattr(helper, "locate", lambda: None if protocol is None else binary)
    monkeypatch.setattr(helper, "protocol", lambda path: protocol)
    with pytest.raises(click.ClickException) as stop:
        run()
    assert "\n" not in stop.value.format_message() and "boltcutter" in stop.value.format_message()
    assert not run.downloads
    run(skip_dl=True)


def test_a_batch_that_boltcutter_cannot_run_fails_in_one_line_without_a_traceback(run, monkeypatch):
    import unshackle.commands.dl as module
    from unshackle.core.downloaders import helper

    def uncopyable(*a, **k):
        raise helper.Uncopyable("boltcutter cannot run the batch: an item passes data")

    monkeypatch.setattr(module, "download_tracks_in_passes", uncopyable)
    monkeypatch.setattr(module.console, "print_exception", lambda *a, **k: pytest.fail("printed a traceback"))
    failed = run()
    assert failed.failure_lines(failed.download_error)[1] == "   boltcutter cannot run the batch: an item passes data"


def test_a_failure_line_with_rich_markup_prints_as_it_is(run, monkeypatch):
    """An error can quote a server body, and a closing tag with no opening tag makes Rich raise."""
    import unshackle.commands.dl as module

    def failing(*a, **k):
        raise click.ClickException("the body is [/b] [red]no")

    monkeypatch.setattr(module, "download_tracks_in_passes", failing)
    with module.console.capture() as printed:
        run()
    assert "the body is [/b] [red]no" in printed.get()


def test_a_cache_clear_keeps_the_receipt_and_a_removal_downloads_again(run):
    run()
    assert clear_directory(config.directories.cache) == (0, 0)
    assert run().already_present
    assert DownloadArchive(config.directories.cache).remove("EXAMPLE", "example-episode-1") == 1
    assert run().completed_files


def test_new_best_quality_downloads_instead_of_skipping(run):
    run(height=720)
    count = len(run.downloads)
    assert run(height=1080).completed_files
    assert len(run.downloads) > count
    assert run(height=1080).already_present


def test_an_archived_title_drops_the_kept_playlists(monkeypatch, run):
    get_tracks = EXAMPLE.get_tracks
    listed = []

    def kept(self, title):
        tracks = get_tracks(self, title)
        for track in tracks:
            track._kept_playlist = "#EXTINF", track.url, self.session, 0.0
        listed.extend(tracks)
        return tracks

    run()
    monkeypatch.setattr(EXAMPLE, "get_tracks", kept)
    assert run().already_present
    assert [track._kept_playlist for track in listed] == [None, None]


@pytest.fixture
def living_tracks(monkeypatch, run):
    """The numbers of the titles that still have a track in memory, taken when each title loads its tracks and at the end.

    The source keeps the tracks of each title, as a remote source does, and the key resolver holds a first window of each.
    """
    get_tracks = EXAMPLE.get_tracks
    held = {}
    refs = []
    snapshots = []

    def snapshot():
        run.muxes.clear()
        snapshots.append({number for number, ref in refs if ref() is not None})
        return snapshots

    def load(self, title):
        snapshot()
        tracks = held[title.id] = get_tracks(self, title)
        for track in tracks:
            refs.append((title.number, weakref.ref(track)))
            verify.EARLY_HOOK.__self__.first_windows[id(track)] = track
        if title.number == 1:
            tracks.audio[0].language = "ko"
        return tracks

    monkeypatch.setattr(EXAMPLE, "get_tracks", load)
    monkeypatch.setattr(EXAMPLE, "release_tracks", lambda self, title: held.pop(title.id), raising=False)
    gc.disable()
    yield snapshot
    gc.enable()


@pytest.mark.parametrize("flags", [{}, {"skip_dl": True}, {"list_": True}, {"no_mux": True}], ids=str)
def test_a_title_has_no_track_in_memory_when_the_second_title_after_it_starts(run, living_tracks, flags):
    run(count=4, lang=["all"], skip_existing=False, **flags)
    seen = living_tracks()
    assert seen[2] <= {2} and seen[3] <= {3} and seen[4] <= {4}


def test_a_skipped_title_and_the_title_before_a_failed_one_leave_no_track_in_memory(monkeypatch, run, living_tracks):
    import unshackle.commands.dl as module

    download = module.download_tracks_in_passes

    def fail_on_third(tracks, *a, **k):
        if tracks.videos[0].id == "v-3":
            raise RuntimeError("test download failure")
        download(tracks, *a, **k)

    monkeypatch.setattr(module, "download_tracks_in_passes", fail_on_third)
    ran = run(count=3, require_audio=["en"], skip_missing=True, skip_existing=False)
    seen = living_tracks()
    assert [title["title"] for title in ran.skipped_titles] == ["Example S01E01"]
    assert ran.download_error is not None and len(ran.completed_files) == 1
    assert seen[2] <= {2} and seen[3] <= {3}


def test_failed_publication_does_not_record(monkeypatch, run):
    import unshackle.commands.dl as module

    monkeypatch.setattr(module.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("publication failed")))
    monkeypatch.setattr(module.shutil, "move", lambda *a: (_ for _ in ()).throw(OSError("publication failed")))
    with pytest.raises(OSError, match="publication failed"):
        run()
    assert not DownloadArchive(config.directories.cache).path.exists()


def test_api_scopes_and_unowned_worker_do_not_use_cli_archive(run):
    run()
    assert run(scope="api-" + "a" * 64).completed_files
    assert run(scope="api-" + "b" * 64).completed_files
    assert run(scope="api-" + "a" * 64).already_present
    assert run(scope="api-unowned").completed_files


def test_mux_failure_does_not_record(monkeypatch, run, events):
    monkeypatch.setattr(Tracks, "mux", lambda *a, **k: (Path("unused.mkv"), 2, ["mux failed"]))
    with pytest.raises(RunStopped) as exc:
        run()
    assert exc.value.code == 1
    assert exc.value.reason.startswith("mkvmerge failed (exit 2): mux failed")
    assert events == [("failure", f"RunStopped: {exc.value.reason}")]
    assert not DownloadArchive(config.directories.cache).path.exists()


def test_download_failure_does_not_record(monkeypatch, run, events):
    import unshackle.commands.dl as module

    def fail(*a, **k):
        raise RuntimeError("test download failure")

    monkeypatch.setattr(module, "download_tracks_in_passes", fail)
    result = run(count=2)
    assert result.download_error is not None
    assert events == [("failure", "RuntimeError: test download failure")]
    assert not DownloadArchive(config.directories.cache).path.exists()


def test_opt_out_does_not_read_or_write_archive(run):
    run()
    result = run(skip_existing=False)
    assert result.completed_files and not result.already_present


def test_missing_requested_quality_still_fails(run):
    run(height=720)
    with pytest.raises(SystemExit) as exc:
        run(height=720, quality=[1080])
    assert exc.value.code == 1


def test_partial_publication_of_multiple_variants_does_not_record(monkeypatch, run, events):
    import unshackle.commands.dl as module

    get_tracks = EXAMPLE.get_tracks
    replace_file = module.os.replace

    def variants(self, title):
        tracks = get_tracks(self, title)
        tracks.add(
            Video(
                id_="v-higher",
                url="https://example.invalid/video",
                language="en",
                codec=Video.Codec.AVC,
                range_=Video.Range.SDR,
                height=1080,
                width=1920,
                bitrate=2_000_000,
            )
        )
        return tracks

    monkeypatch.setattr(EXAMPLE, "get_tracks", variants)
    published = []

    def replace(source, target):
        if published:
            raise OSError("second variant failed")
        replace_file(source, target)
        published.append(target)

    def fail_move(*a, **k):
        raise OSError("second variant failed")

    monkeypatch.setattr(module.os, "replace", replace)
    monkeypatch.setattr(module.shutil, "move", fail_move)
    with pytest.raises(OSError, match="second variant failed"):
        run(quality=[720, 1080])
    assert len(published) == 1 and published[0].exists()
    assert events == [("success", ""), ("failure", "OSError: second variant failed")]
    assert not DownloadArchive(config.directories.cache).path.exists()


@pytest.fixture
def get_tracks_calls(monkeypatch):
    calls = []
    get_tracks = EXAMPLE.get_tracks

    def counted(self, title):
        calls.append(title.number)
        return get_tracks(self, title)

    monkeypatch.setattr(EXAMPLE, "get_tracks", counted)
    return calls


def test_max_downloads_counts_only_downloaded_titles_and_leaves_the_rest_untouched(run, get_tracks_calls):
    run(count=1)
    get_tracks_calls.clear()
    result = run(count=4, max_downloads=2)
    assert get_tracks_calls == [1, 2, 3]
    assert [path.stem for path in result.completed_files] == ["Example.S01E02", "Example.S01E03"]
    assert [entry["title"] for entry in result.already_present] == ["Example S01E01"]
    assert not result.skipped_titles
    get_tracks_calls.clear()
    following = run(count=4, max_downloads=2)
    assert get_tracks_calls == [1, 2, 3, 4]
    assert [path.stem for path in following.completed_files] == ["Example.S01E04"]


@pytest.mark.parametrize("flags", [{}, {"skip_dl": True}, {"no_mux": True}])
def test_max_downloads_without_the_archive_takes_the_first_titles(run, get_tracks_calls, flags):
    run(count=3, max_downloads=2, skip_existing=False, **flags)
    assert get_tracks_calls == [1, 2]


def test_a_title_skipped_for_a_missing_track_does_not_count(monkeypatch, run):
    get_tracks = EXAMPLE.get_tracks
    monkeypatch.setattr(
        EXAMPLE, "get_tracks", lambda self, title: get_tracks(self, title) if title.number > 1 else Tracks()
    )
    result = run(count=3, max_downloads=2, skip_missing=True)
    assert [entry["title"] for entry in result.skipped_titles] == ["Example S01E01"]
    assert len(result.completed_files) == 2


def test_a_title_that_published_no_file_does_not_count(monkeypatch, run, get_tracks_calls):
    import unshackle.commands.dl as module

    download = module.download_tracks_in_passes

    def lose_first_title(tracks, *a, **k):
        download(tracks, *a, **k)
        for track in tracks:
            if track.id.endswith("-1"):
                track.path.unlink()

    monkeypatch.setattr(module, "download_tracks_in_passes", lose_first_title)
    result = run(count=3, max_downloads=2, no_mux=True)
    assert get_tracks_calls == [1, 2, 3]
    assert len(result.completed_files) == 4


def test_a_season_cut_short_by_max_downloads_gets_no_season_event(monkeypatch, run):
    import unshackle.commands.dl as module

    events = []
    monkeypatch.setattr(module, "dispatch", lambda status, scope, *a, **k: events.append(scope))
    run(count=3, max_downloads=2)
    assert events == ["file", "file", "run"]
    events.clear()
    run(count=3, max_downloads=3, skip_existing=False)
    assert events == ["file", "file", "file", "season", "run"]


@pytest.fixture
def events(monkeypatch, run):
    import unshackle.commands.dl as module

    sent = []
    monkeypatch.setattr(
        module,
        "dispatch",
        lambda event, mode, context, *a: sent.append((event, context["error"])) if mode == "file" else None,
    )
    return sent


DL = "unshackle.commands.dl"


@pytest.mark.parametrize(
    ("targets", "flags"),
    [
        ([f"{DL}.remux_music_tracks"], {}),
        ([f"{DL}.Tracks.mux"], {}),
        ([f"{DL}.MediaInfo.parse"], {}),
        ([f"{DL}.os.replace", f"{DL}.shutil.move"], {}),
        ([f"{DL}.shutil.move"], {"no_mux": True}),
        ([f"{DL}.tags.tag_file"], {}),
    ],
    ids=["remux", "mux", "parse", "move", "no_mux_move", "tag"],
)
@pytest.mark.parametrize("error", [OSError("disk failed"), click.ClickException("no hybrid")], ids=["os", "click"])
def test_a_failure_after_the_download_sends_one_event_and_keeps_its_error(
    monkeypatch, run, events, targets, flags, error
):
    for target in targets:
        monkeypatch.setattr(target, Mock(side_effect=error))
    with pytest.raises(type(error)) as exc:
        run(count=2, **flags)
    assert exc.value is error
    assert events == [("failure", f"{type(error).__name__}: {error}")]


@pytest.mark.parametrize("target", [f"{DL}.download_tracks_in_passes", f"{DL}.Tracks.mux"], ids=["download", "mux"])
def test_the_failure_event_masks_the_content_key_of_a_decrypt_error(monkeypatch, run, events, target):
    kid, key = "fedcba9876543210fedcba9876543210", "0123456789abcdef0123456789abcdef"
    command = [sys.executable, "-c", "raise SystemExit(1)", "--key", f"{kid}:{key}", "in.mp4"]
    monkeypatch.setattr(target, lambda *a, **k: run_tool("mp4decrypt", command, "mp4decrypt"))
    with contextlib.suppress(ToolFailed):
        run()
    ((event, text),) = events
    assert event == "failure"
    assert text.startswith("ToolFailed: mp4decrypt failed (exit 1); command: ")
    assert text.endswith(f" --key {kid}:*** in.mp4")


def test_the_failure_event_masks_a_bad_vault_key_and_keeps_its_kid(monkeypatch, run, events, tmp_path):
    kid, key = UUID("fedcba98-7654-3210-fedc-ba9876543210"), "0123456789abcdef0123456789abcdef"
    monkeypatch.setattr(
        f"{DL}.download_tracks_in_passes",
        lambda *a, **k: decrypt_with_a_bad_vault_key(monkeypatch, tmp_path / "video.mp4", kid, key),
    )
    run()
    assert events == [
        ("failure", f"ValueError: {kid.hex}:*** from memory was bad and no other source has the key"),
    ]


@pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit(143)], ids=["interrupt", "signal"])
def test_a_stopped_mux_sends_no_failure_event(monkeypatch, run, events, error):
    monkeypatch.setattr(Tracks, "mux", Mock(side_effect=error))
    with pytest.raises(type(error)):
        run()
    assert events == []


def test_a_closed_terminal_sends_no_failure_event(monkeypatch, run, events):
    monkeypatch.setattr(process_exit.Stop, "terminals", [-1])
    monkeypatch.setattr(Tracks, "mux", Mock(side_effect=OSError(errno.EIO, "write failed")))
    with pytest.raises(OSError):
        run()
    assert events == []


def test_a_run_does_not_report_the_title_of_an_earlier_run():
    reports = []
    cmd = SimpleNamespace(title_failure=reports.append)
    with pytest.raises(RuntimeError):
        with_title_failure(Mock(side_effect=RuntimeError("login failed")))(cmd)
    assert reports == []


@pytest.mark.parametrize("flags", [{}, {"skip_dl": True}])
def test_a_title_that_fails_before_its_download_sends_no_failure_event(monkeypatch, run, events, flags):
    get_tracks = EXAMPLE.get_tracks
    monkeypatch.setattr(
        EXAMPLE, "get_tracks", lambda self, title: get_tracks(self, title) if title.number == 1 else Tracks()
    )
    with pytest.raises(RunStopped):
        run(count=2, **flags)
    assert events == ([] if flags else [("success", "")])


def test_a_failed_receipt_after_the_move_sends_no_failure_event(monkeypatch, run, events):
    monkeypatch.setattr(DownloadArchive, "record", Mock(side_effect=OSError("archive failed")))
    with pytest.raises(OSError, match="archive failed"):
        run()
    assert events == [("success", "")]


def test_a_fault_in_the_failure_event_keeps_the_error_of_the_title(monkeypatch, run):
    error = OSError("disk failed")
    monkeypatch.setattr(f"{DL}.tags.tag_file", Mock(side_effect=error))
    monkeypatch.setattr(f"{DL}.dispatch", Mock(side_effect=ValueError("bad entry")))
    with pytest.raises(OSError) as exc:
        run()
    assert exc.value is error
