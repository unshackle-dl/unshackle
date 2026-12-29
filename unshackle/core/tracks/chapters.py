from __future__ import annotations

import math
import os
import re
import threading
from abc import ABC
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from zlib import crc32

from sortedcontainers import SortedKeyList

from unshackle.core.tracks.chapter import Chapter
from unshackle.core.utils.webvtt import timestamp_ms

OGM_SIMPLE_LINE_1_FORMAT = re.compile(r"^CHAPTER(?P<number>\d+)=(?P<timestamp>\d{2,}:\d{2}:\d{2}\.\d{3})$")
OGM_SIMPLE_LINE_2_FORMAT = re.compile(r"^CHAPTER(?P<number>\d+)NAME=(?P<name>.*)$")
FFMETADATA_SPECIAL = re.compile(r"[=;#\\\r\n]")


class Chapters(SortedKeyList, ABC):
    def __init__(self, iterable: Iterable[Chapter] | None = None) -> None:
        super().__init__(key=lambda x: x.timestamp or 0)
        for chapter in iterable or []:
            self.add(chapter)

    def __repr__(self) -> str:
        return "{name}({items})".format(
            name=self.__class__.__name__, items=", ".join([f"{k}={repr(v)}" for k, v in self.__dict__.items()])
        )

    def __str__(self) -> str:
        return "\n".join(
            [
                " | ".join(filter(bool, ["CHP", f"[{i:02}]", chapter.timestamp, chapter.name]))
                for i, chapter in enumerate(self, start=1)
            ]
        )

    @classmethod
    def loads(cls, data: str) -> Chapters:
        """Load chapter data from a string."""
        lines = [line.strip() for line in data.strip().splitlines(keepends=False)]

        if len(lines) % 2 != 0:
            raise ValueError("The number of chapter lines must be even.")

        chapters = []

        for line_1, line_2 in zip(lines[::2], lines[1::2], strict=False):
            line_1_match = OGM_SIMPLE_LINE_1_FORMAT.match(line_1)
            if not line_1_match:
                raise SyntaxError(f"An unexpected syntax error occurred on: {line_1}")
            line_2_match = OGM_SIMPLE_LINE_2_FORMAT.match(line_2)
            if not line_2_match:
                raise SyntaxError(f"An unexpected syntax error occurred on: {line_2}")

            line_1_number, timestamp = line_1_match.groups()
            line_2_number, name = line_2_match.groups()

            if line_1_number != line_2_number:
                raise SyntaxError(
                    f"The chapter numbers {line_1_number} and {line_2_number} do not match on:\n{line_1}\n{line_2}"
                )

            if not timestamp:
                raise SyntaxError(f"The timestamp is missing on: {line_1}")

            chapters.append(Chapter(timestamp, name))

        return cls(chapters)

    @classmethod
    def load(cls, path: Path | str) -> Chapters:
        """Load chapter data from a file."""
        if isinstance(path, str):
            path = Path(path)
        return cls.loads(path.read_text(encoding="utf8"))

    def dumps(self, fallback_name: str = "") -> str:
        """
        Return chapter data in OGM-based Simple Chapter format.
        https://mkvtoolnix.download/doc/mkvmerge.html#mkvmerge.chapters.simple

        Parameters:
            fallback_name: Name used for Chapters without a Name set.

        The fallback name can use the following variables in f-string style:

        - {i}: The Chapter number starting at 1.
               E.g., `"Chapter {i}"`: "Chapter 1", "Intro", "Chapter 3".
        - {j}: A number starting at 1 that increments any time a Chapter has no name.
               E.g., `"Chapter {j}"`: "Chapter 1", "Intro", "Chapter 2".

        unshackle formats these with f-strings, so format directives work.
        For example, `"Chapter {i:02}"` will result in `"Chapter 01"`.
        """
        return "\n".join(
            f"CHAPTER{i:02}={chapter.timestamp}\nCHAPTER{i:02}NAME={name}"
            for i, (chapter, name) in enumerate(zip(self, self.names(fallback_name), strict=True), start=1)
        )

    def names(self, fallback_name: str = "") -> list[str]:
        """The name of each chapter, with `fallback_name` filled in for an unnamed one as `dumps` describes."""
        names = []
        j = 0
        for i, chapter in enumerate(self, start=1):
            j += not chapter.name
            names.append(chapter.name or fallback_name.format(i=i, j=j))
        return names

    def window(self, offset: float, length: float, fallback_name: str = "") -> Chapters:
        """The named chapters of the `length` seconds from `offset`, on a timeline that starts at `offset`.

        The chapter that holds `offset` starts at 0. Names come from the whole list, so a fallback
        number stays the same in a cut.
        """
        offset_ms = round(offset * 1000)
        starts = [timestamp_ms(chapter.timestamp) - offset_ms for chapter in self]
        ends = [*starts[1:], math.inf]
        return Chapters(
            Chapter(max(start, 0), name)
            for start, end, name in zip(starts, ends, self.names(fallback_name), strict=True)
            if start < length * 1000 and end > 0
        )

    def ffmetadata(self, length: float) -> str:
        """Return the chapters as an FFmpeg metadata file. The last chapter ends at `length` seconds."""
        starts = [timestamp_ms(chapter.timestamp) for chapter in self]
        ends = [*starts[1:], max(round(length * 1000), starts[-1])] if starts else []
        lines = [";FFMETADATA1"]
        for chapter, start, end in zip(self, starts, ends, strict=True):
            name = FFMETADATA_SPECIAL.sub(r"\\\g<0>", chapter.name or "")
            lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={start}", f"END={end}", f"title={name}"]
        return "\n".join(lines) + "\n"

    def dump(self, path: Path | str, *args: Any, **kwargs: Any) -> int:
        """
        Write chapter data in OGM-based Simple Chapter format to a file.

        Parameters:
            path: The file path to write the Chapter data to, overwriting
                any existing data.

        See `Chapters.dumps` for more parameter documentation.
        """
        if isinstance(path, str):
            path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)

        ogm_text = self.dumps(*args, **kwargs)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        written = tmp.write_text(ogm_text, encoding="utf8")
        os.replace(tmp, path)
        return written

    def add(self, value: Chapter) -> None:
        if not isinstance(value, Chapter):
            raise TypeError(f"Can only add {Chapter} objects, not {type(value)}")

        if any(chapter.timestamp == value.timestamp for chapter in self):
            raise ValueError(f"A Chapter with the Timestamp {value.timestamp} already exists")

        super().add(value)

        if not any(chapter.timestamp == "00:00:00.000" for chapter in self):
            self.add(Chapter(0))

    @property
    def id(self) -> str:
        """Compute an ID from the Chapter data."""
        checksum = crc32("\n".join([chapter.id for chapter in self]).encode("utf8"))
        return hex(checksum)


__all__ = ("Chapters", "Chapter")
