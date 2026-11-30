"""Malformed input from a client or a server gets a one-line refusal, never an internal error or a traceback."""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import click
import pytest
import requests
from aiohttp import WSMsgType, web
from click.testing import CliRunner

from tests.remote.sessions import hold_session
from tests.remote.unit.test_session_reopen import make_service
from unshackle.core import remote_service
from unshackle.core.api import handlers
from unshackle.core.api.errors import APIError, APIErrorCode
from unshackle.core.api.routes import setup_routes
from unshackle.core.remote_channel import PollingChannel, ServerMessages, WebSocketChannel
from unshackle.core.remote_protocol import AuthStatus
from unshackle.core.remote_service import RemoteClient, RemoteError, RemoteService

pytestmark = pytest.mark.unit


async def test_a_body_that_is_not_an_object_is_invalid_input(aiohttp_client: Any) -> None:
    app = web.Application()
    app["config"] = {"users": {}}
    app["debug_api"] = False
    setup_routes(app)
    client = await aiohttp_client(app)
    for body in (b"[1, 2]", b"null", b'"x"', b"5"):
        resp = await client.post("/api/session/create", data=body, headers={"Content-Type": "application/json"})
        assert resp.status == 400
        assert (await resp.json())["error_code"] == "INVALID_INPUT"


def test_a_cache_value_that_is_not_compressed_is_invalid_input(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handlers.config.directories, "cache", tmp_path)
    with pytest.raises(APIError) as e:
        handlers.write_client_cache({"token": base64.b64encode(b"plain").decode()}, "tag")
    assert e.value.error_code == APIErrorCode.INVALID_INPUT


def test_a_challenge_that_is_not_base64_is_invalid_input() -> None:
    with pytest.raises(APIError) as e:
        handlers.handle_proxy_license(None, None, None, "!!notb64", "widevine")
    assert e.value.error_code == APIErrorCode.INVALID_INPUT


async def test_segments_refuse_track_ids_that_are_not_strings(monkeypatch: pytest.MonkeyPatch) -> None:
    async def session(*_: Any) -> Any:
        return SimpleNamespace(tracks={})

    monkeypatch.setattr(handlers, "get_validated_session", session)
    monkeypatch.setattr(handlers, "require_authenticated", lambda _: None)
    with pytest.raises(APIError) as e:
        await handlers.session_segments_handler({"track_ids": [{"a": 1}]}, "sid")
    assert e.value.error_code == APIErrorCode.INVALID_INPUT


async def test_a_client_owner_key_does_not_reach_the_job(monkeypatch: pytest.MonkeyPatch) -> None:
    from unshackle.core.api import download_manager

    made: dict[str, Any] = {}

    class Manager:
        async def start_workers(self) -> None:
            return None

        def create_job(self, service: str, title_id: str, owner_key: Any = None, **params: Any) -> Any:
            made.update(params, owner=owner_key)
            raise RuntimeError("stop")

    monkeypatch.setattr(handlers, "validate_service", lambda tag, request=None: tag)
    monkeypatch.setattr(handlers.Services, "load", lambda tag: object())
    monkeypatch.setattr(download_manager, "get_download_manager", lambda: Manager())
    await handlers.download_handler({"service": "EXAMPLE", "title_id": "t", "owner_key": "OTHER"})
    assert made["owner"] == "anonymous"
    assert "owner_key" not in made


def remote_answer(monkeypatch: pytest.MonkeyPatch, text: str) -> RemoteClient:
    client = RemoteClient("http://server.example", "key")
    resp = requests.Response()
    resp.status_code = 200
    resp._content = text.encode()
    resp.headers["Content-Type"] = "application/json"
    monkeypatch.setattr(client.session, "get", lambda *a, **k: resp)
    return client


@pytest.mark.parametrize("text", ["not json", "[1, 2]", '{"video": ['])
def test_a_server_answer_that_is_not_a_json_object_is_one_remote_error(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    with pytest.raises(RemoteError):
        remote_answer(monkeypatch, text).get("/api/session/s/titles")


@pytest.mark.parametrize("answer", [{"titles": ["x"]}, {"titles": [{"type": "episode", "season": "x"}]}])
def test_malformed_titles_from_the_server_are_one_remote_error(answer: dict[str, Any]) -> None:
    service = RemoteService.__new__(RemoteService)
    service._titles = None
    service.service_tag = "EXAMPLE"
    service.title_id = "t"
    service.session_call = lambda call: answer  # type: ignore[method-assign]
    service.drain_server_logs = lambda: None  # type: ignore[method-assign]
    with pytest.raises(RemoteError):
        service.get_titles()


@pytest.mark.parametrize("answer", [{"video": None}, {"video": [{"bitrate": "x1"}]}, {"attachments": [5]}])
def test_malformed_tracks_from_the_server_are_one_remote_error(answer: dict[str, Any]) -> None:
    from unshackle.core.titles import Movie

    service = RemoteService.__new__(RemoteService)
    service._tracks_by_title = {}
    service._title_alias = {}
    service.server_draining = lambda: False  # type: ignore[method-assign]
    service.session_call = lambda call: answer  # type: ignore[method-assign]
    service.drain_server_logs = lambda: None  # type: ignore[method-assign]
    with pytest.raises(RemoteError):
        service.get_tracks(Movie(id_="title-1", service=RemoteService, name="Name"))


async def test_full_mode_logs_no_rejected_key_and_answers_405(
    monkeypatch: pytest.MonkeyPatch, aiohttp_client: Any, caplog: pytest.LogCaptureFixture
) -> None:
    from unshackle.commands.serve import serve
    from unshackle.core.config import config as cfg

    captured: dict[str, Any] = {}
    monkeypatch.setattr(web, "run_app", lambda app, **kwargs: captured.update(app=app))
    monkeypatch.setattr(cfg, "serve", {"api_secret": "admin-key", "users": {"user-key": {"username": "a"}}})
    result = CliRunner().invoke(serve, ["--no-playready"])
    assert result.exit_code == 0, result.output
    client = await aiohttp_client(captured["app"])
    with caplog.at_level(logging.DEBUG):
        resp = await client.get("/api/services", headers={"X-Secret-Key": "WRONG-key-example"})
    assert resp.status == 401
    assert "WRONG-key-example" not in caplog.text
    assert (await client.put("/api/download", headers={"X-Secret-Key": "user-key"})).status == 405


@pytest.mark.parametrize("title_id", [5, ["a"]])
async def test_a_title_id_that_is_not_a_string_is_invalid_input(title_id: Any) -> None:
    with pytest.raises(APIError) as e:
        await handlers.download_handler({"service": "EXAMPLE", "title_id": title_id})
    assert e.value.error_code == APIErrorCode.INVALID_INPUT


@pytest.mark.parametrize("wanted", ["zzz", "S01E05-S01E02", [5], {"a": 1}])
async def test_garbage_wanted_is_invalid_input_at_submit(wanted: Any) -> None:
    with pytest.raises(APIError) as e:
        await handlers.download_handler({"service": "EXAMPLE", "title_id": "t", "wanted": wanted})
    assert e.value.error_code == APIErrorCode.INVALID_INPUT


@pytest.mark.parametrize("wanted", ["S01E01", "s1e1-s1e3, 2x4", ["1x1", "!1x1.2"]])
def test_good_wanted_passes_at_submit(wanted: Any) -> None:
    assert handlers.wanted_refusal(wanted) is None


def test_a_job_error_hides_the_configured_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime

    from unshackle.core.api.download_manager import DownloadJob, JobStatus

    monkeypatch.setattr(handlers.config, "credentials", {"EXAMPLE": {"default": "user:EXAMPLE-pass-123"}})
    job = DownloadJob("j1", JobStatus.FAILED, datetime(2026, 1, 1), "EXAMPLE", "t", {})
    job.error_message = "login failed with EXAMPLE-pass-123"
    assert "EXAMPLE-pass-123" not in job.to_dict(include_full_details=True)["error_message"]


@pytest.mark.parametrize(
    "configured, secret",
    [
        ({"default": ["user", "EXAMPLE-pass-123"]}, "EXAMPLE-pass-123"),
        (["user", "EXAMPLE-pass-123", "EXAMPLE-extra-456"], "EXAMPLE-extra-456"),
        ("user:EXAMPLE-pass-123:EXAMPLE-extra-456", "EXAMPLE-extra-456"),
        ({"default": "user\n:EXAMPLE-pass-123\n"}, "EXAMPLE-pass-123"),
    ],
)
def test_a_job_error_hides_every_form_of_configured_credential(
    monkeypatch: pytest.MonkeyPatch, configured: Any, secret: str
) -> None:
    from datetime import datetime

    from unshackle.core.api.download_manager import DownloadJob, JobStatus

    monkeypatch.setattr(handlers.config, "credentials", {"EXAMPLE": configured})
    job = DownloadJob("j1", JobStatus.FAILED, datetime(2026, 1, 1), "EXAMPLE", "t", {})
    job.error_message = f"login failed with {secret}"
    assert secret not in job.to_dict(include_full_details=True)["error_message"]


def test_a_job_error_hides_the_parts_of_a_per_request_credential() -> None:
    from datetime import datetime

    from unshackle.core.api.download_manager import DownloadJob, JobStatus

    job = DownloadJob(
        "j1",
        JobStatus.FAILED,
        datetime(2026, 1, 1),
        "EXAMPLE",
        "t",
        {"credential": "user:EXAMPLE-pass-123:EXAMPLE-extra-456"},
    )
    job.error_message = "login failed with EXAMPLE-pass-123 and EXAMPLE-extra-456"
    shown = job.to_dict(include_full_details=True)["error_message"]
    assert "EXAMPLE-pass-123" not in shown and "EXAMPLE-extra-456" not in shown


def test_decrypting_without_content_keys_is_one_line(tmp_path: Any) -> None:
    import click

    from unshackle.core.drm.decrypters import decrypt_cenc

    with pytest.raises(click.ClickException):
        decrypt_cenc(SimpleNamespace(content_keys={}), tmp_path / "x.mp4", "Widevine")


def test_a_session_create_answer_without_a_session_id_is_one_remote_error() -> None:
    with pytest.raises(RemoteError, match="malformed session"):
        with remote_service.malformed_answer("session"):
            raise TypeError("session_id is not a string")


def test_server_text_loses_its_control_characters() -> None:
    error = RemoteError("Server error [X]: \x1b[31mred\x1b[0m\r\n[forged] INFO ok", "UNKNOWN")
    assert "\x1b" not in error.message and "\n" not in error.message and "\r" not in error.message


def test_relayed_server_logs_lose_their_control_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    service = RemoteService.__new__(RemoteService)
    hold_session(service, "sid")
    seen: list[str] = []
    service.log = SimpleNamespace(log=lambda level, message: seen.append(message))  # type: ignore[assignment]
    service.client = SimpleNamespace(
        get_optional=lambda _: {"logs": [{"seq": 1, "level": "INFO", "message": "a\x1b[2Jb\nc"}], "last_seq": 1}
    )
    PollingChannel(ServerMessages(service)).drain_logs()
    assert seen == ["a[2Jb\nc"]


def test_a_relayed_login_prompt_loses_its_control_characters() -> None:
    service = RemoteService.__new__(RemoteService)
    asked: list[tuple[str, str | None]] = []
    service._input_bridge = SimpleNamespace(request_input=lambda prompt, qr=None: asked.append((prompt, qr)) or "1234")
    assert ServerMessages(service).ask_user("Code\x1b[2J:\n", {"not": "text"}) == "1234"
    assert asked == [("Code[2J:\n", None)]


def test_a_relayed_qr_code_too_long_to_draw_still_logs_its_line(monkeypatch) -> None:
    from unshackle.core import console

    seen: list[str] = []
    service = RemoteService.__new__(RemoteService)
    service._input_bridge, service.auth_qr = None, None
    service.log = SimpleNamespace(log=lambda level, message: seen.append(message))
    monkeypatch.setattr(console.console, "print", lambda *a, **k: pytest.fail("nothing to draw"))
    messages = ServerMessages(service)
    messages.show_logs([{"seq": 1, "level": "INFO", "message": "Scan", "qr": "\u20ac" * 1500}])
    assert seen == ["Scan"] and messages.log_seq == 1


async def feed(channel: WebSocketChannel, *messages: dict[str, Any]) -> None:
    """Read the given messages on the session channel, then end."""

    async def socket() -> AsyncIterator[SimpleNamespace]:
        for message in messages:
            yield SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps(message))

    await channel.read(cast(Any, socket()))


def channel_logging_to(seen: list[str]) -> WebSocketChannel:
    service = make_service()
    service.log = SimpleNamespace(log=lambda level, message: seen.append(message))  # type: ignore[assignment]
    messages = ServerMessages(service)
    return WebSocketChannel(messages, PollingChannel(messages))


@pytest.mark.parametrize("seq", ["x", "2", None, [1], {"a": 1}, float("inf")])
async def test_a_log_record_with_a_malformed_seq_is_skipped(seq: Any) -> None:
    seen: list[str] = []
    channel = channel_logging_to(seen)
    await feed(channel, {"type": "log", "seq": seq, "message": "bad"}, {"type": "log", "seq": 1, "message": "good"})
    assert seen == ["good"]
    assert channel.messages.log_seq == 1


@pytest.mark.parametrize(
    ("logs", "shown"), [(["x", {"seq": 1, "message": "good"}], ["good"]), (None, []), (5, []), ("ab", [])]
)
def test_a_malformed_polled_log_reply_is_skipped(logs: Any, shown: list[str]) -> None:
    seen: list[str] = []
    channel = channel_logging_to(seen)
    channel.service.client = SimpleNamespace(get_optional=lambda _: {"logs": logs})  # type: ignore[assignment]
    channel.fallback.drain_logs()
    assert seen == shown


async def test_a_channel_message_that_fails_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    channel = channel_logging_to([])
    show_logs = Mock(side_effect=[RuntimeError("bad"), None])
    monkeypatch.setattr(channel.messages, "show_logs", show_logs)
    await feed(channel, {"type": "log", "seq": 1}, {"type": "log", "seq": 2})
    assert show_logs.call_count == 2


async def test_a_failed_login_status_shows_the_server_error_without_control_characters() -> None:
    channel = channel_logging_to([])
    await feed(channel, {"type": "status", "status": AuthStatus.FAILED, "error": "\x1b[2Jbad\r\nforged"})
    channel.connected.set()
    with pytest.raises(RemoteError) as caught:
        channel.auth_step()
    assert caught.value.message == "Remote auth failed: [2Jbadforged"


@pytest.mark.parametrize("answer", [{"license": None}, {}, {"license": "x"}, {"license": 5}])
def test_a_relayed_licence_with_no_licence_is_one_click_error(answer: dict[str, Any]) -> None:
    service = RemoteService.__new__(RemoteService)
    service._track_alias = {}
    service.session_call = lambda call: answer  # type: ignore[method-assign]
    service.drain_server_logs = lambda: None  # type: ignore[method-assign]
    track = SimpleNamespace(id="v1", drm=[])
    with pytest.raises(click.ClickException, match="no valid licence for track v1"):
        service.proxy_license(b"challenge", cast(Any, track), "widevine")


@pytest.mark.parametrize("chapters", [[{"name": "x"}], [{"timestamp": "not a time"}], [5]])
def test_malformed_chapters_from_the_server_are_one_remote_error(chapters: list[Any]) -> None:
    service = RemoteService.__new__(RemoteService)
    service._chapters_by_title = {"t": chapters}
    with pytest.raises(RemoteError, match="malformed chapters"):
        service.get_chapters(cast(Any, SimpleNamespace(id="t")))
