"""Members behind one shared API key: each owns its own remote sessions, and the server names the member."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
import requests

from tests.remote.unit.test_remote_loopback import server  # noqa: F401
from tests.remote.unit.test_remote_loopback import KEY, OTHER_KEY
from tests.remote.unit.test_session_lifetime import (  # noqa: F401
    DEADLINE,
    build,
    error_code,
    in_thread,
    logins,
    sessions,
)
from unshackle.core.api.session_store import get_session_store
from unshackle.core.config import config
from unshackle.core.remote_protocol import SESSION_CREATE_ROUTE, SESSION_ROUTE, APIErrorCode

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def shared_key(server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """KEY is a gateway's shared key; OTHER_KEY is a key that a client uses directly."""
    monkeypatch.setitem(config.serve, "users", {KEY: {"username": "tier1", "shared": True}, OTHER_KEY: {}})


def headers(member: str | None, key: str = KEY) -> dict[str, str]:
    return {"X-Secret-Key": key, **({"X-Client-Id": member} if member else {})}


def create(url: str, session_id: str, member: str | None, key: str = KEY, **body: Any) -> requests.Response:
    data = {"service": "EXAMPLE", "title_id": "example-1", "session_id": session_id, **body}
    return requests.post(url + SESSION_CREATE_ROUTE, json=data, headers=headers(member, key), timeout=DEADLINE)


def info(url: str, session_id: str, member: str | None, key: str = KEY) -> requests.Response:
    return requests.get(
        url + SESSION_ROUTE.format(session_id=session_id), headers=headers(member, key), timeout=DEADLINE
    )


def delete(url: str, session_id: str, member: str | None, key: str = KEY) -> requests.Response:
    route = SESSION_ROUTE.format(session_id=session_id)
    return requests.delete(url + route, headers=headers(member, key), timeout=DEADLINE)


def client_of(session_id: str) -> dict[str, Any]:
    entry = get_session_store().peek(session_id)
    assert entry is not None
    return entry.client


@pytest.mark.parametrize("state", ["pending", "open"])
def test_another_member_of_a_shared_key_cannot_use_the_session(build: SimpleNamespace, state: str) -> None:  # noqa: F811
    url, session_id = build.server.url, str(uuid.uuid4())
    reply = in_thread(lambda: create(url, session_id, "member-a"))
    assert build.started.wait(DEADLINE)
    if state == "open":
        build.release.set()
        assert reply().status_code == 200

    assert error_code(create(url, session_id, "member-b")) == APIErrorCode.FORBIDDEN
    assert error_code(create(url, session_id, None)) == APIErrorCode.FORBIDDEN
    assert delete(url, session_id, "member-b").status_code == (404 if state == "pending" else 403)
    assert info(url, session_id, "member-b").status_code == (404 if state == "pending" else 403)
    build.release.set()

    assert reply().status_code == 200
    (opened,) = sessions()
    assert opened.session_id == session_id and not opened.channel.ended
    assert info(url, session_id, "member-a").status_code == 200
    assert create(url, session_id, "member-a").status_code == 200
    assert delete(url, session_id, "member-a").status_code == 200
    assert sessions() == []


def test_the_server_names_the_member_and_drops_the_name_a_client_sent(
    server: SimpleNamespace,  # noqa: F811
    logins: list[Any],  # noqa: F811
) -> None:
    named, direct, oversized = (str(uuid.uuid4()) for _ in range(3))
    forged = {"version": "7.1.0", "discord_id": "FORGED"}
    assert create(server.url, named, "member-a", client=forged).status_code == 200
    assert create(server.url, direct, "member-a", OTHER_KEY, client=forged).status_code == 200
    assert create(server.url, oversized, "member-a", client={"argv": "x" * 5000}).status_code == 200

    assert client_of(named) == {"version": "7.1.0", "discord_id": "member-a"}
    assert client_of(direct) == {"version": "7.1.0"}
    assert client_of(oversized) == {"discord_id": "member-a"}


def test_a_key_that_is_not_shared_ignores_the_member_header(
    server: SimpleNamespace,  # noqa: F811
    logins: list[Any],  # noqa: F811
) -> None:
    session_id = str(uuid.uuid4())
    assert create(server.url, session_id, "member-a", OTHER_KEY).status_code == 200
    assert info(server.url, session_id, "member-b", OTHER_KEY).status_code == 200
    assert info(server.url, session_id, None, OTHER_KEY).status_code == 200
    assert delete(server.url, session_id, "member-b", OTHER_KEY).status_code == 200


def test_a_session_from_before_the_key_was_shared_stays_open_to_its_members(
    server: SimpleNamespace,  # noqa: F811
    logins: list[Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = str(uuid.uuid4())
    monkeypatch.setitem(config.serve, "users", {KEY: {}, OTHER_KEY: {}})
    assert create(server.url, session_id, "member-a").status_code == 200
    monkeypatch.setitem(config.serve, "users", {KEY: {"shared": True}, OTHER_KEY: {}})
    assert info(server.url, session_id, "member-b").status_code == 200


def test_a_session_stays_with_its_member_after_the_key_is_no_longer_shared(
    server: SimpleNamespace,  # noqa: F811
    logins: list[Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reload that turns shared off makes the key a direct one again, so its sessions stay open to it."""
    session_id = str(uuid.uuid4())
    assert create(server.url, session_id, "member-a").status_code == 200
    assert info(server.url, session_id, None).status_code == 403
    monkeypatch.setitem(config.serve, "users", {KEY: {}, OTHER_KEY: {}})
    assert info(server.url, session_id, "member-a").status_code == 200
    assert delete(server.url, session_id, None).status_code == 200


def test_eviction_takes_the_busiest_member_and_not_another_members_older_session(
    server: SimpleNamespace,  # noqa: F811
    logins: list[Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(config.serve, "max_sessions", 3)
    first_a, first_b, second_b, third_b = (str(uuid.uuid4()) for _ in range(4))
    for session_id, member in ((first_a, "member-a"), (first_b, "member-b"), (second_b, "member-b")):
        assert create(server.url, session_id, member).status_code == 200

    assert create(server.url, third_b, "member-b").status_code == 200
    assert sorted(s.session_id for s in sessions()) == sorted([first_a, second_b, third_b])


def test_eviction_takes_a_session_of_the_shared_key_before_the_only_session_of_another_key(
    server: SimpleNamespace,  # noqa: F811
    logins: list[Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(config.serve, "max_sessions", 3)
    direct, first_a, first_b, first_c = (str(uuid.uuid4()) for _ in range(4))
    assert create(server.url, direct, None, OTHER_KEY).status_code == 200
    assert create(server.url, first_a, "member-a").status_code == 200
    assert create(server.url, first_b, "member-b").status_code == 200

    assert create(server.url, first_c, "member-c").status_code == 200
    assert sorted(s.session_id for s in sessions()) == sorted([direct, first_b, first_c])
