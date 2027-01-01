from __future__ import annotations

import codecs
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from functools import partial
from itertools import product
from pathlib import Path
from typing import TYPE_CHECKING, Any

from langcodes import Language
from rich.markup import escape
from rich.progress import Progress, SpinnerColumn, TaskID, TextColumn, TimeRemainingColumn
from rich.styled import Styled
from rich.table import Column
from rich.tree import Tree

from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.console import GradientPulseBarColumn, ProgressRow, console
from unshackle.core.constants import AnyTrack, TrackT
from unshackle.core.drm.verify import children, has_second_view, read_top_level_box
from unshackle.core.events import events
from unshackle.core.tracks.attachment import Attachment
from unshackle.core.tracks.audio import Audio
from unshackle.core.tracks.chapters import Chapter, Chapters
from unshackle.core.tracks.subtitle import Subtitle
from unshackle.core.tracks.track import (
    Track,
    has_mp4_only_audio_entry,
    prepare_for_mp4box,
)
from unshackle.core.tracks.video import HDR10_RANGES, HYBRID_BASE_RANGES, Video, same_frame_rate
from unshackle.core.utilities import (
    FPS,
    is_close_match,
    log_event,
    matching_languages,
    original_tag,
    sanitize_filename,
    standard_resolution,
    valid_language,
)
from unshackle.core.utils.collections import as_list, flatten
from unshackle.core.utils.subprocess import run_step

if TYPE_CHECKING:
    from unshackle.core.stream_mux import StreamMux

MP4BOX_PROGRESS = re.compile(r"\((\d{1,3})/100\)")
# GPAC prints this at exit 0 when HOME is not writable, and runs on with a temporary config
MP4BOX_NO_CONFIG_DIR = re.compile(r'Cannot create directory ".*\.gpac"')
MP4BOX_OPEN_FAILED = re.compile(r"error while opening|Error opening file|Invalid IsoMedia File", re.I)


def quality_heights(video: Video) -> set[int]:
    """Every ``-q`` height that selects a track: its height, the height from a 16:9 width, its standard resolution."""
    width_height = int(video.width * 9 / 16) if video.width else None
    return {r for r in (video.height, width_height, standard_resolution(video.width, video.height)) if r}


def at_resolution(video: Video, res: int) -> bool:
    """Whether ``-q res`` selects a track; a padded encode matches by its standard resolution."""
    return video.height == res or res in quality_heights(video)


def video_rank(video: Video) -> tuple[int, bool, float, int]:
    """The quality key of a video, highest first when sorted in reverse: standard resolution, 2D, bitrate, height."""
    return (
        standard_resolution(video.width, video.height) or 0,
        not video.stereo,
        float(video.bitrate or 0.0),
        video.height or 0,
    )


def pick_video(candidates: list[Video], worst: bool) -> Video | None:
    """The best candidate by ``video_rank``, or with ``worst`` the lowest bitrate of the lowest resolution.

    ``worst`` prefers 2D and counts a track with no bitrate or no size as the highest. A full tie goes to the
    earlier track, or with ``worst`` to the later one.
    """
    if worst:
        return min(
            reversed(candidates),
            key=lambda v: (v.stereo, standard_resolution(v.width, v.height) or math.inf, v.bitrate or math.inf),
            default=None,
        )
    return max(candidates, key=video_rank, default=None)


def video_language_groups(videos: list[Video], requests: list[str] | None, exact: bool) -> list[set[str] | None]:
    """The tag sets to pick one video from each: one per request, or one per tag when ``requests`` is None.

    A request that matches several regional tags (en-AU, en-GB) is one set, so it gives one video. With no
    requests, the whole pool is one group, given as None.
    """
    if requests is None:
        return [{tag} for tag in dict.fromkeys(str(v.language) for v in videos)]
    tags = [v.language for v in videos]
    return [matching_languages(request, tags, exact) for request in requests] or [None]


def select_videos(
    pool: list[Video],
    qualities: Sequence[int],
    ranges: Sequence[Video.Range],
    codecs: Sequence[Video.Codec],
    requests: list[str] | None,
    exact: bool,
    worst: bool,
) -> list[Video]:
    """One ``pick_video`` pick for each quality, range, codec and language group of the pool, without repeats.

    An empty quality, range or codec list puts no limit on that field. The groups come from ``video_language_groups``.
    """
    selected: list[Video] = []
    for res, range_, codec, group in product(
        qualities or (None,), ranges or (None,), codecs or (None,), video_language_groups(pool, requests, exact)
    ):
        match = pick_video(
            [
                v
                for v in pool
                if (not res or at_resolution(v, res))
                and (not range_ or v.range == range_)
                and (not codec or v.codec == codec)
                and (group is None or str(v.language) in group)
            ],
            worst,
        )
        if match and match not in selected:
            selected.append(match)
    return selected


def mkvmerge_tracks(path: Path) -> list[dict[str, Any]]:
    """The tracks ``mkvmerge -J`` reports for a file, empty when it reads none."""
    res = subprocess.run(
        [str(binaries.MKVToolNix), "-J", str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    return json.loads(res.stdout or "{}").get("tracks") or []


def file_track_ids(path: Path) -> dict[str, int]:
    """Return the mkvmerge ID of the first track of each type in a file. A TS file can hold its audio first."""
    ids: dict[str, int] = {}
    for track in mkvmerge_tracks(path):
        ids.setdefault(track["type"], track["id"])
    if not ids:
        logging.getLogger("Tracks").debug(
            f"mkvmerge found no tracks in {path.name}, so it is addressed as video 0, audio 1"
        )
    return ids or {"video": 0, "audio": 1}


def remux_vvc(source: Path) -> Path:
    """Remux an H.266 file to a temp Matroska file with FFmpeg, the one input mkvmerge keeps as VVC.

    mkvmerge stores VVC from an MP4 as V_QUICKTIME, and FFmpeg before 8.0 writes another codec ID. Both exit 0
    with video no player decodes, so the codec ID FFmpeg wrote is checked.
    """
    if not binaries.FFMPEG:
        raise OSError('FFmpeg executable "ffmpeg" was not found but is required to mux H.266.')
    output = config.directories.temp / f"vvcmux_{source.stem}_{os.getpid()}_{threading.get_ident()}.mkv"
    cmd: list[str | Path] = [binaries.FFMPEG, "-nostdin", "-y", "-i", source, "-map", "0:v", "-map", "0:a?"]
    cmd += ["-map_metadata", "-1", "-fflags", "+bitexact", "-c", "copy", output]
    run_step(
        cmd,
        status="Remuxing H.266 for mkvmerge...",
        output=output,
        label="ffmpeg H.266 remux",
    )
    codec = next(
        (t.get("properties", {}).get("codec_id") for t in mkvmerge_tracks(output) if t["type"] == "video"), None
    )
    if codec != "V_MPEGI/ISO/VVC":
        output.unlink(missing_ok=True)
        raise RuntimeError(f"FFmpeg wrote H.266 as {codec}, muxing H.266 needs FFmpeg 8.0 or later")
    return output


def mkvmerge_value(text: str) -> str:
    """``text``, with a space before it when it has the form of an option.

    mkvmerge also obeys a general option, such as ``--gui-mode``, where it is the value of another option. The
    next argument then takes its place, so it can become an input file.
    """
    return f" {text}" if re.fullmatch(r"-[a-zA-Z?]|--[a-z][\w-]*", text) else text


MP4_AUDIO_GROUP = 1
MP4_SUBTITLE_GROUP = 3
MP4_UNSUPPORTED_SUBTITLES = (".ass", ".ssa")


def mp4_track_count(moov: bytes | None) -> int:
    """How many tracks ``MP4Box -add`` takes from a file: each ``trak`` of its moov, or 1 for a file with none."""
    return sum(1 for kind, _, _ in children(moov or b"", 8) if kind == b"trak") or 1


class Tracks:
    """
    Video, Audio, Subtitle, Chapter, and Attachment Track Store.
    It provides convenience functions for listing, sorting, and selecting tracks.
    """

    TRACK_ORDER_MAP = {Video: 0, Audio: 1, Subtitle: 2, Chapter: 3, Attachment: 4}

    def __init__(
        self,
        *args: Tracks | Sequence[AnyTrack | Chapter | Chapters | Attachment] | Track | Chapter | Chapters | Attachment,
        manifest_url: str | None = None,
    ) -> None:
        self.videos: list[Video] = []
        self.audio: list[Audio] = []
        self.subtitles: list[Subtitle] = []
        self.chapters = Chapters()
        self.attachments: list[Attachment] = []
        self.manifest_url: str | None = manifest_url

        if args:
            self.add(args)

    def __iter__(self) -> Iterator[AnyTrack]:
        return iter(as_list(self.videos, self.audio, self.subtitles))

    def __len__(self) -> int:
        return len(self.videos) + len(self.audio) + len(self.subtitles)

    def __add__(
        self,
        other: Tracks | Sequence[AnyTrack | Chapter | Chapters | Attachment] | Track | Chapter | Chapters | Attachment,
    ) -> Tracks:
        self.add(other)
        return self

    def __repr__(self) -> str:
        return "{name}({items})".format(
            name=self.__class__.__name__, items=", ".join([f"{k}={repr(v)}" for k, v in self.__dict__.items()])
        )

    def __str__(self) -> str:
        rep: dict[type, list[str]] = {Video: [], Audio: [], Subtitle: [], Chapter: [], Attachment: []}
        tracks = [*list(self), *self.chapters]

        for track in sorted(tracks, key=lambda t: self.TRACK_ORDER_MAP[type(t)]):
            if not rep[type(track)]:
                count = sum(type(x) is type(track) for x in tracks)
                rep[type(track)].append(
                    "{count} {type} Track{plural}{colon}".format(
                        count=count,
                        type=track.__class__.__name__,
                        plural="s" if count != 1 else "",
                        colon=":" if count > 0 else "",
                    )
                )
            rep[type(track)].append(str(track))

        return "\n".join(
            "\n".join([lines[0]] + [f"├─ {x}" for x in lines[1:-1]] + [f"└─ {lines[-1]}"])
            for lines in rep.values()
            if lines
        )

    def tree(self, add_progress: bool = False, music: bool = False) -> tuple[Tree, list[Callable[..., None]]]:
        """The track listing; ``music`` shows the bit depth and sample rate of each audio track."""
        all_tracks = [*list(self), *self.chapters, *self.attachments]

        progress_callables = []

        tree = Tree("", hide_root=True)
        for track_type in self.TRACK_ORDER_MAP:
            tracks = list(x for x in all_tracks if isinstance(x, track_type))
            if tracks:
                num_tracks = len(tracks)
                track_type_plural = track_type.__name__ + ("s" if track_type != Audio and num_tracks != 1 else "")
                tracks_tree = tree.add(f"[repr.number]{num_tracks}[/] {track_type_plural}")
                for track in tracks:
                    text = track.line(resolution=True) if music and isinstance(track, Audio) else str(track)
                    label = escape(text[6:])
                    if add_progress and track_type not in (Chapter, Attachment):
                        progress = Progress(
                            SpinnerColumn(finished_text=""),
                            GradientPulseBarColumn(),
                            "•",
                            TimeRemainingColumn(compact=True, elapsed_when_finished=True),
                            "•",
                            TextColumn(
                                "[progress.data.speed]{task.fields[downloaded]}", table_column=Column(min_width=11)
                            ),
                            console=console,
                            speed_estimate_period=10,
                        )
                        task = progress.add_task("", downloaded="-")
                        state = {"total": 100.0}

                        def update_track_progress(
                            task_id: TaskID = task,
                            _state: dict[str, float] = state,
                            _progress: Progress = progress,
                            **kwargs: Any,
                        ) -> None:
                            """
                            Make sure that terminal status states render as a fully completed bar.

                            Some downloaders can report completed slightly below total
                            before emitting the final "Downloaded" state.
                            """
                            if "total" in kwargs:
                                if kwargs["total"] is None:
                                    # Progress.update() ignores total=None; an un-started task pulses
                                    del kwargs["total"]
                                    _progress.reset(task_id, start=False)
                                else:
                                    _state["total"] = kwargs["total"]
                                    _progress.start_task(task_id)

                            downloaded_state = kwargs.get("downloaded")
                            if downloaded_state in {"Downloaded", "Decrypted", "[yellow]SKIPPED"}:
                                kwargs["completed"] = _state["total"]
                                kwargs["total"] = _state["total"]
                                _progress.start_task(task_id)
                            _progress.update(task_id=task_id, **kwargs)

                        progress_callables.append(update_track_progress)
                        tracks_tree.add(ProgressRow(Styled(label, "text2"), progress))
                    else:
                        tracks_tree.add(label, style="text2")

            # Show Closed Captions right after Subtitles (even if no subtitle tracks exist)
            if track_type is Subtitle:
                seen_cc: set[str] = set()
                unique_cc: list[str] = []
                for video in (x for x in all_tracks if isinstance(x, Video)):
                    for cc in getattr(video, "closed_captions", []):
                        lang = cc.get("language", "und")
                        name = cc.get("name", "")
                        instream_id = cc.get("instream_id", "")
                        key = f"{lang}|{instream_id}"
                        if key in seen_cc:
                            continue
                        seen_cc.add(key)
                        parts = [f"[CC] | {lang}"]
                        if name:
                            parts.append(name)
                        if instream_id:
                            parts.append(instream_id)
                        unique_cc.append(" | ".join(parts))
                if unique_cc:
                    cc_tree = tree.add(
                        f"[repr.number]{len(unique_cc)}[/] Closed Caption{'s' if len(unique_cc) != 1 else ''}"
                    )
                    for cc_str in unique_cc:
                        cc_tree.add(cc_str, style="text2")

        return tree, progress_callables

    def exists(self, by_id: str | None = None, by_url: str | list[str] | None = None) -> bool:
        """Examine whether a track already exists, by various methods."""
        if by_id:
            return any(x.id == by_id for x in self)
        if by_url:
            return any(x.url == by_url for x in self)
        return False

    def add(
        self,
        tracks: Tracks
        | Sequence[Tracks | Sequence[Any] | Track | Chapter | Chapters | Attachment]
        | Track
        | Chapter
        | Chapters
        | Attachment,
        warn_only: bool = False,
    ) -> None:
        """Add a provided track to its appropriate array.

        A track whose ID is already in the collection raises ValueError. With `warn_only`
        set, this method skips such a track and logs how many it skipped.
        """
        if isinstance(tracks, Tracks):
            if tracks.manifest_url and not self.manifest_url:
                self.manifest_url = tracks.manifest_url
            tracks = [*list(tracks), *tracks.chapters, *tracks.attachments]

        duplicates = 0
        for track in flatten(tracks):
            if self.exists(by_id=track.id):
                if not warn_only:
                    raise ValueError(f"Duplicate track ID {track.id}: track IDs must be unique and stable")
                duplicates += 1
                continue

            if isinstance(track, Video):
                self.videos.append(track)
            elif isinstance(track, Audio):
                self.audio.append(track)
            elif isinstance(track, Subtitle):
                self.subtitles.append(track)
            elif isinstance(track, Chapter):
                self.chapters.add(track)
            elif isinstance(track, Attachment):
                self.attachments.append(track)
            else:
                raise ValueError("Track type was not set or is invalid.")

        log = logging.getLogger("Tracks")

        if duplicates:
            log.debug(f" - Found and skipped {duplicates} duplicate tracks...")

    @staticmethod
    def signature(track: AnyTrack) -> tuple:
        """The attributes that listing and selection read. Two tracks with one signature look and select the same."""
        if isinstance(track, Video):
            return (
                Video,
                track.codec,
                track.range,
                track.stereo,
                track.width,
                track.height,
                track.fps,
                track.bitrate,
                track.name,
            )
        if isinstance(track, Audio):
            return (
                Audio,
                str(track.language),
                track.codec,
                track.channels,
                track.joc,
                track.atmos,
                track.descriptive,
                track.bitrate,
                track.bit_depth,
                track.sample_rate,
                track.name,
            )
        return type(track), str(track.language), track.codec, track.forced, track.sdh, track.cc, track.name

    def dedupe(self) -> None:
        """Drop each video, audio or subtitle track whose signature matches an earlier track."""
        seen: set[tuple] = set()
        for kind in ("videos", "audio", "subtitles"):
            kept = []
            for track in getattr(self, kind):
                key = self.signature(track)
                if key not in seen:
                    seen.add(key)
                    kept.append(track)
            setattr(self, kind, kept)

    def dedupe_subtitle_codecs(self, priority: Sequence[Subtitle.Codec]) -> None:
        """
        Drop a subtitle when the same language, flag set and name exists in a codec earlier in priority.
        A subtitle in an unlisted codec is always kept.
        """
        rank = {codec: i for i, codec in reversed(list(enumerate(priority)))}

        def variant(sub: Subtitle) -> tuple:
            signature = self.signature(sub)
            return signature[:2] + signature[3:]  # the signature without its codec

        best: dict[tuple, int] = {}
        for sub in self.subtitles:
            if sub.codec in rank:
                best[variant(sub)] = min(best.get(variant(sub), rank[sub.codec]), rank[sub.codec])
        self.subtitles = [s for s in self.subtitles if s.codec not in rank or rank[s.codec] == best[variant(s)]]

    def sort_videos(self, by_language: Sequence[str | Language] | None = None, exact_match: bool = False) -> None:
        """Sort video tracks by standard resolution, 2D before 3D, then bitrate, and optionally language.

        The standard resolution puts a 3840x1606 and a 3840x1610 crop in one 2160p group, ordered by bitrate.
        A 3D track carries two views, so its higher bitrate would otherwise rank it over the 2D one.
        """
        if not self.videos:
            return
        self.videos.sort(key=video_rank, reverse=True)
        for language in reversed(by_language or []):
            if str(language) in ("all", "best"):
                language = self._original_language(self.videos, exact_match)
            if not language:
                continue
            langs = [x.language for x in self.videos]
            wanted = matching_languages(language, langs, exact_match)
            related = matching_languages(language, langs, exact_match, every_variant=True)
            self.videos.sort(key=lambda x: str(x.language))
            self.videos.sort(key=lambda x: (str(x.language) not in related, str(x.language) not in wanted))

    def sort_audio(
        self,
        by_language: Sequence[str | Language] | None = None,
        codec_priority: Sequence[str] | None = None,
        exact_match: bool = False,
    ) -> None:
        """Sort audio tracks by bitrate, codec priority, Atmos, descriptive, and optionally language."""
        if not self.audio:
            return
        # bitrate (highest first)
        self.audio.sort(key=lambda x: float(x.bitrate or 0.0), reverse=True)
        # codec priority (listed codecs ranked in order; unlisted fall to end with bitrate order preserved)
        if codec_priority:
            rank = {str(c).upper(): i for i, c in enumerate(codec_priority)}
            default_rank = len(rank)
            self.audio.sort(key=lambda x: rank.get(x.codec.name if x.codec else "", default_rank))
        # Atmos tracks first (prioritize over higher bitrate non-Atmos)
        self.audio.sort(key=lambda x: not x.atmos)
        self.audio.sort(key=lambda x: x.descriptive)
        for language in reversed(by_language or []):
            if str(language) in ("all", "best"):
                language = self._original_language(self.audio, exact_match)
            if not language:
                continue
            langs = [x.language for x in self.audio]
            wanted = matching_languages(language, langs, exact_match)
            related = matching_languages(language, langs, exact_match, every_variant=True)
            self.audio.sort(key=lambda x: (str(x.language) not in related, str(x.language) not in wanted))

    def sort_subtitles(
        self,
        by_language: Sequence[str | Language] | None = None,
        type_priority: Sequence[str] | None = None,
        group_by: str | None = None,
        exact_match: bool = False,
    ) -> None:
        """
        Sort subtitle tracks by various track attributes to a common P2P standard.
        You may optionally give a sequence of languages to prioritise to the top.

        Section Order:
          - by_language groups prioritized to top, and ascending alphabetically
          - then rest ascending alphabetically after the prioritized groups
          (Each section ascending alphabetically, but separated)

        Type Order:
          - Forced
          - Normal
          - Hard of Hearing (SDH/CC)
          (Least to most captions expected in the subtitle)

        type_priority overrides the Type Order with an explicit ranking of "forced",
        "normal", and "sdh" (cc counts as sdh). Unlisted types fall to the end.

        group_by sets the major sort order. "type" (default) keeps every forced track together,
        then every normal, then every SDH, each block ascending by language. "language"
        groups by language instead, so Finnish sits next to Finnish SDH, with the Type
        Order applied inside each language.

        exact_match makes a by_language entry sort only its own tag. By default "en" also
        sorts "en-US" and "en-GB".
        """
        if not self.subtitles:
            return

        def by_type() -> None:
            if type_priority:
                rank = {str(t).lower(): i for i, t in enumerate(type_priority)}
                default_rank = len(rank)
                self.subtitles.sort(key=lambda x: rank.get(x.kind, default_rank))
            else:
                self.subtitles.sort(key=lambda x: x.sdh or x.cc)
                self.subtitles.sort(key=lambda x: x.forced, reverse=True)

        def by_lang() -> None:
            self.subtitles.sort(key=lambda x: str(x.language))

        # stable sorts, so the last pass is the major key
        if str(group_by or "type").lower() == "language":
            by_type()
            by_lang()
        else:
            by_lang()
            by_type()
        for language in reversed(by_language or []):
            if str(language) in ("all", "best"):
                language = self._original_language(self.subtitles, exact_match)
            if not language:
                continue
            langs = [x.language for x in self.subtitles]
            wanted = matching_languages(language, langs, exact_match)
            related = matching_languages(language, langs, exact_match, every_variant=True)
            self.subtitles.sort(key=lambda x: (str(x.language) not in related, str(x.language) not in wanted))

    def select_video(self, x: Callable[[Video], bool]) -> None:
        self.videos = list(filter(x, self.videos))

    def select_audio(self, x: Callable[[Audio], bool]) -> None:
        self.audio = list(filter(x, self.audio))

    def select_subtitles(self, x: Callable[[Subtitle], bool]) -> None:
        self.subtitles = list(filter(x, self.subtitles))

    def drop(self, ids: set[str]) -> None:
        """Remove the video, audio and subtitle tracks whose id is in ``ids``."""
        self.select_video(lambda t: str(t.id) not in ids)
        self.select_audio(lambda t: str(t.id) not in ids)
        self.select_subtitles(lambda t: str(t.id) not in ids)

    def filter(self, predicate: Callable[[AnyTrack], bool]) -> Tracks:
        """Return a new Tracks with tracks filtered by predicate, preserving metadata."""
        new_tracks = Tracks(manifest_url=self.manifest_url)
        new_tracks.videos = [t for t in self.videos if predicate(t)]
        new_tracks.audio = [t for t in self.audio if predicate(t)]
        new_tracks.subtitles = [t for t in self.subtitles if predicate(t)]
        new_tracks.chapters = self.chapters
        new_tracks.attachments = list(self.attachments)
        return new_tracks

    @staticmethod
    def merge_video_selections(*groups: list[Video]) -> list[Video]:
        """Concatenate video selections, dropping duplicates (by track id, order-preserving).

        A caller can choose a DV track as both the hybrid ingredient (lowest) and an
        explicit deliverable. Without dedup, unshackle would mux and download the same
        track twice.
        """
        merged: list[Video] = []
        for group in groups:
            for video in group:
                if video not in merged:
                    merged.append(video)
        return merged

    @staticmethod
    def partition_hybrid_videos(
        videos: list[Video], non_hybrid_ranges: list[Video.Range], rpu_only: Sequence[Video] = ()
    ) -> tuple[list[Video], list[Video]]:
        """Split videos into hybrid-ingredient candidates and the standalone-deliverable pool.

        HDR10/HDR10+/VIVID/DV tracks are hybrid ingredients. They only enter the standalone
        pool when the user explicitly requested their range alongside HYBRID, so for
        example `-r HYBRID` muxes only the hybrid while `-r HYBRID,HDR10P` also delivers
        HDR10+. A 3D track is never an ingredient: dovi_tool does not handle a second view.
        A track in ``rpu_only`` never enters the standalone pool, and neither does a composite finished
        hybrid (HDR10+DV): it is only the hybrid, and its range takes another track.
        A VIVID track to build on must be HEVC, PQ and of the frame rate of a DV track, with no HEVC
        HDR10 or HDR10+ track in the title: those always have the PQ base that the hybrid needs. Call it
        before a filter by height, or a VIVID track that another height rules out counts as a base.
        """
        ingredient_ranges = (*HYBRID_BASE_RANGES, Video.Range.DV)
        hybrid_candidates = [v for v in videos if v.range in ingredient_ranges and not v.stereo]
        hevc = (Video.Codec.HEVC, None)
        dv_rates = [v.fps for v in hybrid_candidates if v.range == Video.Range.DV] or [None]
        has_pq_base = any(v.range in HDR10_RANGES and v.codec in hevc for v in hybrid_candidates)

        def usable(v: Video) -> bool:
            if v.range != Video.Range.VIVID or v.finished_hybrid:
                return True
            if has_pq_base or v.hlg_base or v.codec not in hevc:
                return False
            return any(same_frame_rate(v.fps, rate) for rate in dv_rates)

        hybrid_candidates = [v for v in hybrid_candidates if usable(v)]
        non_hybrid = [
            v
            for v in videos
            if v not in rpu_only
            and (v.range not in ingredient_ranges or v.range in non_hybrid_ranges)
            and not (v.finished_hybrid and v.range != Video.Range.DV)
        ]
        return hybrid_candidates, non_hybrid

    @staticmethod
    def flag_hybrid_ingredients(hybrid_selected: list[Video], non_hybrid_selected: list[Video]) -> None:
        """Mark every hybrid ingredient, and the ingredient-only ones that the standalone mux loop skips.

        A track that the caller also selected as an explicit deliverable (same track in both
        selections) stays unflagged, and the standalone mux loop muxes it alongside the hybrid.
        A ``native_hybrid`` track is the hybrid itself, so it stays unflagged too.
        """
        for video in hybrid_selected:
            video.hybrid_ingredient = True
            if video not in non_hybrid_selected and not video.native_hybrid:
                video.hybrid_base_only = True

    @staticmethod
    def take_rpu_from_delivered_dv(hybrid_selected: list[Video], non_hybrid_selected: list[Video]) -> list[Video]:
        """The hybrid selection without the lowest DV track when the run delivers an HEVC 2D DV track for the RPU.

        The smallest delivered one gets ``rpu_source``. The lowest DV track stays when the run also delivers it,
        and a selection with no lowest DV track (natives only, or a generated DV) does not change.
        """
        lowest = [v for v in hybrid_selected if v.range == Video.Range.DV and not v.native_hybrid]
        delivered = [
            v for v in non_hybrid_selected if v.range == Video.Range.DV and v.codec == Video.Codec.HEVC and not v.stereo
        ]
        if not lowest or not delivered or any(v in non_hybrid_selected for v in lowest):
            return hybrid_selected
        smallest = pick_video(delivered, worst=True)
        assert smallest
        smallest.rpu_source = True
        return [v for v in hybrid_selected if v not in lowest]

    def select_hybrid(
        self,
        tracks: list[Video],
        quality: list[int],
        worst: bool = False,
        generate_dv: bool = False,
        rpu_only: Sequence[Video] = (),
        delivers_dv: bool = False,
    ) -> Callable[[Video], bool]:
        """A filter for the hybrid ingredients of each resolution. It sets ``native_hybrid`` on every track.

        A track that already carries DV and a PQ base (DV+HDR10, DV+HDR10P, HDR10+DV, HDR10P+DV, VIVID+DV) is a finished
        hybrid, so its resolution takes that track and no base. One that carries HDR10+ comes first. The other
        resolutions get a base only when a DV track can give it an RPU, or with ``generate_dv``. Each pick follows
        ``pick_video``, and the DV track is the lowest one, the best of that height. One with the frame rate of a base
        comes first, and ``generate_dv`` takes no other one. A track in ``rpu_only`` is never the hybrid of its resolution.
        With ``delivers_dv`` (the run also writes a DV file), an HEVC range-DV finished hybrid is not the hybrid of a
        resolution that has a composite finished hybrid, or whose base of the first range has its frame rate.
        """
        natives = {}
        for res in quality:
            candidates = [v for v in tracks if v.finished_hybrid and v not in rpu_only and at_resolution(v, res)]
            if delivers_dv and candidates:
                bases = [
                    v
                    for v in tracks
                    if v.range in HYBRID_BASE_RANGES and v.codec in (Video.Codec.HEVC, None) and at_resolution(v, res)
                ]
                plain = sorted(
                    (v for v in bases if not v.finished_hybrid), key=lambda v: HYBRID_BASE_RANGES.index(v.range)
                )
                base = pick_video([v for v in plain if v.range == plain[0].range], worst) if plain else None
                composite = any(v.finished_hybrid for v in bases)
                candidates = [
                    v
                    for v in candidates
                    if v.range != Video.Range.DV
                    or v.codec != Video.Codec.HEVC
                    or not (composite or (base and same_frame_rate(v.fps, base.fps)))
                ]
            if candidates:
                with_hdr10plus = [v for v in candidates if v.carries_hdr10plus]
                natives[res] = pick_video(with_hdr10plus or candidates, worst)
        for video in tracks:
            video.native_hybrid = any(video is v for v in natives.values())
        dv_tracks = [v for v in tracks if v.range == Video.Range.DV]
        if natives and not dv_tracks and not generate_dv:
            quality = []  # no DV track to take an RPU from
        else:
            quality = [res for res in quality if res not in natives]

        # Prefer HDR10+ over HDR10 as the base layer (preserves dynamic metadata).
        # Only an HEVC base qualifies, because dovi_tool injects the RPU into an HEVC stream.
        base_tracks = []
        for range_type in HYBRID_BASE_RANGES:
            base_tracks = [
                v
                for v in tracks
                if v.range == range_type
                and v.codec in (Video.Codec.HEVC, None)
                and any(at_resolution(v, res) for res in quality)
            ]
            if base_tracks:
                break

        base_selected = []
        for res in quality:
            chosen = pick_video([v for v in base_tracks if at_resolution(v, res)], worst)
            if chosen:
                base_selected.append(chosen)

        lowest_dv = None
        sources = [v for v in dv_tracks if any(same_frame_rate(v.fps, base.fps) for base in base_selected)]
        if not sources and not (generate_dv and base_selected):
            sources = dv_tracks
        if sources and (base_selected or not natives):
            lowest_height = min(v.height or 0 for v in sources)
            lowest = [v for v in sources if (v.height or 0) == lowest_height]
            lowest_dv = pick_video([v for v in lowest if v.native_hybrid] or lowest, worst=False)

        def select(x: Video) -> bool:
            if x in base_selected or x.native_hybrid:
                return True
            if lowest_dv and x is lowest_dv:
                return True
            return False

        return select

    def by_resolutions(self, resolutions: list[int], per_resolution: int = 0) -> None:
        groups: dict[tuple, list[Video]] = {}
        for video in self.videos:
            groups.setdefault((video.range, video.codec), []).append(video)

        keep: set[int] = set()
        for resolution in resolutions:
            for group in groups.values():
                matches = [x for x in group if x.height == resolution]
                if not matches:
                    matches = [x for x in group if at_resolution(x, resolution)]
                keep.update(id(x) for x in matches[: per_resolution or None])
        self.videos = [x for x in self.videos if id(x) in keep]

    @staticmethod
    def by_language(
        tracks: list[TrackT], languages: list[str], per_language: int = 0, exact_match: bool = False
    ) -> list[TrackT]:
        selected: list[TrackT] = []
        seen_ids: set[str] = set()
        for language in languages:
            wanted = matching_languages(language, [x.language for x in tracks], exact_match)
            matches = [x for x in tracks if str(x.language) in wanted]
            # Overlapping tags can still resolve to the same physical track; dedupe by id so
            # callers never get duplicate tracks.
            for track in matches[: per_language or None]:
                if track.id not in seen_ids:
                    seen_ids.add(track.id)
                    selected.append(track)
        return selected

    @staticmethod
    def _original_language(tracks: Sequence[AnyTrack], exact: bool) -> str:
        """The language "all" and "best" sort first: the original-language track's, through original_tag."""
        language = next((x.language for x in tracks if x.is_original_lang), None)
        return original_tag(language, exact) if language else ""

    @staticmethod
    def first_match_index(tracks: Sequence[AnyTrack], language: str | None) -> int | None:
        """The index of the first track that `language` asks for, matched against every track at once.

        Matching the whole list lets the RFC 4647 string preference pick en-US over en.
        """
        if not language:
            return None
        wanted = matching_languages(language, [t.language for t in tracks])
        return next((idx for idx, t in enumerate(tracks) if str(t.language) in wanted), None)

    @staticmethod
    def default_subtitle_index(
        subtitles: Sequence[Subtitle],
        language: str | None,
        types: Sequence[str],
        audio_language: Language | None = None,
    ) -> int | None:
        """The index of the first subtitle of the first type in `types` that a track has.

        `language` limits the choice to the tracks it asks for. With no `types`, or no track
        of a listed type, the first track in `language` is the answer. With no `language`, a
        forced track counts only in `audio_language`, because it adds to that audio alone.
        """
        if language:
            wanted = matching_languages(language, [t.language for t in subtitles])
            candidates = [(idx, t) for idx, t in enumerate(subtitles) if str(t.language) in wanted]
            fallback = candidates[0][0] if candidates else None
        else:
            candidates = [
                (idx, t)
                for idx, t in enumerate(subtitles)
                if not t.forced or (audio_language and is_close_match(t.language, [audio_language]))
            ]
            fallback = None
        return next((idx for kind in types for idx, t in candidates if t.kind == kind), fallback)

    @property
    def sample_base(self) -> float:
        """The earliest ``sample_start`` of the video and audio tracks, which a sample mux uses as time zero."""
        return min((t.sample_start for t in (*self.videos, *self.audio)), default=0.0)

    def muxable_subtitles(self) -> list[Subtitle]:
        """The subtitles to mux: mkvmerge and MP4Box refuse a file with no text, so one is left out with a warning."""
        kept = []
        for st in self.subtitles:
            if st.path and st.path.exists() and not st.path.read_bytes().removeprefix(codecs.BOM_UTF8).strip():
                logging.getLogger("Tracks").warning(
                    f"Subtitle {st.get_track_name() or st.language} has no text, leaving it out of the mux"
                )
            else:
                kept.append(st)
        return kept

    def _mux_mp4(
        self,
        title: str,
        delete: bool = True,
        progress: partial | None = None,
        subtitles: Sequence[Subtitle] | None = None,
        output_path: Path | None = None,
        default_subtitle: Subtitle | None = None,
        default_audio: Audio | None = None,
    ) -> tuple[Path, int, list[str]]:
        """
        Multiplex the Tracks into an MP4 Container with MP4Box.

        Only used for what Matroska cannot carry: DTS-UHD or MPEG-H audio, and stereoscopic 3D
        (MV-HEVC) video, whose second view mkvmerge drops. MP4 carries far less: it drops the
        forced, hearing-impaired and original flags, holds no attachments at all, and leaves
        out a subtitle it has no format for rather than mangling it. Losing those beats
        shipping audio no player can name or a 3D film as 2D. ``-for-test`` drops the dates and
        the GPAC version tag; ``tkhd`` restores the flags it clears on a non-MP4 input. The audio and the
        subtitles each share one alternate group, in which the mux enables only ``default_audio`` and
        ``default_subtitle``: the MP4 form of the Matroska default flag.

        Returns the same (path, returncode, errors) shape as the Matroska mux.
        """
        mp4box = getattr(binaries, "MP4Box", None)
        if not mp4box:
            raise RuntimeError("MP4Box (GPAC) not found, muxing DTS-UHD or MPEG-H audio or 3D video needs it")

        progress = progress or partial(lambda **kwargs: None)

        stereo = any(v.stereo for v in self.videos)
        cl = [str(mp4box), "-for-test"]
        sample_base = self.sample_base
        names: list[str] = []
        sources: list[Path] = []
        cleaned: list[Path] = []
        track_id = 0

        for track in [*self.videos, *self.audio, *(self.subtitles if subtitles is None else subtitles)]:
            if not track.path or not track.path.exists():
                raise ValueError(f"{track.__class__.__name__} Track must be downloaded before muxing...")
            if isinstance(track, Subtitle) and track.path.suffix.lower() in MP4_UNSUPPORTED_SUBTITLES:
                log_event(
                    "mux_mp4_subtitle_skipped",
                    level="WARNING",
                    message=f"MP4 cannot store {track.path.suffix.lstrip('.').upper()} subtitles, leaving out {track.language}",
                    context={"track_id": track.id, "language": str(track.language), "suffix": track.path.suffix},
                )
                continue
            events.emit(events.Types.TRACK_MULTIPLEX, track=track)

            candidate = config.directories.temp / f"mp4mux_{track.file_id}_{os.getpid()}_{threading.get_ident()}.mp4"
            source = prepare_for_mp4box(track.path, candidate, track.id)
            if source == candidate:
                cleaned.append(candidate)
            # GPAC before 2.4 cuts an -add path at its last "%" (old duration syntax) and has no escape for it
            mp4box_source = source.absolute()
            if "%" in str(mp4box_source):
                alias = config.directories.temp / (
                    f"mp4mux_in{len(sources)}_{os.getpid()}_{threading.get_ident()}{source.suffix}"
                )
                alias.unlink(missing_ok=True)
                try:
                    os.link(source, alias)
                except OSError:
                    shutil.copyfile(source, alias)
                cleaned.append(alias)
                mp4box_source = Path(alias.name)
            sources.append(mp4box_source)

            delay = round((track.sample_start - sample_base) * 1000) if config.sample else 0
            moov = read_top_level_box(source, b"moov")
            if isinstance(track, (Audio, Subtitle)):
                group, default = (
                    (MP4_AUDIO_GROUP, default_audio)
                    if isinstance(track, Audio)
                    else (MP4_SUBTITLE_GROUP, default_subtitle)
                )
                enable = "enable," if track is default else ""
                flags = f"{'' if moov else ':ID=-1'}:group={group}:tkhd={enable}movie,preview"
            else:
                flags = "" if moov else ":tkhd=enable,movie,preview:ID=-1"
            only = f"#{'video' if isinstance(track, Video) else 'audio'}" if track.data.get("own_stream_only") else ""
            cl.extend(
                [
                    "-add",
                    f"{mp4box_source}{only}:lang={track.mux_language}{flags}" + (f":delay={delay}" if delay else ""),
                ]
            )
            name = "" if isinstance(track, Video) else (track.get_track_name() or "")
            if name:
                names.extend(["-name", f"{track_id + 1}={name}"])
            track_id += 1 if only else mp4_track_count(moov)

        if not track_id:
            raise ValueError("No tracks provided, at least one track must be provided.")

        cl.extend(names)

        chapters_path = None
        if self.chapters and not config.sample:
            chapters_path = config.directories.temp / config.filenames.chapters.format(
                title=sanitize_filename(title), random=f"{self.chapters.id}_{os.getpid()}_{threading.get_ident()}"
            )
            self.chapters.dump(chapters_path, fallback_name=config.chapter_fallback_name)
            cl.extend(["-chapqt" if stereo else "-chap", str(chapters_path.absolute())])

        if self.attachments:
            log_event(
                "mux_mp4_attachments_skipped",
                level="WARNING",
                message=f"MP4 cannot store attachments, leaving out {len(self.attachments)} file(s)",
                context={"count": len(self.attachments)},
            )

        if output_path is None:
            first = self.videos[0].path if self.videos else self.audio[0].path if self.audio else None
            if first is None:
                raise ValueError("No tracks provided, at least one track must be provided.")
            output_path = first.with_suffix(".muxed.mp4")
        else:
            output_path = output_path.with_suffix(".mp4")

        output_path = output_path.absolute()
        full_command = [*cl, "-new", str(output_path)]
        own_paths = re.compile("|".join(re.escape(str(p)) for p in (output_path, *sources, *(s.name for s in sources))))

        log_event(
            "mux_start",
            level="INFO",
            message=f"Muxing {len(self.videos)}V/{len(self.audio)}A/{len(self.subtitles)}S -> {output_path.name}",
            context={
                "title": title,
                "output_path": str(output_path),
                "muxer": str(mp4box),
                "command": full_command,
                "container": "mp4",
                "reason": "3D video has no Matroska mapping"
                if stereo
                else "DTS-UHD or MPEG-H audio has no Matroska CodecID",
            },
        )

        try:
            errors = []
            mux_start_time = time.monotonic()
            p = subprocess.Popen(
                full_command,
                cwd=config.directories.temp,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            assert p.stdout is not None
            for line in iter(p.stdout.readline, ""):
                line = line.strip()
                if not line:
                    continue
                percent = MP4BOX_PROGRESS.search(line)
                if percent:
                    progress(total=100, completed=int(percent.group(1)))
                elif MP4BOX_NO_CONFIG_DIR.search(line):
                    continue
                elif "error" in (text := own_paths.sub("", line).lower()) or "not supported" in text:
                    errors.append(line)

            returncode = p.wait()
            if returncode < 2 and any(MP4BOX_OPEN_FAILED.search(line) for line in errors):
                returncode = 2
            if returncode and not output_path.exists():
                returncode = 2
            if config.sample and returncode == 0 and not stereo:
                start, end = (seconds - sample_base for seconds in config.sample)
                cut_path = output_path.with_suffix(".cut.mp4")
                try:
                    run_step(
                        [mp4box, "-for-test", "-splitx", f"{start:.3f}:{end:.3f}", output_path, "-out", cut_path],
                        output=cut_path,
                        label="MP4Box sample cut",
                    )
                    os.replace(cut_path, output_path)
                except RuntimeError as e:
                    returncode = 2
                    errors.append(f"MP4Box could not cut the sample window: {e}")
            if stereo and returncode == 0 and not has_second_view(output_path):
                logging.getLogger("Tracks").warning(f"The 3D mux of {output_path.name} lost its second view")
            mux_duration_ms = round((time.monotonic() - mux_start_time) * 1000, 1)
            output_size = output_path.stat().st_size if output_path.exists() else 0

            log_event(
                "mux_failed" if returncode != 0 else "mux_complete",
                level="ERROR" if returncode != 0 else "INFO",
                message=(
                    f"MP4Box exited with code {returncode}"
                    if returncode != 0
                    else f"Muxed {output_path.name} ({output_size} bytes) in {mux_duration_ms}ms"
                ),
                context={
                    "output_path": str(output_path),
                    "output_size": output_size,
                    "duration_ms": mux_duration_ms,
                    "returncode": returncode,
                    "errors": errors,
                },
            )

            return output_path, returncode, errors
        finally:
            if chapters_path:
                chapters_path.unlink()
            for path in cleaned:
                path.unlink(missing_ok=True)
            if delete:
                for track in self:
                    track.delete()

    def mux(
        self,
        title: str,
        delete: bool = True,
        progress: partial | None = None,
        audio_expected: bool = True,
        title_language: Language | None = None,
        skip_subtitles: bool = False,
        output_path: Path | None = None,
        stream_mux: StreamMux | None = None,
    ) -> tuple[Path, int, list[str]]:
        """
        Multiplex all the Tracks into a Matroska Container file.

        A failed mux does not raise. mkvmerge's exit code and error lines come back alongside the
        output path, and the caller must examine them. An audio track with ``data["audio_variant"]`` gets the
        default flag only when no unmarked track can take it.

        Parameters:
            title: Set the Matroska Container file title. Usually displayed in players
                instead of the filename if set.
            delete: Delete all track files after multiplexing.
            progress: Update a rich progress bar with `completed=...`. This must be the
                progress object's update() func, pre-set with task id by functools.partial.
            audio_expected: Whether the output must have audio. unshackle uses this to
                decide if it adds embedded audio metadata.
            title_language: The title's intended language. Used to select the best video track
                for audio metadata when multiple video tracks exist.
            skip_subtitles: Skip muxing subtitle tracks into the container.
            output_path: Explicit destination for the muxed container. When None (default)
                unshackle derives the path from the first track, so callers muxing several track groups that
                share a video list must pass distinct paths to avoid clobbering each other.
            stream_mux: The mux made while the tracks downloaded, which gets the mkvmerge command; mkvmerge runs
                only when it refuses it.
        """
        if self.videos and not self.audio and audio_expected:
            video_track = None
            if title_language:
                video_track = next((v for v in self.videos if v.language == title_language), None)
                if not video_track:
                    video_track = next((v for v in self.videos if v.is_original_lang), None)

            video_track = video_track or self.videos[0]
            if video_track.language.is_valid():
                lang_code = str(video_track.language)
                for video in self.videos:
                    if video.data.get("audio_language"):
                        continue
                    video.needs_repack = True
                    video.data["audio_language"] = lang_code

        default_language = config.muxing.get("default_language") or {}
        # mux() runs after every track is downloaded, so a typo here must not discard the title
        preferred_video_lang = valid_language(default_language.get("video"))
        preferred_audio_lang = valid_language(default_language.get("audio"))
        preferred_subtitle_lang = valid_language(default_language.get("subtitle"))

        preferred_video_idx = self.first_match_index(self.videos, preferred_video_lang)
        ranked = sorted(self.audio, key=lambda at: bool(at.data.get("audio_variant")))
        preferred_audio_idx = self.first_match_index(ranked, preferred_audio_lang)
        if preferred_audio_idx is not None:
            default_audio: Audio | None = ranked[preferred_audio_idx]
        else:
            default_audio = next((at for at in ranked if at.is_original_lang), ranked[0] if ranked else None)
        default_audio_lang = default_audio.language if default_audio else None

        subtitle_types = []
        for value in as_list(config.muxing.get("default_subtitle_type") or []):
            kind = "sdh" if str(value).lower() == "cc" else str(value).lower()
            if kind in ("forced", "normal", "sdh"):
                subtitle_types.append(kind)
            else:
                logging.getLogger("Tracks").warning("%r is not a subtitle type, ignoring it", value)

        def default_flags(subtitles: Sequence[Subtitle]) -> list[bool]:
            idx = self.default_subtitle_index(subtitles, preferred_subtitle_lang, subtitle_types, default_audio_lang)
            return [
                i == idx
                if idx is not None
                else bool(st.forced and default_audio_lang and is_close_match(st.language, [default_audio_lang]))
                for i, st in enumerate(subtitles)
            ]

        subtitles = [] if skip_subtitles else self.muxable_subtitles()
        if any(v.stereo for v in self.videos) or any(
            at.path and at.path.exists() and has_mp4_only_audio_entry(at.path) for at in self.audio
        ):
            mp4_subtitles = [
                st for st in subtitles if not (st.path and st.path.suffix.lower() in MP4_UNSUPPORTED_SUBTITLES)
            ]
            return self._mux_mp4(
                title=title,
                delete=delete,
                progress=progress,
                subtitles=subtitles,
                output_path=output_path,
                default_audio=default_audio,
                default_subtitle=next(
                    (st for st, default in zip(mp4_subtitles, default_flags(mp4_subtitles), strict=True) if default),
                    None,
                ),
            )

        if not binaries.MKVToolNix:
            raise RuntimeError("MKVToolNix (mkvmerge) is required for muxing but was not found")

        cl = [
            str(binaries.MKVToolNix),
            "--no-date",  # remove dates from the output for security
        ]

        sample_base = self.sample_base

        def sample_sync(start: float) -> list[str]:
            shift = round((start - sample_base) * 1000)
            return ["--sync", f"-1:{shift}"] if config.sample and shift else []

        if config.sample:
            start, end = (seconds - sample_base for seconds in config.sample)
            cl.extend(["--split", f"parts:{start:.3f}s-{end:.3f}s"])

        if config.muxing.get("set_title", True):
            cl.extend(["--title", mkvmerge_value(title)])

        cleaned: list[Path] = []
        for i, vt in enumerate(self.videos):
            if not vt.path or not vt.path.exists():
                raise ValueError("Video Track must be downloaded before muxing...")
            events.emit(events.Types.TRACK_MULTIPLEX, track=vt)

            if preferred_video_idx is not None:
                is_default = i == preferred_video_idx
            elif title_language:
                is_default = vt.language == title_language
                if not any(v.language == title_language for v in self.videos):
                    is_default = vt.is_original_lang or i == 0
            else:
                is_default = i == 0

            source = vt.path
            if vt.codec == Video.Codec.VVC and source.suffix.lower() != ".mkv":
                source = remux_vvc(source)
                cleaned.append(source)

            ids = file_track_ids(source)
            v = ids.get("video", 0)
            video_args = [
                "--language",
                f"{v}:{vt.mux_language}",
                "--default-track",
                f"{v}:{is_default}",
                "--original-flag",
                f"{v}:{vt.is_original_lang}",
                "--compression",
                f"{v}:none",
                *sample_sync(vt.sample_start),
            ]

            # Add FPS fix if needed (typically for hybrid mode to prevent sync issues)
            if hasattr(vt, "needs_duration_fix") and vt.needs_duration_fix and vt.fps:
                video_args.extend(
                    [
                        "--default-duration",
                        f"{v}:{FPS.exact(vt.fps)}p",
                        "--fix-bitstream-timing-information",
                        f"{v}:1",
                    ]
                )

            if vt.codec == Video.Codec.VP9:
                video_args.extend(vt.vp9_colour_args(v))
            elif hasattr(vt, "range") and vt.range == Video.Range.HLG:
                video_args.extend(
                    [
                        "--color-transfer-characteristics",
                        f"{v}:18",  # ARIB STD-B67 (HLG)
                    ]
                )

            a = ids.get("audio")
            if vt.data.get("own_stream_only"):
                video_args.append("--no-audio")
            elif vt.data.get("audio_language") and a is not None:
                video_args.extend(
                    [
                        "--language",
                        f"{a}:{vt.data['audio_language']}",
                        "--track-name",
                        f"{a}:{vt.embedded_audio_name()}",
                        "--original-flag",
                        f"{a}:{vt.is_original_lang}",
                    ]
                )

            cl.extend(video_args + ["(", str(source), ")"])

        for at in self.audio:
            if not at.path or not at.path.exists():
                raise ValueError("Audio Track must be downloaded before muxing...")
            events.emit(events.Types.TRACK_MULTIPLEX, track=at)
            if preferred_audio_idx is not None:
                audio_default = at is default_audio
            else:
                audio_default = at.is_original_lang and (at is default_audio or not at.data.get("audio_variant"))
            own_only = bool(at.data.get("own_stream_only"))
            a = file_track_ids(at.path).get("audio", 0) if own_only else 0
            cl.extend(
                [
                    "--track-name",
                    f"{a}:{at.get_track_name() or ''}",
                    "--language",
                    f"{a}:{at.mux_language}",
                    "--default-track",
                    f"{a}:{audio_default}",
                    "--visual-impaired-flag",
                    f"{a}:{at.descriptive}",
                    "--original-flag",
                    f"{a}:{at.is_original_lang}",
                    "--compression",
                    f"{a}:none",
                    *sample_sync(at.sample_start),
                    *(["--no-video"] if own_only else []),
                    "(",
                    str(at.path),
                    ")",
                ]
            )

        if subtitles:
            subtitle_defaults = default_flags(subtitles)
            for i, st in enumerate(subtitles):
                if not st.path or not st.path.exists():
                    raise ValueError("Text Track must be downloaded before muxing...")
                events.emit(events.Types.TRACK_MULTIPLEX, track=st)
                cl.extend(
                    [
                        "--track-name",
                        f"0:{st.get_track_name() or ''}",
                        "--language",
                        f"0:{st.mux_language}",
                        "--sub-charset",
                        "0:UTF-8",
                        "--forced-track",
                        f"0:{st.forced}",
                        "--default-track",
                        f"0:{subtitle_defaults[i]}",
                        "--hearing-impaired-flag",
                        f"0:{st.kind == 'sdh'}",
                        "--original-flag",
                        f"0:{st.is_original_lang}",
                        "--compression",
                        "0:none",
                        *sample_sync(st.sample_start),
                        "(",
                        str(st.path),
                        ")",
                    ]
                )

        if self.chapters:
            chapters_path = config.directories.temp / config.filenames.chapters.format(
                title=sanitize_filename(title), random=f"{self.chapters.id}_{os.getpid()}_{threading.get_ident()}"
            )
            self.chapters.dump(chapters_path, fallback_name=config.chapter_fallback_name)
            if config.sample and sample_base:
                cl.extend(["--chapter-sync", str(round(-sample_base * 1000))])
            cl.extend(["--chapter-charset", "UTF-8", "--chapters", str(chapters_path)])
        else:
            chapters_path = None

        for attachment in self.attachments:
            if not attachment.path or not attachment.path.exists():
                raise ValueError("Attachment File was not found...")
            cl.extend(
                [
                    "--attachment-description",
                    mkvmerge_value(attachment.description or ""),
                    "--attachment-mime-type",
                    mkvmerge_value(attachment.mime_type),
                    "--attachment-name",
                    mkvmerge_value(attachment.name),
                    "--attach-file",
                    str(attachment.path.resolve()),
                ]
            )

        if output_path is None:
            output_path = (
                self.videos[0].path.with_suffix(".muxed.mkv")
                if self.videos and self.videos[0].path
                else self.audio[0].path.with_suffix(".muxed.mka")
                if self.audio and self.audio[0].path
                else self.subtitles[0].path.with_suffix(".muxed.mks")
                if self.subtitles and self.subtitles[0].path
                else chapters_path.with_suffix(".muxed.mkv")
                if self.chapters and chapters_path
                else None
            )
        if not output_path:
            raise ValueError("No tracks provided, at least one track must be provided.")

        full_command = [*cl, "--output", str(output_path), "--gui-mode"]

        log_event(
            "mux_start",
            level="INFO",
            message=(f"Muxing {len(self.videos)}V/{len(self.audio)}A/{len(self.subtitles)}S -> {output_path.name}"),
            context={
                "title": title,
                "output_path": str(output_path),
                "muxer": str(binaries.MKVToolNix),
                "command": full_command,
                "video_count": len(self.videos),
                "audio_count": len(self.audio),
                "subtitle_count": len(self.subtitles),
                "attachment_count": len(self.attachments),
                "has_chapters": bool(self.chapters),
                "video_tracks": [
                    {"id": v.id, "codec": getattr(v, "codec", None), "language": str(v.language)} for v in self.videos
                ],
                "audio_tracks": [
                    {"id": a.id, "codec": getattr(a, "codec", None), "language": str(a.language)} for a in self.audio
                ],
                "subtitle_tracks": [
                    {"id": s.id, "codec": getattr(s, "codec", None), "language": str(s.language)}
                    for s in self.subtitles
                ],
            },
        )

        try:
            # mkvmerge reads each argument that starts with "@" as an options file, also the value of an option
            if any(arg.startswith("@") for arg in full_command[1:]):
                options_path = config.directories.temp / f"mkvmerge_{os.getpid()}_{threading.get_ident()}.json"
                cleaned.append(options_path)
                options_path.write_text(json.dumps(full_command[1:]), encoding="utf-8")
                full_command = [full_command[0], f"@{options_path}"]
            errors = []
            warnings = []
            mux_start_time = time.monotonic()
            if stream_mux and stream_mux.finish(full_command, output_path, progress):
                returncode = 0
            else:
                p = subprocess.Popen(
                    full_command, text=True, encoding="utf-8", errors="replace", stdout=subprocess.PIPE
                )
                assert p.stdout is not None
                for line in iter(p.stdout.readline, ""):
                    if line.startswith("#GUI#error") or line.startswith("#GUI#warning"):
                        errors.append(line)
                        if line.startswith("#GUI#warning"):
                            warnings.append(line.strip())
                    if progress and line.startswith("#GUI#progress"):
                        progress(total=100, completed=int(line.strip()[14:-1]))

                returncode = p.wait()
            mux_duration_ms = round((time.monotonic() - mux_start_time) * 1000, 1)
            output_size = output_path.stat().st_size if output_path and output_path.exists() else 0

            if returncode != 0 or errors:
                log_event(
                    "mux_failed",
                    level="ERROR",
                    message=f"mkvmerge exited with code {returncode}",
                    context={
                        "returncode": returncode,
                        "output_path": str(output_path),
                        "errors": errors,
                        "warnings": warnings,
                        "duration_ms": mux_duration_ms,
                    },
                )
            else:
                log_event(
                    "mux_complete",
                    level="INFO",
                    message=(
                        f"Muxed {output_path.name} ({output_size} bytes) in {mux_duration_ms}ms"
                        + (f" with {len(warnings)} warning(s)" if warnings else "")
                    ),
                    context={
                        "output_path": str(output_path),
                        "output_exists": output_path.exists() if output_path else False,
                        "output_size": output_size,
                        "duration_ms": mux_duration_ms,
                        "returncode": returncode,
                        "warnings": warnings,
                    },
                )

            return output_path, returncode, errors
        finally:
            if chapters_path:
                chapters_path.unlink()
            for path in cleaned:
                path.unlink(missing_ok=True)
            if delete:
                for track in self:
                    track.delete()
                for attachment in self.attachments:
                    attachment.delete()


__all__ = ("Tracks",)
