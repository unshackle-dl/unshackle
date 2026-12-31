"""The Device Pairing panel of wait_for_approval and request_input, on a terminal and on the text paths."""

import io
import logging
import os
import shutil
import sys
from types import SimpleNamespace

import pytest

from unshackle.core import console as console_module
from unshackle.core.api.input_bridge import InputBridge
from unshackle.core.console import ComfyConsole, pairing_lines, set_notice_handler, set_prompt_handler
from unshackle.core.service import Service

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


def _service(bridge=None):
    return SimpleNamespace(log=logging.getLogger("test"), _input_bridge=bridge)


def test_the_text_lines_keep_the_old_fallback_form():
    assert pairing_lines(ROWS) == LINES
    assert pairing_lines({"\u30b3\u30fc\u30c9": "1", "Code": "2"}) == " + \u30b3\u30fc\u30c9 : 1\n + Code   : 2"


def test_a_number_from_a_service_shows_as_text(caplog):
    with caplog.at_level(logging.INFO, logger="test"):
        Service.wait_for_approval(_service(), {"Pairing Code": 123456}, lambda: "t", timeout=5, interval=0)
    assert caplog.records[0].getMessage() == " + Pairing Code : 123456"


def test_a_dumb_terminal_gets_the_text_lines(monkeypatch, caplog):
    term = ComfyConsole(file=io.StringIO(), force_terminal=True, width=80, _environ={"TERM": "dumb"})
    monkeypatch.setattr(console_module, "console", term)
    with caplog.at_level(logging.DEBUG, logger="test"):
        Service.wait_for_approval(_service(), ROWS, lambda: "t", timeout=5, interval=0)
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [(logging.INFO, LINES)]


def test_the_wait_panel_nests_under_the_status_spinner(terminal):
    stacks = []

    def check():
        stacks.append(len(terminal._live_stack))
        return "t"

    with terminal.status("Preparing Service Session..."):
        Service.wait_for_approval(_service(), ROWS, check, timeout=5, interval=0)
        assert len(terminal._live_stack) == 1
    assert stacks == [2] and terminal._live_stack == []


def test_a_terminal_draws_the_panel_for_the_wait_and_removes_it(terminal, caplog):
    live_during = []

    def check():
        live_during.append(len(terminal._live_stack))
        return "token"

    with caplog.at_level(logging.DEBUG, logger="test"):
        assert Service.wait_for_approval(_service(), ROWS, check, timeout=5, interval=0) == "token"
    out = terminal.file.getvalue()
    assert live_during == [1] and terminal._live_stack == []
    for text in ("Device Pairing", "Activation URL", "Pairing Code", "[x]26wwkj", "\x1b]8;"):
        assert text in out
    assert out.rstrip("\x1b[?25h").endswith("\x1b[2K")
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [(logging.DEBUG, LINES)]


@pytest.mark.parametrize("remote", [False, True])
def test_without_a_terminal_here_the_wait_logs_the_text_lines_and_the_panel(caplog, remote):
    with caplog.at_level(logging.INFO, logger="test"):
        Service.wait_for_approval(
            _service(InputBridge() if remote else None), ROWS, lambda: "t", timeout=5, interval=0, title="Pair"
        )
    [record] = caplog.records
    assert record.getMessage() == LINES
    assert record.panel == {"title": "Pair", "rows": ROWS}


def test_a_remote_session_gets_no_panel_on_the_server_terminal(terminal):
    Service.wait_for_approval(_service(InputBridge()), ROWS, lambda: "t", timeout=5, interval=0)
    assert "Device Pairing" not in terminal.file.getvalue()


def test_a_plain_message_draws_no_panel_and_logs_as_before(terminal, caplog):
    with caplog.at_level(logging.DEBUG, logger="test"):
        Service.wait_for_approval(_service(), "Go to X and enter ABCD", lambda: "t", timeout=5, interval=0)
    assert terminal.file.getvalue() == ""
    [record] = caplog.records
    assert (record.levelno, record.getMessage(), record.qr, record.panel) == (
        logging.INFO,
        "Go to X and enter ABCD",
        None,
        None,
    )


def test_a_rest_job_gets_the_text_lines_as_its_notice_and_prompt(terminal, monkeypatch):
    from unshackle.core.api import download_worker

    read_fd, write_fd = os.pipe()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(fileno=lambda: read_fd))
    updates: list[dict] = []

    def answer_on_prompt(update: dict) -> None:
        updates.append(update)
        if update.get("input_prompt"):
            os.write(write_fd, b'"2"\n')

    download_worker.relay_prompts(answer_on_prompt)
    try:
        Service.wait_for_approval(_service(), ROWS, lambda: "t", timeout=5, interval=0)
        assert Service.request_input(_service(), "Select profile: ", rows=PROFILES) == "2"
    finally:
        set_prompt_handler(None)
        set_notice_handler(None)
        os.close(write_fd)
    assert updates == [
        {"notice": LINES, "qr": None},
        {"notice": None, "qr": None},
        {"input_prompt": " + 1. : Main (Default)\n + 2. : Kids [PIN]\nSelect profile: ", "qr": None},
        {"input_prompt": None, "qr": None},
    ]
    assert terminal.file.getvalue() == ""


def test_a_terminal_draws_the_prompt_panel_and_erases_it_after_the_answer(terminal, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda: "2")
    assert Service.request_input(_service(), "Select profile: ", rows=PROFILES, title="Profile Selection") == "2"
    out = terminal.file.getvalue()
    for text in ("Profile Selection", "Kids [PIN]", "Select profile:"):
        assert text in out
    assert " + 1." not in out
    assert out.count("\x1b[1A\x1b[2K") == 8


def test_the_prompt_erase_counts_the_rows_of_a_narrow_terminal(terminal, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda: "2" * 50)
    monkeypatch.setattr(shutil, "get_terminal_size", lambda: os.terminal_size((40, 24)))
    Service.request_input(_service(), "Select profile: ", rows=PROFILES)
    assert terminal.file.getvalue().count("\x1b[1A\x1b[2K") == 6 * 2 + 1 + 2


def test_a_prompt_without_a_terminal_holds_the_text_lines(monkeypatch):
    asked = []
    monkeypatch.setattr(
        console_module.console, "input", lambda body, above=None: asked.append((body.plain, above)) or "1"
    )
    assert Service.request_input(_service(), "Select profile: ", rows=PROFILES) == "1"
    assert asked == [("      + 1. : Main (Default)\n      + 2. : Kids [PIN]\n     Select profile:\n     > ", None)]


def test_a_remote_session_sends_the_text_lines_and_the_panel():
    asked = []
    bridge = SimpleNamespace(request_input=lambda prompt, qr=None, panel=None: asked.append((prompt, panel)) or "1")
    Service.request_input(_service(bridge), "Select profile: ", rows=PROFILES, title="Profile Selection")
    assert asked == [
        (
            " + 1. : Main (Default)\n + 2. : Kids [PIN]\nSelect profile: ",
            {"title": "Profile Selection", "rows": PROFILES, "prompt": "Select profile: "},
        )
    ]
