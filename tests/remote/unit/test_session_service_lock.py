"""One remote session owns one service instance, so its service calls take turns under the session lock.

Each test holds the first request in ``get_chapters``, its second service call under the lock, on a Handshake and reads
states, never elapsed time. HANDSHAKE_TIMEOUT only stops a failing test from hanging.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Literal

import pytest

from tests.remote.unit.test_handler_event_loop import HANDSHAKE_TIMEOUT, Handshake
from unshackle.core.api import handlers
from unshackle.core.api.session_store import SessionEntry, get_session_store
from unshackle.core.titles.movie import Movie
from unshackle.core.tracks import Tracks

pytestmark = pytest.mark.unit

TITLE_IDS = ("movie-0001", "movie-0002")


class WatchedLock(asyncio.Lock):
    """An asyncio.Lock that records whether an acquire call found it held, so a test sees a request wait on it."""

    def __init__(self) -> None:
        super().__init__()
        self.waited = False

    async def acquire(self) -> Literal[True]:
        self.waited = self.waited or self.locked()
        return await super().acquire()


class BlockingService:
    """A service that logs its calls and holds ``get_chapters`` until the test releases it."""

    LICENSE_FIRST = False

    def __init__(self) -> None:
        self.session: Any = None
        self.calls: list[str] = []
        self.handshake = Handshake()

    def get_tracks(self, title: Movie) -> Tracks:
        self.calls.append(f"tracks:{title.id}")
        return Tracks()

    def get_chapters(self, title: Movie) -> list[Any]:
        self.calls.append(f"chapters:{title.id}")
        self.handshake.block()
        return []

    def fairplay_bridge(self) -> None:
        return None


async def open_session(session_id: str, service: BlockingService) -> SessionEntry:
    """A remote session with both titles seeded, as a prior titles call would leave it."""
    session = await get_session_store().create("EXAMPLE", service, session_id=session_id)
    session.presence.attached()
    for title_id in TITLE_IDS:
        session.title_map[title_id] = Movie(id_=title_id, service=object, name=title_id, year=2024, language=None)
    return session


def request_tracks(session: SessionEntry, title_id: str) -> asyncio.Task[Any]:
    return asyncio.create_task(handlers.session_tracks_handler({"title_id": title_id}, session.session_id))


async def entered(service: BlockingService) -> bool:
    """Wait on a worker thread, so the loop stays free while the service call holds the lock."""
    return await asyncio.to_thread(service.handshake.entered.wait, HANDSHAKE_TIMEOUT)


async def finish(tasks: list[asyncio.Task[Any]], *sessions: SessionEntry) -> list[dict]:
    """Release the service of each remote session, collect the responses and end the remote sessions."""
    for session in sessions:
        session.service_instance.handshake.resume.set()
    try:
        responses = await asyncio.wait_for(asyncio.gather(*tasks), HANDSHAKE_TIMEOUT)
    finally:
        for session in sessions:
            await get_session_store().delete(session.session_id)
    return [json.loads(response.body) for response in responses]


@pytest.mark.asyncio
async def test_a_second_request_of_one_session_waits_for_the_first() -> None:
    service = BlockingService()
    session = await open_session("lock-test-one", service)
    lock = session.lock = WatchedLock()
    tasks = [request_tracks(session, TITLE_IDS[0])]
    try:
        assert await entered(service)
        tasks.append(request_tracks(session, TITLE_IDS[1]))
        async with asyncio.timeout(HANDSHAKE_TIMEOUT):
            while not (lock.waited or len(service.calls) > 2 or tasks[1].done()):
                await asyncio.sleep(0)
        waited, calls = lock.waited, list(service.calls)
    finally:
        bodies = await finish(tasks, session)

    expected = [f"{call}:{title_id}" for title_id in TITLE_IDS for call in ("tracks", "chapters")]
    assert waited, f"the second request did not wait on the session lock: {bodies}"
    assert calls == expected[:2], "the second request entered the service while the first held it"
    assert service.calls == expected
    assert all("error" not in body for body in bodies), bodies


@pytest.mark.asyncio
async def test_the_tracks_reply_reads_the_drm_of_its_tracks_under_the_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """A licence request swaps ``track.drm`` for its callback, so a read outside the lock could serve the swapped DRM."""
    service = BlockingService()
    service.handshake.resume.set()
    session = await open_session("lock-test-reply", service)
    held: dict[str, bool] = {}

    def watch(owner: Any, name: str) -> None:
        call = getattr(owner, name)

        def watched(*args: Any) -> Any:
            held[name] = session.lock.locked()
            return call(*args)

        monkeypatch.setattr(owner, name, watched)

    watch(handlers.server_keys, "server_drm_candidates")
    watch(handlers, "serialize_tracks_reply")

    [body] = await finish([request_tracks(session, TITLE_IDS[0])], session)

    assert "error" not in body, body
    assert held == {"server_drm_candidates": True, "serialize_tracks_reply": True}


@pytest.mark.asyncio
async def test_a_request_of_another_session_runs_while_the_first_is_held() -> None:
    first, second = BlockingService(), BlockingService()
    sessions = await open_session("lock-test-a", first), await open_session("lock-test-b", second)
    tasks = [request_tracks(sessions[0], TITLE_IDS[0])]
    try:
        assert await entered(first)
        tasks.append(request_tracks(sessions[1], TITLE_IDS[0]))
        assert await entered(second), "a second remote session waited for the first one's lock"
    finally:
        bodies = await finish(tasks, *sessions)

    assert all("error" not in body for body in bodies), bodies
