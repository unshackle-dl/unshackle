"""The preparation of the subtitles of a title (conversion, sample cut, SDH strip) beside its video and audio download."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from pathlib import Path
from threading import Lock, Thread

from unshackle.core.constants import DOWNLOAD_CANCELLED, SUBTITLES_CANCELLED, AnyTrack
from unshackle.core.tracks import Subtitle

THREAD_NAME = "early-subtitles"
"""The name of the preparation thread. The threads it starts take it as the prefix of theirs."""


class HeldLines(logging.Filter):
    """Keeps the log lines of the preparation thread off the console until ``release``."""

    def __init__(self) -> None:
        super().__init__()
        self.records: dict[logging.LogRecord, None] = {}
        root = logging.getLogger()
        self.handlers = list(root.handlers) or [h for h in [logging.lastResort] if h]
        for handler in self.handlers:
            handler.addFilter(self)

    def filter(self, record: logging.LogRecord) -> bool:
        if not (record.threadName or "").startswith(THREAD_NAME):
            return True
        self.records[record] = None
        return False

    def drop(self) -> None:
        for handler in self.handlers:
            handler.removeFilter(self)

    def release(self) -> None:
        self.drop()
        for record in self.records:
            for handler in self.handlers:
                if record.levelno >= handler.level:
                    handler.handle(record)


class EarlySubtitles:
    """Runs ``prepare`` once for a title: on a thread after its last subtitle has downloaded, else in ``finish``.

    ``finish`` gives the log lines and the failure of the thread, so both come after the download, where the live table
    is gone. As a context manager it cancels the preparation when its block raises.
    """

    def __init__(self, subtitles: Iterable[Subtitle], prepare: Callable[[], list[Path]]) -> None:
        SUBTITLES_CANCELLED.clear()
        self.waits = {s.id for s in subtitles}
        self.prepare = prepare
        self.lock = Lock()
        self.thread: Thread | None = None
        self.lines: HeldLines | None = None
        self.paths: list[Path] = []
        self.error: BaseException | None = None

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind: object, *_: object) -> None:
        if kind:
            self.cancel()

    def downloaded(self, track: AnyTrack) -> None:
        """Record a track that nothing changes any more, and start after the last subtitle.

        A subtitle with no file or with DRM left, and a cancelled download, leave the preparation to ``finish``.
        """
        with self.lock:
            if track.id not in self.waits or not track.path or track.drm:
                return
            self.waits.discard(track.id)
            if self.waits or DOWNLOAD_CANCELLED.is_set() or SUBTITLES_CANCELLED.is_set():
                return
            self.lines = HeldLines()
            self.thread = Thread(target=self.run, name=THREAD_NAME)
            self.thread.start()

    def run(self) -> None:
        try:
            self.paths = self.prepare()
        except BaseException as e:  # noqa: BLE001 - finish raises it
            self.error = e

    def files(self) -> list[Path]:
        """The prepared files, for a mux that starts during the download; a failure is left to ``finish``."""
        while self.thread and self.thread.is_alive():
            if DOWNLOAD_CANCELLED.is_set():
                raise RuntimeError("the download was cancelled")
            self.thread.join(0.2)
        if not self.thread or self.error:
            raise RuntimeError(self.error or "a subtitle is not ready")
        return self.paths

    def finish(self) -> None:
        """Wait for the thread and raise its failure, or prepare the subtitles now when it did not start."""
        if not self.thread or not self.lines:
            self.prepare()
            return
        with self:
            self.wait(self.thread)
        self.lines.release()
        if self.error:
            try:
                raise self.error
            finally:
                self.error = None

    def cancel(self) -> None:
        """Stop the preparation, and return when nothing of it writes in the temp folder any more."""
        SUBTITLES_CANCELLED.set()
        with self.lock:
            thread, lines = self.thread, self.lines
        if thread and lines:
            self.wait(thread)
            lines.drop()
            self.error = None

    @staticmethod
    def wait(thread: Thread) -> None:
        """Join in turns: on Windows an untimed join holds Ctrl+C back until the thread ends."""
        while thread.is_alive():
            thread.join(0.5)


__all__ = ("EarlySubtitles",)
