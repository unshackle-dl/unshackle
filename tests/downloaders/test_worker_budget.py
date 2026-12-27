"""The connections above the workers of each download come from one budget of the run, which helper splits equally."""

import json
from types import SimpleNamespace
from typing import Any

import pytest

from unshackle.core.downloaders import helper

dl = helper.dl
HOOKED = dict(segmented=True, grant=0, default_workers=True, hooks=True, ceiling=64, workers=16)


class Told:
    """A process that records the lines it is told."""

    def __init__(self) -> None:
        self.lines: list[dict[str, Any]] = []

    def tell(self, line: dict[str, Any]) -> None:
        self.lines.append(line)

    def close(self) -> str:
        return ""


class Ends(Told):
    """A process whose job ends at once."""

    def __init__(self) -> None:
        super().__init__()
        self.proc = SimpleNamespace(stdout=iter([b'{"ev": "done", "ok": true}\n']))


@pytest.fixture(autouse=True)
def no_sharing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(helper, "sharing", {})


def test_the_budget_is_split_equally_and_an_ended_batch_gives_its_share_back() -> None:
    first, second, third = Told(), Told(), Told()
    helper.sharing[1] = (first, 48)  # type: ignore[assignment]
    assert helper.share_out(1) == 48
    helper.sharing[2] = (second, 48)  # type: ignore[assignment]
    assert helper.share_out(2) == 24
    assert first.lines == [{"id": 1, "extra": 24}]
    helper.sharing[5] = (third, 48)  # type: ignore[assignment]
    assert helper.share_out(5) == 16
    assert (first.lines[-1], second.lines[-1]) == ({"id": 1, "extra": 16}, {"id": 2, "extra": 16})
    del helper.sharing[1]
    helper.share_out()
    assert (second.lines[-1], third.lines[-1]) == ({"id": 2, "extra": 24}, {"id": 5, "extra": 24})


def test_the_remainder_goes_to_the_oldest_and_no_batch_gets_more_than_it_can_use() -> None:
    batches = {i: Told() for i in (3, 4, 7)}
    helper.sharing.update({3: (batches[3], 10), 4: (batches[4], 10), 7: (batches[7], 2)})  # type: ignore[dict-item]
    assert helper.share_out(7) == 2
    assert [batches[i].lines[-1]["extra"] for i in (3, 4)] == [4, 3]


@pytest.mark.parametrize(
    ("job", "spare"),
    [
        (dict(segmented=True, grant=0, adaptive=True, default_workers=False, hooks=False, ceiling=40, workers=8), 32),
        (dict(segmented=True, grant=0, adaptive=False, default_workers=True, hooks=False, ceiling=64, workers=16), 48),
        (dict(segmented=True, grant=0, adaptive=False, default_workers=False, hooks=False, ceiling=8, workers=8), 0),
        (
            dict(segmented=True, grant=4096, adaptive=False, default_workers=True, hooks=False, ceiling=64, workers=16),
            48,
        ),
        (dict(segmented=True, grant=4096, adaptive=True, default_workers=False, hooks=False, ceiling=40, workers=8), 0),
        (dict(HOOKED, adaptive=False, timeout=None), 48),
        (dict(HOOKED, adaptive=False, timeout=5), 0),
        (dict(HOOKED, adaptive=True, timeout=5), 48),
        (dict(segmented=False, ranged=True, grant=0, adaptive=True, default_workers=True, ceiling=64, workers=16), 48),
        (dict(segmented=False, ranged=True, grant=0, adaptive=True, default_workers=False, ceiling=8, workers=8), 0),
        (dict(segmented=False, ranged=True, grant=0, adaptive=False, default_workers=True, ceiling=64, workers=16), 0),
        (dict(segmented=False, ranged=False, grant=0, adaptive=True, default_workers=True, ceiling=64, workers=16), 0),
    ],
)
def test_only_a_job_that_can_run_more_connections_than_its_workers_shares(job: dict[str, Any], spare: int) -> None:
    assert helper.spare(job) == spare


def test_the_ceiling_is_max_adaptive_workers_else_the_given_workers_else_the_default() -> None:
    assert dl.ceiling_of(16, default_workers=True) == dl.WORKER_CEILING
    assert dl.ceiling_of(8, default_workers=False) == 8
    dl.set_worker_ceiling(32)
    assert (dl.ceiling_of(16, True), dl.ceiling_of(8, False), dl.ceiling_of(40, False)) == (32, 32, 40)


def test_a_batch_holds_its_share_while_it_runs_and_gives_it_back_when_it_ends_or_fails_to_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = Told()
    helper.sharing[0] = (other, 48)  # type: ignore[assignment]
    job = dict(segmented=True, grant=0, adaptive=True, default_workers=True, hooks=False, ceiling=64, workers=16)
    sent: list[dict[str, Any]] = []

    def started(worker: Any, path: Any, line: dict[str, Any]) -> Any:
        sent.append(dict(line["job"]))
        assert other.lines[-1] == {"id": 0, "extra": 24}
        return worker

    monkeypatch.setattr(helper, "binary", lambda: "boltcutter")
    monkeypatch.setattr(helper, "take", lambda session, path: Ends())
    monkeypatch.setattr(helper, "give", lambda session, worker: None)
    monkeypatch.setattr(helper, "start", started)
    assert list(helper.run(dict(job, segments=[]), None)) == []
    assert sent[0]["extra"] == 24
    assert other.lines == [{"id": 0, "extra": 24}, {"id": 0, "extra": 48}]
    assert list(helper.sharing) == [0]

    def refused(worker: Any, path: Any, line: dict[str, Any]) -> Any:
        raise OSError("boltcutter exited")

    monkeypatch.setattr(helper, "start", refused)
    with pytest.raises(OSError):
        list(helper.run(dict(job, segments=[]), None))
    assert other.lines[-1] == {"id": 0, "extra": 48}
    assert list(helper.sharing) == [0]


def single_file(worker: Any, lines: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The job of one adaptive file, whose process is worker and sends lines."""
    worker.proc.stdout = iter([json.dumps(line).encode() + b"\n" for line in lines])
    monkeypatch.setattr(helper, "binary", lambda: "boltcutter")
    monkeypatch.setattr(helper, "take", lambda session, path: worker)
    monkeypatch.setattr(helper, "give", lambda session, worker: None)
    monkeypatch.setattr(helper, "start", lambda worker, path, line: worker)
    job: dict[str, Any] = dict(segmented=False, ranged=True, grant=0, adaptive=True, default_workers=True)
    return dict(job, ceiling=64, workers=16, segments=[dict(url="http://example.test/f", path="f")])


@pytest.mark.parametrize(
    ("total", "shares"),
    [
        ({"parts": 32}, [24, 48]),
        ({"parts": 16}, []),
        ({}, []),
    ],
)
def test_a_single_file_takes_its_share_once_it_is_in_more_parts_than_workers(
    total: dict[str, int], shares: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A small file, a server with no ranges and an older boltcutter send no parts, so the other batches keep theirs."""
    other, worker = Told(), Ends()
    helper.sharing[0] = (other, 48)  # type: ignore[assignment]
    lines = [dict(ev="total", n=9, **total), dict(ev="file", index=0, written=9), dict(ev="done", ok=True)]
    job = single_file(worker, lines, monkeypatch)
    assert dict(total=9) in list(helper.run(job, None))
    assert job["extra"] == 0
    assert [line["extra"] for line in other.lines] == shares
    assert [line["extra"] for line in worker.lines] == shares[:1]
    assert list(helper.sharing) == [0]


def test_a_file_whose_parts_failed_gives_its_share_back_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    other, worker = Told(), Ends()
    helper.sharing[0] = (other, 48)  # type: ignore[assignment]
    failed = dict(ev="ranged_failed", kind="status", status=500, message="500", head=None)
    lines = [dict(ev="total", n=9, parts=32), failed, dict(ev="advance", n=1), dict(ev="done", ok=False)]
    events = helper.run(single_file(worker, lines, monkeypatch), None)
    assert next(events) == dict(total=9)
    assert next(events) == dict(advance=1)
    assert [line["extra"] for line in other.lines] == [24, 48]
    with pytest.raises(OSError):
        list(events)


@pytest.mark.parametrize("raised", [TypeError, KeyboardInterrupt])
def test_a_batch_that_fails_to_start_for_any_reason_gives_its_share_back(
    raised: type[BaseException], monkeypatch: pytest.MonkeyPatch
) -> None:
    other = Told()
    helper.sharing[0] = (other, 48)  # type: ignore[assignment]
    job = dict(segmented=True, grant=0, adaptive=True, default_workers=True, hooks=False, ceiling=64, workers=16)

    def refused(worker: Any, path: Any, line: dict[str, Any]) -> Any:
        raise raised()

    monkeypatch.setattr(helper, "binary", lambda: "boltcutter")
    monkeypatch.setattr(helper, "take", lambda session, path: Ends())
    monkeypatch.setattr(helper, "start", refused)
    with pytest.raises(raised):
        list(helper.run(dict(job, segments=[]), None))
    assert other.lines[-1] == {"id": 0, "extra": 48}
    assert list(helper.sharing) == [0]


class Refuses:
    """A process whose send raises, and which counts its closes."""

    def __init__(self, raised: BaseException) -> None:
        self.raised = raised
        self.closed = 0

    def send(self, line: dict[str, Any]) -> None:
        raise self.raised

    def close(self) -> str:
        self.closed += 1
        return "exited with 1: no output"


@pytest.mark.parametrize("raised", [TypeError(), KeyboardInterrupt()])
def test_a_send_that_fails_for_any_reason_closes_its_process_once(
    raised: BaseException, monkeypatch: pytest.MonkeyPatch
) -> None:
    idle = Refuses(raised)
    with pytest.raises(type(raised)):
        helper.start(idle, "boltcutter", {})  # type: ignore[arg-type]
    assert idle.closed == 1

    dead, fresh = Refuses(BrokenPipeError()), Refuses(raised)
    monkeypatch.setattr(helper, "Process", lambda path: fresh)
    with pytest.raises(type(raised)):
        helper.start(dead, "boltcutter", {})  # type: ignore[arg-type]
    assert (dead.closed, fresh.closed) == (1, 1)


def test_an_interrupt_while_the_share_lines_go_out_gives_the_share_back(monkeypatch: pytest.MonkeyPatch) -> None:
    class Stuck(Told):
        def tell(self, line: dict[str, Any]) -> None:
            raise KeyboardInterrupt()

    helper.sharing[0] = (Stuck(), 48)  # type: ignore[assignment]
    job = dict(segmented=True, grant=0, adaptive=True, default_workers=True, hooks=False, ceiling=64, workers=16)
    monkeypatch.setattr(helper, "binary", lambda: "boltcutter")
    monkeypatch.setattr(helper, "take", lambda session, path: Ends())
    with pytest.raises(KeyboardInterrupt):
        list(helper.run(dict(job, segments=[]), None))
    assert list(helper.sharing) == [0]
