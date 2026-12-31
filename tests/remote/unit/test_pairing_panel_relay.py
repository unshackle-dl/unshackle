"""The Device Pairing panel over a remote session: the server record or prompt, through JSON, to the client draw."""

from __future__ import annotations

import io
import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from unshackle.core import console as console_module
from unshackle.core import remote_channel
from unshackle.core.api.input_bridge import InputBridge
from unshackle.core.api.sanitize import safe_panel
from unshackle.core.api.session_channel import ask_message
from unshackle.core.api.session_log import SessionLogBuffer, SessionLogMirror
from unshackle.core.console import ComfyConsole
from unshackle.core.remote_service import RemoteService
from unshackle.core.service import Service

pytestmark = pytest.mark.unit

ROWS = {"Activation URL": "https://www.example/tv", "Pairing Code": "[x]26wwkj"}
LINES = " + Activation URL : https://www.example/tv\n + Pairing Code   : [x]26wwkj"
PROFILES = {"1.": "Main (Default)", "2.": "Kids [PIN]"}


@pytest.fixture
def terminal(monkeypatch):
    term = ComfyConsole(
        file=io.StringIO(), force_terminal=True, width=80, color_system="truecolor", legacy_windows=False
    )
    monkeypatch.setattr(console_module, "console", term)
    return term


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(RemoteService, "local_cdm", None)
    remote = object.__new__(RemoteService)
    remote.auth_notice, remote.auth_qr, remote._input_bridge = None, None, None
    remote.log = logging.getLogger("client")
    return remote_channel.ServerMessages(remote)


def server_records(message: Any) -> list[dict[str, Any]]:
    """The records a remote session's wait sends, as the client reads them off the wire."""
    buffer = SessionLogBuffer()
    service = SimpleNamespace(log=SessionLogMirror(logging.getLogger("server"), buffer), _input_bridge=InputBridge())
    Service.wait_for_approval(service, message, lambda: "t", timeout=5, interval=0)
    return json.loads(json.dumps(buffer.since(0)))


def server_prompt(rows: dict[str, str] | None, title: str = "") -> dict[str, Any]:
    """The prompt message a remote session's request_input sends, as the client reads it off the wire."""
    asks = []

    def offer(ask: Any) -> bool:
        asks.append(ask)
        ask.response = "1"
        ask.answered.set()
        return True

    bridge = InputBridge()
    bridge.channel = SimpleNamespace(offer=offer, attached=True)
    Service.request_input(SimpleNamespace(_input_bridge=bridge), "Select profile: ", rows=rows, title=title)
    return json.loads(json.dumps(ask_message(asks[0])))


def test_the_client_draws_the_wait_panel_until_the_login_ends(terminal, client, caplog):
    records = server_records(ROWS)
    assert records[0]["panel"] == {"title": "Device Pairing", "rows": ROWS}
    with caplog.at_level(logging.DEBUG, logger="client"):
        client.show_logs(records)
    out = terminal.file.getvalue()
    assert client.panel is not None and terminal._live_stack == [client.panel]
    for text in ("Device Pairing", "Activation URL", "[x]26wwkj"):
        assert text in out
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [(logging.DEBUG, records[0]["message"])]
    client.login_done()
    assert client.panel is None and terminal._live_stack == []


def test_the_panel_draws_under_the_login_status_and_goes_before_it(terminal, client):
    with terminal.status("Preparing Remote Service Session..."):
        client.show_logs(server_records(ROWS))
        assert len(terminal._live_stack) == 2 and terminal._live_stack[1] is client.panel
        client.login_done()
        assert len(terminal._live_stack) == 1
    assert terminal._live_stack == []


def test_the_next_wait_replaces_the_panel_and_a_prompt_removes_it(terminal, client, monkeypatch):
    records = server_records(ROWS)
    client.show_logs(records)
    first = client.panel
    client.show_logs([{**records[0], "seq": 2}])
    assert client.panel is not first and terminal._live_stack == [client.panel]
    monkeypatch.setattr(remote_channel, "prompt_user", lambda *args: "1")
    client.ask_user("Enter PIN")
    assert client.panel is None and terminal._live_stack == []


def test_a_panel_after_the_login_or_on_a_relaying_client_is_logged_as_text(terminal, client, caplog):
    records = server_records(ROWS)
    client.login_done()
    client.show_logs(records)
    client.service._input_bridge = object()
    with caplog.at_level(logging.DEBUG, logger="client"):
        client.show_logs([{**records[0], "seq": 2}])
    client.logging_in = True
    with caplog.at_level(logging.DEBUG, logger="client"):
        client.show_logs([{**records[0], "seq": 3}])
    assert client.panel is None and terminal.file.getvalue() == "" and terminal._live_stack == []
    assert [r.levelno for r in caplog.records] == [logging.INFO, logging.INFO]


def test_the_server_record_holds_only_a_checked_panel():
    assert "panel" not in server_records({str(n): "v" for n in range(21)})[0]
    assert server_records({"Code\x1b[2J": "12\x0734"})[0]["panel"] == {
        "title": "Device Pairing",
        "rows": {"Code[2J": "1234"},
    }


def test_an_old_server_record_logs_the_text_as_before(terminal, client, caplog):
    with caplog.at_level(logging.DEBUG, logger="client"):
        client.show_logs([{"seq": 1, "level": "INFO", "message": LINES}])
    assert client.panel is None and terminal.file.getvalue() == ""
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [(logging.INFO, LINES)]


def test_a_client_without_a_terminal_logs_the_text(client, caplog):
    records = server_records(ROWS)
    with caplog.at_level(logging.DEBUG, logger="client"):
        client.show_logs(records)
    assert client.panel is None
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [(logging.INFO, records[0]["message"])]
    assert records[0]["message"] == LINES.replace("\n", "")


@pytest.mark.parametrize(
    "panel",
    [
        pytest.param("Device Pairing", id="text"),
        pytest.param(["a", "b"], id="list"),
        pytest.param({"title": "T", "rows": [["a", "b"]]}, id="rows-list"),
        pytest.param({"title": "T", "rows": {}}, id="no-rows"),
        pytest.param({"title": "T", "rows": {"a": 1}}, id="number-value"),
        pytest.param({"title": 5, "rows": {"a": "b"}}, id="number-title"),
        pytest.param({"title": "T", "rows": {str(n): "v" for n in range(21)}}, id="too-many-rows"),
        pytest.param({"title": "T", "rows": {"a": "v" * 501}}, id="long-value"),
        pytest.param({"title": "T" * 501, "rows": {"a": "b"}}, id="long-title"),
        pytest.param({"title": "T", "rows": {"a": "b"}, "prompt": 5}, id="number-prompt"),
    ],
)
def test_a_hostile_panel_is_dropped_and_the_text_logged(terminal, client, caplog, panel):
    assert safe_panel(panel) is None
    with caplog.at_level(logging.DEBUG, logger="client"):
        client.show_logs([{"seq": 1, "level": "INFO", "message": LINES, "panel": panel}])
    assert client.panel is None and terminal.file.getvalue() == ""
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [(logging.INFO, LINES)]


def test_the_panel_text_loses_its_control_characters():
    panel = safe_panel({"title": "Pair\x1b[2J", "rows": {"Code\x1b]8;;x\x07": "12\x0734"}})
    assert panel == {"title": "Pair[2J", "rows": {"Code]8;;x": "1234"}}


def test_the_client_asks_the_bare_prompt_under_the_panel(client, monkeypatch):
    asked = []
    monkeypatch.setattr(remote_channel, "prompt_user", lambda *args: asked.append(args) or "1")
    message = server_prompt(PROFILES, "Profile Selection")
    assert message["prompt"] == " + 1. : Main (Default)\n + 2. : Kids [PIN]\nSelect profile: "
    client.ask_user(message["prompt"], message.get("qr"), message.get("panel"))
    assert asked == [("Select profile: ", None, PROFILES, "Profile Selection")]


def test_the_client_draws_the_prompt_panel_on_its_terminal(terminal, client, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda: "2")
    message = server_prompt(PROFILES, "Profile Selection")
    assert client.ask_user(message["prompt"], None, message["panel"]) == "2"
    out = terminal.file.getvalue()
    assert "Profile Selection" in out and " + 1." not in out


def test_an_old_client_or_a_plain_prompt_asks_the_whole_text(client, monkeypatch):
    asked = []
    monkeypatch.setattr(remote_channel, "prompt_user", lambda *args: asked.append(args) or "1")
    message = server_prompt(PROFILES, "Profile Selection")
    client.ask_user(message["prompt"])
    assert "panel" not in server_prompt(None)
    client.ask_user("Select profile: ", None, {"title": "T", "rows": {"9.": "Other"}})
    assert asked == [(message["prompt"], None), ("Select profile: ", None)]


def test_a_relaying_client_passes_the_panel_on(client):
    relayed = []
    client.service._input_bridge = SimpleNamespace(
        request_input=lambda prompt, qr=None, panel=None: relayed.append((prompt, panel)) or "1"
    )
    message = server_prompt(PROFILES, "Profile Selection")
    client.ask_user(message["prompt"], None, message["panel"])
    assert relayed == [
        (message["prompt"], {"title": "Profile Selection", "rows": PROFILES, "prompt": "Select profile: "})
    ]
