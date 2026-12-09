"""The boltcutter binary runs a segment batch: hedged tail segments, the adaptive worker target, the tail boost and the
debug-log records.

Each server orders the batch with events and deadlines: it holds a request until the helper has done the step under test.
"""

from __future__ import annotations

import importlib
import random
import socket
import sys
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from requests import HTTPError, Session

from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.downloaders import helper

dl = importlib.import_module("unshackle.core.downloaders.requests")
DEADLINE = 10.0


def payload(index: int, size: int) -> bytes:
    return random.Random(index).randbytes(size)


class Segments(ThreadingHTTPServer):
    """A loopback server of /seg/<i>, each with a payload of its own; it records each request and its Range.

    hook(handler, index, nth) runs before the answer, with the count of earlier requests for the same segment, and
    returns True when it answered the request itself.
    """

    daemon_threads = True
    block_on_close = False

    def __init__(self, size: int) -> None:
        super().__init__(("127.0.0.1", 0), SegmentHandler)
        self.size = size
        self.lock = threading.Lock()
        self.hits: list[tuple[int, str | None]] = []
        self.hook: Callable[[SegmentHandler, int, int], bool] = lambda handler, index, nth: False

    def urls(self, count: int) -> list[str]:
        return [f"http://127.0.0.1:{self.server_address[1]}/seg/{i}" for i in range(count)]

    def handle_error(self, request: object, client_address: object) -> None:
        pass


class SegmentHandler(BaseHTTPRequestHandler):
    server: Segments

    def do_GET(self) -> None:
        srv = self.server
        index = int(self.path.rsplit("/", 1)[-1])
        rng = self.headers.get("Range")
        with srv.lock:
            nth = sum(1 for i, _ in srv.hits if i == index)
            srv.hits.append((index, rng))
        if srv.hook(self, index, nth):
            return
        body = payload(index, srv.size)
        if rng:
            first, _, last = rng.removeprefix("bytes=").partition("-")
            start, end = int(first), min(int(last or len(body) - 1), len(body) - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(body)}")
            body = body[start : end + 1]
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def answer(self, status: int) -> bool:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()
        return True

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def segments() -> Iterator[Callable[[int], Segments]]:
    started: list[Segments] = []

    def start(size: int) -> Segments:
        srv = Segments(size)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        started.append(srv)
        return srv

    yield start
    for srv in started:
        srv.shutdown()
        srv.server_close()


@pytest.fixture
def small_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tail boost for 64 KiB segments in 32 KiB parts, and no hedge."""
    for name, value in dict(
        TAIL_BOOST_MIN_SEGMENT_SIZE=64 << 10, TAIL_BOOST_PART_SIZE=32 << 10, HEDGE_MIN_WAIT=60.0
    ).items():
        monkeypatch.setattr(dl, name, value)


def run(srv: Segments, count: int, out: Path, workers: int, adaptive: bool = False) -> list[dict[str, Any]]:
    """The batch of count segments through requests()."""
    urls = srv.urls(count)
    return list(dl.requests(urls, out, "{i}.bin", session=Session(), max_workers=workers, adaptive=adaptive))


def assert_complete(out: Path, count: int, size: int, events: list[dict[str, Any]]) -> None:
    assert [(out / f"{i}.bin").read_bytes() == payload(i, size) for i in range(count)] == [True] * count
    assert sorted(e["file_downloaded"].name for e in events if "file_downloaded" in e) == sorted(
        f"{i}.bin" for i in range(count)
    )
    assert sorted(p.name for p in out.iterdir()) == sorted(f"{i}.bin" for i in range(count))


@pytest.mark.usefixtures("native")
def test_a_slow_segment_is_raced_and_the_loser_leaves_nothing(
    segments: Callable[[int], Segments], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dl, "HEDGE_MIN_WAIT", 0.2)
    srv = segments(64 << 10)
    hedge_sent, released = threading.Event(), threading.Event()

    def hold_the_first_request_of_the_last_segment(handler: SegmentHandler, index: int, nth: int) -> bool:
        if index != 3:
            return False
        if nth == 1:
            hedge_sent.set()
            return False
        body = payload(index, srv.size)
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body[: len(body) // 2])
        handler.wfile.flush()
        hedge_sent.wait(DEADLINE)
        released.wait(DEADLINE)
        return True

    srv.hook = hold_the_first_request_of_the_last_segment
    try:
        events = run(srv, 4, tmp_path, workers=4)
    finally:
        released.set()

    assert hedge_sent.is_set()
    assert [i for i, _ in srv.hits].count(3) == 2
    assert_complete(tmp_path, 4, srv.size, events)


@pytest.mark.usefixtures("native")
def test_a_segment_that_answers_404_fails_the_batch_with_its_url(
    segments: Callable[[int], Segments], tmp_path: Path
) -> None:
    srv = segments(1 << 10)
    srv.hook = lambda handler, index, nth: index == 1 and handler.answer(404)
    DOWNLOAD_CANCELLED.clear()
    try:
        with pytest.raises(HTTPError) as caught:
            run(srv, 3, tmp_path, 2)
    finally:
        # a failed batch cancels its siblings through the process-wide flag
        DOWNLOAD_CANCELLED.clear()
    assert caught.value.response.status_code == 404
    assert str(caught.value).endswith(f"for url: {srv.urls(3)[1]}")


@pytest.mark.usefixtures("native")
def test_a_segment_whose_connection_is_refused_fails_the_batch_with_its_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dl, "OUTAGE_ATTEMPTS", 1)
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{closed.getsockname()[1]}/seg/0"
    try:
        with pytest.raises(OSError) as caught:
            list(dl.requests([url, url + "1"], tmp_path, "{i}.bin", session=Session(), max_workers=2))
    finally:
        DOWNLOAD_CANCELLED.clear()
    assert " for url: http://127.0.0.1:" in str(caught.value)


@pytest.mark.usefixtures("native")
def test_a_racer_partial_of_an_earlier_run_resumes_from_its_length(
    segments: Callable[[int], Segments], tmp_path: Path
) -> None:
    srv = segments(64 << 10)
    half = srv.size // 2
    (tmp_path / "0.bin.p.!dev").write_bytes(payload(0, srv.size)[:half])

    events = run(srv, 2, tmp_path, workers=2)

    assert (0, f"bytes={half}-") in srv.hits
    assert_complete(tmp_path, 2, srv.size, events)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows drops a trailing slash, so the rename does not fail")
@pytest.mark.usefixtures("native")
def test_a_segment_whose_rename_fails_after_its_claim_fails_the_batch(
    segments: Callable[[int], Segments], tmp_path: Path
) -> None:
    srv = segments(64 << 10)
    items = [dict(url=url, save_path=tmp_path / f"{i}.bin") for i, url in enumerate(srv.urls(8))]
    job = helper.build_job(items, helper.session_spec(Session(), urls=srv.urls(8)), 8, True)
    # a trailing slash makes the final rename fail with ENOTDIR once the racer has claimed the segment
    job["segments"][-1]["path"] += "/"

    with pytest.raises(OSError):
        list(helper.run(job, None))


@pytest.mark.usefixtures("native")
def test_the_adaptive_target_backs_off_on_an_error_burst_and_ramps_up_after_it(
    segments: Callable[[int], Segments], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in dict(ADAPTIVE_TICK=0.2, RETRY_WAIT=0.05, MAX_ATTEMPTS=5, HEDGE_MIN_WAIT=60.0).items():
        monkeypatch.setattr(dl, name, value)
    changes: list[tuple[int, int, str | None]] = []
    backed_off, ramped = threading.Event(), threading.Event()

    def record(old: int, new: int, speed: float, reason: str | None) -> None:
        changes.append((old, new, reason))
        (backed_off if reason == "error_burst" else ramped if backed_off.is_set() else threading.Event()).set()

    monkeypatch.setattr(dl, "log_worker_target", record)
    srv = segments(4 << 10)

    def burst_then_hold(handler: SegmentHandler, index: int, nth: int) -> bool:
        if not backed_off.is_set():
            return nth == 0 and handler.answer(503)
        ramped.wait(DEADLINE)
        return False

    srv.hook = burst_then_hold
    try:
        events = run(srv, 200, tmp_path, workers=8, adaptive=True)
    finally:
        ramped.set()

    assert changes[0] == (8, 4, "error_burst")
    assert (4, 6, "increase") in changes[1:]
    assert_complete(tmp_path, 200, srv.size, events)


@pytest.mark.usefixtures("native", "small_tail")
def test_the_tail_boost_splits_the_last_big_segments_into_ranged_parts(
    segments: Callable[[int], Segments], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = segments(256 << 10)

    events = run(srv, 10, tmp_path, workers=4, adaptive=True)

    parts = {i: [r for j, r in srv.hits if j == i and r not in (None, "bytes=0-0")] for i in range(10)}
    boosted = [i for i, ranges in parts.items() if ranges]
    assert boosted and set(boosted) <= {8, 9}
    assert all(len(parts[i]) >= 2 and (i, "bytes=0-0") in srv.hits for i in boosted)
    assert_complete(tmp_path, 10, srv.size, events)


@pytest.mark.usefixtures("native", "small_tail")
def test_without_adaptive_no_segment_is_split(
    segments: Callable[[int], Segments], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = segments(256 << 10)

    events = run(srv, 10, tmp_path, workers=4)

    assert [r for _, r in srv.hits] == [None] * 10
    assert_complete(tmp_path, 10, srv.size, events)


@pytest.mark.usefixtures("native", "small_tail")
def test_a_failed_tail_part_puts_its_segment_back_whole(
    segments: Callable[[int], Segments], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = segments(256 << 10)
    refused: list[int] = []

    def refuse_the_first_part(handler: SegmentHandler, index: int, nth: int) -> bool:
        if handler.headers.get("Range") in (None, "bytes=0-0"):
            return False
        with srv.lock:
            if refused:
                return False
            refused.append(index)
        return handler.answer(503)

    srv.hook = refuse_the_first_part
    events = run(srv, 10, tmp_path, workers=4, adaptive=True)

    assert refused
    after = srv.hits[
        srv.hits.index(next(h for h in srv.hits if h[0] == refused[0] and h[1] not in (None, "bytes=0-0"))) :
    ]
    assert (refused[0], None) in after
    assert_complete(tmp_path, 10, srv.size, events)


class Records:
    """A debug logger that keeps the operation and context of each record."""

    def __init__(self) -> None:
        self.records: list[tuple[str, dict[str, Any]]] = []

    def log(self, operation: str = "", context: dict[str, Any] | None = None, **kwargs: Any) -> None:
        self.records.append((operation, dict(context or {})))


@pytest.mark.usefixtures("native")
def test_the_helper_writes_the_segment_retry_record(
    segments: Callable[[int], Segments], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dl, "MAX_ATTEMPTS", 2)
    monkeypatch.setattr(dl, "RETRY_WAIT", 0.01)
    srv = segments(4 << 10)
    srv.hook = lambda handler, index, nth: index == 1 and nth % 2 == 0 and handler.answer(503)
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(helper, "log_event", lambda *args, **kwargs: calls.append((args, kwargs)))
    run(srv, 3, tmp_path, workers=2)

    assert calls == [
        (
            ("segment_retry",),
            dict(
                message="503 Service Unavailable, retry 1/1 in 0.0s",
                context={"file": "1.bin.p.!dev", "failures": 1, "resumes": 0},
            ),
        )
    ]


@pytest.mark.usefixtures("native")
@pytest.mark.parametrize(
    ("count", "refuse"),
    [pytest.param(3, 1, id="batch"), pytest.param(1, 0, id="ranged-one-url")],
)
def test_the_helper_writes_the_debug_log_records(
    count: int,
    refuse: int,
    segments: Callable[[int], Segments],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch with one segment refused, and one URL whose ranged parts are refused."""
    srv = segments(256 << 10)
    srv.hook = lambda handler, index, nth: (
        index == refuse and handler.headers.get("Range") != "bytes=0-0" and handler.answer(403)
    )
    records = Records()
    monkeypatch.setattr(dl, "get_debug_logger", lambda: records)
    with pytest.raises(Exception, match="403"):
        run(srv, count, tmp_path, workers=4)
    DOWNLOAD_CANCELLED.clear()

    start = dict(
        url_count=count,
        first_url=srv.urls(count)[0],
        output_dir=str(tmp_path),
        filename="{i}.bin",
        max_workers=4,
        has_proxy=False,
        session_type="Session",
        adaptive=False,
    )
    failed = (
        ("downloader_failed", dict(url_count=count, output_dir=str(tmp_path)))
        if count > 1
        else ("ranged_parallel_failed", dict(error="HTTPError", status=403, action="raise"))
    )
    assert records.records == [("downloader_start", start), failed]
