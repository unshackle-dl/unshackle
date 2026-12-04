"""Unit tests for unshackle.core.api.input_bridge.InputBridge."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from unshackle.core.api.input_bridge import InputBridge
from unshackle.core.remote_protocol import AuthStatus

pytestmark = pytest.mark.unit


def pending_prompt(bridge: InputBridge) -> str | None:
    ask = bridge.get_pending_ask()
    return ask.prompt if ask else None


def test_initial_status_is_authenticating() -> None:
    bridge = InputBridge()
    assert bridge.login_status is AuthStatus.AUTHENTICATING
    assert pending_prompt(bridge) is None


def test_submit_response_returns_false_when_no_prompt_pending() -> None:
    bridge = InputBridge()
    assert bridge.submit_response("foo") is False


def test_request_input_blocks_until_submit() -> None:
    bridge = InputBridge()
    result: list[str] = []

    def worker() -> None:
        result.append(bridge.request_input("OTP?", timeout=5))

    t = threading.Thread(target=worker)
    t.start()
    for _ in range(50):
        if pending_prompt(bridge) == "OTP?":
            break
        time.sleep(0.02)
    assert pending_prompt(bridge) == "OTP?"

    assert bridge.submit_response("123456") is True
    t.join(timeout=2)
    assert result == ["123456"]
    assert bridge.login_status is AuthStatus.AUTHENTICATING
    assert pending_prompt(bridge) is None


def test_request_input_times_out() -> None:
    bridge = InputBridge()
    with pytest.raises(TimeoutError, match="No client response"):
        bridge.request_input("hello", timeout=0.6)
    assert bridge.login_status is AuthStatus.AUTHENTICATING


def test_a_prompt_after_a_timed_out_one_takes_its_answer() -> None:
    """A login that catches the timeout and asks again gets the answer through the remote login routes."""
    bridge = InputBridge()
    with pytest.raises(TimeoutError):
        bridge.request_input("Code?", timeout=0.01)
    offered = threading.Event()
    bridge.channel = SimpleNamespace(offer=lambda ask: offered.set() or False, attached=False)  # type: ignore[assignment]
    answers: list[str] = []
    worker = threading.Thread(target=lambda: answers.append(bridge.request_input("Code again?", timeout=5)))
    worker.start()
    assert offered.wait(5)
    assert pending_prompt(bridge) == "Code again?"
    assert bridge.submit_response("1234")
    worker.join(5)
    assert answers == ["1234"]


def test_cancel_before_request_raises_immediately() -> None:
    bridge = InputBridge()
    bridge.cancel()
    with pytest.raises(RuntimeError, match="cancelled"):
        bridge.request_input("hello", timeout=5)
    assert bridge.login_status is AuthStatus.AUTHENTICATING


def test_cancel_unblocks_pending_request() -> None:
    bridge = InputBridge()
    exc: list[Exception] = []

    def worker() -> None:
        try:
            bridge.request_input("OTP?", timeout=5)
        except RuntimeError as e:
            exc.append(e)

    t = threading.Thread(target=worker)
    t.start()
    for _ in range(50):
        if pending_prompt(bridge):
            break
        time.sleep(0.02)

    bridge.cancel()
    t.join(timeout=2)
    assert exc and isinstance(exc[0], RuntimeError)
    assert bridge.login_status is AuthStatus.AUTHENTICATING


def test_login_status_setter() -> None:
    bridge = InputBridge()
    bridge.login_status = AuthStatus.AUTHENTICATED
    assert bridge.login_status is AuthStatus.AUTHENTICATED
    assert pending_prompt(bridge) is None


def test_request_input_after_authentication_fails_fast() -> None:
    """After the login, a prompt with no attached session channel must not wait for an answer."""
    bridge = InputBridge()
    bridge.login_status = AuthStatus.AUTHENTICATED
    with pytest.raises(RuntimeError, match="after authentication"):
        bridge.request_input("Pick a profile", timeout=5)
    assert bridge.login_status is AuthStatus.AUTHENTICATED
