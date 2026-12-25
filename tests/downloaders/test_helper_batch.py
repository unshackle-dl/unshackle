"""The boltcutter binary runs a segment batch: hedged tail segments, the adaptive worker target, the tail boost, the
fan-out of small segments and the debug-log records.

Each server orders the batch with events and deadlines: it holds a request until the helper has done the step under test.
"""

from __future__ import annotations

import importlib
import itertools
import random
import socket
import sys
import threading
import time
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
    """A loopback server of /seg/<i>, each with a payload of its own; it records each request and its Range. With
    trickle a whole body comes 4 KiB per 20 ms, and with ranges each answer sends Accept-Ranges.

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
        self.trickle = False
        self.ranges = False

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
        if srv.ranges:
            self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        step = 4096 if srv.trickle and not rng else max(1, len(body))
        for at in range(0, len(body), step):
            if at:
                time.sleep(0.02)
            try:
                self.wfile.write(body[at : at + step])
            except OSError:
                return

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


def run(srv: Segments, count: int, out: Path, workers: int | None, adaptive: bool = False) -> list[dict[str, Any]]:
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
@pytest.mark.parametrize("merge", [False, True])
def test_a_consumer_that_stops_with_the_event_pipe_full_gets_a_clean_end(
    segments: Callable[[int], Segments],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    started: list[helper.Process],
    merge: bool,
) -> None:
    """The first segment never arrives, so a merge holds the later ones in memory and writes them out only at its end."""
    monkeypatch.setattr(dl, "HEDGE_MIN_WAIT", 60.0)
    srv, count, out = segments(64), 3000, tmp_path / "segments"
    released = threading.Event()
    srv.hook = lambda handler, index, nth: index == 0 and released.wait(DEADLINE * 3)
    job = dict(output=str(tmp_path / "out.bin"), inflate_max=1 << 20, keep=True, memory=1 << 20) if merge else None
    events = dl.requests(srv.urls(count), out, "{i}.bin", session=Session(), max_workers=8, merge=job)
    try:
        read = [event for event in itertools.islice(events, 40) if "written" in event]
        asked, deadline = 0, time.monotonic() + DEADLINE
        while asked < len(srv.hits):
            assert time.monotonic() < deadline, "boltcutter never stopped asking"
            asked = len(srv.hits)
            time.sleep(0.5)
        assert asked < count, "the event pipe took every event"
        events.close()
    finally:
        released.set()

    assert [worker.proc.returncode for worker in started] == [0]
    names = [f"{event['index']}.bin" if merge else event["file_downloaded"].name for event in read]
    assert names and all((out / name).read_bytes() == payload(int(name[:-4]), srv.size) for name in names)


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
    for name, value in dict(
        ADAPTIVE_TICK=0.2, ADAPTIVE_WAIT=0.2, RETRY_WAIT=0.05, MAX_ATTEMPTS=5, HEDGE_MIN_WAIT=60.0
    ).items():
        monkeypatch.setattr(dl, name, value)
    dl.set_worker_ceiling(16)
    changes: list[tuple[int, int, str | None]] = []
    climbed, backed_off, ramped = threading.Event(), threading.Event(), threading.Event()

    def record(old: int, new: int, speed: float, reason: str | None) -> None:
        changes.append((old, new, reason))
        (backed_off if reason == "errors" else ramped if backed_off.is_set() else climbed).set()

    monkeypatch.setattr(dl, "log_worker_target", record)
    srv = segments(4 << 10)

    def hold_or_fail(handler: SegmentHandler, index: int, nth: int) -> bool:
        if climbed.is_set() and not backed_off.is_set():
            return nth == 0 and handler.answer(503)
        ramped.wait(0.05)
        return False

    srv.hook = hold_or_fail
    events = run(srv, 1500, tmp_path, workers=8, adaptive=True)

    assert changes[:2] == [(8, 16, "climb"), (16, 8, "errors")]
    assert changes[2][0] == 8 < changes[2][1]
    assert_complete(tmp_path, 1500, srv.size, events)


@pytest.mark.usefixtures("native")
@pytest.mark.parametrize("adaptive", [True, False])
@pytest.mark.parametrize(("workers", "ceiling"), [(1, None), (4, None), (4, 8), (None, 24)])
def test_given_workers_cap_the_requests_and_a_higher_ceiling_lets_only_adaptive_workers_pass_it(
    workers: int | None,
    ceiling: int | None,
    adaptive: bool,
    segments: Callable[[int], Segments],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each request holds its connection for the same time, so more requests at a time are faster. A request counts until
    just before its last byte, which the client needs before it starts the next one."""
    for name, value in dict(
        ADAPTIVE_TICK=0.2, ADAPTIVE_WAIT=0.2, HEDGE_MIN_WAIT=60.0, HEDGE_STALL_WAIT=60.0, FAN_BYTES=1
    ).items():
        monkeypatch.setattr(dl, name, value)
    dl.set_worker_ceiling(ceiling)
    start = workers or dl.default_max_workers()
    limit = ceiling if ceiling and adaptive else start
    climbed = threading.Event()
    lock, running, most = threading.Lock(), 0, 0
    srv = segments(32 << 10)

    def held(handler: SegmentHandler, index: int, nth: int) -> bool:
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        if most > start:
            climbed.set()
        body = payload(index, srv.size)
        handler.send_response(200)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body[:-1])
        climbed.wait(0.1)
        with lock:
            running -= 1
        handler.wfile.write(body[-1:])
        return True

    srv.hook = held
    count = start * (100 if limit > start else 12)
    events = run(srv, count, tmp_path, workers=workers, adaptive=adaptive)

    assert most <= limit
    assert climbed.is_set() is (limit > start)
    assert_complete(tmp_path, count, srv.size, events)


@pytest.mark.usefixtures("native", "small_tail")
def test_big_segments_go_to_ranged_parts_on_the_idle_workers(
    segments: Callable[[int], Segments], tmp_path: Path
) -> None:
    srv = segments(128 << 10)
    srv.trickle = srv.ranges = True

    events = run(srv, 2, tmp_path, workers=8)

    parts = {i: [r for j, r in srv.hits if j == i and r] for i in range(2)}
    assert all(len(ranges) >= 2 for ranges in parts.values()), parts
    assert_complete(tmp_path, 2, srv.size, events)


@pytest.mark.usefixtures("native", "small_tail")
def test_a_segment_whose_server_takes_no_ranges_is_not_split(
    segments: Callable[[int], Segments], tmp_path: Path
) -> None:
    srv = segments(128 << 10)
    srv.trickle = True

    events = run(srv, 2, tmp_path, workers=8)

    assert [r for _, r in srv.hits] == [None] * 2
    assert_complete(tmp_path, 2, srv.size, events)


@pytest.mark.usefixtures("native", "small_tail")
def test_a_failed_tail_part_puts_its_segment_back_whole(
    segments: Callable[[int], Segments], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = segments(128 << 10)
    srv.trickle = srv.ranges = True
    monkeypatch.setattr(dl, "MAX_ATTEMPTS", 1)

    def refuse_the_parts_of_0(handler: SegmentHandler, index: int, nth: int) -> bool:
        return index == 0 and handler.headers.get("Range") is not None and handler.answer(503)

    srv.hook = refuse_the_parts_of_0
    events = run(srv, 2, tmp_path, workers=8)

    first_part = next(n for n, (i, r) in enumerate(srv.hits) if i == 0 and r)
    assert any(i == 0 and r is None for i, r in srv.hits[first_part:])
    assert_complete(tmp_path, 2, srv.size, events)


@pytest.mark.usefixtures("native")
def test_small_segments_run_more_requests_per_worker_only_with_the_default_worker_count(
    segments: Callable[[int], Segments], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv = segments(16 << 10)
    now, most = [0], [0]

    def count(handler: SegmentHandler, index: int, nth: int) -> bool:
        with srv.lock:
            now[0] += 1
            most[0] = max(most[0], now[0])
        time.sleep(0.02)
        with srv.lock:
            now[0] -= 1
        return False

    srv.hook = count
    monkeypatch.setattr(dl, "default_max_workers", lambda: 2)
    for workers, (low, high) in ((2, (1, 2)), (None, (3, 8))):
        most[0] = 0
        out = tmp_path / str(workers)
        events = list(dl.requests(srv.urls(60), out, "{i}.bin", session=Session(), max_workers=workers))
        assert low <= most[0] <= high, (workers, most[0])
        assert_complete(out, 60, srv.size, events)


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
    srv.hook = lambda handler, index, nth: index == refuse and (count > 1 or nth > 0) and handler.answer(403)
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
