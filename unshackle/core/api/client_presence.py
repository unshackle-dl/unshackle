"""Whether the client of a remote session is still there, from what its channel, its requests and its create show.

The limits of the silence, each of which must be longer than the silence of a client that still works:

- ``FIRST_CONTACT_LIMIT``: a client whose create reply got lost sends the DELETE after its request timeout (120 s).
- ``AWAY_LIMIT``: a client that lost its channel polls at once and then in each third of the TTL. When the first poll
  gets no answer, the next one arrives 160 s after the server saw the loss. It reconnects with a backoff of 30 s at most.
- ``LEFT_LIMIT``: the DELETE of a client that closed its channel arrives within 55 s, and its reply has the login cache.
  A gateway can also close a working channel with 1000, and 61 s cover six tries to reconnect.
"""

from __future__ import annotations

import math
import time
from enum import Enum, auto

FIRST_CONTACT_LIMIT = 150.0
AWAY_LIMIT = 180.0
LEFT_LIMIT = 90.0


class ClientState(Enum):
    """AWAITED: the client named the id in its create and has sent nothing since. POLLING: it has had no channel."""

    AWAITED = auto()
    POLLING = auto()
    PRESENT = auto()
    AWAY = auto()
    LEFT = auto()


class ClientPresence:
    """The state of the client of one remote session, and the time since its last sign of life.

    Only the event loop calls it. A sign of life is a request of the client for its remote session, or a new channel.
    """

    def __init__(self, named: bool = False) -> None:
        self.state = ClientState.AWAITED if named else ClientState.POLLING
        self.seen_at = time.monotonic()

    @property
    def silence(self) -> float:
        """Seconds since the last sign of life."""
        return time.monotonic() - self.seen_at

    def seen(self) -> None:
        """Take a request of the client. One that arrives after the client left shows that it only left its channel."""
        self.seen_at = time.monotonic()
        if self.state is ClientState.AWAITED:
            self.state = ClientState.POLLING
        elif self.state is ClientState.LEFT:
            self.state = ClientState.AWAY

    def attached(self) -> None:
        self.state = ClientState.PRESENT

    def detached(self, left: bool) -> None:
        """Take the loss of the channel; ``left`` when the client closed it with code 1000."""
        self.seen_at = time.monotonic()
        self.state = ClientState.LEFT if left else ClientState.AWAY

    def limit(self, ttl: float) -> float:
        """Seconds of silence after which the client is gone."""
        match self.state:
            case ClientState.AWAITED:
                return FIRST_CONTACT_LIMIT
            case ClientState.AWAY:
                return max(AWAY_LIMIT, ttl / 2)
            case ClientState.LEFT:
                return LEFT_LIMIT
            case _:
                return math.inf

    def gone(self, ttl: float) -> bool:
        """Whether the client has been silent for longer than it may, also while work for it still runs."""
        return self.silence > self.limit(ttl)
