"""Dashboard auth split, stats middleware, log ring buffer and session events."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import uuid
from collections import deque
from datetime import UTC, datetime, timedelta

import pytest
from aiohttp import web

from unshackle.core.api import handlers
from unshackle.core.api.events import EventBus, bus
from unshackle.core.api.handlers import api_key_authentication, dashboard_authentication
from unshackle.core.api.routes import cors_middleware, no_5xx_middleware, setup_routes
from unshackle.core.api.session_store import SessionStore
from unshackle.core.api.stats import RATE_LIMIT_WINDOW, RingLogHandler, key_id, stats, stats_middleware
from unshackle.core.config import config
from unshackle.core.remote_protocol import APIErrorCode, coded

pytestmark = pytest.mark.unit


@pytest.fixture
def dashboard_cfg(monkeypatch):
    monkeypatch.setitem(config.serve, "dashboard", {"key": "dash-secret"})
    monkeypatch.setitem(config.serve, "users", {"tier-key": {"username": "tier1"}})
    monkeypatch.setitem(config.serve, "services", None)
    stats.requests_total = 0
    stats.requests_rejected = 0
    stats.keys.clear()


def make_app(dashboard: bool = True) -> web.Application:
    app = web.Application(middlewares=[cors_middleware, stats_middleware, dashboard_authentication])
    app["config"] = {"users": {}}
    app["debug_api"] = False
    setup_routes(app, remote_only=True, dashboard=dashboard)
    return app


async def test_dashboard_key_split(aiohttp_client, dashboard_cfg) -> None:
    client = await aiohttp_client(make_app())
    assert (await client.get("/api/dashboard/status", headers={"X-Secret-Key": "tier-key"})).status == 401
    assert (await client.get("/api/dashboard/status")).status == 401
    resp = await client.get("/api/dashboard/status", headers={"X-Secret-Key": "dash-secret"})
    assert resp.status == 200
    body = await resp.json()
    assert body["mode"] and "uptime_seconds" in body and body["sessions"] == 0
    # rejected requests count only as rejected; accepted ones are keyed by masked label
    assert stats.requests_total == 3 and stats.requests_rejected == 2 and stats.requests_by_key == {"dash…": 1}
    await client.get("/api/health", headers={"X-Secret-Key": "tier-key"})
    assert stats.requests_by_key["tier1"] == 1


async def test_status_reports_the_wire_bytes_and_the_cpu_time(aiohttp_client, dashboard_cfg) -> None:
    stats.bytes_in = stats.bytes_out = 0
    client = await aiohttp_client(make_app())
    await client.post("/api/session/create", data=b"x" * 100, headers={"X-Secret-Key": "tier-key"})
    body = await (await client.get("/api/dashboard/status", headers={"X-Secret-Key": "dash-secret"})).json()
    assert body["bytes_in"] == 100 and body["bytes_out"] > 0
    again = await (await client.get("/api/dashboard/status", headers={"X-Secret-Key": "dash-secret"})).json()
    assert again["bytes_out"] == body["bytes_out"]
    assert isinstance(body["cpu_seconds"], float) and body["cpu_seconds"] > 0


async def test_dashboard_routes_absent_without_key(aiohttp_client, dashboard_cfg) -> None:
    client = await aiohttp_client(make_app(dashboard=False))
    assert (await client.get("/api/dashboard/status", headers={"X-Secret-Key": "dash-secret"})).status == 404


def test_ring_since_and_level() -> None:
    ring = RingLogHandler(maxlen=3)
    ring.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger("test.ring")
    logger.propagate = False
    logger.addHandler(ring)
    logger.setLevel(logging.DEBUG)
    for i in range(5):
        (logger.warning if i % 2 else logger.info)(f"m{i}")
    assert [r["msg"] for r in ring.records] == ["m2", "m3", "m4"]
    assert ring.seq == 5
    assert [r["msg"] for r in ring.since(3)] == ["m3", "m4"]
    assert [r["msg"] for r in ring.since(0, "warning")] == ["m3"]


def test_bus_publish_reenters_its_lock() -> None:
    local = EventBus()

    def nested() -> None:
        with local._lock:
            local.publish("log", {})

    worker = threading.Thread(target=nested, daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), "publish() deadlocked re-entering its own lock"
    assert [item["seq"] for item in local.since(0)] == [1]


def test_a_poll_during_a_replacement_neither_waits_nor_misses_the_new_event() -> None:
    removing, polled = threading.Event(), threading.Event()

    class PausedDeque(deque):
        def remove(self, value) -> None:
            removing.set()
            assert polled.wait(10)
            super().remove(value)

    local = EventBus()
    local.history = PausedDeque(maxlen=10)
    old = local.publish("job", {"n": 1})
    writer = threading.Thread(target=local.publish, args=("job", {"n": 2}, old), daemon=True)
    writer.start()
    assert removing.wait(10)
    polls: list = []
    reader = threading.Thread(target=lambda: polls.append((local.seq, local.since(old["seq"]))), daemon=True)
    reader.start()
    reader.join(5)
    waited = reader.is_alive()
    polled.set()
    writer.join(10)
    assert not waited, "since() waited for the writer"
    assert [(seq, [item["data"]["n"] for item in items]) for seq, items in polls] == [(2, [2])]
    assert [item["data"]["n"] for item in local.since(0)] == [2]


def test_polls_beside_a_writer_thread_get_each_other_event_once_and_in_order() -> None:
    local = EventBus(history=5000)
    started, done = threading.Event(), threading.Event()

    def write() -> None:
        try:
            item = None
            for n in range(4000):
                item = local.publish("job", {"n": n}, item)
                local.publish("log", {"n": n})
                started.set()
        finally:
            done.set()

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    assert started.wait(10)
    cursor, got, last = 0, [], False
    while not last:
        last = done.is_set()
        before = local.seq
        items = local.since(cursor)
        cursor = max(cursor, handlers._poll_cursor(before, items))
        got += items
    seqs = [item["seq"] for item in got]
    assert seqs == sorted(set(seqs))
    assert [item["data"]["n"] for item in got if item["event"] == "log"] == list(range(4000))
    assert [item["data"]["n"] for item in got if item["event"] == "job"][-1] == 3999
    assert [item["event"] for item in local.since(0)].count("job") == 1


def test_an_append_while_a_poll_filters_the_history_does_not_break_the_poll() -> None:
    local = EventBus()

    class Appending(dict):
        def __getitem__(self, key: str):
            local.history.appendleft({"seq": 3})
            return super().__getitem__(key)

    local.history.extendleft([Appending(seq=1), {"seq": 2}])
    assert [item.get("seq") for item in local.since(0)] == [1, 2]


def test_a_replaced_event_that_already_left_the_full_history_is_ignored() -> None:
    local = EventBus(history=2)
    old = local.publish("job", {"n": 1})
    local.publish("log", {})
    local.publish("log", {})
    local.publish("job", {"n": 2}, old)
    assert [item["seq"] for item in local.since(0)] == [3, 4]


def test_ring_masks_host_paths_and_secrets_in_records() -> None:
    """The ring feeds both /api/logs and the SSE stream, so it must mask on the way in."""
    from pathlib import Path

    import unshackle.core.utils.redact as redact_mod

    root = str(Path(redact_mod.__file__).resolve().parents[3])
    ring = RingLogHandler(maxlen=3)
    ring.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger("test.ring.redact")
    logger.setLevel(logging.INFO)
    logger.addHandler(ring)
    logger.error(f'File "{root}/unshackle/services/EXAMPLE/__init__.py" 404: https://api.x/y?token=abc')
    logger.removeHandler(ring)

    msg = ring.records[-1]["msg"]
    assert root not in msg
    assert "<unshackle>/unshackle/services/EXAMPLE" in msg
    assert "token=abc" not in msg
    assert "https://api.x/y" in msg
    assert ring.since(0, logger="test") and not ring.since(0, logger="other")


async def test_session_events() -> None:
    queue = bus.subscribe()
    try:
        store = SessionStore()
        entry = await store.create("EXAMPLE", object())
        assert [e.session_id for e in store.list()] == [entry.session_id]
        await store.delete(entry.session_id)
        create, delete = queue.get_nowait(), queue.get_nowait()
        assert create["event"] == "session" and create["data"]["action"] == "create"
        assert delete["data"]["action"] == "delete" and delete["data"]["id"] == entry.session_id
        assert "owner_key" not in create["data"]
    finally:
        bus.unsubscribe(queue)
    await asyncio.sleep(0)


async def test_events_burst_mode(aiohttp_client, dashboard_cfg) -> None:
    client = await aiohttp_client(make_app())
    mark = bus.seq
    bus.publish("session", {"action": "create", "id": "s1"})
    bus.publish("session", {"action": "delete", "id": "s1"})
    resp = await client.get(f"/api/dashboard/events?since={mark}", headers={"X-Secret-Key": "dash-secret"})
    assert resp.status == 200
    body = await resp.json()
    assert body["seq"] == bus.seq and "stats" in body
    assert [e["data"]["action"] for e in body["events"] if e["event"] == "session"] == ["create", "delete"]


async def test_a_reconnect_does_not_replay_a_replaced_event(aiohttp_client, dashboard_cfg, monkeypatch) -> None:
    local = EventBus()
    monkeypatch.setattr("unshackle.core.api.events.bus", local)
    client = await aiohttp_client(make_app())
    local.publish("session", {"action": "create"})
    old = local.publish("job", {"progress": 1.0})
    local.publish("session", {"action": "delete"})
    local.publish("job", {"progress": 2.0}, old)
    headers = {"X-Secret-Key": "dash-secret", "Last-Event-ID": "1"}
    async with client.get("/api/dashboard/events", headers=headers) as resp:
        frames = [await asyncio.wait_for(resp.content.readuntil(b"\n\n"), 10) for _ in range(3)]
    assert frames[0].startswith(b"event: stats")
    assert frames[1:] == [
        b'id: 3\nevent: session\ndata: {"action":"delete"}\n\n',
        b'id: 4\nevent: job\ndata: {"progress":2.0}\n\n',
    ]


def test_bus_close_ends_a_full_subscriber_queue() -> None:
    local = EventBus()
    queue: asyncio.Queue = asyncio.Queue(maxsize=1)
    local._subs.append(queue)
    local.publish("session", {"action": "create"})
    local.close()
    assert queue.get_nowait() is None


async def test_the_event_stream_ends_at_serve_shutdown(aiohttp_client, dashboard_cfg) -> None:
    from unshackle.core.api.download_manager import shutdown_download_manager
    from unshackle.core.api.events import close_event_streams

    app = make_app()
    assert {close_event_streams, shutdown_download_manager} <= set(app.on_shutdown)
    client = await aiohttp_client(app)
    resp = await client.get("/api/dashboard/events", headers={"X-Secret-Key": "dash-secret"})
    assert resp.status == 200
    await asyncio.wait_for(resp.content.readuntil(b"\n\n"), timeout=10)
    await close_event_streams(app)
    await asyncio.wait_for(resp.content.read(), timeout=10)
    assert resp.content.at_eof()


async def test_session_action_log() -> None:
    store = SessionStore()
    entry = await store.create("EXAMPLE", object(), owner_key="k")
    queue = bus.subscribe()
    try:
        store.record_action(entry.session_id, {"action": "titles", "status": 200})
        store.record_action("missing", {"action": "titles", "status": 200})
        assert entry.summary()["actions"] == [{"action": "titles", "status": 200}]
        event = queue.get_nowait()["data"]
        assert event["action"] == "update" and queue.empty()
        assert event["action_entry"] == {"action": "titles", "status": 200} and "actions" not in event
    finally:
        bus.unsubscribe(queue)


async def test_key_stats_separate_unnamed_keys_sharing_a_prefix(aiohttp_client, monkeypatch) -> None:
    """mask_key truncates to four characters, so two unnamed keys can share a label."""
    monkeypatch.setitem(config.serve, "dashboard", {"key": "dash-secret"})
    monkeypatch.setitem(config.serve, "users", {"abcd-one": {}, "abcd-two": {}})
    stats.keys.clear()
    client = await aiohttp_client(make_app())
    await client.get("/api/health", headers={"X-Secret-Key": "abcd-one"})
    for _ in range(2):
        await client.get("/api/health", headers={"X-Secret-Key": "abcd-two"})

    # The legacy label-keyed view still merges them; that is why /keys exists.
    assert stats.requests_by_key["abcd…"] == 3
    assert stats.keys[key_id("abcd-one")].requests == 1
    assert stats.keys[key_id("abcd-two")].requests == 2

    resp = await client.get("/api/dashboard/keys", headers={"X-Secret-Key": "dash-secret"})
    rows = {r["id"]: r for r in await resp.json()}
    assert rows[key_id("abcd-one")]["requests"] == 1
    assert rows[key_id("abcd-two")]["requests"] == 2
    assert all(r["rate_limit"] is None for r in rows.values())


def test_rate_limit_window(monkeypatch) -> None:
    monkeypatch.setitem(config.serve, "tiers", {"bot": {"rate_limit": 2}})
    monkeypatch.setitem(config.serve, "users", {"k": {"tier": "bot"}, "free": {}})
    stats.keys.clear()

    assert stats.check_rate_limit("k") is None
    assert stats.check_rate_limit("k") is None
    retry_after = stats.check_rate_limit("k")
    assert retry_after is not None and 0 < retry_after <= RATE_LIMIT_WINDOW

    # A key with no tier and no override is unlimited and never opens a window.
    assert all(stats.check_rate_limit("free") is None for _ in range(5))

    # The window is fixed, not sliding: it reopens once the hour has passed.
    stats.keys[key_id("k")].window_start -= RATE_LIMIT_WINDOW + 1
    assert stats.check_rate_limit("k") is None


def test_rate_limit_per_key_override_beats_tier(monkeypatch) -> None:
    monkeypatch.setitem(config.serve, "tiers", {"bot": {"rate_limit": 2}})
    monkeypatch.setitem(config.serve, "users", {"k": {"tier": "bot", "rate_limit": 5}})
    stats.keys.clear()
    assert [stats.check_rate_limit("k") for _ in range(5)] == [None] * 5
    assert stats.check_rate_limit("k") is not None


async def test_rate_limited_request_returns_429(aiohttp_client, monkeypatch) -> None:
    monkeypatch.setitem(config.serve, "dashboard", {"key": "dash-secret"})
    monkeypatch.setitem(config.serve, "tiers", {"bot": {"rate_limit": 1}})
    monkeypatch.setitem(config.serve, "users", {"tier-key": {"username": "tier1", "tier": "bot"}})
    stats.keys.clear()

    app = web.Application(
        middlewares=[cors_middleware, stats_middleware, dashboard_authentication, api_key_authentication]
    )
    app["config"] = {"users": {"tier-key": {}}}
    app["debug_api"] = False
    setup_routes(app, remote_only=True, dashboard=True)
    client = await aiohttp_client(app)

    resp = await client.get("/api/services", headers={"X-Secret-Key": "tier-key"})
    assert resp.status == 200
    assert (resp.headers["X-RateLimit-Limit"], resp.headers["X-RateLimit-Remaining"]) == ("1", "0")
    assert 0 < int(resp.headers["X-RateLimit-Reset"]) <= 3600
    resp = await client.get("/api/services", headers={"X-Secret-Key": "tier-key"})
    assert resp.status == 429 and int(resp.headers["Retry-After"]) > 0
    assert resp.headers["X-RateLimit-Remaining"] == "0"
    assert (await client.get("/api/health", headers={"X-Secret-Key": "tier-key"})).status == 200
    assert (await client.get("/api/health")).status == 401
    # The dashboard key leaves the middleware before the limit check, so it always answers.
    assert (await client.get("/api/dashboard/status", headers={"X-Secret-Key": "dash-secret"})).status == 200


async def test_dashboard_session_logs(aiohttp_client, dashboard_cfg) -> None:
    from unshackle.core.api.session_log import SessionLogBuffer
    from unshackle.core.api.session_store import get_session_store

    store = get_session_store()
    entry = await store.create("EXAMPLE", object())
    entry.log_buffer = SessionLogBuffer()
    entry.log_buffer.append(logging.ERROR, "login rejected: MFA required")
    assert entry.summary()["log_seq"] == 1

    client = await aiohttp_client(make_app())
    headers = {"X-Secret-Key": "dash-secret"}
    body = await (await client.get(f"/api/dashboard/sessions/{entry.session_id}/logs", headers=headers)).json()
    assert body["last_seq"] == 1
    assert body["records"][0]["message"] == "login rejected: MFA required"

    # A cursor read, so the client draining the same buffer still gets every record.
    empty = await (await client.get(f"/api/dashboard/sessions/{entry.session_id}/logs?since=1", headers=headers)).json()
    assert empty["records"] == [] and empty["last_seq"] == 1

    assert (await client.get("/api/dashboard/sessions/nope/logs", headers=headers)).status == 404
    await store.delete(entry.session_id)


async def test_drain_refuses_new_work_and_warns_open_sessions(aiohttp_client, dashboard_cfg) -> None:
    from unshackle.core.api.download_manager import get_download_manager
    from unshackle.core.api.errors import APIError
    from unshackle.core.api.session_log import SessionLogBuffer
    from unshackle.core.api.session_store import get_session_store

    store = get_session_store()
    entry = await store.create("EXAMPLE", object())
    entry.log_buffer = SessionLogBuffer()
    client = await aiohttp_client(make_app())
    headers = {"X-Secret-Key": "dash-secret"}
    try:
        body = await (await client.post("/api/dashboard/drain", headers=headers)).json()
        assert body["draining"] is True and body["sessions"] == 1
        await client.post("/api/dashboard/drain", headers=headers)
        assert [r["level"] for r in entry.log_buffer.since(0)] == ["WARNING"]

        create = {"session_id": str(uuid.uuid4())}
        refused = await client.post("/api/session/create", json=create)
        assert refused.status == 409
        assert (await refused.json())["error_code"] == "SERVER_DRAINING"
        with pytest.raises(APIError, match="restarts for an update"):
            get_download_manager().create_job("EXAMPLE", "t")

        body = await (await client.delete("/api/dashboard/drain", headers=headers)).json()
        assert body["draining"] is False
        assert (await client.post("/api/session/create", json=create)).status == 400
    finally:
        store.stop_drain()
        await store.delete(entry.session_id)


async def test_dashboard_log_read_does_not_touch_the_session() -> None:
    from unshackle.core.api.session_store import SessionStore

    store = SessionStore()
    entry = await store.create("EXAMPLE", object())

    stale = datetime.now(UTC) - timedelta(seconds=1)
    entry.last_accessed = stale
    assert store.peek(entry.session_id) is entry
    assert entry.last_accessed == stale

    # get() is the touching read, and is why the dashboard must not use it.
    await store.get(entry.session_id)
    assert entry.last_accessed > stale


async def test_dashboard_services_lists_only_configured(aiohttp_client, dashboard_cfg, monkeypatch) -> None:
    from pathlib import Path

    from unshackle.core import services as services_module

    monkeypatch.setattr(services_module, "SERVICES", [Path(f"/svc/{t}/__init__.py") for t in ("AAA", "BBB", "CCC")])
    client = await aiohttp_client(make_app())
    headers = {"X-Secret-Key": "dash-secret"}

    async def listed() -> set[str]:
        rows = await (await client.get("/api/dashboard/services", headers=headers)).json()
        count = (await (await client.get("/api/dashboard/status", headers=headers)).json())["services"]
        assert count == len(rows)
        return {r["tag"] for r in rows}

    assert await listed() == {"AAA", "BBB", "CCC"}
    users = {"k1": {"services": ["aaa"]}, "k2": {"services": ["BBB", 1]}, "k3": {"services": "CCC"}, "k4": {}}
    monkeypatch.setitem(config.serve, "users", users)
    assert await listed() == {"AAA", "BBB"}
    monkeypatch.setitem(config.serve, "users", ["not", "a", "mapping"])
    assert await listed() == {"AAA", "BBB", "CCC"}
    monkeypatch.setitem(config.serve, "services", ["CCC"])
    assert await listed() == {"CCC"}
    everything = await (await client.get("/api/dashboard/services?all=1", headers=headers)).json()
    assert {r["tag"] for r in everything} == {"AAA", "BBB", "CCC"}


async def test_unknown_key_on_open_route_does_not_grow_key_stats(aiohttp_client, monkeypatch) -> None:
    """Counters keyed by the raw header of an unknown key would grow without bound."""
    monkeypatch.setitem(config.serve, "users", {"real": {}})
    stats.keys.clear()
    client = await aiohttp_client(make_app())
    for i in range(20):
        assert (await client.get("/api/health", headers={"X-Secret-Key": f"garbage-{i}"})).status == 200
    await client.get("/api/health", headers={"X-Secret-Key": "real"})
    assert set(stats.keys) == {"anonymous", key_id("real")}
    assert stats.keys["anonymous"].requests == 20


async def test_refresh_events_never_report_a_failed_reload_as_applied() -> None:
    from unshackle.core.api.events import publish_refresh_events

    queue: asyncio.Queue = bus.subscribe()
    try:
        publish_refresh_events(
            [
                {
                    "spec": "x",
                    "updated": True,
                    "changes": ["~GOOD", "~BAD", "~BUSY"],
                    "deferred": ["BUSY"],
                    "load_errors": ["BAD: failed to import - ImportError: boom"],
                }
            ]
        )
        events = []
        while not queue.empty():
            events.append(queue.get_nowait()["data"])
    finally:
        bus.unsubscribe(queue)
    by_action = {e["action"]: e for e in events}
    assert by_action["applied"]["tags"] == ["GOOD"]
    assert by_action["staged"]["tags"] == ["BUSY"]
    assert by_action["failed"]["tags"] == [] and "boom" in by_action["failed"]["errors"][0]


def test_health_check_masks_vault_secrets() -> None:
    from unshackle.core.api.handlers import health_check

    def probe() -> tuple[str, str]:
        raise ConnectionError("could not connect to https://user:hunter2@vault.example/api?token=hunter2")

    detail = health_check("vault:API", "vault API", probe, ["hunter2"])["detail"]
    assert "hunter2" not in detail and detail.startswith("ConnectionError")


async def test_health_vault_checks_are_told_apart_by_name(aiohttp_server, monkeypatch) -> None:
    """Two vaults of one type used to answer under the same id and the same label."""
    from unshackle.core.api.handlers import run_health_checks

    async def reject(request: web.Request) -> web.Response:
        return web.json_response({"code": 4, "message": "bad kid"})

    vault_app = web.Application()
    vault_app.router.add_get("/{tail:.*}", reject)
    server = await aiohttp_server(vault_app)
    uri = str(server.make_url("/"))
    monkeypatch.setattr(
        config,
        "key_vaults",
        [
            {"type": "API", "name": "primary", "uri": uri, "token": "tok"},
            {"type": "API", "name": "backup", "uri": uri, "token": "tok"},
        ],
    )
    monkeypatch.setattr(config, "proxy_providers", {})
    ids = [c["id"] for c in await asyncio.to_thread(run_health_checks) if c["id"].startswith("vault:")]
    assert ids == ["vault:primary", "vault:backup"]


def test_rate_limit_value_must_be_a_positive_whole_number() -> None:
    """KeyPolicy.rate_limit reads anything else as unlimited, so it has to be caught at startup."""
    from unshackle.core.api.key_policy import KeyPolicy, rate_limit_error

    assert rate_limit_error("serve.tiers.bot", 600) is None
    assert rate_limit_error("serve.tiers.bot", None) is None
    for bad in ("600", 600.0, 0, -1, True):
        assert rate_limit_error("serve.tiers.bot", bad), bad

    with pytest.MonkeyPatch().context() as m:
        m.setitem(config.serve, "tiers", {"bot": {"rate_limit": "600"}})
        m.setitem(config.serve, "users", {"k": {"tier": "bot"}})
        assert KeyPolicy.of("k").rate_limit is None


async def test_dashboard_key_gets_its_own_row(aiohttp_client, dashboard_cfg) -> None:
    """configured_key counts the dashboard key, so a row must exist to attribute its polling to."""
    client = await aiohttp_client(make_app())
    headers = {"X-Secret-Key": "dash-secret"}
    await client.get("/api/dashboard/status", headers=headers)
    rows = await (await client.get("/api/dashboard/keys", headers=headers)).json()

    by_id = {r["id"]: r for r in rows}
    assert len(by_id) == len(rows)
    dash = by_id[key_id("dash-secret")]
    assert dash["role"] == "dashboard" and dash["requests"] > 0
    # null would render as "all services" on a key that reaches no service route.
    assert dash["services"] == []
    assert not any((dash["server_cdm"], dash["server_accounts"], dash["server_proxy"]))
    assert by_id[key_id("tier-key")]["role"] == "user"

    # Every counted bucket now has a row to attribute it to; only anonymous is left over.
    labels = {r["label"] for r in rows} | {"anonymous"}
    assert set(stats.requests_by_key) <= labels


async def test_dashboard_key_listed_as_a_user_appears_once(aiohttp_client, monkeypatch) -> None:
    monkeypatch.setitem(config.serve, "dashboard", {"key": "dash-secret"})
    monkeypatch.setitem(config.serve, "users", {"dash-secret": {"username": "ops", "services": ["EXAMPLE"]}})
    monkeypatch.setitem(config.serve, "api_secret", "dash-secret")
    stats.keys.clear()

    client = await aiohttp_client(make_app())
    rows = await (await client.get("/api/dashboard/keys", headers={"X-Secret-Key": "dash-secret"})).json()
    assert len(rows) == 1
    # The dashboard role wins as the most specific, and a real users entry keeps its allowlist.
    assert rows[0]["role"] == "dashboard" and rows[0]["label"] == "ops"
    assert rows[0]["services"] == ["EXAMPLE"]


async def test_admin_row_is_distinguishable(aiohttp_client, monkeypatch) -> None:
    monkeypatch.setitem(config.serve, "dashboard", {"key": "dash-secret"})
    monkeypatch.setitem(config.serve, "users", {"tier-key": {"username": "tier1"}})
    monkeypatch.setitem(config.serve, "api_secret", "master-secret")
    stats.keys.clear()

    client = await aiohttp_client(make_app())
    rows = await (await client.get("/api/dashboard/keys", headers={"X-Secret-Key": "dash-secret"})).json()
    roles = {r["role"]: r for r in rows}
    assert set(roles) == {"user", "admin", "dashboard"}
    # No serve.users entry, so the master secret keeps the implicit access the resolvers give it.
    assert roles["admin"]["services"] is None and roles["admin"]["server_cdm"] is True


def test_health_check_masks_a_pymysql_password_alias() -> None:
    """pymysql accepts passwd and ssl_key_password as well as password; all three reach the driver."""
    from unshackle.core.api.handlers import config_secrets, health_check

    def probe() -> tuple[str, str]:
        raise ConnectionError("connect failed for passwd=hunter2 key=keypass1")

    secrets = config_secrets({"type": "MySQL", "host": "db", "passwd": "hunter2", "ssl_key_password": "keypass1"})
    detail = health_check("vault:x", "vault x", probe, secrets)["detail"]
    assert "hunter2" not in detail and "keypass1" not in detail


def test_health_check_masks_a_nested_config_secret() -> None:
    """An API vault's headers and a MySQL vault's ssl are driver arguments with no fixed names."""
    from unshackle.core.api.handlers import config_secrets, health_check

    def probe() -> tuple[str, str]:
        raise ConnectionError("rejected header nested-token-1 and cert nested-pass-2")

    secrets = config_secrets(
        {"type": "API", "uri": "https://vault.example", "headers": {"X-Api-Key": "nested-token-1"}}
    ) + config_secrets({"type": "MySQL", "ssl": {"key_password": "nested-pass-2"}})
    detail = health_check("vault:x", "vault x", probe, secrets)["detail"]
    assert "nested-token-1" not in detail and "nested-pass-2" not in detail
    # Too short to mask usefully: replacing it would garble the detail without hiding anything.
    assert config_secrets({"token": "ab"}) == []


def test_health_check_detail_is_capped_after_redaction() -> None:
    """A driver can raise with a whole response body; redaction only hides what it recognises."""
    from unshackle.core.api.handlers import HEALTH_DETAIL_MAX, health_check

    def probe() -> tuple[str, str]:
        raise ValueError("API returned an invalid response: " + "hunter2 filler " * 200)

    detail = health_check("vault:x", "vault x", probe, ["hunter2"])["detail"]
    assert len(detail) == HEALTH_DETAIL_MAX + 1 and detail.endswith("…")
    # Capped after masking, so no secret survives in the part that is kept.
    assert "hunter2" not in detail


def test_health_proxy_probe_masks_provider_credentials(monkeypatch) -> None:
    """The proxy check held only by luck: no provider happens to raise with its own password."""
    from unshackle.core.api.handlers import config_secrets, run_health_checks

    providers = {
        "basic": {"us": "http://someone:proxypass1@host:8080"},
        "nordvpn": {"username": "u" * 24, "password": "nordpass1234"},
    }
    secrets = config_secrets(providers)
    # basic maps a country to a whole proxy URI, so the URI itself is the collected secret.
    assert "nordpass1234" in secrets and any("proxypass1" in s for s in secrets)

    monkeypatch.setattr(config, "key_vaults", [])
    monkeypatch.setattr(config, "proxy_providers", providers)
    detail = {c["id"]: c for c in run_health_checks()}["proxies"]["detail"]
    assert "nordpass1234" not in detail and "proxypass1" not in detail


async def test_dashboard_services_carry_the_catalogue(aiohttp_client, dashboard_cfg, monkeypatch) -> None:
    import enum
    from pathlib import Path

    import click

    from unshackle.core import services as services_module
    from unshackle.core.api import routes
    from unshackle.core.service import Service

    class Mode(enum.Enum):
        FAST = 1

    class Loaded(Service):
        """How to use AAA."""

        cli = click.Command(
            "AAA",
            params=[
                click.Argument(["title"]),
                click.Option(["--mode"], type=click.Choice(Mode)),
                click.Option(["--dir"], multiple=True, default=[Path("/x")]),
            ],
            short_help="https://aaa.example",
        )

    class NoGeofence(Service):
        """How to use DDD."""

        GEOFENCE = None

    real_details = routes.service_details

    def details(tag: str) -> dict:
        if tag == "CCC":
            raise RuntimeError("bad module")
        return real_details(tag)

    tags = ("AAA", "BBB", "CCC", "DDD")
    monkeypatch.setattr(services_module, "SERVICES", [Path(f"/svc/{t}/__init__.py") for t in tags])
    monkeypatch.setattr(services_module, "MODULES", {"AAA": Loaded, "CCC": Loaded, "DDD": NoGeofence})
    monkeypatch.setattr(services_module, "LOAD_ERRORS", ["BBB: failed to import - ImportError: boom"])
    monkeypatch.setattr(services_module, "PENDING", {"DDD"})
    monkeypatch.setattr(routes, "SERVICE_DETAILS", {})
    monkeypatch.setattr(routes, "service_details", details)
    monkeypatch.setitem(config.serve, "server_accounts", {"aaa": {"default": ["us", "gb"]}})

    client = await aiohttp_client(make_app())
    resp = await client.get("/api/dashboard/services", headers={"X-Secret-Key": "dash-secret"})
    assert resp.status == 200
    rows = {r["tag"]: r for r in await resp.json()}

    assert rows["AAA"]["help"] == "How to use AAA." and rows["AAA"]["url"] == "https://aaa.example"
    title, mode, folder = rows["AAA"]["cli_params"]
    assert title == {"name": "title", "kind": "argument", "required": True}
    assert mode["choices"] == ["FAST"] and folder["default"] == ["x"]
    assert rows["AAA"]["state"] == "loaded"
    assert rows["AAA"]["server_accounts"] == {"regions": ["gb", "us"], "global": False}
    for tag in ("BBB", "CCC"):
        assert rows[tag]["help"] is None and "cli_params" not in rows[tag] and "server_accounts" not in rows[tag]
    assert rows["BBB"]["state"] == "failed"
    assert rows["DDD"]["state"] == "staged" and rows["DDD"]["help"] == "How to use DDD."
    assert rows["DDD"]["geofence"] == []


def served_app(users: dict, no_key: bool = False) -> web.Application:
    """The middleware order of serve, so a fault in a middleware reaches no_5xx_middleware as it does live."""
    auth = [] if no_key else [api_key_authentication]
    app = web.Application(
        middlewares=[cors_middleware, no_5xx_middleware, stats_middleware, dashboard_authentication, *auth]
    )
    app["config"] = {"users": users}
    app["debug_api"] = False
    setup_routes(app, remote_only=True, dashboard=True)
    return app


async def raw_get(client, path: str, key: bytes) -> tuple[int, dict]:
    """GET *path* with the X-Secret-Key header as raw bytes, which the aiohttp client cannot send."""
    reader, writer = await asyncio.open_connection(client.host, client.port)
    writer.write(
        b"GET %s HTTP/1.1\r\nHost: test\r\nX-Secret-Key: %s\r\nConnection: close\r\n\r\n" % (path.encode(), key)
    )
    head, _, body = (await reader.read()).partition(b"\r\n\r\n")
    writer.close()
    await writer.wait_closed()
    return int(head.split(b" ")[1]), json.loads(body)


@pytest.mark.parametrize("key", ["kéy".encode(), b"\xff\xfe"], ids=["non-ascii", "not-utf8"])
@pytest.mark.parametrize(
    ("path", "message"),
    [("/api/services", "Secret Key is Invalid."), ("/api/dashboard/status", "Dashboard key is invalid.")],
    ids=["api-key", "dashboard-key"],
)
async def test_an_unknown_key_of_any_bytes_gets_401(
    aiohttp_client, dashboard_cfg, key: bytes, path: str, message: str
) -> None:
    client = await aiohttp_client(served_app({"tier-key": {}}))
    assert await raw_get(client, path, key) == (401, {"status": 401, "message": message})


async def test_only_a_request_that_holds_the_remote_session_lands_in_its_action_log(
    aiohttp_client, dashboard_cfg
) -> None:
    from unshackle.core.api.session_store import get_session_store

    store = get_session_store()
    entry = await store.create("EXAMPLE", object(), owner_key="tier-key")
    client = await aiohttp_client(served_app({"tier-key": {}, "other-key": {}}))
    path = f"/api/session/{entry.session_id}"
    try:
        assert (await client.get(path, params={"by": "other"}, headers={"X-Secret-Key": "other-key"})).status == 403
        assert (await client.get(path, params={"by": "bad"}, headers={"X-Secret-Key": "bad-key"})).status == 401
        await client.get(path, params={"by": "owner"}, headers={"X-Secret-Key": "tier-key"})
        assert [action["query"] for action in entry.actions] == [{"by": "owner"}]
        assert (await raw_get(client, path + "?by=raw", b"\xff"))[0] == 401
        assert len(entry.actions) == 1
        await client.post(f"{path}/tracks", data=b'{"title_id": "1"}', headers={"X-Secret-Key": "tier-key"})
        assert entry.actions[-1]["bytes_in"] == 17
    finally:
        await store.delete(entry.session_id)


async def test_another_member_of_a_shared_key_stays_out_of_the_action_log(
    aiohttp_client, dashboard_cfg, monkeypatch
) -> None:
    from unshackle.core.api.session_store import get_session_store

    monkeypatch.setitem(config.serve, "users", {"tier-key": {"shared": True}})
    store = get_session_store()
    entry = await store.create("EXAMPLE", object(), owner_key="tier-key", client_id="member-a")
    client = await aiohttp_client(served_app({"tier-key": {"shared": True}}))
    path = f"/api/session/{entry.session_id}"
    try:
        for member in ("member-b", "member-a"):
            await client.get(path, params={"by": member}, headers={"X-Secret-Key": "tier-key", "X-Client-Id": member})
        assert [action["query"] for action in entry.actions] == [{"by": "member-a"}]
    finally:
        await store.delete(entry.session_id)


async def test_a_create_refused_for_a_dead_proxy_logs_the_member_and_the_request_time(
    aiohttp_client, dashboard_cfg, monkeypatch, caplog
) -> None:
    def dead_proxy(*args) -> None:
        raise coded(ConnectionError("Proxy check failed"), APIErrorCode.INVALID_PROXY)

    users = {"tier-key": {"username": "tier1", "shared": True}, "own-key": {"username": "own"}}
    monkeypatch.setitem(config.serve, "users", users)
    monkeypatch.setattr(handlers, "validate_service", lambda tag: tag)
    monkeypatch.setattr(handlers, "launch_served", dead_proxy)
    client = await aiohttp_client(served_app(users))
    for key, member in (("tier-key", "member-a"), ("tier-key", None), ("own-key", "forged")):
        resp = await client.post(
            "/api/session/create",
            json={"service": "EXAMPLE", "title_id": "1", "session_id": str(uuid.uuid4())},
            headers={"X-Secret-Key": key, **({"X-Client-Id": member} if member else {})},
        )
        body = await resp.json()
        assert (resp.status, body["error_code"]) == (400, "INVALID_PROXY") and "member-a" not in str(body)

    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Error ref ")]
    shared, unnamed, own = (line.split(" user=")[1].split(": ")[0] for line in lines)
    assert re.fullmatch(r"tier1 member=member-a at=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", shared)
    assert (unnamed, own) == ("tier1", "own")


async def test_a_key_that_is_not_utf8_gets_403_from_a_remote_session_in_no_key_mode(
    aiohttp_client, dashboard_cfg
) -> None:
    from unshackle.core.api.session_store import get_session_store

    store = get_session_store()
    entry = await store.create("EXAMPLE", object(), owner_key="anonymous")
    client = await aiohttp_client(served_app({}, no_key=True))
    try:
        status, body = await raw_get(client, f"/api/session/{entry.session_id}", b"\xff\xfe")
        assert (status, body["error_code"]) == (403, "FORBIDDEN") and not entry.actions
    finally:
        await store.delete(entry.session_id)


@pytest.mark.parametrize("key", ["kéy".encode(), b"\xff\xfe"], ids=["non-ascii", "not-utf8"])
async def test_the_integrated_server_answers_an_unknown_key_of_any_bytes_with_401(
    aiohttp_client, monkeypatch: pytest.MonkeyPatch, key: bytes
) -> None:
    from click.testing import CliRunner

    from unshackle.commands.serve import serve

    captured: dict = {}
    monkeypatch.setattr(web, "run_app", lambda app, **kwargs: captured.update(app=app))
    monkeypatch.setattr(config, "serve", {"api_secret": "admin-key", "users": {"user-key": {"username": "a"}}})
    result = CliRunner().invoke(serve, ["--no-playready"])
    assert result.exit_code == 0, result.output
    client = await aiohttp_client(captured["app"])
    assert await raw_get(client, "/api/services", key) == (401, {"status": 401, "message": "Secret Key is Invalid."})


async def test_a_refused_request_adds_no_bytes_in(aiohttp_client, dashboard_cfg) -> None:
    stats.bytes_in = 0
    client = await aiohttp_client(served_app({"tier-key": {}}))
    refused = await client.post("/api/session/create", data=b"x" * 100, headers={"X-Secret-Key": "wrong"})
    assert refused.status == 401 and stats.bytes_in == 0
