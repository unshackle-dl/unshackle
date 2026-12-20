"""Opt-in completion receipts, not an inventory of files currently on disk."""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from filelock import FileLock

from unshackle.core.tracks import Video
from unshackle.core.utilities import standard_resolution

ARCHIVE_DIR = "download-archive"
RANGES = {r.value for r in Video.Range if r != Video.Range.HYBRID}
CODECS = {c.value for c in Video.Codec}

PARTIAL_MODES = (
    "sample",
    "skip_dl",
    "no_mux",
    "video_only",
    "audio_only",
    "subs_only",
    "chapters_only",
    "no_video",
    "no_audio",
    "no_subs",
    "no_chapters",
    "no_attachments",
    "audio_description_only",
    "forced_subs_only",
    "cdm_only",
    "list_",
    "list_titles",
    "skip_subtitle_errors",
    "generate_dv",
)


@dataclass(frozen=True)
class ArchiveEntry:
    """The identity of a finished title variant. The title name is for display and takes no part in a match."""

    service: str
    title_id: str | int
    quality: int
    range: str
    codec: str
    name: str | None = field(default=None, compare=False)

    @classmethod
    def from_video(cls, service: str, title_id: Any, video: Video, name: str) -> ArchiveEntry | None:
        """Use the resolved video, never the requested quality or a filename."""
        quality = standard_resolution(video.width, video.height)
        if (
            type(title_id) not in (str, int)
            or not title_id
            or not quality
            or not isinstance(video.codec, Video.Codec)
            or not isinstance(video.range, Video.Range)
            or video.range == Video.Range.HYBRID
            or video.hybrid_ingredient
            or video.finished_hybrid
            or video.stereo
        ):
            return None
        return cls(service, title_id, quality, video.range.value, video.codec.value, name)


def parse_receipt(line: bytes) -> ArchiveEntry | None:
    """The receipt on an archive line, or None for a blank or corrupt line and for another version."""
    try:
        row = json.loads(line)
        if not isinstance(row, dict) or row.pop("version", None) != 1:
            return None
        entry = ArchiveEntry(**row)
        if (
            type(entry.title_id) not in (str, int)
            or not entry.title_id
            or not isinstance(entry.service, str)
            or type(entry.quality) is not int
            or entry.quality <= 0
            or entry.range not in RANGES
            or entry.codec not in CODECS
        ):
            return None
        return entry
    except (ValueError, TypeError, RecursionError):
        return None


def archive_entries(service: str, title: Any, options: dict[str, Any]) -> list[ArchiveEntry]:
    """Only fully known ordinary movie/episode variants may use completion receipts."""
    from unshackle.core.titles import Episode, Movie

    if not isinstance(title, (Episode, Movie)) or any(options.get(mode) for mode in PARTIAL_MODES):
        return []
    entries = [ArchiveEntry.from_video(service, title.id, video, str(title)) for video in title.tracks.videos]
    if not entries or any(entry is None for entry in entries):
        return []
    return list(dict.fromkeys(entry for entry in entries if entry is not None))


class DownloadArchive:
    def __init__(self, cache: Path, scope: str = "cli") -> None:
        if scope != "cli" and not re.fullmatch(r"api-[0-9a-f]{64}", scope):
            raise ValueError("Invalid download archive scope")
        self.path = cache / ARCHIVE_DIR / f"{scope}.jsonl"
        self.lock = FileLock(str(self.path) + ".lock", timeout=30)
        self._snapshot: tuple[int, int, int] | None = None
        self._records: set[ArchiveEntry] = set()

    def _read(self) -> set[ArchiveEntry]:
        if not self.path.exists():
            return set()
        stat = self.path.stat()
        snapshot = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        if snapshot == self._snapshot:
            return self._records
        with self.path.open("rb") as handle:
            records = {entry for entry in map(parse_receipt, handle) if entry}
        self._snapshot = snapshot
        self._records = records
        return records

    def entries(self) -> list[ArchiveEntry]:
        """Every receipt, oldest first."""
        if not self.path.exists():
            return []
        with self.lock, self.path.open("rb") as handle:
            return [entry for entry in map(parse_receipt, handle) if entry]

    def remove(self, service: str, title_id: str) -> int:
        """Delete every receipt of a title and return how many there were.

        The service matches without regard to case, and the ID as ``archive list`` prints it. A line that is not a
        valid receipt stays as it is.
        """
        from unshackle.core.api.sanitize import strip_controls

        if not self.path.exists():
            return 0
        wanted = (service.casefold(), strip_controls(title_id))
        with self.lock:
            with self.path.open("rb") as handle:
                lines = handle.readlines()
            kept = [
                line
                for line in lines
                if not (entry := parse_receipt(line))
                or (entry.service.casefold(), strip_controls(entry.title_id)) != wanted
            ]
            if len(kept) < len(lines):
                target = self.path.resolve()
                temp = target.with_name(f"{target.name}.tmp")
                with temp.open("wb") as handle:
                    handle.writelines(kept)
                    handle.flush()
                    os.fsync(handle.fileno())
                shutil.copymode(target, temp)
                os.replace(temp, target)
        return len(lines) - len(kept)

    def contains(self, entries: Iterable[ArchiveEntry]) -> bool:
        requested = set(entries)
        if not requested or not self.path.exists():
            return False
        with self.lock:
            return requested <= self._read()

    def record(self, entries: Iterable[ArchiveEntry]) -> None:
        entries = list(entries)
        if not entries:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:
            recorded = self._read()
            pending = [entry for entry in entries if entry not in recorded]
            if not pending:
                return
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write("\n")
                for entry in pending:
                    handle.write(json.dumps({"version": 1, **asdict(entry)}, ensure_ascii=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
                stat = os.fstat(handle.fileno())
            self._records = recorded.union(pending)
            self._snapshot = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
