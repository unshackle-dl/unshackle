"""How long a remote session stays without a sign of its client: the close of its channel, its requests, its create.

The clients are real ones, and the silence is a moved clock: the limits are the ones of the server.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest
import requests

from tests.remote.unit.test_remote_loopback import server  # noqa: F401
from tests.remote.unit.test_remote_loopback import (
    KEY,
    OTHER_KEY,
    make_client,
    on_loop,
)
from tests.remote.unit.test_session_lifetime import (  # noqa: F401
    DEADLINE,
    client,
    create,
    delete,
    in_thread,
    logins,
    sessions,
    wait_authenticated,
)
from tests.remote.unit.test_tunnel import wait_until
from unshackle.core.api import session_store
from unshackle.core.api.client_presence import (
    FIRST_CONTACT_LIMIT,
    LEFT_LIMIT,
    ClientState,
)
from unshackle.core.api.input_bridge import AUTH_INPUT_TIMEOUT
from unshackle.core.api.session_store import SessionEntry
from unshackle.core.config import config
from unshackle.core.remote_protocol import (
    CHANNEL_ROUTE,
    SESSION_CREATE_ROUTE,
    SESSION_ROUTE,
    TITLES_ROUTE,
    APIErrorCode,
    AuthStatus,
)

pytestmark = pytest.mark.unit

TTL = 300
Start = Callable[..., subprocess.Popen[str]]


@pytest.fixture(autouse=True)
def ttl(server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setitem(config.serve, "session_ttl", TTL)


def silent_for(entry: SessionEntry, seconds: float) -> None:
    entry.presence.seen_at = time.monotonic() - seconds


def sweep(server: SimpleNamespace) -> int:  # noqa: F811
    return on_loop(server, session_store.get_session_store().cleanup_expired())


def ends_after(server: SimpleNamespace, entry: SessionEntry, limit: float) -> bool:  # noqa: F811
    """Whether the sweep keeps the remote session just before *limit* seconds of silence, and ends it just after."""
    silent_for(entry, limit - 5)
    kept = sweep(server) == 0 and sessions() == [entry]
    silent_for(entry, limit + 1)
    return kept and sweep(server) == 1 and sessions() == []


def stays(server: SimpleNamespace, entry: SessionEntry) -> bool:  # noqa: F811
    silent_for(entry, 10 * AUTH_INPUT_TIMEOUT)
    return sweep(server) == 0


def logged_in(entry: SessionEntry) -> bool:
    return wait_until(lambda: entry.auth_status is AuthStatus.AUTHENTICATED, DEADLINE)


def store_token(entry: SessionEntry) -> Path:
    """Write a login cache file on the server, and return its directory."""
    stored = config.directories.cache / str(entry.cache_tag) / "token.json"
    stored.parent.mkdir(parents=True)
    stored.write_text('"EXAMPLE"', encoding="utf-8")
    return stored.parent


def get(server: SimpleNamespace, route: str, entry: SessionEntry, key: str = KEY) -> requests.Response:  # noqa: F811
    url = server.url + route.format(session_id=entry.session_id)
    return requests.get(url, headers={"X-Secret-Key": key}, timeout=DEADLINE)


def state_is(entry: SessionEntry, state: ClientState) -> bool:
    return wait_until(lambda: entry.presence.state is state, DEADLINE)


@pytest.fixture
def killed(server: SimpleNamespace, client: Start) -> Callable[[], SessionEntry]:  # noqa: F811
    """Start a real client and kill it when its channel is attached; the result is its remote session."""

    def run(logs_in: bool = True, before: Callable[[SessionEntry], Any] = lambda entry: None) -> SessionEntry:
        process = client(server.url)
        if logs_in:
            wait_authenticated(process)
        assert wait_until(lambda: any(s.channel.attached for s in sessions()), DEADLINE)
        (entry,) = sessions()
        assert stays(server, entry)
        before(entry)
        process.kill()
        assert state_is(entry, ClientState.AWAY)
        return entry

    return run


def test_a_delete_after_the_close_of_the_channel_returns_the_login_cache(
    server: SimpleNamespace,  # noqa: F811
    logins: list[Any],  # noqa: F811
) -> None:
    service = make_client(server.url)
    service.authenticate()
    (entry,) = sessions()
    assert state_is(entry, ClientState.PRESENT)
    store_token(entry)

    service.lifetime.close_channel()
    assert state_is(entry, ClientState.LEFT)
    silent_for(entry, LEFT_LIMIT - 5)
    assert sweep(server) == 0
    service.close()

    assert sessions() == []
    assert (config.directories.cache / "EXAMPLE" / "token.json").exists()


def test_a_session_ends_when_no_delete_follows_the_close_of_the_channel(
    server: SimpleNamespace,  # noqa: F811
    logins: list[Any],  # noqa: F811
) -> None:
    service = make_client(server.url)
    service.authenticate()
    (entry,) = sessions()
    assert state_is(entry, ClientState.PRESENT)
    service.lifetime.close_channel()
    assert state_is(entry, ClientState.LEFT)
    assert ends_after(server, entry, LEFT_LIMIT)
    service.close()


Socket = aiohttp.ClientWebSocketResponse


@pytest.fixture
def channel(server: SimpleNamespace, logins: list[Any]) -> Callable[..., None]:  # noqa: F811
    """Run a check with real client sockets on the channel of one remote session, off the loop of the server."""

    def run(check: Callable[[SessionEntry, Callable[[], Any]], Any]) -> None:
        assert create(server.url, str(uuid.uuid4())).status_code == 200
        (entry,) = sessions()
        url = server.url + CHANNEL_ROUTE.format(session_id=entry.session_id)

        async def main() -> None:
            async with aiohttp.ClientSession(headers={"X-Secret-Key": KEY}) as http:
                await check(entry, lambda: http.ws_connect(url))

        asyncio.run(asyncio.wait_for(main(), DEADLINE))

    return run


def test_a_client_that_never_comes_back_for_its_session_loses_it(
    server: SimpleNamespace,  # noqa: F811
    logins: list[Any],  # noqa: F811
) -> None:
    assert create(server.url, str(uuid.uuid4())).status_code == 200
    (entry,) = sessions()
    assert get(server, SESSION_ROUTE, entry, OTHER_KEY).status_code == 403
    assert ends_after(server, entry, FIRST_CONTACT_LIMIT)


def test_a_client_without_the_session_channel_is_refused(
    server: SimpleNamespace,  # noqa: F811
    logins: list[Any],  # noqa: F811
) -> None:
    body = {"service": "EXAMPLE", "title_id": "example-1"}
    headers = {"X-Secret-Key": KEY}
    refused = requests.post(server.url + SESSION_CREATE_ROUTE, json=body, headers=headers, timeout=DEADLINE)
    assert refused.status_code == 426 and refused.json()["error_code"] == APIErrorCode.CLIENT_OUTDATED
    assert "\n" not in refused.json()["message"] and sessions() == []
    assert create(server.url, str(uuid.uuid4())).status_code == 200
    (entry,) = sessions()
    assert logged_in(entry)
    titles = get(server, TITLES_ROUTE, entry)
    assert titles.status_code == 426 and titles.json()["error_code"] == APIErrorCode.CLIENT_OUTDATED
    assert get(server, SESSION_ROUTE, entry).ok
    assert entry.presence.state is ClientState.AWAITED
