"""Suite-wide test setup."""

from __future__ import annotations

import importlib
import os
import socket
import socketserver
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from unshackle.core import binaries, console, plugins, process_exit
from unshackle.core import session as http_session
from unshackle.core.api.stats import stats
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_LICENCE_ONLY, SUBTITLES_CANCELLED, RunCancel
from unshackle.core.drm import verify
from unshackle.core.music import tagger
from unshackle.core.providers import ADAPTER, ANSWERS, anilist
from unshackle.core.proxies.proxy import CATALOGUES
from unshackle.core.update_checker import UpdateChecker

requests_downloader = importlib.import_module("unshackle.core.downloaders.requests")

# shutdown() blocks until the serve loop polls again, and the 0.5s default is paid by every
# test server at teardown. The default changes for the whole process, servers in core included.
socketserver.BaseServer.serve_forever.__defaults__ = (0.01,)


@pytest.fixture(autouse=True)
def loopback_only(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail a name lookup for any host but loopback, so a stray request cannot hang a unit test."""
    if request.node.get_closest_marker("live") or request.node.get_closest_marker("slow"):
        return
    resolve = socket.getaddrinfo

    def offline(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host not in (None, "", "localhost", "127.0.0.1", "::1"):
            raise socket.gaierror(socket.EAI_NONAME, f"unit tests are offline: {host!r} is not loopback")
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", offline)


@pytest.fixture(autouse=True)
def no_user_netrc(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give requests and the boltcutter job an empty netrc file in place of the user's own."""
    monkeypatch.setenv("NETRC", os.devnull)


@pytest.fixture(autouse=True)
def no_update_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the release lookup of the health route off the network."""

    monkeypatch.setattr(UpdateChecker, "check_for_updates_sync", lambda *args, **kwargs: None)


@pytest.fixture(autouse=True)
def no_anime_id_map(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the AniList ID map download and its cache file out of every test."""
    monkeypatch.setattr(anilist, "western_id_map", dict)


@pytest.fixture(autouse=True)
def no_remembered_metadata() -> None:
    """Drop the metadata answers, the provider connections and the album cover that an earlier test left."""
    ADAPTER.close()
    ANSWERS.clear()
    tagger.LAST_COVER.clear()


@pytest.fixture(autouse=True)
def client_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start as a client process, so a test that ran serve or a job worker leaves no response body or mode setting."""
    monkeypatch.setattr(http_session, "record_bodies", True)
    monkeypatch.setattr(stats, "mode", "full")


@pytest.fixture(autouse=True)
def keep_signal_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the signal handlers and the cancel of a command or a job worker out of the pytest process."""
    monkeypatch.setattr(process_exit, "listen", lambda *args: None)
    monkeypatch.setattr(process_exit.Stop, "raised", False)
    monkeypatch.setattr(RunCancel, "pressed", False)
    monkeypatch.setattr(process_exit, "ends", set())


@pytest.fixture(autouse=True)
def no_worker_handlers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the prompt and notice relay of a job worker out of the next test, whose prompt then waits for an answer."""
    monkeypatch.setattr(console, "_prompt_handler", None)
    monkeypatch.setattr(console, "_notice_handler", None)


@pytest.fixture(autouse=True)
def fixed_console_width(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold the shared console at 80 columns, whatever the terminal and the user's ``wide_output``."""
    monkeypatch.setattr(console.console, "_width", 80)


@pytest.fixture(autouse=True)
def fresh_proxy_catalogues() -> None:
    """Fetch each proxy provider catalogue again, so one test's stub never answers another test."""
    CATALOGUES.clear()


@pytest.fixture(autouse=True)
def default_muxing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mux with the default options, whatever the muxing block of the local unshackle.yaml sets."""
    monkeypatch.setattr(config, "muxing", {})


@pytest.fixture(autouse=True)
def no_config_vaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start with no key vault, so no test reads or writes the vaults that the local unshackle.yaml lists."""
    monkeypatch.setattr(config, "key_vaults", [])


@pytest.fixture(autouse=True)
def default_codec_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """Name codecs with the built-in labels, whatever codec_names the local unshackle.yaml sets."""
    monkeypatch.setattr(config, "codec_names", {})


@pytest.fixture(autouse=True)
def no_filename_replacements(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep names as sanitize_filename makes them, whatever filename_replacements the local unshackle.yaml sets."""
    monkeypatch.setattr(config, "filename_replacements", {})


@pytest.fixture(autouse=True)
def no_dl_run_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start without the decrypt hooks and the flags that a dl run of an earlier test leaves set."""
    monkeypatch.setattr(verify, "DECRYPT_HOOK", None)
    monkeypatch.setattr(verify, "EARLY_HOOK", None)
    DOWNLOAD_LICENCE_ONLY.clear()
    SUBTITLES_CANCELLED.clear()


@pytest.fixture(autouse=True)
def no_drm_plugins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start with an empty DRM plugin registry, whatever the local plugin folder holds."""
    monkeypatch.setattr(plugins, "PLUGINS", {})
    monkeypatch.setattr(plugins, "FAILURES", {})


@pytest.fixture
def example_plugins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Load the EXAMPLE and OTHER test DRM plugins (tests/drm_plugins.py) as the only plugins."""
    from tests.drm_plugins import EXAMPLE, FINISHED, OTHER

    FINISHED.clear()
    monkeypatch.setattr(plugins, "PLUGINS", {EXAMPLE.id: EXAMPLE, OTHER.id: OTHER})


@pytest.fixture(autouse=True)
def no_speed_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start with no speed limit and no worker ceiling, so the run values of an earlier test cannot reach a later one."""
    monkeypatch.setattr(requests_downloader, "speed_limiter", None)
    monkeypatch.setattr(requests_downloader, "worker_ceiling", None)


@pytest.fixture
def example_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the in-repo EXAMPLE the only installed service, whatever the local unshackle.yaml lists."""
    from unshackle.core import services

    path = config.directories.namespace_dir / "services" / "EXAMPLE" / "__init__.py"
    monkeypatch.setattr(services, "SERVICES", [path])
    monkeypatch.setattr(services, "MODULES", {})
    monkeypatch.setattr(services, "LOAD_ERRORS", [])


@pytest.fixture
def mux_args(monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[str]]:
    """Run Tracks.mux up to mkvmerge and return its arguments; ``ids`` is what the track ID probe reports."""

    class Stop(Exception):
        pass

    def run(tracks: Any, ids: dict[str, int] | None = None, title: str = "Title", **kwargs: Any) -> list[str]:
        captured: list[list[str]] = []

        def fake_popen(args: list[str], **_: object) -> None:
            captured.append(args)
            raise Stop

        monkeypatch.setattr("unshackle.core.tracks.tracks.subprocess.Popen", fake_popen)
        monkeypatch.setattr("unshackle.core.tracks.tracks.file_track_ids", lambda path: ids or {"video": 0})
        monkeypatch.setattr(binaries, "MKVToolNix", Path("mkvmerge"))
        with pytest.raises(Stop):
            tracks.mux(title, delete=False, **kwargs)
        return captured[0]

    return run


@pytest.fixture
def stub_mp4decrypt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An mp4decrypt that copies its input to its output and records its argv."""
    argv_log = tmp_path / "argv.jsonl"
    script = tmp_path / "mp4decrypt"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, shutil, sys\n"
        f"open({str(argv_log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "shutil.copyfile(sys.argv[-2], sys.argv[-1])\n"
    )
    script.chmod(0o755)
    monkeypatch.setattr(binaries, "Mp4decrypt", script)
    return argv_log
