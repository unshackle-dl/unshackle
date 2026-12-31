import inspect
import threading
from collections.abc import Callable
from typing import Any

import pytest
from rich.console import Console
from rich.text import Text

from tests.core.test_themes import pinned_console, replay
from unshackle.core.console import ComfyConsole, SyncLive

DEADLINE = 10.0
STATUS = "Loading Proxy Providers..."
LINE = "Loaded 5/5 Vaults: Local, Blank Space"


class Probe:
    """A lock that sets *blocked* when a thread has to wait for it."""

    def __init__(self, lock: Any, blocked: threading.Event) -> None:
        self.lock = lock
        self.blocked = blocked

    def acquire(self) -> None:
        if not self.lock.acquire(blocking=False):
            self.blocked.set()
            self.lock.acquire()

    def release(self) -> None:
        self.lock.release()

    def __enter__(self) -> "Probe":
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


class PausingHooks(list[Any]):
    """Render hooks that hold the first thread right after it copies them, until *go* is set."""

    def __init__(self, hooks: list[Any], copied: threading.Event, go: threading.Event) -> None:
        super().__init__(hooks)
        self.copied = copied
        self.go = go

    def __getitem__(self, index: Any) -> Any:
        items = super().__getitem__(index)
        if isinstance(index, slice) and threading.current_thread().name == "first":
            self.copied.set()
            assert self.go.wait(DEADLINE)
        return items


def status(con: ComfyConsole) -> SyncLive:
    return SyncLive(Text(STATUS), console=con, transient=True, auto_refresh=False)


def race(
    monkeypatch: pytest.MonkeyPatch,
    first: Callable[[], None],
    second: Callable[[], None],
    owner: Any,
    paused: threading.Event,
    go: threading.Event,
) -> None:
    """Run *first* in a thread until it sets *paused*, then *second* in a thread, and set *go* once *second* waits
    for the lock of *owner* or ends."""
    settled = threading.Event()
    monkeypatch.setattr(owner, "_lock", Probe(owner._lock, settled))

    def run_second() -> None:
        second()
        settled.set()

    one = threading.Thread(target=first, name="first", daemon=True)
    two = threading.Thread(target=run_second, daemon=True)
    one.start()
    assert paused.wait(DEADLINE)
    two.start()
    assert settled.wait(DEADLINE)
    go.set()
    one.join(DEADLINE)
    two.join(DEADLINE)
    assert not one.is_alive() and not two.is_alive()


def pause_hook_copy(monkeypatch: pytest.MonkeyPatch, con: ComfyConsole) -> tuple[threading.Event, threading.Event]:
    copied, go = threading.Event(), threading.Event()
    monkeypatch.setattr(con, "_render_hooks", PausingHooks(con._render_hooks, copied, go))
    return copied, go


def assert_shown_alone(out: str) -> None:
    """The terminal shows the line, and no status row stays beside it or after it."""
    scrollback, screen = replay(out, 12)
    assert any("Loaded 5/5" in row for row in scrollback + screen)
    assert not any(STATUS in row for row in scrollback + screen)


@pytest.mark.parametrize("method", ["print", "log"])
def test_a_print_that_starts_before_a_status_is_not_drawn_beside_it(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    out, con = pinned_console()
    live = status(con)
    race(
        monkeypatch,
        lambda: getattr(con, method)(LINE),
        lambda: live.start(refresh=True),
        con,
        *pause_hook_copy(monkeypatch, con),
    )
    live.stop()
    assert_shown_alone(out.getvalue())


@pytest.mark.parametrize("method", ["print", "log"])
def test_a_print_that_starts_while_a_status_runs_is_not_drawn_after_it_stops(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    out, con = pinned_console()
    live = status(con)
    live.start(refresh=True)
    race(monkeypatch, lambda: getattr(con, method)(LINE), live.stop, live, *pause_hook_copy(monkeypatch, con))
    assert_shown_alone(out.getvalue())


@pytest.mark.parametrize(("step", "waits_for"), [("clear_live", "live"), ("pop_render_hook", "console")])
def test_a_print_in_the_stop_of_a_status_waits_for_the_stop(
    monkeypatch: pytest.MonkeyPatch, step: str, waits_for: str
) -> None:
    out, con = pinned_console()
    live = status(con)
    live.start(refresh=True)
    done, go = threading.Event(), threading.Event()
    original = getattr(con, step)

    def paused() -> None:
        original()
        done.set()
        assert go.wait(DEADLINE)

    monkeypatch.setattr(con, step, paused)
    race(monkeypatch, live.stop, lambda: con.print(LINE), {"live": live, "console": con}[waits_for], done, go)
    assert_shown_alone(out.getvalue())


def test_only_print_and_log_copy_the_render_hooks() -> None:
    """ComfyConsole enters `with self` before these two copy the hooks; a copy outside it can deadlock a stop."""
    copiers = {
        name
        for name, member in vars(Console).items()
        if inspect.isfunction(member) and member.__name__ == name and "_render_hooks[:]" in inspect.getsource(member)
    }
    assert copiers == {"print", "log"}
