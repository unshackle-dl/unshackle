"""Unit tests for unshackle.core.api.session_store.SessionStore."""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from unshackle.core.api import session_store as session_store_module
from unshackle.core.api.input_bridge import AUTH_INPUT_TIMEOUT, InputBridge
from unshackle.core.api.session_store import SessionEntry, SessionStore, get_session_store
from unshackle.core.remote_protocol import AuthStatus

pytestmark = pytest.mark.unit


class _FakeService:
    """Minimal stub Service used to fill SessionEntry.service_instance."""

    def __init__(self, tag: str = "TEST") -> None:
        self.tag = tag


@pytest.fixture
def store() -> SessionStore:
    return SessionStore()


async def test_create_returns_entry_with_uuid(store: SessionStore) -> None:
    entry = await store.create("EXAMPLE", _FakeService())
    assert isinstance(entry, SessionEntry)
    assert entry.service_tag == "EXAMPLE"
    assert entry.session_id and len(entry.session_id) >= 32
    assert store.session_count == 1


async def test_create_with_explicit_session_id(store: SessionStore) -> None:
    entry = await store.create("DEMO", _FakeService(), session_id="fixed-id")
    assert entry.session_id == "fixed-id"


async def test_get_returns_none_for_missing(store: SessionStore) -> None:
    assert await store.get("nope") is None


async def test_get_touches_last_accessed(store: SessionStore) -> None:
    entry = await store.create("DEMO", _FakeService())
    before = entry.last_accessed
    entry.idle_since -= 100
    await asyncio.sleep(0.01)
    fetched = await store.get(entry.session_id)
    assert fetched is entry
    assert fetched.last_accessed > before
    assert fetched.idle_seconds < 100


async def test_delete_removes_and_cancels_bridge(store: SessionStore) -> None:
    entry = await store.create("EXAMPLE", _FakeService(), input_bridge=InputBridge())

    deleted = await store.delete(entry.session_id)
    assert deleted is True
    with pytest.raises(RuntimeError, match="cancelled"):
        entry.input_bridge.ensure_active()
    assert entry.channel.ended
    assert entry.auth_status is AuthStatus.AUTHENTICATING  # the delete event reports the login state as it was
    assert store.session_count == 0


async def test_delete_returns_false_when_missing(store: SessionStore) -> None:
    assert await store.delete("missing") is False


@pytest.mark.parametrize("via", ["get", "sweep"])
@pytest.mark.parametrize(
    ("ttl", "status", "idle", "expires"),
    [
        (300, AuthStatus.AUTHENTICATING, 301, False),
        (300, AuthStatus.AUTHENTICATING, AUTH_INPUT_TIMEOUT + 1, True),
        (300, AuthStatus.AUTHENTICATED, 301, True),
        (900, AuthStatus.AUTHENTICATING, AUTH_INPUT_TIMEOUT + 1, False),
        (900, AuthStatus.AUTHENTICATING, 901, True),
        (900, AuthStatus.AUTHENTICATED, AUTH_INPUT_TIMEOUT + 1, False),
        (900, AuthStatus.AUTHENTICATED, 901, True),
    ],
)
async def test_get_and_the_sweep_share_one_expiry_rule(
    store: SessionStore,
    monkeypatch: pytest.MonkeyPatch,
    via: str,
    ttl: int,
    status: AuthStatus,
    idle: float,
    expires: bool,
) -> None:
    """A login that still runs gets max(ttl, AUTH_INPUT_TIMEOUT), never less than an idle authenticated session."""
    monkeypatch.setattr(type(store), "ttl", property(lambda _: ttl))
    bridge = InputBridge()
    bridge.login_status = status
    entry = await store.create("EXAMPLE", _FakeService(), session_id="s", input_bridge=bridge)
    entry.idle_since = time.monotonic() - idle

    if via == "get":
        assert (await store.get("s") is None) is expires
    else:
        assert await store.cleanup_expired() == int(expires)
    assert store.session_count == int(not expires)


@pytest.mark.parametrize("step", [1, -1], ids=["forward", "back"])
@pytest.mark.parametrize("idle", [0, 1], ids=["active", "idle"])
async def test_a_step_of_the_wall_clock_changes_no_expiry(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch, step: int, idle: int
) -> None:
    entry = await store.create("EXAMPLE", _FakeService(), session_id="s")
    entry.idle_since -= idle * (store.ttl + 100)
    stepped = datetime.now(UTC) + timedelta(seconds=step * 2 * (store.ttl + 100))
    monkeypatch.setattr(session_store_module, "datetime", SimpleNamespace(now=lambda tz: stepped))

    assert entry.summary()["idle_seconds"] // (store.ttl + 100) == idle
    assert await store.cleanup_expired() == idle
    assert await store.get("s") is (None if idle else entry)


async def test_session_with_work_in_progress_does_not_expire(store: SessionStore) -> None:
    """A request that holds the lock for longer than the TTL keeps its session and cache directory."""
    entry = await store.create("EXAMPLE", _FakeService(), session_id="busy")
    entry.idle_since = time.monotonic() - store.ttl - 100
    async with entry.lock:
        assert await store.cleanup_expired() == 0
        assert await store.get("busy") is entry


async def test_close_ends_every_session_and_removes_its_cache_dir(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shutdown ends each session without a delete event or a staged service reload."""
    removed: list = []
    published: list = []
    monkeypatch.setattr(SessionStore, "cleanup_cache_dir", staticmethod(removed.append))
    monkeypatch.setattr(session_store_module, "_publish", lambda *a, **k: published.append(a))
    monkeypatch.setattr(session_store_module, "_schedule_pending_reload", lambda tag: published.append(tag))
    a = await store.create("EXAMPLE", _FakeService(), input_bridge=InputBridge(), cache_tag="_sessions/k/s/EXAMPLE")
    b = await store.create("OTHER", _FakeService(), input_bridge=InputBridge())
    published.clear()

    await store.close()
    for entry in (a, b):
        with pytest.raises(RuntimeError, match="cancelled"):
            entry.input_bridge.ensure_active()
        assert entry.channel.ended
    assert removed == [a.cache_tag, None]
    assert store.session_count == 0
    assert published == []


async def test_close_waits_for_a_login_and_stops_the_sweep(store: SessionStore) -> None:
    login = asyncio.create_task(asyncio.sleep(0.05))
    store.track_login(login)
    await store.start_cleanup_loop()
    sweep = store._cleanup_task

    await store.close()
    assert login.done()
    assert store._logins == set()
    assert sweep is not None and sweep.cancelled()


async def test_close_gives_up_on_a_login_that_does_not_end(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_store_module, "LOGIN_WAIT", 0.01)
    login = asyncio.create_task(asyncio.Event().wait())
    store.track_login(login)
    await store.start_cleanup_loop()

    await asyncio.wait_for(store.close(), 5)
    assert not login.done()
    assert store._cleanup_task is None
    login.cancel()


async def test_get_session_store_returns_singleton() -> None:
    a = get_session_store()
    b = get_session_store()
    assert a is b


async def test_max_sessions_evicts_oldest(store: SessionStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(store), "max_sessions", property(lambda _: 2))

    await store.create("A", _FakeService(), session_id="a")
    await asyncio.sleep(0.01)
    b = await store.create("B", _FakeService(), session_id="b")
    await asyncio.sleep(0.01)
    c = await store.create("C", _FakeService(), session_id="c")

    assert store.session_count == 2
    assert await store.get("a") is None  # evicted
    assert (await store.get("b")) is b
    assert (await store.get("c")) is c


async def test_max_sessions_evicts_the_oldest_session_of_the_key_that_holds_the_most(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(store), "max_sessions", property(lambda _: 3))
    await store.create("EXAMPLE", _FakeService(), session_id="a-1", owner_key="KEY-A")
    for n in (1, 2, 3):
        await asyncio.sleep(0.01)
        await store.create("EXAMPLE", _FakeService(), session_id=f"b-{n}", owner_key="KEY-B")

    assert set(store._sessions) == {"a-1", "b-2", "b-3"}


async def test_max_sessions_evicts_a_session_with_work_in_progress_last(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(store), "max_sessions", property(lambda _: 2))
    busy = await store.create("EXAMPLE", _FakeService(), session_id="busy")
    async with busy.lock:
        await asyncio.sleep(0.01)
        await store.create("EXAMPLE", _FakeService(), session_id="idle")
        await store.create("EXAMPLE", _FakeService(), session_id="new")
    assert set(store._sessions) == {"busy", "new"}


async def test_get_expiry_removes_cache_dir(store: SessionStore, monkeypatch: pytest.MonkeyPatch) -> None:
    removed: list = []
    monkeypatch.setattr(SessionStore, "cleanup_cache_dir", staticmethod(removed.append))
    entry = await store.create("EXAMPLE", _FakeService())
    entry.cache_tag = "_sessions/k/s/EXAMPLE"
    entry.idle_since = time.monotonic() - store.ttl - 100
    assert await store.get(entry.session_id) is None
    assert removed == ["_sessions/k/s/EXAMPLE"]


async def test_session_end_applies_staged_service_reload(store: SessionStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """A staged reload swaps in as soon as the last session on that tag ends, not on the next refresh tick."""
    from unshackle.core import services
    from unshackle.core.api import download_manager

    applied: list[set[str]] = []

    def fake_apply(busy: set[str]) -> list[str]:
        applied.append(busy)
        return sorted(services.PENDING - busy)

    monkeypatch.setattr(services, "PENDING", {"EXAMPLE"})
    monkeypatch.setattr(services, "apply_pending", fake_apply)
    monkeypatch.setattr(download_manager, "publish_service_event", lambda *a, **k: None)

    entry = await store.create("EXAMPLE", _FakeService())
    assert await store.delete(entry.session_id)
    await asyncio.sleep(0.05)
    assert applied == [set()]


def _stage_reload(monkeypatch: pytest.MonkeyPatch, pending: set[str], delay: float = 0.0) -> list[set[str]]:
    """Stage ``pending`` for reload and record every apply_pending call; returns the call log."""
    from unshackle.core import services
    from unshackle.core.api import download_manager

    applied: list[set[str]] = []

    def fake_apply(busy: set[str]) -> list[str]:
        if delay:
            time.sleep(delay)
        applied.append(busy)
        return sorted(services.PENDING - busy)

    monkeypatch.setattr(services, "PENDING", pending)
    monkeypatch.setattr(services, "apply_pending", fake_apply)
    monkeypatch.setattr(download_manager, "publish_service_event", lambda *a, **k: None)
    monkeypatch.setattr(download_manager, "_reload_task", None)
    return applied


async def test_session_end_on_unstaged_tag_skips_reload(store: SessionStore, monkeypatch: pytest.MonkeyPatch) -> None:
    applied = _stage_reload(monkeypatch, {"OTHER"})

    entry = await store.create("EXAMPLE", _FakeService())
    assert await store.delete(entry.session_id)
    await asyncio.sleep(0.05)
    assert applied == []


async def test_concurrent_session_ends_reload_once(store: SessionStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Session ends that overlap an in-flight reload share it instead of each re-importing the tag."""
    applied = _stage_reload(monkeypatch, {"EXAMPLE"}, delay=0.05)

    ids = [(await store.create("EXAMPLE", _FakeService())).session_id for _ in range(10)]
    await asyncio.gather(*(store.delete(sid) for sid in ids))
    await asyncio.sleep(0.3)
    assert len(applied) == 1


async def test_eviction_applies_staged_service_reload(store: SessionStore, monkeypatch: pytest.MonkeyPatch) -> None:
    applied = _stage_reload(monkeypatch, {"EXAMPLE"})
    monkeypatch.setattr(type(store), "max_sessions", property(lambda _: 1))

    await store.create("EXAMPLE", _FakeService(), session_id="a")
    await store.create("OTHER", _FakeService(), session_id="b")
    await asyncio.sleep(0.05)
    assert len(applied) == 1


async def test_inline_expiry_applies_staged_service_reload(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    applied = _stage_reload(monkeypatch, {"EXAMPLE"})

    entry = await store.create("EXAMPLE", _FakeService())
    entry.idle_since = time.monotonic() - store.ttl - 100
    assert await store.get(entry.session_id) is None
    await asyncio.sleep(0.05)
    assert applied == [set()]


async def test_cleanup_expired_applies_staged_service_reload_once(
    store: SessionStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cleanup sweep that drops several sessions on one tag schedules one reload for that tag."""
    applied = _stage_reload(monkeypatch, {"EXAMPLE"})
    stale = time.monotonic() - store.ttl - 100
    for sid in ("a", "b"):
        (await store.create("EXAMPLE", _FakeService(), session_id=sid)).idle_since = stale

    assert await store.cleanup_expired() == 2
    await asyncio.sleep(0.05)
    assert applied == [set()]


async def test_live_session_on_same_tag_keeps_it_busy(store: SessionStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ending one of two sessions on a staged tag reports the tag busy; ending the last one frees it."""
    from unshackle.core.api import download_manager

    applied = _stage_reload(monkeypatch, {"EXAMPLE"})
    monkeypatch.setattr(session_store_module, "session_store", store)
    monkeypatch.setattr(download_manager, "download_manager", None)

    first = await store.create("EXAMPLE", _FakeService())
    second = await store.create("EXAMPLE", _FakeService())
    assert await store.delete(first.session_id)
    await asyncio.sleep(0.05)
    assert applied == [{"EXAMPLE"}]

    assert await store.delete(second.session_id)
    await asyncio.sleep(0.05)
    assert applied == [{"EXAMPLE"}, set()]


def test_the_login_state_is_the_one_its_bridge_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """A waiting prompt keeps the session authenticating; the bridge alone moves it to authenticated or failed."""
    entry = SessionEntry("s", "EXAMPLE", None, input_bridge=InputBridge())
    bridge = entry.input_bridge
    assert bridge.channel is entry.channel
    offered = threading.Event()
    monkeypatch.setattr(entry.channel, "offer", lambda ask: offered.set() or False)
    answers: list[str] = []
    worker = threading.Thread(target=lambda: answers.append(bridge.request_input("Code?")))
    worker.start()
    assert offered.wait(5)
    assert bridge.get_pending_ask().prompt == "Code?"
    assert entry.auth_status is AuthStatus.AUTHENTICATING
    assert bridge.submit_response("1234")
    worker.join(5)
    assert answers == ["1234"]

    bridge.login_status = AuthStatus.AUTHENTICATED
    assert entry.summary()["auth_status"] == "authenticated"
    bridge.login_status = AuthStatus.FAILED
    assert entry.summary()["auth_status"] == "failed"
    assert SessionEntry("s", "EXAMPLE", None).auth_status is AuthStatus.AUTHENTICATED


def test_add_tracks_registers_every_track_of_a_title() -> None:
    entry = SessionEntry("s", "EXAMPLE", None)
    video, audio, subtitle, other = (SimpleNamespace(id=i) for i in ("v", "a", "s", "o"))
    entry.add_tracks("t1", SimpleNamespace(videos=[video], audio=[audio], subtitles=[subtitle]))  # type: ignore[arg-type]
    entry.add_tracks("t2", SimpleNamespace(videos=[other], audio=[], subtitles=[]))  # type: ignore[arg-type]
    assert entry.tracks == {"v": video, "a": audio, "s": subtitle, "o": other}
    assert entry.tracks_by_title == {"t1": {"v": video, "a": audio, "s": subtitle}, "t2": {"o": other}}
