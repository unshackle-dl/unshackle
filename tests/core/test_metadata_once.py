"""A run looks up the metadata IDs of a series, and the cover of an album, one time and not for each output file."""

from __future__ import annotations

import json
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from requests.adapters import Retry

from unshackle.core import providers
from unshackle.core.config import config
from unshackle.core.music import tagger
from unshackle.core.providers import _base, anilist
from unshackle.core.providers.omdb import OMDBProvider
from unshackle.core.providers.tmdb import TMDBProvider
from unshackle.core.title_metadata import TitleMetadata
from unshackle.core.titles import Episode
from unshackle.core.utils import tags as tags_module

pytestmark = pytest.mark.unit

FULL_TAGS = {"IMDB": "tt5", "TMDB": "tv/5", "TVDB2": "series/7"}


class DummyService:
    """Stand-in service class; a Title only requires a type, never an instance."""


class Tmdb:
    """A loopback TMDB that counts its requests and connections; ``replies`` replaces the reply of a path.

    A status of 0 closes the connection with no reply.
    """

    def __init__(self) -> None:
        self.hits: Counter[str] = Counter()
        self.connections = 0
        self.replies: dict[str, tuple[int, bytes]] = {}
        self.bodies: dict[str, Any] = {
            "/search/tv": {"results": [{"id": 5, "name": "Example Show", "first_air_date": "2020-01-01"}]},
            "/tv/5": {"id": 5, "name": "Example Show", "first_air_date": "2020-01-01", "original_language": "ja"},
            "/tv/5/external_ids": {"imdb_id": "tt5", "tvdb_id": 7},
        }
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                stub.connections += 1
                super().setup()

            def do_GET(self) -> None:
                path = self.path.split("?")[0]
                stub.hits[path] += 1
                status, body = stub.replies.get(path) or (200, json.dumps(stub.bodies[path]).encode())
                if not status:
                    self.close_connection = True
                    return
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def tmdb(monkeypatch: pytest.MonkeyPatch) -> Iterator[Tmdb]:
    stub = Tmdb()
    monkeypatch.setattr(TMDBProvider, "BASE_URL", f"http://127.0.0.1:{stub.server.server_port}")
    monkeypatch.setattr(config, "tmdb_api_key", "key")
    monkeypatch.setattr(config, "metadata_providers", ["tmdb"])
    monkeypatch.setattr(config, "disable_metadata", False)
    monkeypatch.setattr(config, "tag_imdb_tmdb", True)
    monkeypatch.setattr(config, "tag", "")
    monkeypatch.setattr(providers.ADAPTER, "max_retries", Retry(0, read=False))
    yield stub
    stub.server.shutdown()
    stub.server.server_close()


@pytest.fixture
def applied(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    written: list[dict[str, str]] = []
    monkeypatch.setattr(tags_module, "apply_tags", lambda _path, tags: written.append(tags))
    return written


def episode(number: int, season: int = 1) -> Episode:
    return Episode(
        id_=f"ep-{season}x{number}", service=DummyService, title="Example Show", season=season, number=number
    )


def tag(number: int, season: int = 1, **ids: Any) -> None:
    tags_module.tag_file(Path("Example.mkv"), episode(number, season), **ids)


@pytest.mark.parametrize("ids", [{}, {"tmdb_id": 5}], ids=["by-title", "by-id"])
def test_the_files_of_a_series_share_one_lookup_and_one_connection(
    tmdb: Tmdb, applied: list[dict[str, str]], ids: dict[str, int]
) -> None:
    for number in (1, 2, 3):
        tag(number, **ids)

    assert applied == [FULL_TAGS] * 3
    assert set(tmdb.hits.values()) == {1}
    assert tmdb.connections == 1


def test_the_search_fetches_the_external_ids_of_a_series_once(tmdb: Tmdb) -> None:
    metadata = TitleMetadata(tmdb_id=5)
    metadata.searched = True
    for number in (1, 2, 3):
        metadata.search(episode(number))

    assert tmdb.hits == {"/tv/5/external_ids": 1}


@pytest.mark.parametrize(
    "reply",
    [(0, b""), (429, b"{}"), (200, b"<html>"), (200, b'{"errors": [{"message": "down"}]}')],
    ids=["no-reply", "status", "not-json", "error-body"],
)
def test_a_lookup_with_a_failed_request_is_asked_again(
    tmdb: Tmdb, applied: list[dict[str, str]], reply: tuple[int, bytes]
) -> None:
    tmdb.replies["/tv/5/external_ids"] = reply
    tag(1)
    tmdb.replies.clear()
    tag(2)
    tag(3)

    assert applied == [{"TMDB": "tv/5"}, FULL_TAGS, FULL_TAGS]
    assert tmdb.hits["/search/tv"] == 2


def test_a_lookup_that_finds_nothing_is_asked_again(tmdb: Tmdb, applied: list[dict[str, str]]) -> None:
    tmdb.replies = {"/tv/5": (404, b"{}"), "/tv/5/external_ids": (404, b"{}")}
    tag(1, tmdb_id=5)
    tmdb.replies.clear()
    tag(2, tmdb_id=5)

    assert applied == [{"TMDB": "tv/5"}, FULL_TAGS]


def test_a_provider_without_the_title_does_not_stop_the_memory(
    tmdb: Tmdb, applied: list[dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "metadata_providers", ["omdb", "tmdb"])
    monkeypatch.setattr(config, "omdb_api_key", "key")
    monkeypatch.setattr(OMDBProvider, "BASE_URL", f"{TMDBProvider.BASE_URL}/omdb")
    tmdb.bodies["/omdb"] = {"Response": "False", "Error": "Series not found!"}
    tmdb.replies["/tv/5"] = (404, b"{}")
    for number in (1, 2, 3):
        tag(number)

    assert applied == [FULL_TAGS] * 3
    assert set(tmdb.hits.values()) == {1}


def test_a_lookup_after_a_pause_opens_a_new_connection(
    tmdb: Tmdb, applied: list[dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    tag(1, season=1)
    monkeypatch.setattr(_base, "IDLE_SECONDS", -1)
    tag(1, season=2)

    assert tmdb.connections == 1 + 3
    assert applied == [FULL_TAGS] * 2


def test_each_season_of_an_anime_keeps_its_own_anilist_id(
    tmdb: Tmdb, applied: list[dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    seasons = {"101": {"tmdb_tv": 5, "tmdb_season": 1}, "102": {"tmdb_tv": 5, "tmdb_season": 2}}
    monkeypatch.setattr(anilist, "western_id_map", lambda: seasons)
    for season in (1, 2, 1, 2):
        tag(1, season)

    assert [tags["ANILIST"] for tags in applied] == ["101", "102", "101", "102"]
    assert tmdb.hits["/search/tv"] == 2


def test_the_remembered_answers_stay_bounded() -> None:
    lookup = providers.remember(found=bool)(lambda number: number)
    negative = providers.remember(found=bool)(lambda number: -number)
    for number in range(1, 3 * providers.MAX_ANSWERS):
        assert (lookup(number), negative(number)) == (number, -number)

    assert len(providers.ANSWERS) <= providers.MAX_ANSWERS


def cover_session(*replies: bytes | Exception) -> MagicMock:
    """Answers each cover request with the next item of ``replies``; an exception is raised."""
    session = MagicMock()
    headers = {"Content-Type": "image/png"}
    session.get.side_effect = [
        r if isinstance(r, Exception) else nullcontext(Mock(content=r, headers=headers)) for r in replies
    ]
    return session


def test_the_songs_of_an_album_share_one_cover_download() -> None:
    first, second = (b"\x89PNG\r\n\x1a\n" + name for name in (b"first", b"second"))
    session = cover_session(OSError("down"), first, second)

    assert tagger.download_cover(session, "a") == (None, "")
    assert [tagger.download_cover(session, "a") for _ in range(3)] == [(first, "image/png")] * 3
    assert tagger.download_cover(session, "b") == (second, "image/png")
    assert [call.args[0] for call in session.get.call_args_list] == ["a", "a", "b"]
    assert list(tagger.LAST_COVER) == ["b"], "only the last cover stays in memory"


@pytest.mark.parametrize(
    "body", [b"<html>slow down</html>", b"\x89PNG\r\n\x1a\n" + bytes(99)], ids=["not-an-image", "too-large"]
)
def test_a_reply_that_is_no_usable_cover_is_not_kept(body: bytes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tagger, "MAX_COVER_BYTES", 50)
    session = cover_session(body)

    assert tagger.download_cover(session, "a") == (body, "image/png")
    assert tagger.LAST_COVER == {}
