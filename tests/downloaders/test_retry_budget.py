"""RetryBudget, the retry counters of one download() call, and how download() feeds it."""

import importlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests as rq

from unshackle.core.constants import DOWNLOAD_CANCELLED
from unshackle.core.downloaders.requests import RetryAction, RetryBudget, RetryVerdict

dl = importlib.import_module("unshackle.core.downloaders.requests")

MB = 1024 * 1024


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dl, "retry_sleep", lambda exc, attempts: float(attempts))


def fail(
    budget: RetryBudget, outage: bool = False, progress: int = 0, item_range: bool = False, stop: bool = False
) -> RetryVerdict:
    return budget.on_failure(OSError("cut"), outage=outage, progress=progress, item_range=item_range, stop=stop)


@pytest.mark.parametrize(
    ("outage", "limit"),
    [(False, dl.MAX_ATTEMPTS), (True, dl.OUTAGE_ATTEMPTS)],
    ids=["attempts", "outages"],
)
def test_budget_gives_up_on_the_limit_th_failure(outage: bool, limit: int) -> None:
    budget = RetryBudget()
    verdicts = [fail(budget, outage=outage) for _ in range(limit)]
    assert [v.action for v in verdicts] == [RetryAction.RETRY] * (limit - 1) + [RetryAction.GIVE_UP]
    assert [v.tries for v in verdicts[:-1]] == list(range(1, limit))
    assert [v.delay for v in verdicts[:-1]] == [float(t) for t in range(1, limit)]
    assert all(v.limit == limit for v in verdicts)
    assert budget.failures == limit


def test_outages_and_attempts_count_apart() -> None:
    budget = RetryBudget()
    for _ in range(dl.MAX_ATTEMPTS - 1):
        assert fail(budget).action is RetryAction.RETRY
    for _ in range(dl.OUTAGE_ATTEMPTS - 1):
        assert fail(budget, outage=True).action is RetryAction.RETRY
    assert fail(budget).action is RetryAction.GIVE_UP
    assert budget.failures == dl.MAX_ATTEMPTS + dl.OUTAGE_ATTEMPTS - 1


def test_stop_gives_up_at_once_and_still_counts_the_failure() -> None:
    budget = RetryBudget()
    assert fail(budget, stop=True).action is RetryAction.GIVE_UP
    assert budget.failures == 1


@pytest.mark.parametrize(
    ("offsets", "refreshed"),
    [((None,), True), ((5,), True), ((5, 5), False), ((5, 3), False), ((5, 6), True)],
    ids=["sub-range", "new-high", "same-offset", "below-high", "past-high"],
)
def test_progress_refreshes_both_counters(offsets: tuple[int | None, ...], refreshed: bool) -> None:
    budget = RetryBudget()
    for offset in offsets[:-1]:
        budget.on_progress(offset)
    fail(budget)
    fail(budget, outage=True)
    budget.on_progress(offsets[-1])
    assert (budget.attempts, budget.outages) == ((1, 0) if refreshed else (2, 1))


def test_resume_spends_no_attempt_and_halves_the_request_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dl, "MIN_REQUEST_CHUNK", dl.REQUEST_CHUNK_SIZE // 4)
    budget = RetryBudget()
    limits = []
    for _ in range(4):
        verdict = fail(budget, progress=dl.MIN_RESUME_PROGRESS)
        assert (verdict.action, verdict.tries) == (RetryAction.RESUME, 1)
        limits.append(budget.request_limit)
    assert limits == [dl.REQUEST_CHUNK_SIZE, dl.REQUEST_CHUNK_SIZE // 2] + [dl.REQUEST_CHUNK_SIZE // 4] * 2
    assert (budget.resumes, budget.attempts) == (4, 1)


def test_item_range_resume_keeps_the_request_whole() -> None:
    budget = RetryBudget()
    assert fail(budget, progress=MB, item_range=True).action is RetryAction.RESUME
    assert budget.request_limit is None


def test_small_progress_is_a_retry() -> None:
    budget = RetryBudget()
    assert fail(budget, progress=dl.MIN_RESUME_PROGRESS - 1).action is RetryAction.RETRY
    assert (budget.resumes, budget.attempts) == (0, 2)


def test_resumes_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dl, "MAX_RESUMES", 2)
    budget = RetryBudget()
    actions = [fail(budget, progress=MB).action for _ in range(2 + dl.MAX_ATTEMPTS)]
    assert actions == [RetryAction.RESUME] * 2 + [RetryAction.RETRY] * (dl.MAX_ATTEMPTS - 1) + [RetryAction.GIVE_UP]


BODY = bytes(range(256)) * 64
STEP = 1024


class _StepServer(ThreadingHTTPServer):
    """Answers each range with at most STEP bytes; with ``fail_once`` the first request for each range gets a 503."""

    daemon_threads = True

    def __init__(self, fail_once: bool) -> None:
        self.fail_once = fail_once
        self.seen: set[str | None] = set()
        super().__init__(("127.0.0.1", 0), _StepHandler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}/a"


class _StepHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    server: _StepServer

    def log_message(self, *_: object) -> None:
        pass

    def do_GET(self) -> None:
        header = self.headers.get("Range")
        if self.server.fail_once and header not in self.server.seen:
            self.server.seen.add(header)
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start_s, _, end_s = (header or "bytes=0-").removeprefix("bytes=").partition("-")
        start = int(start_s)
        end = min(int(end_s) if end_s else len(BODY) - 1, start + STEP - 1)
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(BODY)}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        self.wfile.write(BODY[start : end + 1])


@pytest.fixture
def serve(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(dl, "retry_sleep", lambda exc, attempts: 0.0)
    monkeypatch.setattr(dl, "MAX_ATTEMPTS", 3)
    monkeypatch.setattr(dl, "MIN_RESUME_PROGRESS", STEP)
    monkeypatch.setattr(dl, "REQUEST_CHUNK_SIZE", STEP)
    DOWNLOAD_CANCELLED.clear()
    servers: list[_StepServer] = []

    def start(fail_once: bool) -> _StepServer:
        server = _StepServer(fail_once)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()
    DOWNLOAD_CANCELLED.clear()


@pytest.mark.parametrize("fail_once", [False, True], ids=["clean", "each-step-fails-once"])
@pytest.mark.parametrize("part_mode", [False, True], ids=["resume", "part"])
def test_download_refreshes_the_budget_on_each_step(tmp_path, serve, part_mode: bool, fail_once: bool) -> None:
    server = serve(fail_once)
    save_path = tmp_path / "a.bin"
    part = {}
    if part_mode:
        save_path.write_bytes(bytes(len(BODY)))
        part = {"part_offset": 0, "part_end": len(BODY) - 1}
    retried: list[Exception] = []

    list(dl.download(url=server.url, save_path=save_path, session=rq.Session(), on_retry=retried.append, **part))

    assert save_path.read_bytes() == BODY
    assert len(retried) == (len(BODY) // STEP if fail_once else 0)
