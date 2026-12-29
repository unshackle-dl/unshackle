"""A service licence function that raises prints one failure line and no traceback, unless its error has a kind of its own."""

from __future__ import annotations

import logging
import re
from typing import Any

import click
import pytest

from tests.core.key_resolver import key_table, resolver
from tests.core.test_licence_turns import KID_A, prepare, widevine
from unshackle.commands.dl import dl
from unshackle.core.constants import DownloadCancelled
from unshackle.core.downloaders.requests import GAVE_UP_NOTE
from unshackle.core.drm import Widevine
from unshackle.core.remote_protocol import APIErrorCode, coded

pytestmark = pytest.mark.unit


def raised_by_licence(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> BaseException:
    """The exception that leaves the key resolution when the Widevine licence raises ``error``."""

    def refuse(self: Widevine, **_: Any) -> None:
        raise error

    monkeypatch.setattr(Widevine, "get_content_keys", refuse)
    with pytest.raises(BaseException) as raised:
        prepare(resolver(tag="EXAMPLE"), widevine(KID_A), KID_A, key_table())
    return raised.value


def caused_by_coded() -> RuntimeError:
    error = RuntimeError("relay refused")
    error.__cause__ = coded(ValueError("bad key"), APIErrorCode.SERVICE_UNAVAILABLE)
    return error


@pytest.mark.parametrize(
    ("error", "line", "code"),
    [
        pytest.param(
            ConnectionError("{'code': 'server-error'}"),
            re.escape("ConnectionError: {'code': 'server-error'}"),
            APIErrorCode.DRM_ERROR,
            id="plain",
        ),
        pytest.param(KeyError("ckc"), r"KeyError: \W?ckc\W?", APIErrorCode.DRM_ERROR, id="key-error"),
        pytest.param(
            RuntimeError("https://user:pass@license.example/x"),
            re.escape("RuntimeError: https://***@license.example/x"),
            APIErrorCode.DRM_ERROR,
            id="secret",
        ),
        pytest.param(
            coded(ConnectionError("503"), APIErrorCode.SERVICE_UNAVAILABLE),
            "ConnectionError: 503",
            APIErrorCode.SERVICE_UNAVAILABLE,
            id="coded",
        ),
        pytest.param(caused_by_coded(), "RuntimeError: relay refused", APIErrorCode.SERVICE_UNAVAILABLE, id="cause"),
    ],
)
def test_a_refused_licence_prints_one_line(
    monkeypatch: pytest.MonkeyPatch, error: Exception, line: str, code: APIErrorCode
) -> None:
    """dl prints no traceback for a ClickException."""
    e = raised_by_licence(monkeypatch, error)

    header, failure = dl.failure_lines(e)
    assert header == ":x: Download Failed..."
    assert re.fullmatch(f"   EXAMPLE Widevine license failed: {line}", failure)
    assert isinstance(e, click.ClickException)
    assert e.__cause__ is error
    assert getattr(e, "error_code", None) is code


def test_the_traceback_of_a_refused_licence_goes_to_the_debug_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="download")
    error = ConnectionError("refused")

    raised_by_licence(monkeypatch, error)

    [record] = [r for r in caplog.records if r.levelno == logging.DEBUG and r.exc_info]
    assert record.exc_info is not None and record.exc_info[1] is error


def gave_up() -> ConnectionError:
    e = ConnectionError("read timed out")
    e.add_note(f"{GAVE_UP_NOTE} 5 attempts")
    return e


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(DownloadCancelled(), id="cancelled"),
        pytest.param(click.ClickException("Licence request failed"), id="click"),
        pytest.param(gave_up(), id="retries-exhausted"),
    ],
)
def test_an_error_with_a_kind_of_its_own_leaves_as_it_is(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    assert raised_by_licence(monkeypatch, error) is error
