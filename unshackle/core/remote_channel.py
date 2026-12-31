"""The messages a remote server starts for a remote session, on the client.

The server starts some messages itself: a login prompt, a call on this machine's CDM, a service log record, a
login state change and a drain notice. :func:`open_channel` gives :class:`RemoteService` the remote session channel,
a WebSocket that :class:`WebSocketChannel` holds open.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
from collections import deque
from threading import Event, Lock, Thread
from typing import TYPE_CHECKING, Any, cast

import aiohttp
from aiohttp import WSMsgType

from unshackle.core.api.sanitize import safe_panel, sanitize_log
from unshackle.core.console import SyncLive, pairing_live, prompt_user, show_notice, show_qr
from unshackle.core.remote_protocol import (
    CHANNEL_ROUTE,
    CHANNEL_SESSION_GONE,
    APIErrorCode,
    AuthStatus,
    ChannelAnswer,
    ChannelMessage,
    ClientErrorKind,
    LogRecord,
    PairingPanel,
)
from unshackle.core.remote_service import RemoteError, cancelled, pause, quiet, require_run, ws_headers
from unshackle.core.tunnel import HEARTBEAT, refusal, retry_after, run_loop, server_session
from unshackle.core.utils.redact import safe_display_url

if TYPE_CHECKING:
    from unshackle.core.remote_service import RemoteService

log = logging.getLogger("remote_channel")

AUTH_TIMEOUT = 600.0
AUTH_POLL_INTERVAL = 2.0
CONNECT_TIMEOUT = 10.0
RECONNECT_DELAY = 1.0
RECONNECT_MAX = 5.0  # below CDM_PICKUP_TIMEOUT, so a CDM call made while the channel is down still reaches this client
RETRIED_STATUSES = (429, 502, 503, 504)  # a gateway or a rate limit that can pass: the first open tries once more
GONE_STATUSES = (401, 403, 404)  # the API key or the remote session is gone, so a reconnect cannot help
SEND_TIMEOUT = 10.0
CDM_CLOSE_TIMEOUT = 5.0
KEPT_ANSWERS = 64
LEVELS = logging.getLevelNamesMapping()


def server_qr(value: object) -> str | None:
    """The QR code text the server sent, or None when it is not text."""
    return value if isinstance(value, str) and value else None


class ServerMessages:
    """What this client does with each message the server starts."""

    def __init__(self, service: RemoteService) -> None:
        self.service = service
        self.log_seq = 0
        self.recent_logs: deque[str] = deque(maxlen=3)
        self.log_lock = Lock()
        self.cdm_lock = Lock()
        self.cdm_sessions: dict[str, bytes] = {}
        self.panel: SyncLive | None = None
        self.panel_lock = Lock()
        self.logging_in = True

    def show_panel(self, panel: PairingPanel | None) -> bool:
        """Replace the drawn panel with *panel*, or only remove it for None; True when this terminal draws *panel*.

        Only a login in progress draws one: login_done removes it before the status spinner of the login stops.
        """
        with self.panel_lock:
            draws = panel and self.logging_in and self.service._input_bridge is None
            live = pairing_live(panel["rows"], panel["title"]) if panel and draws else None
            if self.panel is not None:
                self.panel.stop()
            self.panel = live
            if live is not None:
                live.start(refresh=True)
        return live is not None

    def show_logs(self, records: list[LogRecord]) -> None:
        """Log the service's server-side records here, each once: a record that a reconnect brought again is skipped."""
        with self.log_lock:
            for record in records:
                seq = record.get("seq") if isinstance(record, dict) else None
                if not isinstance(seq, int):
                    log.debug(f"Skipped a malformed server log record: {record!r:.200}")
                    continue
                if seq <= self.log_seq:
                    continue
                message = sanitize_log(record.get("message", ""), keep_lines=True)
                level = LEVELS.get(str(record.get("level", "INFO")), logging.INFO)
                panel = safe_panel(record.get("panel"))
                if panel is not None and self.show_panel(panel):
                    level = logging.DEBUG
                self.service.log.log(level, message)
                if qr := server_qr(record.get("qr")):
                    self.service.auth_qr = qr
                    if self.service._input_bridge is None:
                        show_qr(qr)
                self.recent_logs.append(message.strip())
                self.log_seq = seq

    def answer_cdm(self, call: dict[str, Any]) -> dict[str, Any]:
        """Run one of the server's CDM calls on this machine's device."""
        from unshackle.core.cdm.client_relay import answer_cdm_call

        with self.cdm_lock:
            answer = answer_cdm_call(self.service.local_cdm, call, self.cdm_sessions)
        self.service.log.debug(
            f"Answered a server CDM call: {call.get('op')} ({'refused' if 'error' in answer else 'ok'})"
        )
        return answer

    def ask_user(self, prompt: str, qr: object = None, panel: object = None) -> str:
        """Ask the user the server's prompt, with control characters stripped as the server text can hold any.

        The prompt text starts with the rows of its panel as text lines, so a client that draws the panel asks the
        panel's own prompt under it.
        """
        prompt = sanitize_log(prompt, keep_lines=True)
        code = server_qr(qr)
        checked = safe_panel(panel)
        self.show_panel(None)
        bridge = self.service._input_bridge
        try:
            if bridge:
                return str(bridge.request_input(prompt, qr=code, panel=checked))
            if checked and "prompt" in checked:
                return prompt_user(checked["prompt"], code, checked["rows"], checked["title"])
            return prompt_user(prompt, code)
        except EOFError:
            raise RemoteError("Remote auth needs interactive input but stdin is closed", ClientErrorKind.AUTH) from None

    def note_waiting(self, seen: int) -> None:
        """Show the last service log lines while the login waits on the user (a pair code, an approval link)."""
        if self.log_seq == seen and self.recent_logs and not cancelled():
            notice = "\n".join(self.recent_logs)
            if notice != self.service.auth_notice:
                self.service.auth_notice = notice
                show_notice(notice, self.service.auth_qr)

    def close_cdm_sessions(self) -> None:
        """Close the local CDM sessions that the server's calls opened; best effort, without a long wait on a running call."""
        cdm = self.service.local_cdm
        if not self.cdm_lock.acquire(timeout=CDM_CLOSE_TIMEOUT):
            return
        try:
            for session_id in self.cdm_sessions.values():
                with contextlib.suppress(Exception):
                    cdm.close(session_id)
            self.cdm_sessions.clear()
        finally:
            self.cdm_lock.release()

    def login_done(self) -> None:
        self.close_cdm_sessions()
        self.logging_in = False
        self.show_panel(None)
        if self.service.auth_notice is not None or self.service.auth_qr is not None:
            self.service.auth_notice = self.service.auth_qr = None
            show_notice(None)


class WebSocketChannel:
    """The remote session channel: the server sends its messages on a WebSocket that a daemon thread holds open.

    While the WebSocket is down, the thread reconnects with a backoff. The thread never reopens a session: a close
    with ``CHANNEL_SESSION_GONE`` ends it, and the next call finds the remote session gone.
    """

    def __init__(self, messages: ServerMessages) -> None:
        self.messages = messages
        self.service = messages.service
        self.headers = ws_headers(self.service.client)
        self.connected = Event()
        self.attempted = Event()
        self.changed = Event()
        self.status: str | None = None
        self.error = ""
        self.failure: RemoteError | None = None
        self.refusal: str | None = None
        self.cause = "no answer"
        self.draining_now = False
        self.answers: dict[str, ChannelAnswer | None] = {}  # None while this client still works on the ask
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.task: asyncio.Task[None] | None = None
        self.stopped = False
        self.thread = Thread(target=run_loop, args=(self.run,), name=f"{self.service.service_tag}-channel", daemon=True)

    def open(self, timeout: float = CONNECT_TIMEOUT) -> None:
        """Connect once, or raise when the server or a gateway refuses the channel or the connection fails."""
        self.thread.start()
        pause(timeout, self.attempted)
        if self.connected.is_set():
            return
        self.close()
        self.service.lifetime.require_open()
        host = safe_display_url(self.service.client.server_url)
        if self.refusal is not None:
            raise RemoteError(
                f"The remote server at {host} refused the session channel: {self.refusal}", ClientErrorKind.UNKNOWN
            )
        raise RemoteError(f"Could not open the session channel to {host}: {self.cause}", ClientErrorKind.CONNECT)

    async def run(self) -> None:
        self.loop, self.task = asyncio.get_running_loop(), asyncio.current_task()
        try:
            if not self.stopped:
                with quiet():
                    await self.connect()
        except (asyncio.CancelledError, RemoteError):
            pass
        finally:
            self.attempted.set()
            self.changed.set()

    async def connect(self) -> None:
        backoff = RECONNECT_DELAY
        retried = False
        async with server_session(self.service.client.server_url, self.headers) as http:
            while True:
                code = None
                url = (
                    self.service.client.server_url
                    + CHANNEL_ROUTE.format(session_id=self.service.lifetime.require_session())
                    + f"?since={self.messages.log_seq}"
                )
                try:
                    async with http.ws_connect(url, heartbeat=HEARTBEAT) as ws:
                        self.ws = ws
                        self.connected.set()
                        self.attempted.set()
                        backoff = RECONNECT_DELAY
                        await self.read(ws)
                        code = ws.close_code
                except aiohttp.WSServerHandshakeError as e:
                    log.debug(f"The server refused the session channel: HTTP {e.status}")
                    if not self.attempted.is_set():
                        self.refusal = refusal(e)
                        if retried or e.status not in RETRIED_STATUSES or (retry_after(e) or 0) >= CONNECT_TIMEOUT:
                            return
                        retried = True
                    elif e.status in GONE_STATUSES:
                        return
                    backoff = max(backoff, retry_after(e) or 0)
                except (TimeoutError, aiohttp.ClientError, OSError) as e:
                    log.debug(f"The session channel could not connect: {e!r}")
                    if not self.attempted.is_set():
                        self.cause = " ".join(str(e).split()) or type(e).__name__
                        return
                finally:
                    self.ws = None
                    self.connected.clear()
                    self.changed.set()
                if code == CHANNEL_SESSION_GONE:
                    log.debug("The server closed the session channel: the remote session is gone")
                    return
                log.debug(f"The session channel dropped, reconnecting in {backoff:.1f}s")
                # jittered, so the clients of a restarted server do not all reconnect at the same moment
                await asyncio.sleep(random.uniform(backoff / 2, backoff))  # nosec B311
                backoff = min(backoff * 2, RECONNECT_MAX)

    async def read(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except ValueError:
                continue
            if isinstance(data, dict):
                try:
                    await self.receive(ws, data)
                except Exception as e:
                    log.debug(f"Skipped a session channel message that failed: {e!r}")

    async def receive(self, ws: aiohttp.ClientWebSocketResponse, data: dict[str, Any]) -> None:
        kind = data.get("type")
        if kind == ChannelMessage.LOG:
            self.messages.show_logs([cast(LogRecord, data)])
        elif kind == ChannelMessage.STATUS:
            self.status, self.error = data.get("status"), str(data.get("error") or "")
            self.changed.set()
        elif kind == ChannelMessage.DRAIN:
            self.draining_now = bool(data.get("draining"))
        elif kind in (ChannelMessage.PROMPT, ChannelMessage.CDM_CALL) and isinstance(data.get("id"), str):
            ask_id = data["id"]
            if ask_id not in self.answers:
                self.answers[ask_id] = None
                if len(self.answers) > KEPT_ANSWERS:
                    self.answers.pop(next(iter(self.answers)))
                Thread(target=self.answer, args=(data,), name=f"{self.service.service_tag}-ask", daemon=True).start()
            elif kept := self.answers[ask_id]:
                await ws.send_json(kept)  # the server sends an ask again after a reconnect when its answer was lost

    def answer(self, data: dict[str, Any]) -> None:
        """Answer one prompt or CDM call on this thread, so the channel keeps reading while the user types."""
        cdm_call = data["type"] == ChannelMessage.CDM_CALL
        answer = ChannelAnswer(type=ChannelMessage.ANSWER, id=data["id"], response="")
        try:
            if cdm_call:
                answer["response"] = json.dumps(self.messages.answer_cdm(data.get("call") or {}))
            else:
                answer["response"] = self.messages.ask_user(
                    str(data.get("prompt") or "Enter input: "), data.get("qr"), data.get("panel")
                )
        except (Exception, RemoteError) as e:  # an unanswered ask would hold the service thread until it times out
            if isinstance(e, RemoteError):
                self.failure = e
                self.changed.set()
            log.debug(f"Could not answer the server's {data['type']}: {e!r}")
            if cdm_call:
                answer["response"] = json.dumps({"error": str(e) or type(e).__name__})
            else:
                answer["error"] = str(e) or type(e).__name__
        self.answers[data["id"]] = answer
        loop, ws = self.loop, self.ws
        if loop is not None and ws is not None:
            with contextlib.suppress(Exception):  # a lost answer goes again when the server sends the ask again
                asyncio.run_coroutine_threadsafe(ws.send_json(answer), loop).result(SEND_TIMEOUT)

    def wait_auth(self, timeout: float = AUTH_TIMEOUT) -> None:
        """Wait for the login state on the channel, while another thread answers the server's prompts and CDM calls."""
        deadline = time.monotonic() + timeout
        self.messages.logging_in = True
        try:
            while time.monotonic() < deadline:
                require_run()
                if self.auth_step():
                    return
            raise RemoteError("Remote authentication timed out", ClientErrorKind.AUTH)
        finally:
            self.messages.login_done()

    def auth_step(self) -> bool:
        """Wait one interval for the login state: True when authenticated."""
        if self.failure is not None:
            raise self.failure
        self.changed.clear()
        if self.status == AuthStatus.AUTHENTICATED:
            return True
        if self.status == AuthStatus.FAILED:
            raise RemoteError(
                f"Remote auth failed: {self.error or 'Authentication failed on server'}", ClientErrorKind.AUTH
            )
        if not self.thread.is_alive():
            raise RemoteError("The session channel closed before the login ended", APIErrorCode.SESSION_NOT_FOUND)
        seen = self.messages.log_seq
        if not pause(AUTH_POLL_INTERVAL, self.changed) and self.status == AuthStatus.AUTHENTICATING:
            self.messages.note_waiting(seen)
        return False

    def close(self) -> None:
        self.stopped = True
        if self.loop and self.task and self.thread.is_alive():
            with contextlib.suppress(RuntimeError):  # the loop closes before its thread ends
                self.loop.call_soon_threadsafe(self.task.cancel)
            self.thread.join(5)
        self.messages.close_cdm_sessions()
        self.messages.show_panel(None)


def open_channel(service: RemoteService) -> WebSocketChannel:
    """Open the remote session channel of ``service``; raise when it cannot open."""
    channel = service.lifetime.channel = WebSocketChannel(ServerMessages(service))
    channel.open()
    return channel
