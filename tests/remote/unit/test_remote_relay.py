import asyncio
import time
from types import SimpleNamespace

import pytest

from unshackle.core import remote_service
from unshackle.core.api import handlers
from unshackle.core.api.errors import APIError
from unshackle.core.api.key_policy import KeyPolicy
from unshackle.core.config import config
from unshackle.core.remote_protocol import APIErrorCode

SERVICES = [
    {
        "tag": "EXAMPLE",
        "aliases": ["sample"],
        "cli_params": [{"kind": "option", "name": "extras"}, {"kind": "argument", "name": "title"}],
    }
]
INFO = SERVICES[0]


class FakeRemote:
    service_tag = "EXAMPLE"

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def pool(monkeypatch):
    logins = []

    def fake_setup(data, server, profile, title_id, request=None):
        time.sleep(0.05)  # long enough that every request queues on the lease lock
        logins.append(title_id)
        return FakeRemote()

    monkeypatch.setattr(handlers, "setup_remote_service", fake_setup)
    monkeypatch.setattr(handlers, "_remote_pool", {})
    return logins


def lease(data, request=None, **extra):
    return handlers.lease_remote_service({**data, **extra}, "srv", INFO, None, "show", request)


DATA = {"service": "EXAMPLE", "title_id": "show", "remote": "srv"}


async def test_a_broken_session_leaves_the_pool_at_once_but_closes_after_its_last_holder(pool):
    first = await lease(DATA)
    second = await lease(DATA)
    first.dead = True

    await handlers.release_remote_service(first)
    assert not handlers._remote_pool and not first.service.closed

    await handlers.release_remote_service(second)
    assert first.service.closed
    assert (await lease(DATA)).service is not first.service


async def test_only_options_that_reach_the_remote_split_the_pool(pool):
    a = await lease(DATA, extras="a")
    b = await lease(DATA, extras="b")
    c = await lease(DATA, extras="a", tvdb_id="1", client_name="x")
    assert a.service is not b.service
    assert a.service is c.service


def keyed(key):
    return SimpleNamespace(headers={"X-Secret-Key": key})


async def test_each_api_key_gets_its_own_pooled_session(pool):
    a = await lease(DATA, keyed("a"), proxy="us")
    again = await lease(DATA, keyed("a"), proxy="us")
    b = await lease(DATA, keyed("b"), proxy="us")
    assert a.service is again.service
    assert b.service is not a.service
    assert pool == ["show", "show"]


@pytest.fixture
def remote_config(monkeypatch):
    monkeypatch.setattr(config, "remote_services", {"srv": {"url": "https://srv", "api_key": "k"}})
    monkeypatch.setattr(remote_service, "remote_service_list", lambda name, lean=False: SERVICES)
    monkeypatch.setattr(handlers, "request_policy", lambda request=None: KeyPolicy())


def test_remote_server_resolves_case_and_aliases(remote_config):
    assert handlers.remote_server({"remote": "srv", "service": "example"}) == ("srv", INFO)
    assert handlers.remote_server({"remote": "srv", "service": "Sample"}) == ("srv", INFO)
    assert handlers.remote_server({"service": "EXAMPLE"}) is None


@pytest.mark.parametrize(
    "data, code",
    [
        ({"remote": "nope", "service": "EXAMPLE"}, APIErrorCode.INVALID_PARAMETERS),
        ({"remote": ["srv"], "service": "EXAMPLE"}, APIErrorCode.INVALID_PARAMETERS),
        ({"remote": "srv", "service": "OTHER"}, APIErrorCode.INVALID_SERVICE),
    ],
)
def test_remote_server_rejects(remote_config, data, code):
    with pytest.raises(APIError) as e:
        handlers.remote_server(data)
    assert e.value.error_code == code


@pytest.mark.parametrize(("entry", "proxy"), [({"server_proxy": True}, {"proxy": "ca"}), ({}, {})])
def test_a_relayed_request_gets_the_geofence_proxy_only_under_server_proxy(remote_config, monkeypatch, entry, proxy):
    fenced = {**INFO, "geofence": ["ca"]}
    monkeypatch.setattr(remote_service, "remote_service_list", lambda name, lean=False: [fenced])
    monkeypatch.setattr(handlers, "request_policy", lambda request=None: KeyPolicy(entry))
    data = {"remote": "srv", "service": "example"}
    assert asyncio.run(handlers.relay_target(data)) == ("srv", fenced, {**data, "service": "EXAMPLE", **proxy})


def test_remote_server_applies_the_allowlist_and_reports_an_unreachable_server(remote_config, monkeypatch):
    monkeypatch.setattr(handlers, "request_policy", lambda request=None: KeyPolicy({"services": ["OTHER"]}))
    with pytest.raises(APIError) as e:
        handlers.remote_server({"remote": "srv", "service": "EXAMPLE"})
    assert e.value.error_code == APIErrorCode.INVALID_SERVICE

    monkeypatch.setattr(remote_service, "remote_service_list", lambda name, lean=False: None)
    with pytest.raises(APIError) as e:
        handlers.remote_server({"remote": "srv", "service": "EXAMPLE"})
    assert e.value.error_code == APIErrorCode.SERVICE_UNAVAILABLE


def test_make_remote_service_passes_only_cli_options(remote_config, monkeypatch):
    built = {}
    monkeypatch.setattr(remote_service, "resolve_server", lambda name: ("https://srv", "k", {"EXAMPLE": {"x": 1}}))
    monkeypatch.setattr(remote_service, "RemoteService", lambda *a, **kw: built.update(args=a, **kw))
    asked: list[bool] = []
    listed = remote_service.remote_service_list
    monkeypatch.setattr(
        remote_service, "remote_service_list", lambda name, lean=False: asked.append(lean) or listed(name, lean=lean)
    )

    remote_service.make_remote_service(
        None, "srv", "EXAMPLE", "id", {"service_params": {"extras": "y", "service": "OTHER", "proxy": "x"}}, False
    )
    assert built["service_params"] == {"extras": "y"}
    assert "EXAMPLE" not in built["args"][5]  # apply_overrides=False keeps the remote's overrides out

    remote_service.make_remote_service(None, "srv", "EXAMPLE", "id", {"extras": "z", "service": "OTHER", "quality": 1})
    assert built["service_params"] == {"extras": "z"}
    assert built["args"][5]["EXAMPLE"] == {"x": 1}
    assert asked == [True, True]


def test_quiet_mutes_a_remote_error_the_caller_reports(caplog):
    with caplog.at_level("DEBUG", logger="remote_service"), remote_service.quiet():
        with remote_service.quiet(lambda: False):
            remote_service.RemoteError("Server error [SERVICE_ERROR]: refused", "SERVICE_ERROR")
        remote_service.RemoteError("Remote auth failed: bad key", "AUTH")
    remote_service.RemoteError("Server error [NOT_FOUND]: outside", "NOT_FOUND")

    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("DEBUG", "Server error [SERVICE_ERROR]: refused"),
        ("DEBUG", "Remote auth failed: bad key"),
        ("ERROR", "Server error [NOT_FOUND]: outside"),
    ]


def test_an_unreachable_server_list_logs_one_warning(monkeypatch, caplog):
    class Down:
        def get(self, endpoint):
            raise remote_service.RemoteError("Could not connect to remote server at http://srv", "CONNECT")

    monkeypatch.setattr(remote_service, "remote_client", lambda name: Down())
    monkeypatch.setattr(remote_service, "_remote_lists", {})

    assert remote_service.remote_service_list("down") is None
    assert [r.levelname for r in caplog.records if r.levelname in ("WARNING", "ERROR")] == ["WARNING"]


def test_a_lean_list_asks_without_help_and_a_full_list_answers_it(monkeypatch):
    asked = []

    class Server:
        def get(self, endpoint):
            asked.append(endpoint)
            return {"services": SERVICES}

    monkeypatch.setattr(remote_service, "remote_client", lambda name: Server())
    monkeypatch.setattr(remote_service, "_remote_lists", {})

    assert remote_service.remote_service_list("srv", lean=True) == SERVICES
    assert remote_service.remote_service_list("srv") == SERVICES
    assert remote_service.remote_service_list("srv", lean=True) == SERVICES
    assert asked == ["/api/services?help=0", "/api/services"]


def test_a_relayed_login_keeps_its_qr_code_until_the_login_ends(monkeypatch):
    import logging

    from unshackle.core import remote_channel

    shown = []
    monkeypatch.setattr(remote_channel, "show_notice", lambda message, qr=None: shown.append(message))
    monkeypatch.setattr(remote_channel, "show_qr", lambda data: pytest.fail("a relaying serve has no terminal"))
    monkeypatch.setattr(remote_service.RemoteService, "local_cdm", None)
    remote = object.__new__(remote_service.RemoteService)
    remote.auth_notice, remote.auth_qr, remote._input_bridge = None, None, object()
    remote.log = logging.getLogger("test")
    messages = remote_channel.ServerMessages(remote)
    messages.show_logs([{"seq": 1, "level": "INFO", "message": "Scan the code", "qr": "https://login.example/scan"}])
    assert remote.auth_qr == "https://login.example/scan"
    messages.login_done()
    assert remote.auth_qr is None and shown == [None]


def test_only_a_help_run_asks_for_the_full_list(monkeypatch) -> None:
    import sys

    from unshackle.core import remote_service
    from unshackle.core.services import Services

    asked: list[bool] = []
    monkeypatch.setattr(remote_service, "resolve_server", lambda name: None)
    monkeypatch.setattr(remote_service, "remote_service_list", lambda name, lean=False: asked.append(lean) or [])
    for argv in (["unshackle", "dl", "EXAMPLE", "-h"], ["unshackle", "dl", "EXAMPLE", "https://example.com/t"]):
        monkeypatch.setattr(sys, "argv", argv)
        Services.fetch_remote_services("local")
    assert asked == [False, True]
