"""A side session of a service goes through the run proxy, runs the run hooks and sends the headers of its form."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
import wreq

from tests.core.test_session_fingerprint import Wire
from tests.core.test_session_fingerprint import wire as wire  # noqa: F401
from tests.core.test_title_source import service
from unshackle.core.config import config
from unshackle.core.service import Service
from unshackle.core.session import preset_headers, session


@pytest.mark.parametrize("bare", [False, True], ids=["hook-list", "bare-hook"])
@pytest.mark.parametrize("run_session", [Service.get_session, session], ids=["requests", "rnet"])
def test_a_side_session_goes_through_the_run_proxy_and_runs_the_run_hooks(
    run_session: Callable[[], Any], bare: bool, wire: Wire
) -> None:
    """The host does not resolve, so only the proxy can answer it."""
    seen: list[int] = []
    run = run_session()
    run.proxies.update({"all": wire.url})
    hook = lambda response, *args, **kwargs: seen.append(response.status_code)  # noqa: E731
    run.hooks["response"] = hook if bare else [hook]
    side = service(session=run).side_session("OkHttp5", max_retries=0)
    side.get("http://cdn.example/x")
    assert wire.first == ["GET http://cdn.example/x HTTP/1.1"]
    assert seen == [200]


@pytest.mark.parametrize("browser_headers", [True, False], ids=["browser", "app"])
def test_the_app_form_sends_none_of_the_preset_headers(
    browser_headers: bool, wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "headers", {})
    service(session=Service.get_session()).side_session("SafariIos26", browser_headers=browser_headers).get(wire.url)
    sent = {name.lower() for name, _ in wire.heads[-1]}
    expected = set(preset_headers(wreq.Profile.SafariIos26)) if browser_headers else {"accept-encoding"}
    assert sent == expected | {"host"}
