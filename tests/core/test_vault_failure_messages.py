import logging
from pathlib import Path
from uuid import UUID

import click
import pytest
import requests

from tests.core.key_resolver import fake_response
from unshackle.commands.kv import copy_service_data
from unshackle.core.utilities import close_debug_logger, init_debug_logger
from unshackle.core.vault import brief
from unshackle.core.vaults import Vaults
from unshackle.vaults.API import API
from unshackle.vaults.HTTP import HTTP
from unshackle.vaults.SQLite import SQLite

KID = UUID("11111111-2222-3333-4444-555555555555")
SIBLING = UUID("99999999-2222-3333-4444-555555555555")
URL = "http://u:SECRETPW@vault.example:8080/vault.php?username=u&password=SECRETPW&kid=00"
REFUSED = (
    "HTTPConnectionPool(host='vault.example', port=8080): Max retries exceeded with url: "
    '/vault.php?username=u&password=SECRETPW (Caused by NewConnectionError("<urllib3.connection.HTTPConnection '
    'object at 0x7f>: Failed to establish a new connection: [Errno 111] Connection refused"))'
)


def request() -> requests.PreparedRequest:
    return requests.Request("GET", URL).prepare()


def html(status: int = 200) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r.headers["Content-Type"] = "text/html"
    r._content = b"<html><body>parked</body></html>"
    r.request = request()
    return r


def test_brief_keeps_the_host_and_reason_and_drops_the_url() -> None:
    text = brief(requests.ConnectionError(REFUSED, request=request()))
    assert "vault.example:8080" in text
    assert "Connection refused" in text
    for leak in ("SECRETPW", "?", "/vault.php", "\n"):
        assert leak not in text


def test_brief_keeps_the_text_of_a_requests_error_with_no_request() -> None:
    assert brief(requests.JSONDecodeError("Expecting value", "<html>", 0)).startswith("Expecting value")
    text = brief(requests.exceptions.InvalidSchema(f"No connection adapters were found for 'htp{URL[4:]}'"))
    assert text.startswith("No connection adapters were found")
    assert "SECRETPW" not in text


def test_brief_masks_a_password_in_the_text_of_any_other_error() -> None:
    assert "SECRETPW" not in brief(ValueError(f"bad answer from {URL}"))


def records(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def test_a_query_mode_vault_that_is_down_never_logs_its_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def down(*args: object, **kw: object) -> None:
        raise requests.ConnectionError(REFUSED, request=request())

    vault = HTTP("http", "http://vault.example:8080/vault.php", password="SECRETPW", username="u")
    monkeypatch.setattr(vault.session, "get", down)
    vaults = Vaults("SVC")
    vaults.vaults = [vault]

    debug_log = tmp_path / "debug.jsonl"
    init_debug_logger(log_path=debug_log, enabled=True)
    try:
        with caplog.at_level(logging.DEBUG):
            assert vaults.get_key(KID) == (None, None)
            assert vaults.get_key(SIBLING) == (None, None)
    finally:
        close_debug_logger()

    assert "vault_get_key" in debug_log.read_text()
    assert "SECRETPW" not in debug_log.read_text()

    assert not [m for m in (r.getMessage() for r in caplog.records) if "SECRETPW" in m]
    assert len([m for m in records(caplog, logging.WARNING) if m.startswith("Failed to get key")]) == 1
    assert vault in vaults.unreachable


def test_a_broken_sqlite_file_warns_once_and_is_still_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "local.db"
    path.write_bytes(b"<html><body>not a database</body></html>" * 100)
    vault = SQLite("local", path)
    queried: list[UUID | str] = []
    get_key = vault.get_key

    def counted(kid: UUID | str, service: str) -> str | None:
        queried.append(kid)
        return get_key(kid, service)

    monkeypatch.setattr(vault, "get_key", counted)
    vaults = Vaults("SVC")
    vaults.vaults = [vault]

    with caplog.at_level(logging.DEBUG):
        assert vaults.get_key(KID) == (None, None)
        assert vaults.get_key(SIBLING) == (None, None)
        assert vaults.add_keys({KID: "bb" * 16}) == 0

    warnings = records(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert "file is not a database" in warnings[0]
    assert len([m for m in records(caplog, logging.DEBUG) if "file is not a database" in m]) == 2
    assert vault not in vaults.unreachable
    assert queried == [KID, SIBLING]


def test_kv_copy_skips_a_service_whose_content_key_an_api_vault_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    source = SQLite("source", tmp_path / "source.db")
    source.add_key("EXAMPLE", KID, "bb" * 16)
    vault = API("api", "https://api.example/", "tok")
    reply = fake_response(200, b'{"code": 5, "message": "bad content key"}', "application/json")
    monkeypatch.setattr(vault.session, "post", lambda *a, **kw: reply)
    with caplog.at_level(logging.WARNING, logger="kv"):
        assert copy_service_data(vault, source, "EXAMPLE", logging.getLogger("kv")) == 0
    assert [r.getMessage() for r in caplog.records] == [
        "EXAMPLE: Could not write to api API (bad content key (5)), skipped"
    ]


def test_kv_copy_names_the_vault_it_cannot_write_to_without_its_password(tmp_path: Path) -> None:
    class Down(SQLite):
        def add_keys(self, service: str, kid_keys: dict[UUID | str, str]) -> int:
            raise requests.ConnectionError(REFUSED, request=request())

    source = SQLite("source", tmp_path / "source.db")
    source.add_key("EXAMPLE", KID, "bb" * 16)
    with pytest.raises(click.ClickException) as raised:
        copy_service_data(Down("down", tmp_path / "down.db"), source, "EXAMPLE", logging.getLogger("kv"))
    assert (
        raised.value.message
        == "Could not write to down Down (ConnectionError to vault.example:8080 (Connection refused))"
    )
