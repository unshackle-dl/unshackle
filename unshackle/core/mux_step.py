"""The mux step of a Movie or Episode: one muxed file per video group and audio codec, with hybrid DV."""

from __future__ import annotations

import logging
import shutil
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from concurrent import futures
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from copy import deepcopy
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click
from pymediainfo import MediaInfo
from rich.padding import Padding
from rich.progress import Progress, SpinnerColumn, TaskID, TextColumn, TimeRemainingColumn

from unshackle.core.config import config
from unshackle.core.console import GradientPulseBarColumn, SyncLive, console
from unshackle.core.drm.verify import drop_hvcc_arrays
from unshackle.core.placement import Placement
from unshackle.core.run_plan import RunStopped
from unshackle.core.temp import low_free_space
from unshackle.core.titles import Movie
from unshackle.core.titles.episode import Episode
from unshackle.core.tracks import Audio, Tracks, Video
from unshackle.core.tracks.dv_fixup import apply_dv_fixup
from unshackle.core.tracks.hybrid import Hybrid
from unshackle.core.tracks.selection import select_hybrid_bases
from unshackle.core.utilities import standard_resolution
from unshackle.core.utils.subprocess import tool_reason

if TYPE_CHECKING:
    from unshackle.core.api.job_channel import ProgressSink
    from unshackle.core.stream_mux import StreamMux

MuxOutput = tuple[Path, Path]


def merge_settings(split_audio: bool | None, merge_video: bool | None) -> tuple[bool, bool]:
    """Whether a title muxes all its audio into one file and its same-variant videos into one file."""
    merge_audio = (not split_audio) if split_audio is not None else config.muxing.get("merge_audio", True)
    return merge_audio, merge_video if merge_video is not None else config.muxing.get("merge_video", False)


def group_videos_by_variant(videos: list[Video], *, merge: bool) -> list[list[Video]]:
    """Group video tracks for muxing.

    When ``merge`` is True, this function groups tracks that share ``(height, range, codec)``
    into one file, so only language varies within a group. Different resolutions, ranges and
    codecs stay in separate groups (separate files). When False, each track is its own group
    (one file per track, the default behaviour). Group order follows first-seen track order.
    """
    if not merge:
        return [[video] for video in videos]
    groups: dict[tuple[Any, ...], list[Video]] = {}
    for video in videos:
        groups.setdefault((video.height, video.range, video.codec), []).append(video)
    return list(groups.values())


def hybrid_plan(videos: Sequence[Video], generate_dv: bool) -> tuple[list[Video], Video | None]:
    """The hybrid bases and the 2D DV track to pair with them: the ``rpu_source`` one, else the lowest.

    With no DV track, a base qualifies only with ``--generate-dv``. A resolution with a
    finished hybrid (``native_hybrid``) gets no base: that track is its hybrid.
    """
    dv_tracks = [v for v in videos if v.range == Video.Range.DV and not v.stereo]
    native_heights = {v.height for v in videos if v.native_hybrid}
    base_pool = [v for v in videos if v.height not in native_heights and (dv_tracks or generate_dv)]
    matching_dv = min(dv_tracks, key=lambda v: (not v.rpu_source, v.height or 0)) if dv_tracks else None
    return select_hybrid_bases(base_pool), matching_dv


def hybrid_source_tracks(
    base: Video, dv: Video | None, base_container: Path | None = None, dv_container: Path | None = None
) -> list[Video]:
    """Copies of the base and DV tracks for the hybrid step, each on its container file when the DV fixup kept one.

    The hybrid step reads the duration and seeks, and the raw stream from the DV fixup
    permits neither. With no DV track, the hybrid step makes Dolby Vision for the base.
    """
    tracks = [deepcopy(track) for track in (base, dv) if track]
    for track, container in zip(tracks, (base_container, dv_container), strict=False):
        track.path = container or track.path
    return tracks


class FileReaders:
    """The steps that still read each temp video file; a file goes when its last reader succeeds.

    A failed reader keeps the file. The cleanup at the end of the title deletes what stays, also a file
    that Windows did not let go because another program had it open.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.left: Counter[Path] = Counter()
        self.kept: set[Path] = set()

    def add(self, paths: Iterable[Path | None]) -> None:
        with self.lock:
            self.left.update(path for path in paths if path)

    def release_once(self, paths: Iterable[Path | None]) -> Callable[[bool], None]:
        """A release of paths that does nothing after its first call."""
        held = [list(paths)]

        def release(ok: bool) -> None:
            if held:
                self.done(held.pop(), ok)

        return release

    def done(self, paths: Iterable[Path | None], ok: bool) -> None:
        unread = []
        with self.lock:
            for path in filter(None, paths):
                self.left[path] -= 1
                if not ok:
                    self.kept.add(path)
                elif self.left[path] == 0 and path not in self.kept:
                    unread.append(path)
        for path in unread:
            with suppress(OSError):
                path.unlink(missing_ok=True)


def hybrid_step_error(
    tracks: list[Video], source: str, output_name: str, sources_read: Callable[[], None] | None = None
) -> str | None:
    """Run the hybrid step for one resolution; the error that failed it, or None.

    A failure here is this resolution's alone: the title goes on with its other resolutions.
    """
    try:
        Hybrid(tracks, source, output_name=output_name, sources_read=sources_read)
    except (ValueError, KeyError, OSError, RuntimeError) as e:
        return (str(e) or type(e).__name__) + low_free_space(e)
    return None


def missing_hybrid_error(bases: Sequence[Video], made: int) -> str | None:
    """Why the title has no hybrid file, or None when at least one was made."""
    if made:
        return None
    if not bases:
        return "No HEVC HDR10, HDR10+ or VIVID track to make a hybrid from"
    return f"Every hybrid failed ({', '.join(f'{v.height or 0}p' for v in bases)}), so the title has no hybrid file"


def mux_title(
    title: Movie | Episode,
    placement: Placement,
    *,
    log: logging.Logger,
    service_tag: str,
    split_audio: bool | None,
    merge_video: bool | None,
    audio_expected: bool,
    skip_subtitles: bool,
    quality: Sequence[Any],
    range_: Sequence[Video.Range],
    vcodec: Sequence[Any],
    generate_dv: bool,
    progress_sink: ProgressSink | None,
    write_sidecars: Callable[[str, Path], list[Path]] | None,
    stream_mux: StreamMux | None = None,
) -> tuple[list[MuxOutput], dict[Path, list[Path]]]:
    """Mux the tracks of a title, then delete them; the muxed files and the sidecar files of each.

    Each output is a muxed file and the final path that the caller moves it to. Its sidecar files are
    already in the folder of that path and have its name. The first output can take the file of ``stream_mux``,
    made while the tracks downloaded.
    A failed mux, or one that wrote no file, stops the run with RunStopped, whose reason names the muxer, its exit,
    its error and the free space of a nearly full temp volume, read before the temp files go. A failing exit of one file
    is the reason before the missing file of another.
    A video that a hybrid takes as a raw H.265 stream, after a join with its parameter sets in band, first loses the
    parameter sets of its hvcC: the extraction puts those before the in-band ones at each IRAP.
    """
    for video in title.tracks.videos:
        if video.in_band_join and video.path and video.hybrid_ingredient:
            drop_hvcc_arrays(video.path)
    outputs: list[MuxOutput] = []
    sidecars: dict[Path, list[Path]] = {}
    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        SpinnerColumn(finished_text=""),
        GradientPulseBarColumn(),
        "•",
        TimeRemainingColumn(compact=True, elapsed_when_finished=True),
        "•",
        TextColumn("{task.fields[downloaded]}"),
        console=console,
    )

    merge_audio, merge_video = merge_settings(split_audio, merge_video)

    multiplex_tasks: list[tuple[TaskID, Tracks, Audio.Codec | None]] = []
    mux_futures: list[futures.Future[tuple[Path, int, list[str]]]] = []
    # Track hybrid-processing outputs explicitly so we can always clean them up,
    # even if muxing fails early (e.g. SystemExit) before the normal delete loop.
    hybrid_temp_paths: list[Path] = []
    hybrid_source_ids: set[str] = set()
    container_paths: dict[str, Path] = {}
    readers = FileReaders()

    def clone_tracks_for_audio(base_tracks: Tracks, audio_tracks: list[Audio]) -> Tracks:
        task_tracks = Tracks()
        task_tracks.videos = list(base_tracks.videos)
        task_tracks.audio = audio_tracks
        task_tracks.subtitles = list(base_tracks.subtitles)
        task_tracks.chapters = base_tracks.chapters
        task_tracks.attachments = list(base_tracks.attachments)
        return task_tracks

    def unique_mux_output(task_tracks: Tracks, index: int) -> Path | None:
        src: Path | None = None
        ext = ".muxed.mkv"
        if task_tracks.videos:
            src = task_tracks.videos[0].path
        elif task_tracks.audio:
            src, ext = task_tracks.audio[0].path, ".muxed.mka"
        elif task_tracks.subtitles:
            src, ext = task_tracks.subtitles[0].path, ".muxed.mks"
        if src is None:
            return None
        base = src.with_suffix(ext)
        return base.with_name(f"{base.stem}.{index}{base.suffix}")

    def mux_one(
        mux_index: int, task_id: TaskID, task_tracks: Tracks, reads: list[Path | None]
    ) -> tuple[Path, int, list[str]]:
        ok = False
        try:
            progress.start_task(task_id)
            muxed_path, return_code, errors = task_tracks.mux(
                str(title),
                progress=partial(progress.update, task_id=task_id),
                delete=False,
                audio_expected=audio_expected,
                title_language=title.language,
                skip_subtitles=skip_subtitles,
                output_path=unique_mux_output(task_tracks, mux_index),
                stream_mux=stream_mux if mux_index == 1 else None,
            )
            ok = 0 <= return_code < 2 and muxed_path.exists()
            return muxed_path, return_code, errors
        finally:
            readers.done(reads, ok)

    def submit(pool: ThreadPoolExecutor, task_id: TaskID, task_tracks: Tracks, audio_codec: Audio.Codec | None) -> None:
        reads = [v.path for v in task_tracks.videos]
        multiplex_tasks.append((task_id, task_tracks, audio_codec))
        mux_futures.append(pool.submit(mux_one, len(multiplex_tasks), task_id, task_tracks, reads))

    def enqueue_mux_tasks(task_description: str, base_tracks: Tracks, hybrid: bool = False) -> None:
        pool = hybrid_mux_pool if hybrid else mux_pool
        if merge_audio or not base_tracks.audio:
            readers.add(v.path for v in base_tracks.videos)
            task_id = progress.add_task(f"{task_description}...", total=None, start=False, downloaded="")
            submit(pool, task_id, base_tracks, None)
            return

        audio_by_codec: dict[Audio.Codec | None, list[Audio]] = {}
        for audio_track in base_tracks.audio:
            audio_by_codec.setdefault(audio_track.codec, []).append(audio_track)

        readers.add([v.path for v in base_tracks.videos] * len(audio_by_codec))
        for audio_codec, codec_audio_tracks in audio_by_codec.items():
            description = task_description
            if audio_codec:
                description = f"{task_description} {audio_codec.name}"

            task_id = progress.add_task(f"{description}...", total=None, start=False, downloaded="")
            submit(pool, task_id, clone_tracks_for_audio(base_tracks, codec_audio_tracks), audio_codec)

    def mux_video_group(video_tracks: list[Video | None]) -> None:
        for video_track in video_tracks:
            if video_track and video_track.dv_compatible_bitstream:
                container = apply_dv_fixup(video_track, keep_source=video_track.id in hybrid_source_ids)
                if container:
                    container_paths[video_track.id] = container
                    hybrid_temp_paths.append(container)

        task_description = "Multiplexing"
        # All tracks in a merged group share height/range/codec, so describe from the first.
        head = next((v for v in video_tracks if v), None)
        if head:
            if len(quality) > 1:
                task_description += f" {standard_resolution(head.width, head.height)}p"
            if len(range_) > 1:
                task_description += f" {head.range.name}"
            if len(vcodec) > 1:
                assert head.codec is not None
                task_description += f" {head.codec.name}"

        task_tracks = Tracks(title.tracks) + title.tracks.chapters + title.tracks.attachments
        if head:
            task_tracks.videos = [v for v in video_tracks if v]

        enqueue_mux_tasks(task_description, task_tracks)

    def group_file_size(video_tracks: Sequence[Video | None]) -> int:
        return sum(v.path.stat().st_size for v in video_tracks if v and v.path and v.path.exists())

    if progress_sink:
        progress_sink({"phase": "muxing", "progress": 96.0, "active_tracks": []})

    try:
        with SyncLive(Padding(progress, (0, 5, 1, 5)), console=console, refresh_per_second=20):
            mux_concurrency = max(1, int(config.muxing.get("concurrency", 4)))

            with (
                ThreadPoolExecutor(mux_concurrency) as mux_pool,
                ThreadPoolExecutor(mux_concurrency) as extra_mux_pool,
            ):
                hybrid_mux_pool = mux_pool if mux_concurrency == 1 else extra_mux_pool

                if any(r == Video.Range.HYBRID for r in range_) and title.tracks.videos:
                    original_videos = list(title.tracks.videos)

                    standalone_videos = [v for v in original_videos if not v.hybrid_base_only]
                    standalone_groups: list[list[Video | None]] = [
                        list(g) for g in group_videos_by_variant(standalone_videos, merge=merge_video)
                    ]
                    hybrid_bases, matching_dv = hybrid_plan(
                        [v for v in original_videos if v.hybrid_ingredient or v.rpu_source], generate_dv
                    )
                    base_label = hybrid_bases[0].range.name if hybrid_bases else "HDR10"
                    log.info(f"Processing Hybrid {base_label}+DV tracks...")
                    hybrid_source_ids.update(v.id for v in (*hybrid_bases, matching_dv) if v)
                    for hdr10_track in hybrid_bases:
                        readers.add([hdr10_track.path, matching_dv.path if matching_dv else None])
                    hybrids_made = 0
                    for video in (v for v in original_videos if v.native_hybrid):
                        log.info(f"The {video.height}p {video.range_label} track is already the hybrid")
                        hybrids_made += 1

                    for group in sorted(standalone_groups, key=group_file_size, reverse=True):
                        mux_video_group(group)

                    for hdr10_track in hybrid_bases:
                        resolution = hdr10_track.height or 0
                        resolution_tracks = hybrid_source_tracks(
                            hdr10_track,
                            matching_dv,
                            container_paths.get(hdr10_track.id),
                            container_paths.get(matching_dv.id) if matching_dv else None,
                        )

                        hybrid_filename = f"HDR10-DV-{resolution}p.hevc"
                        raw_output = config.directories.temp / hybrid_filename
                        mp4_output = raw_output.with_suffix(".mp4")
                        hybrid_temp_paths += [raw_output, mp4_output]

                        release = readers.release_once(v.path for v in resolution_tracks)
                        step_error = hybrid_step_error(
                            resolution_tracks, service_tag, hybrid_filename, partial(release, True)
                        )
                        release(not step_error)
                        if step_error:
                            # the other files of the title are already queued for muxing
                            log.error(f"Hybrid {resolution}p failed, skipping it: {step_error}")
                            continue
                        hybrids_made += 1

                        task_description = f"Multiplexing Hybrid {hdr10_track.range.name}+DV {resolution}p"
                        task_tracks = Tracks(title.tracks) + title.tracks.chapters + title.tracks.attachments

                        hybrid_track = deepcopy(hdr10_track)
                        hybrid_track.id = f"hybrid_{hdr10_track.id}_{resolution}"
                        hybrid_track.path = mp4_output if mp4_output.is_file() else raw_output
                        hybrid_track.range = Video.Range.DV
                        # raw H.265 has no timestamps; the MP4 keeps those of the base
                        hybrid_track.needs_duration_fix = hybrid_track.path == raw_output
                        title.tracks.add(hybrid_track)
                        task_tracks.videos = [hybrid_track]

                        enqueue_mux_tasks(task_description, task_tracks, hybrid=True)

                    no_hybrid = missing_hybrid_error(hybrid_bases, hybrids_made)
                    if no_hybrid:
                        raise click.ClickException(no_hybrid)

                    console.print()
                else:
                    groups: list[list[Video | None]] = [
                        list(g) for g in group_videos_by_variant(title.tracks.videos, merge=merge_video)
                    ] or [[None]]
                    for group in sorted(groups, key=group_file_size, reverse=True):
                        mux_video_group(group)

            mux_results = [f.result() for f in mux_futures]
            failure: str | None = None
            for muxed_path, return_code, errors in sorted(mux_results, key=lambda result: result[1] in (0, 1)):
                bad_exit = return_code not in (0, 1)
                failed = bad_exit or not muxed_path.exists()
                error_lines = [e for e in errors if not e.startswith("#GUI#warning")]
                if failed and not failure:
                    tool = "MP4Box" if muxed_path.suffix == ".mp4" else "mkvmerge"
                    exit_text = f"signal {-return_code}" if return_code < 0 else f"exit {return_code}"
                    reason = tool_reason("\n".join(e.removeprefix("#GUI#error") for e in error_lines))
                    if not reason and not bad_exit:
                        reason = "wrote no file"
                    failure = f"{tool} failed ({exit_text}){f': {reason}' if reason else ''}"
                elif not failed and (return_code == 1 or errors):
                    log.warning(
                        f"{'MP4Box' if muxed_path.suffix == '.mp4' else 'mkvmerge'} had at least one warning or error, continuing anyway..."
                    )
                for line in errors:
                    if failed and line in error_lines:
                        log.debug(line)
                    elif line.startswith("#GUI#error"):
                        log.error(line)
                    else:
                        log.warning(line)
            if failure:
                stopped = RunStopped(failure)
                stopped.reason += low_free_space(stopped)
                raise stopped

            for (_, _, audio_codec), (muxed_path, _, _) in zip(multiplex_tasks, mux_results, strict=True):
                final_path = placement.output_file(muxed_path, MediaInfo.parse(muxed_path), audio_codec)
                outputs.append((muxed_path, final_path))

            if write_sidecars:
                with console.status("Saving subtitle sidecar files..."):
                    first_path, first_final = outputs[0]
                    created = write_sidecars(first_final.stem, first_final.parent)
                    if created:
                        sidecars[first_path] = list(created)
                        log.info(f"Saved {len(created)} sidecar subtitle files")

                    sources = {path: path for path in created}
                    for muxed_path, final_path in outputs[1:]:
                        copies = []
                        for source in created:
                            tail = source.name[len(first_final.stem) :]
                            target = final_path.with_name(f"{final_path.stem}{tail}")
                            n = 2
                            while sources.setdefault(target, source) != source:
                                target = final_path.with_name(f"{final_path.stem}.{n}{tail}")
                                n += 1
                            if target != source:
                                shutil.copy2(source, target)
                            copies.append(target)
                        if copies:
                            sidecars[muxed_path] = copies
                            log.info(f"Saved {len(copies)} sidecar subtitle files")

            for track in title.tracks:
                track.delete()

            for attachment in title.tracks.attachments:
                attachment.delete()
    finally:
        if stream_mux:
            stream_mux.cancel("the mux did not take it")
        # Hybrid() writes a temp file per resolution, so delete each one here.
        for temp_path in hybrid_temp_paths:
            try:
                temp_path.unlink(missing_ok=True)
            except PermissionError:
                log.warning(f"Failed to delete temp file (in use?): {temp_path}")
        for leftover in (
            "HDR10-DV.hevc",
            "HDR10.hevc",
            "RPU.bin",
            "RPU_UNT.bin",
            "RPU_L5.bin",
            "RPU_L6.bin",
            "L5.json",
            "HDR10Plus.json",
        ):
            leftover_path = config.directories.temp / leftover
            try:
                leftover_path.unlink(missing_ok=True)
            except PermissionError:
                log.warning(f"Failed to delete temp file (in use?): {leftover_path}")

    return outputs, sidecars
