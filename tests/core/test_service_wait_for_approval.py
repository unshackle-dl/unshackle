import logging
from types import SimpleNamespace

import pytest

from unshackle.core.api.input_bridge import NO_USER_MESSAGE, InputBridge, NoUserBridge
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.service import Service


def _service(bridge=None):
    return SimpleNamespace(log=logging.getLogger("test"), _input_bridge=bridge)


def test_returns_the_first_value_check_gives():
    answers = iter([None, None, "token"])
    assert Service.wait_for_approval(_service(), "enter code", lambda: next(answers), timeout=5, interval=0) == "token"


def test_stops_when_the_remote_session_is_cancelled():
    bridge = InputBridge()
    calls = []

    def check():
        calls.append(1)
        bridge.cancel()

    with pytest.raises(RuntimeError):
        Service.wait_for_approval(_service(bridge), "enter code", check, timeout=5, interval=0)
    assert len(calls) == 1


def test_logs_the_message_for_a_remote_session(caplog):
    """A remote session reads the message only from the service log."""
    with caplog.at_level(logging.INFO, logger="test"):
        Service.wait_for_approval(_service(), "enter code", lambda: "token", timeout=5, interval=0)
    assert "enter code" in caplog.messages


@pytest.mark.parametrize("remote", [False, True])
def test_draws_the_qr_code_here_only_without_a_remote_session(monkeypatch, caplog, remote):
    drawn = []
    monkeypatch.setattr("unshackle.core.service.show_qr", drawn.append)
    with caplog.at_level(logging.INFO, logger="test"):
        Service.wait_for_approval(
            _service(InputBridge() if remote else None), "scan", lambda: "token", timeout=5, interval=0, qr="EXAMPLE"
        )
    assert drawn == ([] if remote else ["EXAMPLE"])
    assert [getattr(r, "qr", None) for r in caplog.records] == ["EXAMPLE"]


def test_a_request_with_no_user_fails_at_once():
    calls = []
    with pytest.raises(RuntimeError, match="needs the user"):
        Service.wait_for_approval(_service(NoUserBridge()), "enter code", lambda: calls.append(1), timeout=5)
    assert not calls
    with pytest.raises(RuntimeError, match="needs the user"):
        Service.request_input(_service(NoUserBridge()), "Enter OTP")


def test_no_user_message_is_an_authentication_error():
    from unshackle.core.api.errors import categorize_exception

    assert categorize_exception(RuntimeError(NO_USER_MESSAGE)).error_code == APIErrorCode.AUTH_FAILED
