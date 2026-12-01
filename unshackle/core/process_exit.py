"""How a client process ends when a signal or a closed console stops it: each way runs the unwind of Ctrl+C."""

from __future__ import annotations

import contextlib
import errno
import faulthandler
import os
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from threading import Thread, current_thread, main_thread

DEADLINE = 8.0

ends: set[Callable[[], None]] = set()
"""What ends each open remote session. It runs on a thread of its own, because the main thread can wait for others."""


class Stop:
    """The stop of this process: its first signal, and whether the main thread gets no KeyboardInterrupt for it any more."""

    signum = 0
    raised = False
    held = False
    terminals: list[int] = []
    null = -1


def stopping() -> bool:
    """Whether a signal or a closed console stops this process."""
    return Stop.signum != 0


@contextlib.contextmanager
def unwinding(deadline: float = DEADLINE, linger: bool = True) -> Iterator[None]:
    """Stop the block as Ctrl+C does on SIGHUP, SIGTERM, Ctrl+Break and a closed console, and never end it as a success.

    A process enters it once, and ends at the latest ``deadline`` seconds after the first of them. With ``linger`` False
    the block gets no KeyboardInterrupt, and the process ends as soon as its remote sessions have ended. A block that
    ends by itself also ends them, while the exit code can still change.
    """
    if current_thread() is main_thread():
        listen(deadline, linger)
    try:
        yield
        success = sys.exc_info()[0] is None  # click before 8.3 does not pass on the exception of its block
        if success:
            end_all()
    except SystemExit as e:
        if e.code or not Stop.signum:
            raise
        success = True
    except OSError as e:
        if not hung_up(e):
            raise
        drop_terminals()
        sys.exit(1)
    finally:
        Stop.raised = True
    if success and Stop.signum:
        sys.exit(128 + Stop.signum)


@contextlib.contextmanager
def held() -> Iterator[None]:
    """Hold the KeyboardInterrupt of a signal back until the block has ended. Only for the main thread."""
    Stop.held = True
    try:
        yield
    finally:
        Stop.held = False
    if Stop.signum:
        interrupt()


def interrupt() -> None:
    if not Stop.raised:
        Stop.raised = True
        raise KeyboardInterrupt


def hung_up(error: BaseException | None) -> bool:
    """Whether a write failed because the terminal closed. The SIGHUP comes a moment later, or only to the shell."""
    return isinstance(error, OSError) and error.errno == errno.EIO and not all(map(os.isatty, Stop.terminals))


def drop_terminals() -> None:
    for fd in Stop.terminals:
        os.dup2(Stop.null, fd)


def end_all() -> None:
    for end in list(ends):
        with contextlib.suppress(Exception, SystemExit, KeyboardInterrupt):
            end()


if sys.platform == "win32":

    def listen(deadline: float, linger: bool) -> None:
        """Add the console control handler. The system ends the process when it returns, and at a close after about 5s."""
        import atexit
        import ctypes

        Stop.null = os.open(os.devnull, os.O_WRONLY)

        @ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint32)
        def handler(event: int) -> int:
            if event != signal.CTRL_C_EVENT and not Stop.signum:
                Stop.signum = signal.SIGBREAK
                faulthandler.dump_traceback_later(deadline, exit=True, file=Stop.null)
                end_all()
            return 0

        set_handler = ctypes.windll.kernel32.SetConsoleCtrlHandler
        set_handler(handler, 1)
        atexit.register(set_handler, handler, 0)

else:

    def listen(deadline: float, linger: bool) -> None:
        """Handle SIGHUP and SIGTERM where nothing else does: nohup and another owner keep theirs.

        The wakeup fd tells the thread of a signal while the main thread is in a call that no signal breaks. An event
        loop of the main thread can take it, so the Python handler tells the thread also. The kernel keeps the deadline,
        so it holds in such a call and at interpreter shutdown. It ignores the timer of a PID 1, the only process of a
        container, so there a native thread keeps it.
        """
        mine = [s for s in (signal.SIGHUP, signal.SIGTERM) if signal.getsignal(s) is signal.SIG_DFL]
        if not mine:
            return
        Stop.null = os.open(os.devnull, os.O_WRONLY)
        Stop.terminals = [fd for fd in (1, 2) if os.isatty(fd)]
        source, sink = os.pipe()
        os.set_blocking(sink, False)

        def begin(signum: int) -> None:
            if signum == signal.SIGHUP:
                drop_terminals()
            if not Stop.signum:
                signal.setitimer(signal.ITIMER_REAL, deadline)
                if os.getpid() == 1:
                    faulthandler.dump_traceback_later(deadline, exit=True, file=Stop.null)
                # a KeyboardInterrupt can leave an object half made, and then its __del__ prints a traceback
                sys.unraisablehook = lambda unraisable: None
                Stop.signum = signum
                os.write(sink, bytes([signum]))

        def watch() -> None:
            while (signum := os.read(source, 1)[0]) not in mine:
                pass
            begin(signum)
            # the kernel can give the signal to any thread, and then nothing breaks the call of the main thread
            if not Stop.raised:
                signal.pthread_kill(main_thread().ident or 0, signum)
            end_all()
            if not linger:
                os._exit(128 + signum)

        def handler(signum: int, frame: object) -> None:
            begin(signum)
            if not Stop.held:
                interrupt()

        show = threading.excepthook

        def show_thread_error(args: threading.ExceptHookArgs) -> None:
            if not hung_up(args.exc_value):
                show(args)

        threading.excepthook = show_thread_error
        Stop.raised = not linger
        Thread(target=watch, name="process-exit", daemon=True).start()
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.set_wakeup_fd(sink, warn_on_full_buffer=False)
        for signum in mine:
            signal.signal(signum, handler)
