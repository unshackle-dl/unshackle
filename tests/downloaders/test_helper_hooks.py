"""The boltcutter binary runs the response hooks of a requests session on each response, each redirect hop included,
and those of an RnetSession on the final response of each request.

Each test runs a batch through requests() on the Python downloader and through the helper, and compares what the hooks
saw and how the batch ended.
"""

from __future__ import annotations

import gzip
import importlib
import logging
import random
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import click
import pytest
from requests import HTTPError, Response, Session

from unshackle.core.api.errors import categorize_exception
from unshackle.core.constants import DOWNLOAD_CANCELLED, DownloadCancelled
from unshackle.core.downloaders import helper
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.session import RnetResponse, RnetSession

dl = importlib.import_module("unshackle.core.downloaders.requests")
DEADLINE = 20.0
PYTHON_PATH = "Native downloader: this batch uses the Python downloader"


def payload(path: str, size: int = 48 << 10) -> bytes:
    return random.Random(path).randbytes(size)


class Origin(ThreadingHTTPServer):
    """A loopback server of a payload per path; routes gives a path its own status, headers and body."""

    daemon_threads = True
    block_on_close = False

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), OriginHandler)
        self.hits: list[str] = []
        self.size = 48 << 10
        self.routes: dict[str, tuple[int, dict[str, str], bytes]] = {}

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}{path}"

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.server_address[1]}"

    def handle_error(self, request: object, client_address: object) -> None:
        pass


class OriginHandler(BaseHTTPRequestHandler):
    server: Origin

    def do_GET(self) -> None:
        srv = self.server
        srv.hits.append(self.path)
        status, headers, body = srv.routes.get(self.path, (200, {}, payload(self.path, srv.size)))
        rng = self.headers.get("Range")
        if rng and status == 200:
            first, _, last = rng.removeprefix("bytes=").partition("-")
            start, end = int(first), min(int(last or len(body) - 1), len(body) - 1)
            status, headers = 206, {**headers, "Content-Range": f"bytes {start}-{end}/{len(body)}"}
            body = body[start : end + 1]
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def origin() -> Iterator[Callable[[], Origin]]:
    started: list[Origin] = []

    def start() -> Origin:
        srv = Origin()
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        started.append(srv)
        return srv

    yield start
    for srv in started:
        srv.shutdown()
        srv.server_close()


@pytest.fixture(params=[False, True], ids=["python", "boltcutter"])
def native_path(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[bool]:
    """The batch on the Python downloader, or on the helper with a check that the helper ran it; two tries per request."""
    runs: list[object] = []
    if request.param:
        request.getfixturevalue("native")
        run = helper.run

        def counted(*args: Any, **kwargs: Any) -> Any:
            runs.append(args)
            return run(*args, **kwargs)

        monkeypatch.setattr(helper, "run", counted)
    else:
        monkeypatch.setattr(helper, "enabled", False)
    monkeypatch.setattr(dl, "MAX_ATTEMPTS", 2)
    monkeypatch.setattr(dl, "RETRY_WAIT", 0.05)
    DOWNLOAD_CANCELLED.clear()
    caplog = request.getfixturevalue("caplog")
    with caplog.at_level(logging.INFO, logger="boltcutter"):
        yield request.param
    DOWNLOAD_CANCELLED.clear()
    if request.param:
        assert runs, "the helper ran no batch"
        assert not [r for r in caplog.records if r.getMessage().startswith(PYTHON_PATH)]


def batch(session: Session | RnetSession, urls: list[str], out: Path, workers: int = 2) -> list[dict[str, Any]]:
    """The batch through requests() in a thread, so a batch that hangs fails the test."""
    result: dict[str, Any] = {}

    def go() -> None:
        try:
            result["events"] = list(dl.requests(urls, out, "{i}.bin", session=session, max_workers=workers))
        except BaseException as e:
            result["error"] = e

    worker = threading.Thread(target=go, daemon=True)
    worker.start()
    worker.join(DEADLINE)
    assert not worker.is_alive(), "the batch hangs"
    if "error" in result:
        raise result["error"]
    return list(result["events"])


def files(out: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(out.iterdir())}


def test_a_hook_that_raises_on_a_403_of_an_api_host_fails_the_batch_with_its_exception(
    origin: Callable[[], Origin], tmp_path: Path, native_path: bool
) -> None:
    media, api = origin(), origin()
    api.routes["/seg/1"] = (403, {"Content-Type": "application/json"}, b'{"error": "geo"}')

    def api_guard(res: Response, *args: Any, **kwargs: Any) -> None:
        if res.status_code != 403 or urlsplit(res.url).netloc != api.host:
            return
        kind, text = res.headers.get("Content-Type"), res.text
        raise OSError(f"{api.host} refused the request ({kind}: {text})")

    session = Session()
    session.hooks["response"].append(api_guard)
    urls = [media.url("/seg/0"), api.url("/seg/1"), media.url("/seg/2")]
    with pytest.raises(OSError) as caught:
        batch(session, urls, tmp_path / "a")

    assert type(caught.value) is OSError
    assert str(caught.value) == f'{api.host} refused the request (application/json: {{"error": "geo"}})'
    assert [n for n in caught.value.__notes__ if n.startswith("gave up after 2 failed attempts")]
    assert api.hits == ["/seg/1", "/seg/1"]
    DOWNLOAD_CANCELLED.clear()
    after = [media.url("/seg/3"), media.url("/seg/4")]
    batch(session, after, tmp_path / "b")
    assert files(tmp_path / "b") == {"0.bin": payload("/seg/3"), "1.bin": payload("/seg/4")}


def test_a_media_host_403_keeps_its_http_error(origin: Callable[[], Origin], tmp_path: Path, native_path: bool) -> None:
    media = origin()
    media.routes["/seg/1"] = (403, {}, b"denied")
    session = Session()
    session.hooks["response"].append(lambda res, *args, **kwargs: None)
    with pytest.raises(HTTPError) as caught:
        batch(session, [media.url("/seg/0"), media.url("/seg/1")], tmp_path)
    assert caught.value.response.status_code == 403


def test_a_hook_that_reads_the_403_body_raises_its_own_exception(
    origin: Callable[[], Origin], tmp_path: Path, native_path: bool
) -> None:
    srv = origin()
    srv.routes["/seg/1"] = (403, {"Content-Type": "text/plain; charset=utf-8"}, "account suspended \u2014 bye".encode())

    def suspended(r: Response, *args: Any, **kwargs: Any) -> None:
        if r.status_code == 403 and "suspended" in r.text:
            raise click.ClickException(f"Suspended: {r.text}")

    session = Session()
    session.hooks["response"].append(suspended)
    with pytest.raises(click.ClickException) as caught:
        batch(session, [srv.url("/seg/0"), srv.url("/seg/1")], tmp_path)
    assert caught.value.message == "Suspended: account suspended \u2014 bye"


def test_a_hook_sees_each_redirect_hop_in_order(
    origin: Callable[[], Origin], tmp_path: Path, native_path: bool
) -> None:
    srv, other = origin(), origin()
    srv.routes["/seg/0"] = (302, {"Location": other.url("/hop")}, b"")
    other.routes["/hop"] = (301, {"Location": "/final", "Set-Cookie": "k=v; Path=/"}, b"")
    seen: list[tuple[int, str, str | None, str, str | None]] = []

    def record(r: Response, *args: Any, **kwargs: Any) -> None:
        seen.append((r.status_code, r.url, r.headers.get("Location"), r.reason, r.cookies.get("k")))

    session = Session()
    session.hooks["response"].append(record)
    batch(session, [srv.url("/seg/0"), srv.url("/seg/1")], tmp_path, workers=1)

    assert seen == [
        (302, srv.url("/seg/0"), other.url("/hop"), "Found", None),
        (301, other.url("/hop"), "/final", "Moved Permanently", "v"),
        (200, other.url("/final"), None, "OK", None),
        (200, srv.url("/seg/1"), None, "OK", None),
    ]
    assert files(tmp_path) == {"0.bin": payload("/final"), "1.bin": payload("/seg/1")}


def test_a_hook_that_returns_nothing_leaves_every_file_as_the_python_path_writes_it(
    origin: Callable[[], Origin], tmp_path: Path, native_path: bool
) -> None:
    srv = origin()
    calls: list[str] = []
    session = Session()
    session.hooks["response"].append(lambda r, *args, **kwargs: calls.append(r.url))
    urls = [srv.url(f"/seg/{i}") for i in range(12)]
    batch(session, urls, tmp_path, workers=4)
    assert sorted(calls) == sorted(urls)
    assert files(tmp_path) == {f"{i}.bin": payload(f"/seg/{i}") for i in range(12)}


def test_a_hook_that_raises_once_is_retried_after_the_retry_after_of_its_response(
    origin: Callable[[], Origin], tmp_path: Path, native_path: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = origin()
    srv.routes["/seg/1"] = (200, {"Retry-After": "0.4"}, payload("/seg/1"))
    raised: list[str] = []

    def once(r: Response, *args: Any, **kwargs: Any) -> None:
        if r.headers.get("Retry-After") and not raised:
            raised.append(r.url)
            raise HTTPError("not yet", response=r)

    calls: list[tuple[Any, ...]] = []
    for module in (dl, helper):
        monkeypatch.setattr(module, "log_event", lambda *args, **kwargs: calls.append((args, kwargs["message"])))
    session = Session()
    session.hooks["response"].append(once)
    batch(session, [srv.url("/seg/0"), srv.url("/seg/1")], tmp_path)
    assert calls == [(("segment_retry",), "200 OK, retry 1/1 in 0.4s")]
    assert srv.hits.count("/seg/1") == 2
    assert files(tmp_path) == {"0.bin": payload("/seg/0"), "1.bin": payload("/seg/1")}


def test_a_hook_sees_the_range_of_each_request_of_a_ranged_file(
    origin: Callable[[], Origin], tmp_path: Path, native_path: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in dict(
        RANGE_PARALLEL_MIN_SIZE=64 << 10, RANGE_PARALLEL_MIN_PART_SIZE=32 << 10, RANGE_PARALLEL_PART_SIZE=64 << 10
    ).items():
        monkeypatch.setattr(dl, name, value)
    srv = origin()
    srv.size = 192 << 10
    ranges: list[str | None] = []
    session = Session()
    session.hooks["response"].append(lambda r, *args, **kwargs: ranges.append(r.request.headers.get("Range")))
    batch(session, [srv.url("/big")], tmp_path, workers=4)
    parts = [f"bytes={i * (48 << 10)}-{(i + 1) * (48 << 10) - 1}" for i in range(4)]
    assert sorted(map(str, ranges)) == sorted(["bytes=0-0", *parts])
    assert files(tmp_path) == {"0.bin": payload("/big", 192 << 10)}


@pytest.mark.usefixtures("native")
def test_a_hook_that_returns_a_new_response_fails_the_batch_in_one_line(
    origin: Callable[[], Origin], tmp_path: Path
) -> None:
    srv = origin()

    def replace(r: Response, *args: Any, **kwargs: Any) -> Response:
        return Response()

    session = Session()
    session.hooks["response"].append(replace)
    with pytest.raises(
        OSError, match=r"^the response hook .*replace returns a new response for 127\.0\.0\.1:\d+$"
    ) as caught:
        batch(session, [srv.url("/seg/0"), srv.url("/seg/1")], tmp_path)
    assert categorize_exception(caught.value).error_code == APIErrorCode.DOWNLOAD_ERROR
    assert len(srv.hits) <= 2


@pytest.mark.usefixtures("native")
def test_a_hook_that_reads_a_body_boltcutter_did_not_send_fails_the_batch_in_one_line(
    origin: Callable[[], Origin], tmp_path: Path
) -> None:
    srv = origin()
    session = Session()
    session.hooks["response"].append(lambda r, *args, **kwargs: r.content)
    with pytest.raises(OSError, match=r"^the response hook .* reads the body of a 200 response from 127\.0\.0\.1:\d+"):
        batch(session, [srv.url("/seg/0"), srv.url("/seg/1")], tmp_path)


@pytest.mark.usefixtures("native")
def test_a_cancel_while_boltcutter_waits_for_a_verdict_ends_it(
    origin: Callable[[], Origin], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = origin()
    exits: list[str] = []
    close = helper.Process.close

    def closed(self: helper.Process) -> str:
        exits.append(close(self))
        return exits[-1]

    monkeypatch.setattr(helper.Process, "close", closed)
    session = Session()
    session.hooks["response"].append(lambda r, *args, **kwargs: DOWNLOAD_CANCELLED.set())
    with pytest.raises(DownloadCancelled):
        batch(session, [srv.url(f"/seg/{i}") for i in range(4)], tmp_path)
    assert exits and exits[0].startswith("exited with 0"), exits


def test_an_rnet_hook_that_returns_nothing_sees_the_final_response_of_each_request(
    origin: Callable[[], Origin], tmp_path: Path, native_path: bool
) -> None:
    srv, other = origin(), origin()
    srv.routes["/seg/0"] = (302, {"Location": other.url("/final")}, b"")
    seen: list[tuple[str, int, str, bool]] = []
    session = RnetSession()
    session.hooks["response"].append(lambda r, **kwargs: seen.append((type(r).__name__, r.status_code, r.url, r.ok)))
    urls = [srv.url(f"/seg/{i}") for i in range(8)]
    batch(session, urls, tmp_path, workers=4)
    assert sorted(seen) == sorted(
        [("RnetResponse", 200, other.url("/final"), True)] + [("RnetResponse", 200, u, True) for u in urls[1:]]
    )
    assert files(tmp_path) == {"0.bin": payload("/final"), **{f"{i}.bin": payload(f"/seg/{i}") for i in range(1, 8)}}


def test_an_rnet_hook_that_raises_on_a_403_of_an_api_host_fails_the_batch_with_its_exception(
    origin: Callable[[], Origin], tmp_path: Path, native_path: bool
) -> None:
    media, api = origin(), origin()
    api.routes["/seg/1"] = (403, {"Content-Type": "application/json"}, b'{"error": "geo"}')

    def api_guard(res: RnetResponse, **kwargs: Any) -> None:
        if res.status_code == 403 and urlsplit(res.url).netloc == api.host:
            raise OSError(f"{api.host} refused the request ({res.headers.get('Content-Type')}: {res.json()['error']})")

    session = RnetSession()
    session.hooks["response"].append(api_guard)
    with pytest.raises(OSError) as caught:
        batch(session, [media.url("/seg/0"), api.url("/seg/1"), media.url("/seg/2")], tmp_path / "a")

    assert type(caught.value) is OSError
    assert str(caught.value) == f"{api.host} refused the request (application/json: geo)"
    assert [n for n in caught.value.__notes__ if n.startswith("gave up after 2 failed attempts")]
    assert api.hits == ["/seg/1", "/seg/1"]
    DOWNLOAD_CANCELLED.clear()
    batch(session, [media.url("/seg/3"), media.url("/seg/4")], tmp_path / "b")
    assert files(tmp_path / "b") == {"0.bin": payload("/seg/3"), "1.bin": payload("/seg/4")}


def test_an_rnet_hook_that_reads_the_403_body_raises_its_own_exception(
    origin: Callable[[], Origin], tmp_path: Path, native_path: bool
) -> None:
    srv = origin()
    srv.routes["/seg/1"] = (403, {"Content-Type": "text/plain; charset=utf-8"}, "account suspended \u2014 bye".encode())

    def suspended(r: RnetResponse, **kwargs: Any) -> None:
        if not r.ok and "suspended" in r.text:
            raise click.ClickException(f"Suspended: {r.text}")

    session = RnetSession()
    session.hooks["response"].append(suspended)
    with pytest.raises(click.ClickException) as caught:
        batch(session, [srv.url("/seg/0"), srv.url("/seg/1")], tmp_path)
    assert caught.value.message == "Suspended: account suspended \u2014 bye"


def test_an_rnet_hook_that_stores_a_refusal_raises_it_on_every_later_response(
    origin: Callable[[], Origin], tmp_path: Path, native_path: bool
) -> None:
    media, api = origin(), origin()
    api.routes["/seg/1"] = (403, {}, b"refused")
    refusals: list[Exception] = []

    def guard(r: RnetResponse, **kwargs: Any) -> None:
        if refusals:
            raise refusals[0]
        if r.status_code == 403 and urlsplit(r.url).netloc == api.host:
            refusals.append(PermissionError(f"{api.host} refused the account"))
            raise refusals[0]

    session = RnetSession()
    session.hooks["response"].append(guard)
    urls = [media.url("/seg/0"), api.url("/seg/1"), media.url("/seg/2"), media.url("/seg/3")]
    with pytest.raises(PermissionError, match=r"refused the account") as caught:
        batch(session, urls, tmp_path / "a", workers=1)
    assert caught.value is refusals[0]
    assert (tmp_path / "a" / "0.bin").read_bytes() == payload("/seg/0")
    DOWNLOAD_CANCELLED.clear()
    with pytest.raises(PermissionError) as again:
        batch(session, [media.url("/seg/4")], tmp_path / "b")
    assert again.value is refusals[0]


@pytest.mark.usefixtures("native")
def test_an_rnet_hook_that_returns_a_new_response_fails_the_batch_in_one_line(
    origin: Callable[[], Origin], tmp_path: Path
) -> None:
    srv = origin()

    def replace(r: RnetResponse, **kwargs: Any) -> Response:
        return Response()

    session = RnetSession()
    session.hooks["response"].append(replace)
    with pytest.raises(
        OSError, match=r"^the response hook .*replace returns a new response for 127\.0\.0\.1:\d+$"
    ) as caught:
        batch(session, [srv.url("/seg/0"), srv.url("/seg/1")], tmp_path)
    assert categorize_exception(caught.value).error_code == APIErrorCode.DOWNLOAD_ERROR


def test_an_rnet_hook_does_not_run_on_a_status_the_session_retries(
    origin: Callable[[], Origin], tmp_path: Path, native_path: bool
) -> None:
    srv = origin()
    srv.routes["/seg/1"] = (503, {}, b"busy")
    seen: list[int] = []
    session = RnetSession()
    session.hooks["response"].append(lambda r, **kwargs: seen.append(r.status_code))
    with pytest.raises(Exception, match="503"):
        batch(session, [srv.url("/seg/0"), srv.url("/seg/1")], tmp_path, workers=1)
    assert seen == [200]
    assert srv.hits.count("/seg/1") == 2


def test_an_rnet_hook_reads_a_compressed_403_body_decoded(
    origin: Callable[[], Origin], tmp_path: Path, native_path: bool
) -> None:
    srv = origin()
    body = gzip.compress(b'{"error": "geo"}', mtime=0)
    srv.routes["/seg/0"] = (403, {"Content-Type": "application/json", "Content-Encoding": "gzip"}, body)

    def geo(r: RnetResponse, **kwargs: Any) -> None:
        raise PermissionError(f"{r.json()['error']} {r.headers.get('Content-Encoding')}")

    session = RnetSession()
    session.hooks["response"].append(geo)
    with pytest.raises(PermissionError, match="^geo None"):
        batch(session, [srv.url("/seg/0")], tmp_path)


def test_an_rnet_hook_sees_the_cookie_its_response_set_in_the_session(
    origin: Callable[[], Origin], tmp_path: Path, native_path: bool
) -> None:
    srv = origin()
    srv.routes["/seg/0"] = (200, {"Set-Cookie": "k=v; Path=/"}, payload("/seg/0"))
    seen: list[str] = []
    session = RnetSession()
    session.hooks["response"].append(
        lambda r, **kwargs: seen.append(session.export_origin_cookies().get(srv.url(""), ""))
    )
    batch(session, [srv.url("/seg/0")], tmp_path, workers=1)
    assert seen == ["k=v"]
