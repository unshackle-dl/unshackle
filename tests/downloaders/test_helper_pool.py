"""boltcutter keeps an idle process per HTTP session: the next batch of the session runs on it, with the connections the
last batch left open, and gets nothing else from that batch.
"""

from __future__ import annotations

import contextlib
import gc
import socket
import threading
import time
from collections.abc import Callable, Iterator
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import rnet
from requests import HTTPError, Session

from unshackle.core.constants import DOWNLOAD_CANCELLED, DownloadCancelled
from unshackle.core.downloaders import helper
from unshackle.core.session import RnetSession

PAYLOAD = b"keep-alive segment " * 512
DEADLINE = 10.0


class KeepAlive(ThreadingHTTPServer):
    """A loopback HTTP/1.1 server of PAYLOAD that keeps each connection open and records each request."""

    daemon_threads = True
    block_on_close = False

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), KeepAliveHandler)
        self.lock = threading.Lock()
        self.connections: list[socket.socket] = []
        self.open = 0
        self.hits: list[dict[str, Any]] = []
        self.set_cookie: str | None = None
        self.status = 200
        self.hook: Callable[[], None] = lambda: None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def close_idle(self) -> None:
        """Close every connection, as a server does when its keep-alive time runs out, and wait until each is closed."""
        with self.lock:
            for conn in self.connections:
                with contextlib.suppress(OSError):
                    conn.shutdown(socket.SHUT_RDWR)
        until(lambda: self.open == 0)

    def handle_error(self, request: object, client_address: object) -> None:
        pass


class KeepAliveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: KeepAlive

    def setup(self) -> None:
        super().setup()
        with self.server.lock:
            self.server.connections.append(self.connection)
            self.server.open += 1

    def finish(self) -> None:
        with contextlib.suppress(OSError):
            super().finish()
        with self.server.lock:
            self.server.open -= 1

    def do_GET(self) -> None:
        srv = self.server
        with srv.lock:
            srv.hits.append(dict(path=self.path, cookie=self.headers.get("Cookie")))
        srv.hook()
        body = PAYLOAD if srv.status == 200 else b""
        self.send_response(srv.status)
        if srv.set_cookie:
            self.send_header("Set-Cookie", srv.set_cookie)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


def until(done: Callable[[], bool]) -> None:
    deadline = time.monotonic() + DEADLINE
    while not done():
        assert time.monotonic() < deadline, "the state was not reached in time"
        time.sleep(0.01)


@pytest.fixture
def server() -> Iterator[KeepAlive]:
    srv = KeepAlive()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def batch(srv: KeepAlive, spec: dict[str, Any], out: Path, count: int = 2) -> list[dict[str, Any]]:
    """count segments with one worker: one segment is one connection, and a segment after it on the same client can
    open a second one before the first goes back to the pool."""
    out.mkdir()
    items = [dict(url=f"{srv.url}/seg/{i}", save_path=out / f"{i}.bin") for i in range(count)]
    return list(helper.requests(items, spec, 1, segmented=count > 1))


def spec_of(session: Any) -> dict[str, Any]:
    spec = helper.usable_spec(session)
    assert spec is not None
    return spec


def pids(session: Any) -> list[int]:
    return [worker.proc.pid for worker in helper.idle.get(session, [])]


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[helper.Process]:
    """Each boltcutter process the helper starts."""
    made: list[helper.Process] = []

    class Recorded(helper.Process):
        def __init__(self, path: Path) -> None:
            super().__init__(path)
            made.append(self)

    monkeypatch.setattr(helper, "Process", Recorded)
    return made


@pytest.mark.usefixtures("native")
def test_the_next_batch_of_a_session_runs_on_the_same_process_and_connection(
    server: KeepAlive, tmp_path: Path, started: list[helper.Process]
) -> None:
    session = Session()
    batch(server, spec_of(session), tmp_path / "a", count=1)
    batch(server, spec_of(session), tmp_path / "b", count=1)
    assert len(started) == 1 and pids(session) == [started[0].proc.pid]
    assert len(server.hits) == 2 and len(server.connections) == 1
    assert (tmp_path / "b" / "0.bin").read_bytes() == PAYLOAD


@pytest.mark.usefixtures("native")
def test_a_connection_the_server_closed_while_idle_costs_no_try(
    server: KeepAlive, tmp_path: Path, started: list[helper.Process]
) -> None:
    session = Session()
    batch(server, spec_of(session), tmp_path / "a", count=1)
    server.close_idle()
    events = batch(server, spec_of(session), tmp_path / "b", count=1)
    assert len(started) == 1
    assert len(server.hits) == 2 and len(server.connections) == 2
    assert [e["written"] for e in events if "file_downloaded" in e] == [len(PAYLOAD)]


@pytest.mark.usefixtures("native")
@pytest.mark.parametrize(
    ("make", "forget"),
    [
        pytest.param(Session, lambda session, spec: session.cookies.clear() or spec, id="requests"),
        pytest.param(
            lambda: RnetSession(impersonate=rnet.Impersonate.Chrome131, max_retries=0),
            lambda session, spec: dict(spec, cookies=CookieJar()),
            id="rnet",
        ),
    ],
)
def test_a_cookie_the_last_batch_got_goes_only_from_the_session_jar(
    make: Callable[[], Any],
    forget: Callable[[Any, dict[str, Any]], dict[str, Any]],
    server: KeepAlive,
    tmp_path: Path,
    started: list[helper.Process],
) -> None:
    session = make()
    server.set_cookie = "late=1; Path=/"
    batch(server, spec_of(session), tmp_path / "a")
    assert server.hits[1]["cookie"] == "late=1"
    server.set_cookie = None
    server.hits.clear()
    batch(server, forget(session, spec_of(session)), tmp_path / "b")
    assert len(started) == 1
    assert [hit["cookie"] for hit in server.hits] == [None, None]


@pytest.mark.usefixtures("native")
def test_a_cancelled_process_ends_and_is_never_reused(
    server: KeepAlive, tmp_path: Path, started: list[helper.Process]
) -> None:
    session = Session()
    release = threading.Event()

    def cancel_on_the_first_request() -> None:
        DOWNLOAD_CANCELLED.set()
        release.wait(DEADLINE)

    server.hook = cancel_on_the_first_request
    try:
        with pytest.raises(DownloadCancelled):
            batch(server, spec_of(session), tmp_path / "a")
    finally:
        release.set()
    assert started[0].proc.poll() is not None and pids(session) == []
    DOWNLOAD_CANCELLED.clear()
    server.hook = lambda: None
    batch(server, spec_of(session), tmp_path / "b")
    assert len(started) == 2 and pids(session) == [started[1].proc.pid]


@pytest.mark.usefixtures("native")
def test_a_failed_batch_ends_its_process(server: KeepAlive, tmp_path: Path, started: list[helper.Process]) -> None:
    session = Session()
    server.status = 404
    with pytest.raises(HTTPError):
        batch(server, spec_of(session), tmp_path / "a")
    assert started[0].proc.poll() is not None and pids(session) == []


@pytest.mark.usefixtures("native")
def test_a_process_that_died_while_idle_is_replaced(
    server: KeepAlive, tmp_path: Path, started: list[helper.Process]
) -> None:
    session = Session()
    batch(server, spec_of(session), tmp_path / "a")
    started[0].proc.kill()
    started[0].proc.wait(DEADLINE)
    batch(server, spec_of(session), tmp_path / "b")
    assert len(started) == 2 and pids(session) == [started[1].proc.pid]


@pytest.mark.usefixtures("native")
def test_two_batches_at_once_on_one_session_get_a_process_each(
    server: KeepAlive, tmp_path: Path, started: list[helper.Process]
) -> None:
    session = Session()
    spec = spec_of(session)
    both = threading.Barrier(2, timeout=DEADLINE)
    server.hook = lambda: both.wait() if len(server.hits) <= 2 else None
    errors: list[BaseException] = []

    def track(name: str) -> None:
        try:
            batch(server, spec, tmp_path / name, count=1)
        except BaseException as e:
            errors.append(e)

    threads = [threading.Thread(target=track, args=(name,)) for name in "ab"]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(DEADLINE)
    assert errors == []
    assert len(started) == 2 and sorted(pids(session)) == sorted(p.proc.pid for p in started)


@pytest.mark.usefixtures("native")
def test_a_dropped_session_ends_its_idle_processes(
    server: KeepAlive, tmp_path: Path, started: list[helper.Process]
) -> None:
    session = Session()
    batch(server, spec_of(session), tmp_path / "a")
    assert pids(session) == [started[0].proc.pid]
    del session
    gc.collect()
    assert started[0].proc.wait(DEADLINE) is not None
