"""Tests of the download job and history routes: ownership, the list filters and sorts, the event stream and removal."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from aiohttp import web

from unshackle.core.api import download_manager as dm
from unshackle.core.api.download_manager import DownloadJob, DownloadQueueManager, JobStatus
from unshackle.core.api.handlers import api_key_authentication
from unshackle.core.api.routes import setup_routes
from unshackle.core.config import config

pytestmark = pytest.mark.unit

KEY = "test-key"
OTHER_KEY = "other-key"
JOBS = "/api/download/jobs"
HISTORY = "/api/history"
NOON = datetime(2026, 1, 1, 12)


@pytest.fixture
def manager() -> DownloadQueueManager:
    """The manager that the routes use."""
    return dm.get_download_manager()


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch, aiohttp_client: Any) -> Any:
    """A client of an API-only serve that sends KEY."""
    monkeypatch.setattr(config, "serve", {"users": {KEY: {}, OTHER_KEY: {}}})
    app = web.Application(middlewares=[api_key_authentication])
    app["config"] = config.serve
    setup_routes(app)
    return await aiohttp_client(app, headers={"X-Secret-Key": KEY})


def add(
    manager: DownloadQueueManager, title_id: str, owner: str | None = KEY, service: str = "EXAMPLE", **fields: Any
) -> DownloadJob:
    """A job in the manager with these fields set."""
    job = manager.create_job(service, title_id, owner_key=owner)
    for name, value in fields.items():
        setattr(job, name, value)
    return job


async def titles(client: Any, query: str = "") -> list[str]:
    response = await client.get(JOBS + query)
    assert response.status == 200, await response.text()
    return [job["title_id"] for job in (await response.json())["jobs"]]


@pytest.mark.parametrize(
    ("method", "suffix"),
    [("GET", ""), ("GET", "/events"), ("DELETE", ""), ("POST", "/retry"), ("POST", "/priority"), ("POST", "/input")],
)
async def test_a_job_of_another_key_is_not_found(
    client: Any, manager: DownloadQueueManager, method: str, suffix: str
) -> None:
    job = add(manager, "theirs", OTHER_KEY)
    response = await client.request(
        method, f"{JOBS}/{job.job_id}{suffix}", json={"response": "1"} if method == "POST" else None
    )
    assert response.status == 404
    assert (await response.json())["error_code"] == "JOB_NOT_FOUND"
    assert manager.list_jobs() == [job]
    assert job.status is JobStatus.QUEUED


async def test_the_list_and_the_clear_leave_the_jobs_of_another_key_out(
    client: Any, manager: DownloadQueueManager
) -> None:
    add(manager, "mine-queued")
    add(manager, "mine-done", status=JobStatus.COMPLETED)
    add(manager, "shared-done", None, status=JobStatus.FAILED)
    add(manager, "theirs-done", OTHER_KEY, status=JobStatus.COMPLETED)
    assert set(await titles(client)) == {"mine-queued", "mine-done", "shared-done"}

    response = await client.post(f"{JOBS}/clear-finished")
    assert await response.json() == {"removed": 2}
    assert {job.title_id for job in manager.list_jobs()} == {"mine-queued", "theirs-done"}


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("", ["c", "b", "a"]),
        ("?sort_by=created_time&sort_order=asc", ["a", "b", "c"]),
        ("?sort_by=started_time&sort_order=asc", ["b", "c", "a"]),
        ("?sort_by=started_time&sort_order=desc", ["b", "a", "c"]),
        ("?sort_by=completed_time&sort_order=asc", ["b", "c", "a"]),
        ("?sort_by=progress&sort_order=asc", ["b", "a", "c"]),
        ("?sort_by=status&sort_order=asc", ["c", "a", "b"]),
        ("?sort_by=status&sort_order=desc", ["b", "a", "c"]),
        ("?sort_by=service&sort_order=asc", ["b", "a", "c"]),
        ("?status=failed", ["a"]),
        ("?service=OTHER", ["c", "a"]),
    ],
)
async def test_the_list_filters_and_sorts(
    client: Any, manager: DownloadQueueManager, query: str, expected: list[str]
) -> None:
    """Job b has no started or completed time: it comes first in each order."""
    later = [NOON + timedelta(hours=hour) for hour in range(5)]
    add(
        manager,
        "a",
        service="OTHER",
        status=JobStatus.FAILED,
        created_time=NOON,
        started_time=later[3],
        completed_time=later[4],
        progress=50.0,
    )
    add(manager, "b", created_time=later[1])
    add(
        manager,
        "c",
        service="OTHER",
        status=JobStatus.COMPLETED,
        created_time=later[2],
        started_time=later[2],
        completed_time=later[3],
        progress=100.0,
    )
    assert await titles(client, query) == expected


@pytest.mark.parametrize(
    "path", [f"{JOBS}?sort_by=title", f"{JOBS}?sort_order=up", f"{HISTORY}?limit=0", f"{HISTORY}?limit=x"]
)
async def test_a_bad_query_parameter_is_refused(client: Any, path: str) -> None:
    response = await client.get(path)
    assert response.status == 400
    assert (await response.json())["error_code"] == "INVALID_PARAMETERS"


async def read_events(response: Any) -> list[tuple[str, dict[str, Any]]]:
    """The name and the data of each event, up to the end of the stream."""
    body = await asyncio.wait_for(response.text(), timeout=10)
    events = [dict(line.split(": ", 1) for line in event.split("\n")) for event in body.strip().split("\n\n")]
    return [(event["event"], json.loads(event["data"])) for event in events]


async def test_a_finished_job_has_one_full_record_and_its_event_stream_ends(
    client: Any, manager: DownloadQueueManager
) -> None:
    job = add(manager, "t", status=JobStatus.FAILED, error_message="no key", error_traceback="tb")
    shown = await (await client.get(f"{JOBS}/{job.job_id}")).json()
    assert shown["error_message"] == "no key"
    assert "error_traceback" not in shown
    assert await (await client.get(f"{JOBS}?full=true")).json() == {"jobs": [shown]}

    response = await client.get(f"{JOBS}/{job.job_id}/events")
    assert response.content_type == "text/event-stream"
    assert await read_events(response) == [("snapshot", shown), ("failed", shown)]


async def test_the_event_stream_of_a_queued_job_ends_when_a_delete_cancels_it(
    client: Any, manager: DownloadQueueManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = add(manager, "t")
    subscribed = asyncio.Event()
    subscribe = manager.subscribe

    def subscribe_and_tell(job_id: str) -> asyncio.Queue:
        subscribed.set()
        return subscribe(job_id)

    monkeypatch.setattr(manager, "subscribe", subscribe_and_tell)
    response = await client.get(f"{JOBS}/{job.job_id}/events")
    await asyncio.wait_for(subscribed.wait(), timeout=10)
    await client.delete(f"{JOBS}/{job.job_id}")
    events = await read_events(response)
    assert [(name, data["status"]) for name, data in events] == [("snapshot", "queued"), ("cancelled", "cancelled")]


async def test_a_delete_cancels_a_queued_job_and_then_removes_it(client: Any, manager: DownloadQueueManager) -> None:
    job = add(manager, "t")
    response = await client.delete(f"{JOBS}/{job.job_id}")
    assert response.status == 200
    assert job.status is JobStatus.CANCELLED
    assert manager.get_job(job.job_id) is job

    response = await client.delete(f"{JOBS}/{job.job_id}")
    assert (response.status, await response.read()) == (204, b"")
    assert manager.get_job(job.job_id) is None


async def test_a_prioritized_job_runs_first_and_once(
    client: Any, manager: DownloadQueueManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, second, last = (add(manager, title) for title in ("first", "second", "last"))
    assert (await client.post(f"{JOBS}/{second.job_id}/priority")).status == 200
    ran: list[str] = []
    done = asyncio.Event()

    async def run(job: DownloadJob) -> None:
        ran.append(job.title_id)
        job.status = JobStatus.COMPLETED
        if job is last:
            done.set()

    monkeypatch.setattr(manager, "execute_download", run)
    worker = asyncio.create_task(manager.download_worker("w"))
    await asyncio.wait_for(done.wait(), timeout=10)
    worker.cancel()
    await asyncio.wait({worker}, timeout=10)
    assert ran == ["second", "first", "last"]


@pytest.mark.parametrize(("action", "status"), [("priority", JobStatus.COMPLETED), ("retry", JobStatus.QUEUED)])
async def test_an_action_that_the_job_status_does_not_allow_is_a_conflict(
    client: Any, manager: DownloadQueueManager, action: str, status: JobStatus
) -> None:
    job = add(manager, "t", status=status)
    response = await client.post(f"{JOBS}/{job.job_id}/{action}")
    assert response.status == 409
    assert (await response.json())["error_code"] == "CONFLICT"


@pytest.fixture
def history(manager: DownloadQueueManager) -> list[str]:
    """The job ids of four history entries, oldest first: two of KEY, one of KEY for OTHER, one of OTHER_KEY."""
    jobs = [
        add(manager, "a", status=JobStatus.COMPLETED),
        add(manager, "b", status=JobStatus.COMPLETED),
        add(manager, "c", service="OTHER", status=JobStatus.COMPLETED),
        add(manager, "d", OTHER_KEY, status=JobStatus.COMPLETED),
    ]
    for job in jobs:
        dm.record_job_history(job)
    return [job.job_id for job in jobs]


@pytest.mark.parametrize(
    ("services", "query", "expected"),
    [(None, "?limit=1", ["c"]), (["EXAMPLE"], "?limit=1", ["b"]), (None, "?service=EXAMPLE", ["b", "a"])],
    ids=["limit", "limit-allowlist", "service"],
)
async def test_the_history_filters_come_before_the_limit(
    client: Any, history: list[str], services: list[str] | None, query: str, expected: list[str]
) -> None:
    config.serve["users"][KEY] = {"services": services}
    response = await client.get(HISTORY + query)
    assert [entry["title_id"] for entry in (await response.json())["history"]] == expected


async def test_a_key_deletes_only_the_history_it_may_see(client: Any, history: list[str]) -> None:
    config.serve["users"][KEY] = {"services": ["EXAMPLE"]}
    mine, _, not_allowed, theirs = history
    for job_id in (not_allowed, theirs):
        response = await client.delete(f"{HISTORY}/{job_id}")
        assert response.status == 404
        assert (await response.json())["error_code"] == "NOT_FOUND"
    assert (await client.delete(f"{HISTORY}/{mine}")).status == 204
    assert [entry["title_id"] for entry in dm.read_job_history()] == ["d", "c", "b"]
