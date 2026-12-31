"""Thread-safe bridge for the prompts and CDM calls that service code on the server sends to the remote client.

When a service calls ``request_input()`` or its client-device CDM makes a call, the InputBridge blocks the
service thread on an *ask* until the remote client answers it. The remote session channel carries an ask, at once
when one is attached, else when the client attaches it. A relay for a REST client serves its asks one at a time to
the remote login routes instead.
"""

from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from unshackle.core.remote_protocol import APIErrorCode, AuthStatus, PairingPanel, coded

if TYPE_CHECKING:
    from unshackle.core.api.session_channel import SessionChannel

# Seconds the server waits for a remote client to answer an input prompt before giving up.
AUTH_INPUT_TIMEOUT = 600.0
CDM_CALL_TIMEOUT = 60.0
# A client whose channel dropped tries to attach it again every few seconds, so a CDM call nobody takes in this time
# has no client.
CDM_PICKUP_TIMEOUT = 10.0


@dataclass(eq=False)
class Ask:
    """One prompt or CDM call that service code waits on."""

    id: str
    prompt: str
    cdm_call: dict[str, Any] | None = None
    qr: str | None = None
    panel: PairingPanel | None = None
    response: str | None = None
    error: str | None = None  # the client could not answer, and says why
    picked_up: threading.Event = field(default_factory=threading.Event)
    answered: threading.Event = field(default_factory=threading.Event)


@dataclass
class InputBridge:
    """Thread-safe bridge between the service threads and the async HTTP layer.

    A service thread calls :meth:`request_input` or :meth:`request_cdm`, which block until the remote client
    answers through the remote session channel or the remote login routes. ``cut`` is True once a call failed because of
    :meth:`cancel`: the service can go on after the error.
    """

    channel: SessionChannel | None = field(default=None, init=False, repr=False)
    _asks: dict[str, Ask] = field(default_factory=dict, init=False, repr=False)
    _status: AuthStatus = field(default=AuthStatus.AUTHENTICATING, init=False)
    _cancelled: bool = field(default=False, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    cut: bool = field(default=False, init=False, repr=False)

    def _require_active(self) -> None:
        """Raise once the server cancelled the bridge; call it with the lock held."""
        if self._cancelled:
            self.cut = True
            raise RuntimeError("Session was cancelled")

    def _open(
        self,
        prompt: str,
        cdm_call: dict[str, Any] | None = None,
        qr: str | None = None,
        panel: PairingPanel | None = None,
    ) -> Ask:
        """Register an ask and offer it to the attached channel; call it with the lock held."""
        self._require_active()
        ask = Ask(uuid.uuid4().hex, prompt, cdm_call, qr, panel)
        if self.channel is not None and self.channel.offer(ask):
            ask.picked_up.set()
        self._asks[ask.id] = ask
        return ask

    def request_input(
        self,
        prompt: str,
        timeout: float = AUTH_INPUT_TIMEOUT,
        qr: str | None = None,
        panel: PairingPanel | None = None,
    ) -> str:
        """Block until the remote client submits a response for *prompt*.

        After authentication only an attached session channel can carry a prompt.

        Raises:
            TimeoutError: If the bridge gets no response within *timeout*.
            RuntimeError: If the server cancelled the bridge, or authentication is complete and no channel is attached.
        """
        with self._lock:
            if self._status == AuthStatus.AUTHENTICATED and not (self.channel and self.channel.attached):
                self._require_active()
                raise RuntimeError(f"Remote mode cannot relay a prompt after authentication: {prompt}")
            ask = self._open(prompt, qr=qr, panel=panel)
        try:
            # cancel() and an answer both set the event, so a single wait returns on signal-or-cancel
            if not ask.answered.wait(timeout=timeout):
                raise coded(TimeoutError(f"No client response for prompt within {timeout}s"), APIErrorCode.AUTH_FAILED)
            with self._lock:
                self._require_active()
                if ask.error is not None:
                    raise RuntimeError(f"The client could not answer the prompt: {ask.error}")
                return ask.response or ""
        finally:
            with self._lock:
                self._asks.pop(ask.id, None)

    def request_cdm(
        self, call: dict[str, Any], timeout: float = CDM_CALL_TIMEOUT, pickup: float = CDM_PICKUP_TIMEOUT
    ) -> dict[str, Any]:
        """Block until the remote client runs *call* on its own CDM, and return its JSON answer.

        Unlike a prompt, a CDM call also works after authentication, and it leaves the auth status as it was.
        A call that no client fetches within ``pickup`` seconds fails at once, so a vanished client holds the
        service thread for seconds, not for the full ``timeout``.
        """
        with self._lock:
            ask = self._open("", call)
        try:
            picked_up = ask.picked_up.wait(timeout=pickup)
            answered = picked_up and ask.answered.wait(timeout=timeout)
            with self._lock:
                self._require_active()
                answer = ask.response
        finally:
            with self._lock:
                self._asks.pop(ask.id, None)
        if not picked_up:
            raise TimeoutError(f"No client fetched the CDM call within {pickup:.0f}s, so none is listening")
        if not answered:
            raise TimeoutError(f"The client did not answer the CDM call within {timeout:.0f}s")
        try:
            result = json.loads(answer or "")
        except ValueError:
            result = None
        if not isinstance(result, dict):
            raise RuntimeError("The client did not answer the CDM call; update unshackle on the client")
        if result.get("error"):
            raise RuntimeError(f"The client's CDM refused the call: {result['error']}")
        return result

    def _waiting(self) -> list[Ask]:
        """The unanswered asks, oldest first; call it under the lock.

        An answered ask stops being pending at once, before the waiting thread wakes, so a client that polls again
        straight away never sees it twice.
        """
        return [a for a in self._asks.values() if not a.answered.is_set()]

    def get_pending_ask(self) -> Ask | None:
        """Return the oldest unanswered ask, for the remote login routes."""
        with self._lock:
            return next(iter(self._waiting()), None)

    def submit_response(self, response: str) -> bool:
        """Answer the oldest unanswered ask, for the remote login routes.

        Returns:
            ``True`` if an ask was pending and the bridge accepted the response, ``False`` otherwise.
        """
        with self._lock:
            ask = next(iter(self._waiting()), None)
            if ask is None:
                return False
            self._answer(ask, response)
        return True

    def answer(self, ask_id: str, response: str, error: str | None = None) -> bool:
        """Answer the ask with this id, for the remote session channel; False when no such ask waits."""
        with self._lock:
            ask = self._asks.get(ask_id)
            if ask is None or ask.answered.is_set():
                return False
            ask.error = error
            self._answer(ask, response)
        return True

    @staticmethod
    def _answer(ask: Ask, response: str) -> None:
        ask.response = response
        ask.picked_up.set()
        ask.answered.set()

    def claim_for_channel(self) -> list[Ask]:
        """Give every unanswered ask to a newly attached remote session channel."""
        with self._lock:
            asks = self._waiting()
            for ask in asks:
                ask.picked_up.set()
            return asks

    def cancel(self) -> None:
        """Cancel the bridge, unblocking any waiting service thread."""
        with self._lock:
            self._cancelled = True
            asks = list(self._asks.values())
        for ask in asks:
            ask.picked_up.set()
            ask.answered.set()

    def ensure_active(self) -> None:
        """Raise RuntimeError once the server cancelled the bridge, so a login loop stops."""
        with self._lock:
            self._require_active()

    @property
    def login_status(self) -> AuthStatus:
        """The login state alone."""
        with self._lock:
            return self._status

    @login_status.setter
    def login_status(self, value: AuthStatus) -> None:
        with self._lock:
            self._status = value


NO_USER_MESSAGE = "This login needs the user, and only a download job or a remote session can reach the user"


class NoUserBridge(InputBridge):
    """Bridge for a request with no channel to the user: a login step that needs the user fails at once."""

    def request_input(
        self,
        prompt: str,
        timeout: float = AUTH_INPUT_TIMEOUT,
        qr: str | None = None,
        panel: PairingPanel | None = None,
    ) -> str:
        raise coded(RuntimeError(NO_USER_MESSAGE), APIErrorCode.AUTH_FAILED)

    def ensure_active(self) -> None:
        raise coded(RuntimeError(NO_USER_MESSAGE), APIErrorCode.AUTH_FAILED)
