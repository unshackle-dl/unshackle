"""RnetSession runs its response hooks once on each response that request() returns, in the requests shape."""

from __future__ import annotations

import importlib
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
import rnet
from requests import Session

from unshackle.core.downloaders import helper
from unshackle.core.session import RnetResponse, RnetSession, resolve_impersonate

dl = importlib.import_module("unshackle.core.downloaders.requests")


class Handler(BaseHTTPRequestHandler):
    """Answers /flaky with a 503 on its first request, /redirect with a 302 to /ok, any other path with 200."""

    hits: list[str]

    def do_GET(self) -> None:
        self.hits.append(self.path)
        status = 503 if self.path == "/flaky" and self.hits.count("/flaky") == 1 else 200
        status = 302 if self.path == "/redirect" else status
        self.send_response(status)
        self.send_header("Location", "/ok")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    do_POST = do_GET

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def base() -> Iterator[str]:
    Handler.hits = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def recorder(seen: list[tuple[int, str]]) -> Any:
    return lambda r, **kwargs: seen.append((r.status_code, r.url))


def test_a_hook_sees_only_the_response_that_request_returns(base: str) -> None:
    seen: list[tuple[int, str]] = []
    session = RnetSession(backoff_factor=0)
    session.hooks["response"].append(recorder(seen))
    session.get(f"{base}/flaky")
    session.get(f"{base}/redirect")
    session.post(f"{base}/post")
    assert seen == [(200, f"{base}/flaky"), (200, f"{base}/ok"), (200, f"{base}/post")]
    assert Handler.hits == ["/flaky", "/flaky", "/redirect", "/ok", "/post"]


def test_hooks_run_in_order_and_a_returned_response_replaces_the_one_before(base: str) -> None:
    order: list[str] = []
    replacement = object()
    session = RnetSession()
    session.hooks["response"] = [lambda r: order.append("first") or replacement, lambda r: order.append(r) or None]
    assert session.get(f"{base}/a") is replacement
    assert order == ["first", replacement]


def test_a_raising_hook_fails_the_request_with_its_own_exception(base: str) -> None:
    def refuse(r: RnetResponse, **kwargs: Any) -> None:
        raise PermissionError(f"refused {r.status_code}")

    session = RnetSession()
    session.hooks["response"] = refuse
    with pytest.raises(PermissionError, match="^refused 200$"):
        session.get(f"{base}/a")


def test_a_hook_that_raises_an_rnet_error_is_not_retried_by_the_session(base: str) -> None:
    calls: list[int] = []

    def broken(r: RnetResponse, **kwargs: Any) -> None:
        calls.append(r.status_code)
        raise rnet.RequestError("hook failed")

    session = RnetSession(backoff_factor=0)
    session.hooks["response"] = broken
    with pytest.raises(rnet.RequestError, match="^hook failed$"):
        session.get(f"{base}/a")
    assert calls == [200]
    assert Handler.hits == ["/a"]


def test_the_helper_takes_the_hooks_and_a_child_process_does_not() -> None:
    session = RnetSession(impersonate=resolve_impersonate("Chrome131"))
    assert helper.rnet_spec(session)["hooks"] == []
    assert dl.build_session_spec(session) is not None
    session.hooks["response"] = print
    assert helper.rnet_spec(session)["hooks"] == [print]
    assert dl.build_session_spec(session) is None
    hooked = Session()
    hooked.hooks["response"].append(print)
    assert dl.build_session_spec(hooked) is None
