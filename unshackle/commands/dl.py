from __future__ import annotations

import contextlib
import functools
import logging
import os
import random
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from functools import partial
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Lock, current_thread
from typing import TYPE_CHECKING, Any, Concatenate, ParamSpec, TypedDict

import click
from click.core import ParameterSource
from langcodes import Language
from pymediainfo import MediaInfo
from rich import filesize
from rich.console import Group
from rich.markup import escape
from rich.padding import Padding
from rich.rule import Rule
from rich.spinner import Spinner
from rich.table import Table

from unshackle.core import binaries, login, plugins, process_exit
from unshackle.core.cdm.choice import (
    cdm_entry_names_device,
    choose_cdm,
    drm_system,
    quality_key,
    reported_client,
    service_clients,
)
from unshackle.core.cdm.detect import cdm_label, cdm_system, cdm_type_stub, is_remote_cdm
from unshackle.core.cdm.loader import default_device, device_system
from unshackle.core.config import (
    check_filename_replacements,
    config,
    resolve_cdm_name,
    resolve_decryption,
)
from unshackle.core.console import SyncLive, console, listing_panel, print_listing, title_rule
from unshackle.core.constants import (
    DEFAULT_SAMPLE,
    DOWNLOAD_ALL_DRM,
    DOWNLOAD_CANCELLED,
    DOWNLOAD_LICENCE_ONLY,
    AnyTrack,
    DownloadCancelled,
    RunCancel,
    context_settings,
)
from unshackle.core.dl_options import DL_OPTION_ALIASES, NO_CONFIG_DEFAULT
from unshackle.core.downloaders import (
    default_max_workers,
    format_speed,
    helper,
    parse_speed_limit,
    retries_exhausted,
    set_speed_limit,
    set_worker_ceiling,
)
from unshackle.core.drm import drm_type_name, held_key, own_cipher, verify
from unshackle.core.drm.discovery import fairplay_only
from unshackle.core.drm.key_resolution import ContentKeyResolver, no_cdm_source
from unshackle.core.drm.verify import has_encrypted_sample_entry
from unshackle.core.early_subtitles import EarlySubtitles
from unshackle.core.events import events
from unshackle.core.export_name import season_episodes, working_path
from unshackle.core.export_writer import ExportWriter
from unshackle.core.launch import LaunchKeys, launch, load_service_config
from unshackle.core.music.renderer import MusicRenderer
from unshackle.core.mux_step import mux_title
from unshackle.core.placement import SAMPLE_DIR, Placement, sample_name, sidecar_language
from unshackle.core.providers.tvdb import SEASON_TYPES
from unshackle.core.proxies.resolve import (
    is_loopback,
    load_proxy_providers,
    require_alone_local_proxy,
    resolve_proxy,
    resolve_proxy_value,
)
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.run_plan import PlanError, RunOutcome, RunStopped, bitrate_range, check_options
from unshackle.core.service import check_plugin_drm, grow_session_pool
from unshackle.core.services import ROUTING_PARAMS, Services, ensure_loaded, help_run
from unshackle.core.stream_mux import StreamMux, streamable
from unshackle.core.temp import low_free_space, temp_root, with_task_temp
from unshackle.core.title_metadata import Enrichment, TitleMetadata, apply_enrich
from unshackle.core.title_source import KeyArrival, TitleSource, carried_keyformats
from unshackle.core.titles import Movie, Movies, Music, Series, Song, Title_T
from unshackle.core.titles.episode import Episode
from unshackle.core.titles.music import LYRICS_SUFFIXES
from unshackle.core.titles.title import WantedKeys
from unshackle.core.tracks import Audio, Subtitle, Tracks, Video
from unshackle.core.tracks.attachment import Attachment
from unshackle.core.tracks.dv_fixup import settle_dv_box
from unshackle.core.tracks.selection import Kept, Skip, TrackSelection, generated_dv_ranges
from unshackle.core.tracks.subtitle_convert import (
    PYCAPTION_WRITERS,
    SUBSTATION,
    batch_convert,
    build_ass_style,
    stop_if_cancelled,
)
from unshackle.core.tracks.track import Track, assert_fragments_decrypted, fix_data_reference_indexes
from unshackle.core.utilities import (
    FONT_SUFFIXES,
    claim_path,
    find_case_insensitive,
    find_font_with_fallbacks,
    get_debug_logger,
    get_system_fonts,
    index_fonts,
    inherited_exclusions,
    init_debug_logger,
    log_event,
    matching_languages,
    partition_exclusions,
    pick_faces,
    resolve_sort_langs,
    strip_style_words,
    subset_covering_fonts,
    suggest_font_packages,
    time_elapsed_since,
)
from unshackle.core.utils import tags
from unshackle.core.utils.bitrate import apply_real_bitrates, manifest_seconds, playlist_size
from unshackle.core.utils.click_types import (
    AUDIO_CODEC_LIST,
    LANGUAGE_RANGE,
    QUALITY_LIST,
    SAMPLE_RANGE,
    SEASON_RANGE,
    SLOW_DELAY_RANGE,
    SUBTITLE_CODEC,
    VIDEO_CODEC_LIST,
    ContextData,
    MultipleChoice,
)
from unshackle.core.utils.collections import ci_get, merge_dict
from unshackle.core.utils.hdr10plus import probed_tracks
from unshackle.core.utils.post_scripts import NO_POST_SCRIPTS, build_context, dispatch, season_context
from unshackle.core.utils.redact import mask_content_keys, mask_proxy
from unshackle.core.utils.selector import select_multiple
from unshackle.core.utils.subprocess import ffprobe
from unshackle.core.vaults import Vaults, load_run_vaults

if TYPE_CHECKING:
    import pysubs2

    from unshackle.core.api.job_channel import ProgressSink
    from unshackle.core.title_source import ServerKeySource


P = ParamSpec("P")


class SkippedTitle(TypedDict):
    """A title skipped because a requested track or language is missing. Accumulated as ``dl.skipped_titles``."""

    title: str
    reason: str


class SkippedSubtitle(TypedDict):
    """A subtitle skipped under ``--skip-subtitle-errors``. Accumulated as ``dl.skipped_subtitles``,
    one entry per track. ``id`` and ``title`` identify which subtitle of which title was unavailable."""

    id: str
    language: str
    title: str


def normalize_dl_config(dl_config: dict[str, Any]) -> dict[str, Any]:
    """Map aliased config keys (e.g. ``range``) to their Click parameter names (``range_``), without
    ``plugin_drm`` (``NO_CONFIG_DEFAULT``)."""
    return {DL_OPTION_ALIASES.get(key, key): value for key, value in dl_config.items() if key != NO_CONFIG_DEFAULT}


def convert_scc(subtitle: Subtitle, sub_format: Subtitle.Codec | str | None) -> Subtitle.Codec:
    """
    Convert an SCC subtitle to sub_format when pycaption can write it, else to SRT, and return the new codec.
    Only pycaption reads SCC, and nothing later in the pipeline (styling, SDH strip, mux) can.
    """
    target = Subtitle.Codec.SubRip
    if isinstance(sub_format, Subtitle.Codec) and sub_format in PYCAPTION_WRITERS:
        target = sub_format
    subtitle.convert(target)
    if subtitle.path and not subtitle.path.read_text("utf8").strip():
        logging.getLogger("Subtitle").warning(f"SCC subtitle {subtitle.language} has no CC1 captions")
    return target


def add_stripped_copies(tracks: Tracks, subtitles: Iterable[Subtitle]) -> list[Subtitle]:
    """
    Add a plain copy of each SDH or CC subtitle whose language variant has no plain track, and return the copies.

    The caller strips each copy. An SDH track goes before a CC track, so it gives the copy.
    """
    copies: list[Subtitle] = []
    plain_langs = [x.language for x in tracks.subtitles if x.kind == "normal"]
    for subtitle in sorted(subtitles, key=lambda x: x.cc):
        if subtitle.kind != "sdh" or matching_languages(subtitle.language, plain_langs, exact=True):
            continue
        plain_langs.append(subtitle.language)
        plain = deepcopy(subtitle)
        plain.id += "_stripped"
        plain.sdh = plain.cc = False
        plain.data["stripped_copy"] = True
        if subtitle.path:
            plain.path = subtitle.path.with_stem(f"{subtitle.path.stem}_stripped")
            shutil.copy2(subtitle.path, plain.path)
        tracks.add(plain)
        copies.append(plain)
    return copies


def strip_or_drop(tracks: Tracks, subtitles: Iterable[Subtitle], log: logging.Logger) -> None:
    """Strip SDH from each subtitle still in ``tracks``; one that fails is left out with a warning.

    A failed track is left out because its text would go out unstripped.
    """
    for subtitle in [s for s in subtitles if s in tracks.subtitles]:
        try:
            stop_if_cancelled()
            subtitle.strip_hearing_impaired()
        except (ImportError, DownloadCancelled):
            raise
        except Exception as e:  # noqa: BLE001
            tracks.subtitles.remove(subtitle)
            if subtitle.path:
                subtitle.path.unlink(missing_ok=True)
            log.warning(
                f"Could not strip SDH from {subtitle.id}, leaving it out: {next(iter(str(e).splitlines()), repr(e))}"
            )


def replace_sdh_tracks(tracks: Tracks, subtitles: Iterable[Subtitle]) -> list[Subtitle]:
    """
    Drop each SDH or CC subtitle whose language variant has a plain track, make the rest plain, and return those.

    A plain track covers only its own variant, as -sl selects them: a plain en-GB does not cover en-US SDH.
    The caller strips each one returned.
    """
    cleaned: list[Subtitle] = []
    plain_langs = [x.language for x in tracks.subtitles if x.kind == "normal"]
    for subtitle in [x for x in subtitles if x.kind == "sdh"]:
        if matching_languages(subtitle.language, plain_langs, exact=True):
            tracks.subtitles.remove(subtitle)
        else:
            plain_langs.append(subtitle.language)
            subtitle.data["sdh_source"] = {"sdh": subtitle.sdh, "cc": subtitle.cc}
            subtitle.sdh = subtitle.cc = False
            cleaned.append(subtitle)
    return cleaned


def prepare_strip(tracks: Tracks, subtitles: Iterable[Subtitle], strip_sdh: bool | str) -> list[Subtitle]:
    """The subtitles to strip under the strip_sdh value: the replaced tracks, the stripped copies, or none."""
    if strip_sdh == "replace":
        return replace_sdh_tracks(tracks, subtitles)
    return add_stripped_copies(tracks, subtitles) if strip_sdh else []


def target_format(subtitle: Subtitle, sub_format: Subtitle.Codec | str | None) -> Subtitle.Codec | None:
    """The codec to convert a subtitle to, or None. MKV has no TTML, so with no format TTML goes to WebVTT."""
    if isinstance(sub_format, Subtitle.Codec):
        return sub_format if subtitle.codec != sub_format else None
    ttml = sub_format is None and subtitle.codec == Subtitle.Codec.TimedTextMarkupLang
    return Subtitle.Codec.WebVTT if ttml else None


def convert_to_format(
    subtitle: Subtitle, sub_format: Subtitle.Codec | str | None, after: Future | None = None
) -> list[tuple[str, str]]:
    """Convert a subtitle to sub_format and return the source and target codec name of each conversion it took.

    With no format to convert to, only SCC and TTML convert. ``after`` is a conversion that has to end first.
    """
    if after:
        after.result()
    done: list[tuple[str, str]] = []
    if subtitle.codec == Subtitle.Codec.SCC:
        done.append(("SCC", convert_scc(subtitle, sub_format).name))
    if target := target_format(subtitle, sub_format):
        src = getattr(subtitle.codec, "name", str(subtitle.codec))
        subtitle.convert(target, forced=isinstance(sub_format, Subtitle.Codec))
        done.append((src, target.name))
    return done


def convert_subtitles(
    subtitles: Sequence[Subtitle], sub_format: Subtitle.Codec | str | None, *, beside_download: bool = False
) -> Counter[tuple[str, str]]:
    """Convert the subtitles in parallel and count the conversions, in track order.

    Subtitles whose files differ only in the suffix can write the same output, so they convert one after the other.
    More subtitles of one format than threads go through one SubtitleEdit process first. ``beside_download`` does so from
    two subtitles on: that takes a quarter of the CPU time, which the video download needs, and up to 1 s longer.
    A failure is raised once no conversion runs any more, because the caller then deletes the temp folder.
    """
    jobs: list[Future[list[tuple[str, str]]]] = []
    last: dict[Path | None, Future] = {}
    batches: defaultdict[tuple[Subtitle.Codec, Subtitle.Codec], list[Subtitle]] = defaultdict(list)
    for subtitle in subtitles:
        if subtitle.codec and (target := target_format(subtitle, sub_format)):
            batches[subtitle.codec, target].append(subtitle)
    threads = min(8, os.cpu_count() or 1)
    fewest = 2 if beside_download else threads + 1
    with ThreadPoolExecutor(threads, thread_name_prefix=current_thread().name) as pool:
        try:
            list(pool.map(lambda key: batch_convert(batches[key], key[0], key[1], fewest), batches))
            for subtitle in subtitles:
                name = subtitle.path.with_suffix("") if subtitle.path else None
                last[name] = pool.submit(convert_to_format, subtitle, sub_format, last.get(name))
                jobs.append(last[name])
            return Counter(conversion for job in jobs for conversion in job.result())
        except BaseException:
            pool.shutdown(cancel_futures=True)
            raise


def prepare_subtitles(
    tracks: Tracks,
    *,
    sub_format: Subtitle.Codec | str | None,
    sample: tuple[int, int] | None,
    to_strip: list[Subtitle],
    ass_style: pysubs2.SSAStyle | None,
    originals: dict[str, Path] | None,
    log: logging.Logger,
) -> list[Path]:
    """Make the downloaded subtitles ready to mux and return their files.

    A copy of each one goes to ``originals`` first when a sidecar keeps the original format. Then the subtitles get
    their look, the conversion to sub_format, the sample cut and the SDH strip.
    """
    if originals is not None:
        config.directories.temp.mkdir(parents=True, exist_ok=True)
        for subtitle in tracks.subtitles:
            if subtitle.path and subtitle.path.exists() and subtitle.id not in originals:
                original_path = config.directories.temp / f"sidecar_original_{subtitle.file_id}{subtitle.path.suffix}"
                shutil.copy2(subtitle.path, original_path)
                originals[subtitle.id] = original_path

    set_subtitle_look(tracks.subtitles, ass_style, tracks.videos)
    downloading = any(not track.path for track in (*tracks.videos, *tracks.audio))
    sub_conversions = convert_subtitles(tracks.subtitles, sub_format, beside_download=downloading)
    if sample:
        for subtitle in tracks.subtitles:
            if subtitle.path and subtitle.path.exists():
                stop_if_cancelled()
                subtitle.trim(*sample)
    strip_or_drop(tracks, to_strip, log)
    for (src, dst), count in sub_conversions.items():
        log_event(
            "subtitle_convert",
            level="INFO",
            message=f"Converted {src}->{dst} x{count}",
            context={"from": src, "to": dst, "count": count},
        )
    return [subtitle.path for subtitle in tracks.subtitles if subtitle.path]


def subtitle_look(
    sub_format: Subtitle.Codec | str | None,
    sub_font: str | None,
    style_fields: Any,
    *,
    typed_font: bool = True,
    typed_format: bool = True,
) -> tuple[Subtitle.Codec | str | None, pysubs2.SSAStyle | None]:
    """The subtitle format and ASS style for --sub-font and the subtitle.ass_style config.

    A style makes ASS the format when none is set. Another format leaves the style unused. A typed --sub-font
    overrides a format from config, refuses a typed one, and a font from config is ignored like the config style.
    """
    if typed_font and sub_font and sub_format is not None and sub_format not in SUBSTATION:
        if typed_format:
            raise ValueError(f"--sub-font needs ASS subtitles, not {getattr(sub_format, 'name', sub_format)}")
        sub_format = None
    if not (style_fields or sub_font) or sub_format not in (None, *SUBSTATION):
        return sub_format, None
    if not isinstance(style_fields, (dict, type(None))):
        raise ValueError("subtitle.ass_style must be a mapping of style fields")
    style = build_ass_style({**(style_fields or {}), **({"fontname": sub_font} if sub_font else {})})
    return sub_format or Subtitle.Codec.SubStationAlphav4, style


def set_subtitle_look(subtitles: Iterable[Subtitle], style: pysubs2.SSAStyle | None, videos: Iterable[Video]) -> None:
    """Give each subtitle that is not already SSA/ASS the style, and every subtitle the size of the first video."""
    size = next(((v.width, v.height) for v in videos if v.width and v.height), None)
    for subtitle in subtitles:
        subtitle.ass_style = None if subtitle.codec in SUBSTATION else style
        subtitle.ass_video_size = size


def title_wanted(candidate: Any, wanted: Collection[str]) -> bool:
    """Whether ``-w`` selects this title. A title type without selection keys is always kept.

    The download loop and the post-script counter both read this, so the counter cannot
    fall out of step with the titles the loop skips.
    """
    if not wanted or not isinstance(candidate, (Episode, Song)):
        return True
    return bool(candidate.matches_wanted(wanted))


def latest_episode_keys(titles: Any, latest_episode: bool, latest_episodes: int | None) -> list[tuple[int, int]]:
    """The (season, number) of each episode ``--latest-episode(s)`` keeps, oldest first.

    Counts distinct episodes, not Series entries, so a split episode takes one slot and all its parts download.
    """
    count = latest_episodes or (1 if latest_episode else 0)
    if not count or not isinstance(titles, Series):
        return []
    # a Series keeps itself sorted, so the newest episodes are last
    return list(dict.fromkeys((ep.season, ep.number) for ep in titles))[-count:]


def load_tracks(
    service: TitleSource,
    title: Title_T,
    *,
    enrichment: Enrichment | None = None,
    workers: int | None = None,
    on_probe: Callable[[], None] | None = None,
) -> None:
    """Load the tracks and chapters of a title, then apply the --enrich name, year and language again."""
    title.tracks.add(probed_tracks(service, title, workers=workers, on_probe=on_probe), warn_only=True)
    title.tracks.chapters = service.get_chapters(title)
    if enrichment:
        apply_enrich(title, *enrichment)


def server_url(server_name: str | None) -> str:
    """The configured URL of a remote server, or an empty string when the config cannot be read."""
    from unshackle.core.remote_service import resolve_server

    try:
        return resolve_server(server_name)[0]
    except Exception:
        return ""


def post_script_group(candidate: Any) -> Any:
    """Group a title by the folder its outputs share, for post-scripts in season mode."""
    if isinstance(candidate, Episode):
        return ("episode", candidate.title, candidate.season)
    if isinstance(candidate, Song):
        artist = getattr(candidate, "album_artist", None) or getattr(candidate, "artist", "")
        return ("album", artist, getattr(candidate, "album", ""))
    return ("title", id(candidate))


def with_title_failure(fn: Callable[Concatenate[dl, P], RunOutcome]) -> Callable[Concatenate[dl, P], RunOutcome]:
    """Give an error that leaves ``fn`` to ``dl.title_failure``, then raise it unchanged.

    ``fn`` sets ``title_failure`` from the end of the downloads of a title until its files are in their final place.
    """

    @functools.wraps(fn)
    def wrapper(self: dl, /, *args: P.args, **kwargs: P.kwargs) -> RunOutcome:
        self.title_failure = None
        try:
            return fn(self, *args, **kwargs)
        except (Exception, RunStopped) as e:
            if self.title_failure:
                self.title_failure(e)
            raise

    return wrapper


def remux_music_tracks(title: Any, log: logging.Logger, sample: tuple[int, int] | None = None) -> None:
    """Remux each audio track of a Song into the container of its codec, cut to ``sample`` when given.

    A Song never reaches the muxer, so each downloaded audio track is itself a delivered
    file. A failure warns, keeps that downloaded track, and moves on to the next one: the
    user still gets the audio, in a container a player cuts short.
    """
    if not isinstance(title, Song):
        return
    for track in title.tracks.audio:
        window = (max(sample[0] - track.sample_start, 0), sample[1] - sample[0]) if sample else (0.0, None)
        try:
            track.to_music_container(*window, chapters=title.tracks.chapters)
        except Exception as e:  # noqa: BLE001
            log.warning(f"Could not remux audio track {track.id} for music: {e}")


def save_lyrics(song: Song, audio: Path, log: logging.Logger) -> Path | None:
    """Save the timed lyrics of a song beside its audio file and return their path, or None when nothing is saved.

    A remote server can set any suffix after the Song is made, so a suffix that is not a lyrics format warns here.
    """
    suffix = song.lyrics_suffix
    if not song.synced_lyrics or not suffix:
        return None
    if str(suffix).lower() not in LYRICS_SUFFIXES:
        log.warning(f"Not saving the lyrics of {song.name!r}: {suffix!r} is not a lyrics suffix")
        return None
    path = audio.with_suffix(suffix)
    path.write_text(f"{song.synced_lyrics}\n", encoding="utf-8", errors="replace")
    log.info(f"Saved lyrics to {path.name}")
    return path


def mux_skipped(no_mux: bool, title: Any) -> bool:
    """A Song has no mux step, so --no-mux never applies to it."""
    return no_mux and not isinstance(title, Song)


def take_unmuxable_audio(tracks: Tracks) -> list[Audio]:
    """Remove and return the Audio Vivid tracks, which no muxer carries, to be saved beside the output."""
    kept = [a for a in tracks.audio if a.codec == Audio.Codec.AV3A]
    tracks.audio = [a for a in tracks.audio if a.codec != Audio.Codec.AV3A]
    return kept


def cdm_summary(cdm: Any) -> dict[str, Any]:
    """The loaded CDM's DRM system, whether it is remote, its device and any security level, for the load log.

    A plugin CDM gives its ``device_name``, else the plugin label.
    """
    system = cdm_system(cdm)
    drm_type = cdm_label(cdm)
    remote = is_remote_cdm(cdm)
    if remote:
        device = getattr(cdm, "label", None) or cdm.device_name
    elif plugins.get(system):
        device = getattr(cdm, "device_name", None) or drm_type
    elif system == "playready":
        device = cdm.certificate_chain.get_name() if cdm.certificate_chain else "Unknown"
    else:
        device = str(cdm.system_id)
    summary = {"drm_type": drm_type, "remote": remote, "device": device}
    if hasattr(cdm, "security_level"):
        summary["security_level"] = cdm.security_level
    return summary


def apply_service_dl_overrides(ctx: click.Context, service_dl_config: dict[str, Any], log: logging.Logger) -> None:
    """Apply ``services.<TAG>.dl`` config onto ``ctx.params``. Explicit CLI/env values win.
    The config replaces defaults and global ``dl:`` default_map values.
    It skips ``ROUTING_PARAMS``: ``Services.resolve_command`` sets them before the service loads, and an API job
    takes them from its request."""
    params_by_name = {param.name: param for param in ctx.command.params if param.name}
    flags = flag_ids(ctx)
    for name, value in normalize_dl_config(service_dl_config).items():
        if name in ROUTING_PARAMS:
            continue
        param = params_by_name.get(name)
        if param is None:
            if name not in flags:
                log.warning(f"Ignoring unknown dl option '{name}' in service config")
            continue
        if name not in ctx.params:
            log.debug(f"Skipping service dl override '{name}': not present in this context")
            continue
        if value is None:
            continue
        source = ctx.get_parameter_source(name)
        if source not in (ParameterSource.DEFAULT, ParameterSource.DEFAULT_MAP):
            continue
        try:
            ctx.params[name] = param.type_cast_value(ctx, value)
            log.debug(f"Applied service dl override '{name}': {ctx.params[name]}")
        except Exception as e:
            log.warning(f"Failed to apply service dl override '{name}'={value!r}: {e}")


SUBTITLE_DOWNLOADS = 4
"""The subtitles of a title that download at the same time, beside the ``--downloads`` video and audio tracks.

A segmented subtitle opens as many connections as a video, so more subtitles take CPU and connections from the video.
"""


def download_tracks_in_passes(
    tracks: Iterable[AnyTrack],
    max_concurrent: int,
    run_one: Callable[[AnyTrack, int], None],
    *,
    skip_subtitle_errors: bool,
    on_subtitle_skipped: Callable[[Subtitle], None],
) -> None:
    """Download a title's tracks so a skippable subtitle failure cannot corrupt the rest.

    ``max_concurrent`` counts the video and audio tracks. The subtitles download beside them in a pool of
    ``SUBTITLE_DOWNLOADS``, so a small subtitle does not wait for a whole video.

    A track that raises in a pool, at any step, sets the process-global ``DOWNLOAD_CANCELLED`` event, and
    the other tracks stop without raising where they next read it. With ``skip_subtitle_errors`` set, video/audio
    download concurrently first. The subtitles then download one at a time (a concurrent pass would let one
    failure's cancel silently drop the others, unrecorded), with the event cleared before each.
    Video/audio failures stay fatal. This function clears the event on entry (stale cancel from a
    prior title) and on exit (never leave it set for later code). A Ctrl+C leaves it set: a second
    Ctrl+C while the pool waits must not let the tracks that still run carry on. It also sets ``RunCancel``,
    which ends each wait of a track for a remote server, so a lost remote session opens no new one. The shutdowns
    share one ``finally``, not two ``with`` blocks, so that the second Ctrl+C ends the wait for both pools.

    The pools report through one queue: Ctrl+C in ``futures.wait`` can leave the lock of a future held, and its track
    then never ends.

    ``run_one(track, index)`` downloads a single track. ``on_subtitle_skipped(track)`` records a
    subtitle whose download raised (handled here).
    """
    DOWNLOAD_CANCELLED.clear()
    indexed = list(enumerate(tracks))
    if skip_subtitle_errors:
        primary: list[tuple[int, AnyTrack]] = [(i, t) for i, t in indexed if not isinstance(t, Subtitle)]
        skippable = [(i, t) for i, t in indexed if isinstance(t, Subtitle)]
    else:
        primary, skippable = indexed, []

    outcomes: SimpleQueue[BaseException | None] = SimpleQueue()
    error: BaseException | None = None

    def run(track: AnyTrack, i: int) -> None:
        """A track that ends in a process that stops did not finish, and a job worker gets no KeyboardInterrupt for it."""
        try:
            run_one(track, i)
        finally:
            if process_exit.stopping():
                raise KeyboardInterrupt

    def download(track: AnyTrack, i: int) -> None:
        """Report a failure before the cancel, so that a track which the cancel wakes cannot report its error first."""
        try:
            run(track, i)
        except BaseException as e:
            outcomes.put(e)
            DOWNLOAD_CANCELLED.set()
        else:
            outcomes.put(None)

    try:
        pool, subtitle_pool = ThreadPoolExecutor(max_concurrent), ThreadPoolExecutor(SUBTITLE_DOWNLOADS)
        try:
            for i, track in primary:
                (subtitle_pool if isinstance(track, Subtitle) else pool).submit(download, track, i)
            left = len(primary)
            while left:
                # timed: on Windows an untimed wait holds Ctrl+C back until a track ends
                with contextlib.suppress(Empty):
                    failure = outcomes.get(timeout=0.5)
                    left -= 1
                    error = error or failure
                    if isinstance(error, KeyboardInterrupt):
                        raise error
        except KeyboardInterrupt:
            # Ctrl+C reaches only this thread; the pool exit waits for the tracks unless they see the cancel
            RunCancel.pressed = True
            DOWNLOAD_CANCELLED.set()
            raise
        finally:
            pool.shutdown()
            subtitle_pool.shutdown()

        if error:
            raise error  # a video/audio failure is fatal

        for i, track in skippable:
            DOWNLOAD_CANCELLED.clear()
            try:
                run(track, i)
            except Exception:
                on_subtitle_skipped(track)
    finally:
        if not RunCancel.pressed:
            DOWNLOAD_CANCELLED.clear()  # never leave a failed track's cancel set for later code


def license_before_download(
    tracks: Iterable[AnyTrack],
    max_concurrent: int,
    run_one: Callable[[AnyTrack, int], None],
    on_track_downloaded: Callable[[AnyTrack], None],
    *,
    skip_subtitle_errors: bool,
) -> None:
    """Run each track of a title as a licence-only download, as ``--skip-dl`` does (``--license-first``).

    The download after it finds the content keys held and sends no licence. A failed licence raises before any
    segment of the title downloads; a subtitle that ``skip_subtitle_errors`` lets fail is left to the download.
    The service gets no TRACK_DOWNLOADED event for a track that has no file yet.
    """
    DOWNLOAD_LICENCE_ONLY.set()
    events.unsubscribe(events.Types.TRACK_DOWNLOADED, on_track_downloaded)
    try:
        download_tracks_in_passes(
            tracks,
            max_concurrent,
            run_one,
            skip_subtitle_errors=skip_subtitle_errors,
            on_subtitle_skipped=lambda _: None,
        )
    finally:
        DOWNLOAD_LICENCE_ONLY.clear()
        events.subscribe(events.Types.TRACK_DOWNLOADED, on_track_downloaded)


def without_skip_states(progress: Callable[..., None], **kwargs: Any) -> None:
    """Pass an update to ``progress``, but not the SKIPPING or SKIPPED state that ends a licence-only download.

    A SKIPPED track that a failed licence cancelled still shows SKIPPED.
    """
    state = kwargs.get("downloaded")
    if state != "[yellow]SKIPPING" and (state != "[yellow]SKIPPED" or DOWNLOAD_CANCELLED.is_set()):
        progress(**kwargs)


DISK_NEED_FACTOR = 2
"""Times its estimated track size that a title needs on the temp volume: each encrypted track and its decrypted copy."""


class DiskCheck:
    """One title's free-space preflight against the free space when the title starts; it warns once.

    DASH and ISM tracks count at the start, an HLS track when the HLS step has read its media playlist. Any error
    ends the check, because it only advises.
    """

    def __init__(self, tracks: Tracks, warn: Callable[[str], None]) -> None:
        self.warn = warn
        self.lock = Lock()
        self.temp = temp_root()
        self.need = 0.0
        self.free = 0
        self.done = False

        def start() -> float:
            self.free = shutil.disk_usage(self.temp).free
            playable: list[Video | Audio] = [*tracks.videos, *tracks.audio]
            return sum(
                track.bitrate * seconds / 8
                for track in playable
                if track.bitrate and (seconds := manifest_seconds(track))
            )

        self.add(start)

    def add_segments(self, track: Track, segments: list[Any]) -> None:
        """Count the media segments of an HLS video or audio track; download workers call it."""
        if isinstance(track, (Video, Audio)):
            self.add(lambda: playlist_size(track.bitrate, segments))

    def add(self, size: Callable[[], float]) -> None:
        """Add the bytes that ``size`` gives and warn when the title now needs more than the free space."""
        with self.lock:
            if self.done:
                return
            try:
                self.need += size()
            except Exception as e:
                logging.getLogger("download").debug(f"Free-space check skipped: {e!r}")
                self.done = True
                return
            need = int(self.need * DISK_NEED_FACTOR)
            if self.free < need:
                self.done = True
                self.warn(
                    f"Temp volume {self.temp} has {filesize.decimal(self.free)} free, "
                    f"the selected tracks need about {filesize.decimal(need)}"
                )


class DlCommand(Services):
    """The dl command, with the ``--<word>`` flag and the ``--no-<word>`` switch of each loaded DRM plugin with a flag.

    Over ``--remote`` it also takes a flag that the server lists for the service (``parse_args``).
    """

    def get_params(self, ctx: click.Context) -> list[click.Parameter]:
        """The dl options, then each plugin flag, which sets ``plugin_drm`` to its plugin id, then the help option."""
        params = super().get_params(ctx)
        flags = plugin_flags(tuple(plugin for plugin in plugins.plugins().values() if plugin.dl_flag))
        return [*params[:-1], *flags, *params[-1:]]

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        """Parse, and take an unknown ``--<word>`` that the remote server of the run lists as a plugin flag.

        A failed parse sets no ``ctx.params``, so the second parse starts clean, and its own error names another
        argument, as does a failed fetch of the server list. In every other case the first error stays, with its text
        and suggestions.
        """
        try:
            return super().parse_args(ctx, args)
        except click.NoSuchOption as e:
            option = e.option_name
            if not option.startswith("--") or option not in args or any(a in ctx.help_option_names for a in args):
                raise
            rest = list(args)
            rest.remove(option)
            parsed = super().parse_args(ctx, rest)
            name = ctx._protected_args[0] if ctx._protected_args else None
            flags = {} if ctx.params.get("plugin_drm") else server_plugin_flags(ctx, name)
            word = option[2:]
            if word in flags:
                ctx.params["plugin_drm"] = flags[word]
            elif word.startswith("no-") and word[3:] in flags:
                ctx.params["plugin_drm"] = None
            else:
                raise e from None
            ctx.set_parameter_source("plugin_drm", ParameterSource.COMMANDLINE)
            return parsed

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        """Resolve the service, then apply a plugin flag word of its ``services.<TAG>.dl`` (``config_plugin_drm``).

        Only a command-line run passes here: a REST job and a served session build dl without this group. Shell
        completion skips it.
        """
        cmd_name, cmd, rest = super().resolve_command(ctx, args)
        if cmd_name and not ctx.resilient_parsing:
            config_plugin_drm(ctx, cmd_name, logging.getLogger("download"))
        return cmd_name, cmd, rest


SERVER_PLUGIN_FLAGS = "dl.server_plugin_flags"
"""The ``ctx.meta`` key of the plugin flags that the remote server lists for the service of the run."""


def flag_ids(ctx: click.Context) -> dict[str, str]:
    """The plugin id of each dl flag word of the run: a loaded plugin first, then a flag that the remote server lists."""
    local = {plugin.dl_flag: plugin.id for plugin in plugins.plugins().values() if plugin.dl_flag}
    return {**ctx.meta.get(SERVER_PLUGIN_FLAGS, {}), **local}


def config_plugin_drm(ctx: click.Context, name: str, log: logging.Logger) -> None:
    """Set ``plugin_drm`` as ``--<word>`` does when ``services.<TAG>.dl`` sets one plugin flag word to true.

    A plugin flag or ``--no-<word>`` on the command line wins. Two words set to true apply neither.
    """
    names = {param.name for param in ctx.command.params}
    service_dl = (ci_get(config.services, Services.get_tag(name)) or {}).get("dl") or {}
    unknown = {word: value for word, value in normalize_dl_config(service_dl).items() if word not in names}
    if ctx.params.get("remote") and not unknown.keys() <= flag_ids(ctx).keys():
        ctx.meta[SERVER_PLUGIN_FLAGS] = server_plugin_flags(ctx, name)
    if ctx.get_parameter_source("plugin_drm") not in (None, ParameterSource.DEFAULT, ParameterSource.DEFAULT_MAP):
        return
    flags = flag_ids(ctx)
    on = []
    for word, value in unknown.items():
        if word not in flags or value is None or value is False:
            continue
        if value is True:
            on.append(word)
        else:
            log.warning(f"Failed to apply service dl override '{word}'={value!r}: expected true or false")
    if len(on) > 1:
        log.warning(f"Ignoring service dl overrides {', '.join(map(repr, on))}: one DRM plugin only")
    elif on:
        ctx.params["plugin_drm"] = flags[on[0]]


def server_plugin_flags(ctx: click.Context, name: str | None) -> dict[str, str]:
    """The plugin id of each dl flag that the remote server of the run lists for service ``name``; empty when not remote.

    A run that no setting can route remote skips ``get_tag``, which loads every service to match an alias. A refused
    API key or an unknown server name raises its own ClickException from the list fetch.
    """
    configured = (((svc or {}).get("dl") or {}).get("remote") for svc in config.services.values())
    if not name or not (ctx.params.get("remote") or any(configured)):
        return {}
    try:
        routing = Services.routing(ctx, Services.get_tag(name))
    except click.ClickException:
        return {}
    if not routing.get("remote"):
        return {}
    from unshackle.core.remote_service import find_remote_service

    services = Services.fetch_remote_services(routing.get("server")) or []
    flags = (find_remote_service(services, name) or {}).get("plugin_flags")
    if not isinstance(flags, dict):
        return {}
    return {word: plugin_id for word, plugin_id in flags.items() if isinstance(plugin_id, str)}


@functools.cache
def plugin_flags(flagged: tuple[plugins.DrmPlugin, ...]) -> tuple[click.Option, ...]:
    """The dl flag and the ``--no-<word>`` switch of each plugin, the same objects on each call.

    Click orders the parsed options by identity. ``--no-<word>`` has the value ``-``, which its callback makes None:
    rich-click finds a flag with an empty value by its name, which every plugin flag shares. No plugin id has a ``-``.
    """
    return tuple(
        option
        for plugin in flagged
        for option in (
            click.Option(
                [f"--{plugin.dl_flag}", "plugin_drm"],
                flag_value=plugin.id,
                help=plugin.dl_flag_help or f"License with the {plugin.label} DRM plugin.",
            ),
            click.Option(
                [f"--no-{plugin.dl_flag}", "plugin_drm"],
                flag_value="-",
                callback=lambda ctx, param, value: None if value == "-" else value,
                help="Ignore the plugin flag word in the dl config of the service for this run.",
            ),
        )
    )


class dl:
    title_source: TitleSource | None = None
    followed_client: str | None = None
    plugin_drm: str | None = None
    server_drm_types: Any = None

    def find_custom_font(self, font_name: str) -> list[Path]:
        """
        Find the font files of a font name in the custom fonts directory.

        Args:
            font_name: Font family name to find

        Returns:
            The font files of the folder with that name, sorted; empty when there is none. A name that is a path,
            not one folder name, finds nothing.
        """
        if Path(font_name).name != font_name or font_name in ("", ".."):
            return []
        family_dir = Path(config.directories.fonts, font_name)
        if family_dir.is_dir():
            return sorted(p for p in family_dir.iterdir() if p.suffix.lower() in FONT_SUFFIXES and p.is_file())
        return []

    def attach_subtitle_fonts(
        self, fonts: Iterable[tuple[tuple[str, bool, bool], set[str]]], title: Title_T
    ) -> tuple[int, list[str]]:
        """
        Attach the font files of the faces that subtitles ask for, each file once, from where it is.

        A custom font folder named after the family also serves a full name such as "Example Sans Bold". It goes
        through the same choice of faces when a name inside its files matches, else each of its files attaches.
        A missing script font of SCRIPT_FONTS gets renamed subsets of the installed fonts that cover its text.

        Args:
            fonts: The (name, bold, italic) faces of Subtitle.used_fonts with their characters; names compare without
                case
            title: Title object to attach fonts to

        Returns:
            Tuple of (font_files_attached_count, missing_fonts_list)
        """
        wanted: dict[str, tuple[set[str], set[int], set[str]]] = {}
        for (name, bold, italic), chars in fonts:
            names, styles, text = wanted.setdefault(name.lower(), (set(), set(), set()))
            names.add(name)
            styles.add(bold | italic << 1)
            text |= chars
        if not wanted:
            return 0, []
        system_fonts = get_system_fonts()

        font_count = 0
        missing_fonts = []
        attached: set[Path] = set()

        for names, styles, text in (wanted[key] for key in sorted(wanted)):
            font_name = min(names, key=lambda name: (name == name.lower(), name))
            files = self.find_custom_font(font_name) or self.find_custom_font(strip_style_words(font_name))
            if files:
                if key := find_case_insensitive(font_name, custom := index_fonts(files)):
                    files = pick_faces(custom[key], styles)
            elif key := find_font_with_fallbacks(font_name, system_fonts):
                if key.lower() != font_name.lower():
                    self.log.info(f"Using '{key}' as fallback for '{font_name}'")
                files = pick_faces(system_fonts[key], styles)
            else:
                made, uncovered = subset_covering_fonts(font_name, styles, text, system_fonts, config.directories.temp)
                if not made:
                    self.log.warning(f"Subtitle uses font '{font_name}' but it could not be found")
                    missing_fonts.append(font_name)
                    continue
                families = "', '".join(made)
                self.log.info(f"Using subsets of '{families}' as fallback for '{font_name}'")
                files = [path for paths in made.values() for path in paths]
                if uncovered:
                    self.log.warning(f"No installed font draws {len(uncovered)} characters of font '{font_name}'")
                    missing_fonts.append(font_name)

            for source in files:
                if source in attached:
                    continue
                attached.add(source)
                try:
                    title.tracks.add(Attachment(path=source, name=f"{font_name} ({source.stem})"))
                except (OSError, ValueError) as e:
                    self.log.warning(f"Font file {source} could not be attached: {e}")
                    continue
                font_count += 1

        return font_count, missing_fonts

    def suggest_missing_fonts(self, missing_fonts: list[str]) -> None:
        """
        Show package installation suggestions for missing fonts.

        Args:
            missing_fonts: List of font names that could not be found
        """
        if not shutil.which("apt"):
            if given := [font for font in missing_fonts if suggest_font_packages([font])]:
                self.log.info(f"Free font packages give the missing fonts: {', '.join(given)}")
            return
        if not (suggestions := suggest_font_packages(missing_fonts)):
            return
        self.log.info("Install font packages to improve subtitle rendering:")
        for package_cmd, fonts in suggestions.items():
            self.log.info(f"  $ sudo apt install {package_cmd}")
            self.log.info(f"    → Provides: {', '.join(fonts)}")

    def generate_sidecar_subtitle_path(
        self,
        subtitle: Subtitle,
        base_filename: str,
        output_dir: Path,
        target_codec: Subtitle.Codec | None = None,
        source_path: Path | None = None,
        taken: Collection[Path] = (),
    ) -> Path:
        """Make the sidecar path: {base}[.N].{lang}[.forced][.sdh].{ext}, with N from 2 when the path is in ``taken``."""
        lang_suffix = sidecar_language(subtitle.language)
        forced_suffix = ".forced" if subtitle.forced else ""
        sdh_suffix = ".sdh" if (subtitle.sdh or subtitle.cc) else ""

        extension = (target_codec or subtitle.codec or Subtitle.Codec.SubRip).extension
        if not target_codec and not subtitle.codec and source_path and source_path.suffix:
            extension = source_path.suffix.lstrip(".")

        tail = f"{lang_suffix}{forced_suffix}{sdh_suffix}.{extension}"
        path = output_dir / f"{base_filename}.{tail}"
        n = 2
        while path in taken:
            path = output_dir / f"{base_filename}.{n}.{tail}"
            n += 1
        return path

    def output_subtitle_sidecars(
        self,
        subtitles: list[Subtitle],
        base_filename: str,
        output_dir: Path,
        sidecar_format: str,
        original_paths: dict[str, Path] | None = None,
    ) -> list[Path]:
        """
        Output subtitles as sidecar files, converting if needed.

        Conversion runs on a temp copy, so each subtitle's own file stays untouched and mkvmerge can still mux it.
        """
        created_paths: list[Path] = []
        config.directories.temp.mkdir(parents=True, exist_ok=True)

        for subtitle in subtitles:
            source_path = subtitle.path
            if sidecar_format == "original" and original_paths and subtitle.id in original_paths:
                source_path = original_paths[subtitle.id]

            if not source_path or not source_path.exists():
                continue

            if sidecar_format == "original":
                target_codec = None
                if source_path.suffix:
                    try:
                        target_codec = Subtitle.Codec.from_mime(source_path.suffix.lstrip("."))
                    except ValueError:
                        target_codec = None
            else:
                target_codec = Subtitle.Codec.from_mime(sidecar_format)

            sidecar_path = self.generate_sidecar_subtitle_path(
                subtitle, base_filename, output_dir, target_codec, source_path=source_path, taken=created_paths
            )

            if not target_codec or subtitle.codec == target_codec:
                shutil.copy2(source_path, sidecar_path)
            else:
                temp_path = config.directories.temp / f"sidecar_{subtitle.file_id}{source_path.suffix}"
                shutil.copy2(source_path, temp_path)

                temp_sub = Subtitle(
                    subtitle.url,
                    subtitle.language,
                    is_original_lang=subtitle.is_original_lang,
                    descriptor=subtitle.descriptor,
                    codec=subtitle.codec,
                    forced=subtitle.forced,
                    sdh=subtitle.sdh,
                    cc=subtitle.cc,
                    id_=f"{subtitle.id}_sc",
                )
                temp_sub.path = temp_path
                try:
                    temp_sub.convert(target_codec, forced=True)
                    if temp_sub.path and temp_sub.path.exists():
                        shutil.copy2(temp_sub.path, sidecar_path)
                finally:
                    if temp_sub.path and temp_sub.path.exists():
                        temp_sub.path.unlink(missing_ok=True)
                    temp_path.unlink(missing_ok=True)

            created_paths.append(sidecar_path)

        return created_paths

    @click.command(
        short_help="Download, Decrypt, and Mux tracks for titles from a Service.",
        cls=DlCommand,
        context_settings=dict(**context_settings, default_map=normalize_dl_config(config.dl)),
    )
    @click.option(
        "-p", "--profile", type=str, default=None, help="Profile to use for Credentials and Cookies (if available)."
    )
    @click.option(
        "-q",
        "--quality",
        type=QUALITY_LIST,
        default=[],
        help="Download Resolution(s), defaults to the best available resolution.",
    )
    @click.option(
        "-v",
        "--vcodec",
        type=VIDEO_CODEC_LIST,
        default=[],
        help="Video Codec(s) to download, defaults to any codec.",
    )
    @click.option(
        "-a",
        "--acodec",
        type=AUDIO_CODEC_LIST,
        default=[],
        help="Audio Codec(s) to download (comma-separated), e.g., 'AAC,EC3'. Defaults to any.",
    )
    @click.option(
        "-vb",
        "--vbitrate",
        type=int,
        default=None,
        help="Video Bitrate to download (in kbps), defaults to highest available.",
    )
    @click.option(
        "-ab",
        "--abitrate",
        type=int,
        default=None,
        help="Audio Bitrate to download (in kbps), defaults to highest available.",
    )
    @click.option(
        "-vb-range",
        "--vbitrate-range",
        type=str,
        default=None,
        help="Video Bitrate range in kbps (e.g., '6000-7000'). Selects the highest bitrate within the range.",
    )
    @click.option(
        "-ab-range",
        "--abitrate-range",
        type=str,
        default=None,
        help="Audio Bitrate range in kbps (e.g., '128-256'). Selects the highest bitrate within the range.",
    )
    @click.option(
        "-r",
        "--range",
        "range_",
        type=MultipleChoice(Video.Range, case_sensitive=False),
        default=[Video.Range.SDR],
        help="Video Color Range(s) to download, defaults to SDR.",
    )
    @click.option(
        "-c",
        "--channels",
        type=float,
        default=None,
        help="Audio Channel(s) to download. Matches sub-channel layouts like 5.1 with 6.0 implicitly.",
    )
    @click.option(
        "-naa",
        "--noatmos",
        "no_atmos",
        is_flag=True,
        default=False,
        help="Exclude Dolby Atmos audio tracks when selecting audio.",
    )
    @click.option(
        "--split-audio",
        "split_audio",
        is_flag=True,
        default=None,
        help="Create separate output files per audio codec instead of merging all audio.",
    )
    @click.option(
        "--skip-existing",
        is_flag=True,
        default=False,
        help="Skip resolved variants recorded in the completion archive (does not check files on disk).",
    )
    @click.option(
        "--force",
        is_flag=True,
        default=False,
        help="Bypass the completion archive check for this run.",
    )
    @click.option(
        "--merge-video",
        "merge_video",
        is_flag=True,
        default=None,
        help="Mux all selected video tracks into a single file instead of one file per track.",
    )
    @click.option(
        "--select-titles",
        is_flag=True,
        default=False,
        help="Interactively select downloads from a list: episodes of a series, or films when a title has more than one.",
    )
    @click.option(
        "-w",
        "--wanted",
        type=SEASON_RANGE,
        default=None,
        help="Wanted episodes, e.g. `S01-S05,S07`, `S01E01-S02E03`, `S02-S02E03`, etc. Music uses the numbers of the track list, e.g. `1-5`, `1,3,7`, or `2x3` for disc 2 track 3. Defaults to all.",
    )
    @click.option(
        "-l",
        "--lang",
        type=LANGUAGE_RANGE,
        default="orig",
        help="Language(s) wanted for Video and Audio (comma-separated). Use 'orig' to select the original language, e.g. 'orig,en' for both original and English. Prefix a value with '-' to exclude it, e.g. 'all,-es'.",
    )
    @click.option(
        "--latest-episode",
        is_flag=True,
        default=False,
        help="Download only the single most recent episode available.",
    )
    @click.option(
        "--latest-episodes",
        type=click.IntRange(min=1),
        default=None,
        help="Download only the N most recent episodes available.",
    )
    @click.option(
        "--max-downloads",
        type=click.IntRange(min=1),
        default=None,
        help="Stop after N titles have downloaded. A skipped title, or a title already in the completion archive, does not count.",
    )
    @click.option(
        "-vl",
        "--v-lang",
        type=LANGUAGE_RANGE,
        default=[],
        help="Language wanted for Video. You would use this if the video language doesn't match the audio. Prefix a value with '-' to exclude it, e.g. 'all,-es'.",
    )
    @click.option(
        "-al",
        "--a-lang",
        type=LANGUAGE_RANGE,
        default=[],
        help="Language wanted for Audio, overrides -l/--lang for audio tracks. Prefix a value with '-' to exclude it, e.g. 'all,-es'.",
    )
    @click.option(
        "--require-audio",
        type=LANGUAGE_RANGE,
        default=[],
        help="Audio languages that must exist. The title fails even with --best-available.",
    )
    @click.option(
        "--require-video",
        type=LANGUAGE_RANGE,
        default=[],
        help="Video languages that must exist. The title fails even with --best-available.",
    )
    @click.option(
        "-sl",
        "--s-lang",
        type=LANGUAGE_RANGE,
        default=["all"],
        help="Language wanted for Subtitles. Prefix a value with '-' to exclude it, e.g. 'all,-es'.",
    )
    @click.option(
        "--require-subs",
        type=LANGUAGE_RANGE,
        default=[],
        help="Subtitle languages that must exist. The title fails if one is missing. -sl still decides what to keep.",
    )
    @click.option(
        "--skip-missing",
        is_flag=True,
        default=False,
        help="Skip a title that misses a required language or track and continue with the next title.",
    )
    @click.option("-fs", "--forced-subs", is_flag=True, default=False, help="Include forced subtitle tracks.")
    @click.option(
        "-fso",
        "--forced-subs-only",
        is_flag=True,
        default=False,
        help="Download forced subtitle tracks and no other subtitle tracks.",
    )
    @click.option(
        "-fsl",
        "--forced-s-lang",
        type=LANGUAGE_RANGE,
        default=[],
        help="Languages wanted for forced subtitles, implies -fs. Keeps forced subs only in these languages. Prefix a value with '-' to exclude it, e.g. 'all,-es'.",
    )
    @click.option(
        "--exact-lang",
        is_flag=True,
        default=False,
        help="A language tag without a region selects only the variant it means and never falls back to another: -l es does not select es-419. A tag with a region, such as es-419, is always exact.",
    )
    @click.option(
        "--proxy",
        type=str,
        default=None,
        help="Proxy URI to use. If a 2-letter country is provided, it will try to get a proxy from the config.",
    )
    @click.option(
        "--local-proxy",
        is_flag=True,
        default=False,
        help="With --remote, the server sends its service requests out through this machine's own connection (and any VPN on it), or through a --proxy dialled from this machine.",
    )
    @click.option(
        "--tag",
        type=str,
        default=None,
        help="Set the Group Tag to be used, overriding the config tag and any tag rules.",
    )
    @click.option("--repack", is_flag=True, default=False, help="Add REPACK tag to the output filename.")
    @click.option(
        "-rvb",
        "--real-video-bitrate",
        is_flag=True,
        default=False,
        help="Probe actual media size to compute true video bitrates (top renditions per codec/range), "
        "overriding the manifest's declared bitrate.",
    )
    @click.option(
        "-rab",
        "--real-audio-bitrate",
        is_flag=True,
        default=False,
        help="Probe actual media size to compute true audio bitrates (top renditions per codec/channels/language), "
        "overriding the manifest's declared bitrate. Slower than --real-video-bitrate (more renditions).",
    )
    @click.option(
        "--tmdb",
        "tmdb_id",
        type=int,
        default=None,
        help="Use this TMDB ID for tagging instead of an automatic search. Add --enrich to also take "
        "its title, year and original language.",
    )
    @click.option(
        "--tvdb",
        "tvdb_id",
        type=int,
        default=None,
        help="Use this TVDB ID for --tvdb-order and tagging instead of looking the series up "
        "automatically. Add --enrich to also take its title, year and original language.",
    )
    @click.option(
        "--tvdb-order",
        type=click.Choice(SEASON_TYPES, case_sensitive=False),
        default=None,
        help="Renumber episodes to a TVDB season order. Services normally use 'official' (aired) order; "
        "a series' Streaming Order is 'alternate'. Defaults to the tvdb_order config option.",
    )
    @click.option(
        "-ce",
        "--continuous-episodes",
        is_flag=True,
        default=False,
        help="Number each season on from the season before it, e.g. S02E05 after a four-episode season one.",
    )
    @click.option(
        "--anilist",
        "anilist_id",
        type=str,
        default=None,
        help="Use this AniList ID for tagging instead of an automatic search, or a MyAnimeList ID as mal:12345. "
        "Add --enrich to also take its title, year and original language. Combines with one of "
        "--tmdb, --imdb or --tvdb, which wins over the IDs mapped from AniList.",
    )
    @click.option(
        "--enrich",
        is_flag=True,
        default=False,
        help=(
            "Overwrite the show title, year and original language with the external source's. "
            "Requires --tmdb, --imdb, --tvdb, or --anilist."
        ),
    )
    @click.option(
        "--daily",
        is_flag=True,
        default=False,
        help="Treat the title as daily/date-based content and fill missing air dates from TVDB during --enrich.",
    )
    @click.option(
        "--imdb",
        "imdb_id",
        type=str,
        default=None,
        help="Use this IMDB ID (e.g. tt1375666) for tagging instead of an automatic search. Add --enrich "
        "to also take its title, year and original language.",
    )
    @click.option(
        "--sub-format",
        type=SUBTITLE_CODEC,
        default=None,
        help="Set Output Subtitle Format, only converting if necessary. Use 'original' to keep source format.",
    )
    @click.option(
        "--sub-font",
        type=str,
        default=None,
        help="Font for subtitles converted to ASS, with the subtitle.ass_style look. Implies --sub-format ASS.",
    )
    @click.option("-V", "--video-only", is_flag=True, default=False, help="Only download video tracks.")
    @click.option("-A", "--audio-only", is_flag=True, default=False, help="Only download audio tracks.")
    @click.option("-S", "--subs-only", is_flag=True, default=False, help="Only download subtitle tracks.")
    @click.option("-C", "--chapters-only", is_flag=True, default=False, help="Only download chapter markers.")
    @click.option("-ns", "--no-subs", is_flag=True, default=False, help="Do not download subtitle tracks.")
    @click.option(
        "--skip-subtitle-errors",
        is_flag=True,
        default=False,
        help="If a subtitle track fails to download, skip it and continue instead of "
        "aborting the whole title (video/audio failures stay fatal).",
    )
    @click.option("-na", "--no-audio", is_flag=True, default=False, help="Do not download audio tracks.")
    @click.option("-nc", "--no-chapters", is_flag=True, default=False, help="Do not download chapter markers.")
    @click.option("-nv", "--no-video", is_flag=True, default=False, help="Do not download video tracks.")
    @click.option(
        "-nt",
        "--no-attachments",
        is_flag=True,
        default=False,
        help="Do not download or mux attachments (cover art, subtitle fonts, and files the service attaches).",
    )
    @click.option("-ad", "--audio-description", is_flag=True, default=False, help="Download audio description tracks.")
    @click.option(
        "-ado",
        "--audio-description-only",
        is_flag=True,
        default=False,
        help="Download audio description tracks and no standard audio tracks.",
    )
    @click.option(
        "--slow",
        type=SLOW_DELAY_RANGE,
        default=None,
        help="Add a delay between each Title download to act more like a real device. "
        "Use --slow for a 60-120s delay, or --slow MIN-MAX (e.g., --slow 20-40) for a custom range. "
        "MIN must be at least 5 seconds, and MAX at most 3600 seconds.",
    )
    @click.option(
        "--list",
        "list_",
        is_flag=True,
        default=False,
        help="List every track of each title, then stop before track selection.",
    )
    @click.option(
        "--list-titles",
        is_flag=True,
        default=False,
        help="List every title the service returned, then stop. -w and --latest-episode(s) do not apply.",
    )
    @click.option(
        "--skip-dl", is_flag=True, default=False, help="Skip downloading while still retrieving the decryption keys."
    )
    @click.option(
        "--license-first",
        is_flag=True,
        default=False,
        help="Get the content keys of every track of a title before any track of the title downloads.",
    )
    @click.option(
        "--all-drm",
        is_flag=True,
        default=False,
        help="License each track with both Widevine and PlayReady. Needs a CDM for each DRM system.",
    )
    @click.option(
        "--export",
        is_flag=True,
        default=False,
        help="Export track info and decryption keys to a JSON file in the exports directory.",
    )
    @click.option(
        "--import",
        "import_file",
        type=str,
        default=None,
        hidden=True,
        help="Internal: path to an export JSON to reconstruct a download from (used by 'unshackle import').",
    )
    @click.option(
        "--cdm-only/--vaults-only",
        is_flag=True,
        default=None,
        help="Only use CDM, or only use Key Vaults for retrieval of Decryption Keys.",
    )
    @click.option(
        "--cdm",
        "cdm_name",
        type=str,
        default=None,
        help="Use this CDM device for the run, overriding the cdm config mapping and, over --remote, the server CDM.",
    )
    @click.option("--no-proxy", is_flag=True, default=False, help="Force disable all proxy use.")
    @click.option(
        "--no-proxy-download",
        is_flag=True,
        default=False,
        help="Bypass proxy for all downloads. Manifest, license, and auth still use proxy.",
    )
    @click.option(
        "--proxy-download",
        type=str,
        default=None,
        help="Proxy for the downloads only, in the same form as --proxy. Manifest, license, and auth use --proxy.",
    )
    @click.option(
        "--no-folder",
        is_flag=True,
        default=False,
        help="Write the files directly in the output directory, with no title folder.",
    )
    @click.option(
        "--no-source", is_flag=True, default=False, help="Disable the source tag from the output file name and path."
    )
    @click.option("--no-mux", is_flag=True, default=False, help="Do not mux tracks into a container file.")
    @click.option(
        "--sample",
        type=SAMPLE_RANGE,
        default=None,
        help="Download a short sample and write it to a Sample folder. "
        "Use --sample for 60 seconds from 2 minutes in, or --sample START-END (e.g., --sample 0-60) for a custom window.",
    )
    @click.option(
        "--include-sample",
        is_flag=True,
        default=False,
        help="Also cut a 60 second sample from each muxed file into a Sample folder next to it.",
    )
    @click.option(
        "--postscript",
        "postscript",
        type=str,
        multiple=True,
        metavar="COMMAND",
        help=(
            "Run COMMAND after each downloaded file, with {filepath}, {title}, {season} and other "
            "variables substituted. Repeatable. Replaces the post_scripts config for this run."
        ),
    )
    @click.option(
        "--no-postscript",
        is_flag=True,
        default=False,
        help="Do not run any post-script for this run, configured or --postscript.",
    )
    @click.option(
        "--workers",
        type=int,
        default=None,
        help=(
            "Max workers/threads to download with per-track, and the limit on its requests at a time unless "
            "--max-adaptive-workers is higher. Default: CPU threads + 4, at most 16."
        ),
    )
    @click.option(
        "--adaptive-workers/--no-adaptive-workers",
        is_flag=True,
        default=True,
        help=(
            "Scale the connections of each track from --workers up or down by the measured speed, "
            "429 answers and server errors, up to --max-adaptive-workers. On by default."
        ),
    )
    @click.option(
        "--max-adaptive-workers",
        type=click.IntRange(min=1),
        default=None,
        help=(
            "The most connections of a track, shared by all tracks of the run above their workers. "
            "Default: --workers when given, else 64."
        ),
    )
    @click.option(
        "--continue-downloads",
        is_flag=True,
        default=False,
        help=(
            "Keep completed segment files across runs and resume a previously failed download. "
            "One-off enable of the continue_downloads config option."
        ),
    )
    @click.option("--downloads", type=int, default=1, help="Amount of video and audio tracks to download concurrently.")
    @click.option(
        "--speed-limit",
        "speed_limit",
        type=str,
        default=None,
        metavar="SPEED",
        help="Cap total download speed across all downloads combined, e.g. 500k, 5M, 1.5G or plain "
        "bytes/sec (5M = 5.0 MB/s; bytes, not bits). "
        "'off' disables a limit configured in the dl: config block.",
    )
    @click.option(
        "-o",
        "--output",
        "output_dir",
        type=Path,
        default=None,
        help="Override the output directory for this download, instead of the one in config.",
    )
    @click.option("--no-cache", "no_cache", is_flag=True, default=False, help="Bypass title cache for this download.")
    @click.option(
        "--reset-cache", "reset_cache", is_flag=True, default=False, help="Clear title cache before fetching."
    )
    @click.option(
        "--worst",
        is_flag=True,
        default=False,
        help="Select the lowest bitrate track within the specified quality, or of the lowest resolution if no "
        "quality is set.",
    )
    @click.option(
        "--best-available",
        "--warn-only",
        "best_available",
        is_flag=True,
        default=False,
        help="Warn instead of failing when a requested resolution, range, video language, or audio language is missing.",
    )
    @click.option(
        "--generate-dv",
        is_flag=True,
        default=False,
        help="Make Dolby Vision from HDR10+ or the decoded video: with -r HYBRID when a title has no DV track, "
        "with -r HDR10 or HDR10P for that base alone.",
    )
    @click.option(
        "--remote/--local",
        default=False,
        is_eager=True,
        help="Use a remote unshackle server instead of local service code. --local overrides a remote: true config.",
    )
    @click.option(
        "--server",
        type=str,
        default=None,
        is_eager=True,
        help="Name of the remote server from remote_services config (if multiple configured).",
    )
    @click.pass_context
    def cli(ctx: click.Context, **kwargs: Any) -> dl:
        ctx.with_resource(process_exit.unwinding())
        return dl(ctx, **kwargs)

    keys: ContentKeyResolver
    export: ExportWriter | None = None
    _remote_service: ServerKeySource | None = None
    typed_params: frozenset[str] = frozenset()

    def __init__(
        self,
        ctx: click.Context,
        no_proxy: bool,
        profile: str | None = None,
        proxy: str | None = None,
        repack: bool = False,
        tag: str | None = None,
        tmdb_id: int | None = None,
        imdb_id: str | None = None,
        tvdb_id: int | None = None,
        tvdb_order: str | None = None,
        continuous_episodes: bool = False,
        anilist_id: int | str | None = None,
        enrich: bool = False,
        daily: bool = False,
        output_dir: Path | None = None,
        proxy_providers: list[Any] | None = None,
        *_: Any,
        **__: Any,
    ) -> None:
        if not ctx.invoked_subcommand:
            raise ValueError("A subcommand to invoke was not specified, the main code cannot continue.")

        self.log = logging.getLogger("download")
        self.typed_params = frozenset(
            name
            for name in ("sub_font", "sub_format")
            if ctx.get_parameter_source(name) not in (None, ParameterSource.DEFAULT, ParameterSource.DEFAULT_MAP)
        )
        self.completed_files: list[Path] = []
        # Subtitles skipped under --skip-subtitle-errors, recorded so an embedding caller can
        # report which weren't available without parsing the console output. See SkippedSubtitle.
        self.skipped_subtitles: list[SkippedSubtitle] = []
        self.skipped_titles: list[SkippedTitle] = []
        self.already_present: list[dict[str, Any]] = []
        self.archive_scope = "cli"
        self.archive_cache: Path | None = None
        # result() catches a download-worker failure, reports it, and returns rather than
        # re-raising, so later code can tell the title did not complete: cli_result exits 1
        # on it, and the API worker reads it from the outcome.
        self.download_error: BaseException | None = None
        self.title_failure: Callable[[BaseException], None] | None

        if not config.output_template:
            raise click.ClickException("No 'output_template' in your unshackle.yaml")

        self.service = Services.get_tag(ctx.invoked_subcommand)
        self.vault_service = Services.get_vault_tag(self.service)
        apply_service_dl_overrides(ctx, (ci_get(config.services, self.service) or {}).get("dl") or {}, self.log)

        # Refresh locals Click bound before the overrides ran.
        no_proxy = ctx.params.get("no_proxy", no_proxy)
        profile = ctx.params.get("profile", profile)
        proxy = ctx.params.get("proxy", proxy)
        repack = ctx.params.get("repack", repack)
        tag = ctx.params.get("tag", tag)
        tmdb_id = ctx.params.get("tmdb_id", tmdb_id)
        imdb_id = ctx.params.get("imdb_id", imdb_id)
        tvdb_id = ctx.params.get("tvdb_id", tvdb_id)
        tvdb_order = ctx.params.get("tvdb_order", tvdb_order)
        continuous_episodes = ctx.params.get("continuous_episodes", continuous_episodes)
        anilist_id = ctx.params.get("anilist_id", anilist_id)
        enrich = ctx.params.get("enrich", enrich)
        daily = ctx.params.get("daily", daily)
        output_dir = ctx.params.get("output_dir", output_dir)

        self.profile = profile
        self.proxy_requested = bool(proxy)
        check_options(ctx.params)
        self.tmdb_id = tmdb_id
        self.imdb_id = imdb_id
        self.tvdb_id = tvdb_id
        self.anilist_id = anilist_id
        self.tvdb_order = (tvdb_order or config.tvdb_order or "").lower()
        self.continuous_episodes = continuous_episodes
        self.enrich = enrich
        self.daily = daily
        self.output_dir = output_dir

        if self.daily and not self.enrich:
            self.log.warning("--daily takes TVDB air dates only with --enrich")

        # Initialize debug logger with service name if debug logging is enabled
        if config.debug or logging.root.level == logging.DEBUG:
            from collections import defaultdict
            from datetime import datetime

            now = datetime.now().strftime("%Y%m%d-%H%M%S")
            name = config.filenames.debug_log.format_map(defaultdict(str, service=self.service, time=now))
            debug_log_path = config.directories.logs / name
            if now in name:
                debug_log_path.parent.mkdir(parents=True, exist_ok=True)
                debug_log_path = claim_path(debug_log_path)
            init_debug_logger(log_path=debug_log_path, enabled=True, log_keys=config.debug_keys)
            self.debug_logger = get_debug_logger()

            if self.debug_logger:
                self.debug_logger.log(
                    level="INFO",
                    operation="download_init",
                    message=f"Download command initialized for service {self.service}",
                    service=self.service,
                    context={
                        "profile": profile,
                        "proxy": proxy,
                        "tag": tag,
                        "tmdb_id": self.tmdb_id,
                        "imdb_id": self.imdb_id,
                        "anilist_id": anilist_id,
                        "enrich": enrich,
                        "cli_params": {
                            k: v
                            for k, v in ctx.params.items()
                            if k
                            not in [
                                "profile",
                                "proxy",
                                "tag",
                                "tmdb_id",
                                "imdb_id",
                                "anilist_id",
                                "enrich",
                            ]
                        },
                    },
                )

                binary_versions: dict[str, dict[str, str | None] | None] = {}
                for name, binary in [
                    ("boltcutter", helper.locate()),
                    ("shaka_packager", binaries.ShakaPackager),
                    ("mp4decrypt", binaries.Mp4decrypt),
                    ("mkvmerge", binaries.MKVToolNix),
                    ("ffmpeg", binaries.FFMPEG),
                    ("ffprobe", binaries.FFProbe),
                ]:
                    binary_versions[name] = (
                        {"path": str(binary), "version": binaries.binary_version(binary)} if binary else None
                    )

                self.debug_logger.log(
                    level="DEBUG",
                    operation="binary_versions",
                    message="Binary tool versions",
                    context=binary_versions,
                )
        else:
            self.debug_logger = None

        if self.profile:
            self.log.info(f"Using profile: '{self.profile}'")

        self.is_remote = bool(ctx.params.get("remote"))

        with console.status("Loading Service Config...", spinner="dots"):
            self.service_config = load_service_config(self.service, local=not self.is_remote)
            if not self.is_remote:
                self.log.info("Service Config loaded")
                # log key names only: the full config carries service certificates,
                # device fingerprints and endpoints that bloat the log and may be sensitive
                log_event(
                    "load_service_config",
                    level="DEBUG",
                    service=self.service,
                    context={"config_keys": sorted(map(str, self.service_config))},
                )

        service_config = ci_get(config.services, self.service, {})
        if service_config:
            reserved_keys = {
                "profiles",
                "api_key",
                "certificate",
                "api_endpoint",
                "region",
                "device",
                "endpoints",
                "client",
                "dl",
            }

            for config_key, override_value in service_config.items():
                if config_key in reserved_keys or not isinstance(override_value, dict):
                    continue

                if hasattr(config, config_key):
                    current_config = getattr(config, config_key, {})

                    if isinstance(current_config, dict):
                        merged_config = deepcopy(current_config)
                        merge_dict(override_value, merged_config)
                        setattr(config, config_key, merged_config)

                        self.log.debug(
                            f"Applied service-specific '{config_key}' overrides for {self.service}: {override_value}"
                        )
            config.filename_replacements = check_filename_replacements(config.filename_replacements)

        if help_run():
            return

        self.cdm_override = ctx.params.get("cdm_name")
        self.plugin_drm = self.run_plugin_drm(ctx)
        if self.is_remote:
            self.server_drm_types = Services.remote_entry(ctx.params.get("server"), self.service).get(
                "plugin_drm_types"
            )
        if self.plugin_drm and not ctx.params.get("plugin_drm") and ctx.params.get("all_drm"):
            ctx.params["all_drm"] = False
            self.log.warning(f"--all-drm is ignored: {self.service} licenses with one DRM plugin only")
        cdm_only = ctx.params.get("cdm_only")

        if cdm_only:
            self.vaults = Vaults(self.vault_service)
            self.log.info("CDM-only mode: Skipping vault loading")
            log_event(
                "vault_loading_skipped",
                level="INFO",
                service=self.service,
                context={"reason": "cdm_only flag set"},
            )
        else:
            with console.status("Loading Key Vaults...", spinner="dots"):
                self.vaults = load_run_vaults(self.vault_service, critical={"sqlite"})

        with console.status("Loading DRM CDM...", spinner="dots"):
            self.cdm = self.load_run_cdm()
            if self.cdm:
                self.log_loaded_cdm(self.cdm)
            elif plugin := plugins.get(self.plugin_drm):
                self.log.info(f"Licensing with the {plugin.label} DRM plugin")

        if ctx.params.get("local_proxy"):
            require_alone_local_proxy(ctx)
            proxy, no_proxy = ctx.params.get("proxy"), bool(ctx.params.get("no_proxy"))

        # A server on this machine can reach a local proxy, so only a server elsewhere is guarded
        self.remote_needs_public_proxy = (
            self.is_remote
            and not ctx.params.get("local_proxy")
            and not is_loopback(server_url(ctx.params.get("server")))
        )

        self.proxy_providers = []
        keys: LaunchKeys = {}
        if no_proxy:
            ctx.params["proxy"] = None
        else:
            if self.remote_needs_public_proxy and proxy and proxy.lower().startswith("gluetun:"):
                raise click.UsageError("Gluetun runs on your machine, so --remote needs --local-proxy to use it.")
            if proxy_providers is not None:
                self.proxy_providers = list(proxy_providers)
            else:
                with console.status("Loading Proxy Providers...", spinner="dots"):
                    self.proxy_providers = load_proxy_providers()

            keys["proxy_arg"] = proxy
            if proxy:
                try:
                    resolved = resolve_proxy_value(
                        proxy,
                        self.proxy_providers,
                        status=partial(console.status, spinner="dots"),
                        proxy_map=None if self.is_remote else service_config.get("proxy_map"),
                    )
                except ValueError as e:
                    raise coded(PlanError(str(e)), APIErrorCode.INVALID_PROXY) from None
                ctx.params["proxy"] = resolved.uri
                self.log.info(resolved.line)
                keys["proxy_query"] = resolved.query

        launch(
            ctx,
            keys,
            ContextData(
                config=self.service_config,
                cdm=self.cdm,
                proxy_providers=self.proxy_providers,
                profile=self.profile,
                cdm_entry=self.cdm_from_service_entry(),
                cdm_for=self.cdm_for,
                cdm_clients=self.run_cdm_clients(),
                plugin_drm=self.plugin_drm,
            ),
        )
        with self.vaults.lock:
            self.vaults.setup_over = True

        if repack:
            config.repack = True

        if tag:
            config.tag = tag
            config.tag_rules = []

        # needs to be added this way instead of @cli.result_callback to be
        # able to keep `self` as the first positional
        self.cli._result_callback = self.cli_result

    def cli_result(self, *args: Any, **kwargs: Any) -> RunOutcome:
        """Run :meth:`result` for the CLI and exit 1 when a download failed, unless a signal already stops the run."""
        outcome = self.result(*args, **kwargs)
        if outcome.error is not None and not process_exit.stopping():
            sys.exit(1)
        return outcome

    def outcome(self) -> RunOutcome:
        """What the run gave back so far, for an embedding caller such as the API job."""
        return RunOutcome(list(self.completed_files), list(self.skipped_subtitles), self.download_error)

    @with_title_failure
    @with_task_temp
    def result(
        self,
        service: TitleSource,
        quality: list[int],
        vcodec: list[Video.Codec],
        acodec: list[Audio.Codec],
        vbitrate: int | None,
        abitrate: int | None,
        vbitrate_range: str | None,
        abitrate_range: str | None,
        range_: list[Video.Range],
        channels: float | None,
        no_atmos: bool,
        select_titles: bool,
        wanted: Collection[str],
        latest_episode: bool,
        latest_episodes: int | None,
        lang: list[str],
        v_lang: list[str] | None,
        a_lang: list[str] | None,
        s_lang: list[str] | None,
        require_audio: list[str],
        require_video: list[str],
        require_subs: list[str],
        skip_missing: bool,
        forced_subs: bool,
        forced_subs_only: bool,
        forced_s_lang: list[str],
        exact_lang: bool,
        sub_format: Subtitle.Codec | str | None,
        sub_font: str | None,
        video_only: bool,
        audio_only: bool,
        subs_only: bool,
        chapters_only: bool,
        no_subs: bool,
        skip_subtitle_errors: bool,
        no_audio: bool,
        no_chapters: bool,
        no_video: bool,
        no_attachments: bool,
        audio_description: bool,
        audio_description_only: bool,
        slow: tuple[int, int] | None,
        list_: bool,
        list_titles: bool,
        skip_dl: bool,
        export: bool | None,
        cdm_only: bool | None,
        no_proxy: bool,
        no_proxy_download: bool,
        proxy_download: str | None,
        no_folder: bool,
        no_source: bool,
        no_mux: bool,
        sample: tuple[int, int] | None,
        include_sample: bool,
        workers: int | None,
        adaptive_workers: bool,
        continue_downloads: bool,
        downloads: int,
        worst: bool,
        best_available: bool,
        speed_limit: str | float | None = None,
        max_adaptive_workers: int | None = None,
        split_audio: bool | None = None,
        merge_video: bool | None = None,
        real_video_bitrate: bool = False,
        real_audio_bitrate: bool = False,
        progress_sink: ProgressSink | None = None,
        postscript: Sequence[str] = (),
        no_postscript: bool = False,
        all_drm: bool = False,
        generate_dv: bool = False,
        skip_existing: bool = False,
        force: bool = False,
        max_downloads: int | None = None,
        license_first: bool = False,
        *_: Any,
        **__: Any,
    ) -> RunOutcome:
        RunCancel.pressed = False
        if all_drm:
            DOWNLOAD_ALL_DRM.set()
        else:
            DOWNLOAD_ALL_DRM.clear()
        if no_postscript:
            postscript = NO_POST_SCRIPTS
        if continue_downloads:
            config.continue_downloads = True
        config.sample = sample
        # a remote session sends --cdm to the server, which can hand it the tracks above its cap
        if self.cdm_override and service.key_arrival is KeyArrival.EXPORT:
            self.log.warning("--cdm is ignored: an import uses the keys in the export")
        self._remote_service = service.key_source
        self.title_source = service
        self.follow_cdm_client()
        start_time = time.monotonic()

        lang, lang_excl = partition_exclusions(lang)
        v_lang, v_lang_excl = partition_exclusions(v_lang)
        a_lang, a_lang_excl = partition_exclusions(a_lang)
        s_lang, s_lang_excl = partition_exclusions(s_lang)
        forced_s_lang, fsl_excl = partition_exclusions(forced_s_lang)
        # exclusion-only use falls back to the flag's own default; -vl/-al have none, they cascade to -l
        if lang_excl and not lang:
            lang = ["orig"]
        if s_lang_excl and not s_lang:
            s_lang = ["all"]
        video_excl = inherited_exclusions(v_lang, v_lang_excl, lang_excl)
        audio_excl = inherited_exclusions(a_lang, a_lang_excl, lang_excl)

        ctx = service.ctx
        parent_params = ctx.parent.params if ctx and ctx.parent else None
        if parent_params is not None:
            # services read the raw ctx params, they must never see a '-xx' token
            for name, includes, excludes in (
                ("lang", lang, lang_excl),
                ("v_lang", v_lang, v_lang_excl),
                ("a_lang", a_lang, a_lang_excl),
                ("s_lang", s_lang, s_lang_excl),
                ("forced_s_lang", forced_s_lang, fsl_excl),
            ):
                if excludes and name in parent_params:
                    parent_params[name] = includes

        if audio_description_only:
            audio_description = True

        if forced_s_lang or fsl_excl or forced_subs_only:
            # services read forced_subs from raw ctx params, so the implication must be pushed there too
            forced_subs = True
            if "all" in forced_s_lang:
                forced_s_lang = []
            if parent_params is not None:
                parent_params["forced_subs"] = True

        if skip_dl:
            DOWNLOAD_LICENCE_ONLY.set()

        speed_limit_bps = parse_speed_limit(speed_limit)
        set_speed_limit(speed_limit_bps)
        set_worker_ceiling(max_adaptive_workers)
        if not (list_ or list_titles or skip_dl):
            helper.binary()
        if speed_limit_bps:
            self.log.info(f"Speed limit: {format_speed(speed_limit_bps)}")

        if no_proxy or no_proxy_download:
            proxy_download = None
        else:
            try:
                proxy_download = resolve_proxy(proxy_download, self.proxy_providers)
            except ValueError as e:
                raise click.ClickException(f"--proxy-download: {e}") from None

        if export:
            config.directories.exports.mkdir(parents=True, exist_ok=True)
            self.export = ExportWriter(
                working_path(config.directories.exports, self.service),
                self.service,
                service,
                proxy_requested=self.proxy_requested,
            )

        vbitrate_min, vbitrate_max = bitrate_range(vbitrate_range, "--vbitrate-range", "6000-7000") or (None, None)
        abitrate_min, abitrate_max = bitrate_range(abitrate_range, "--abitrate-range", "128-256") or (None, None)

        if not acodec:
            acodec = []
        elif isinstance(acodec, Audio.Codec):
            acodec = [acodec]
        elif isinstance(acodec, str) or (
            isinstance(acodec, list) and not all(isinstance(v, Audio.Codec) for v in acodec)
        ):
            acodec = AUDIO_CODEC_LIST.convert(acodec)

        try:
            sub_format, ass_style = subtitle_look(
                sub_format,
                sub_font,
                config.subtitle.get("ass_style"),
                typed_font="sub_font" in self.typed_params,
                typed_format="sub_format" in self.typed_params,
            )
        except ValueError as e:
            raise PlanError(str(e)) from None

        if generate_dv and Video.Range.DV in range_ and Video.Range.HYBRID not in range_:
            self.log.warning("--generate-dv ignored: DV is in the selected ranges")
        range_, generated_dv_bases = generated_dv_ranges(range_, generate_dv)

        if cdm_only is None:
            vaults_only = None
        else:
            vaults_only = not cdm_only
        self.start_key_resolution(
            service,
            cdm_only=bool(cdm_only),
            vaults_only=bool(vaults_only),
            best_available=bool(best_available),
            export=self.export,
        )

        config.decryption = resolve_decryption(
            config.decryption_map, config.decryption, service.__class__.__name__.upper()
        )

        log_event(
            "drm_mode_config",
            level="DEBUG",
            service=self.service,
            context={
                "cdm_only": cdm_only,
                "vaults_only": vaults_only,
                "mode": "CDM only" if cdm_only else ("Vaults only" if vaults_only else "Both CDM and Vaults"),
                "decryption": config.decryption,
            },
        )

        if not (list_titles and getattr(service, "ANONYMOUS_LIST_TITLES", False)):
            with console.status(
                "Preparing Remote Service Session..." if self.is_remote else "Preparing Service Session...",
                spinner="dots",
            ):
                try:
                    cookies = login.get_cookie_jar(self.service, self.profile)
                    credential = login.get_credentials(self.service, self.profile)
                    service.authenticate(cookies, credential)
                    self.follow_cdm_client()
                    service.cookie_file = getattr(cookies, "filename", None)
                    if cookies or credential:
                        self.log.info("Authenticated with Service")
                        log_event(
                            "authenticate",
                            level="INFO",
                            service=self.service,
                            context={
                                "has_cookies": bool(cookies),
                                "has_credentials": bool(credential),
                                "profile": self.profile,
                            },
                        )
                except Exception as e:
                    if self.debug_logger:
                        self.debug_logger.log_error(
                            "authenticate", e, service=self.service, context={"profile": self.profile}
                        )
                    raise

        with console.status(
            "Fetching Remote Title Metadata..." if self.is_remote else "Fetching Title Metadata...", spinner="dots"
        ):
            try:
                titles = service.get_titles_cached()
                if not titles:
                    self.log.error("No titles returned, nothing to download...")
                    log_event(
                        "get_titles",
                        level="ERROR",
                        service=self.service,
                        message="No titles returned from service",
                        success=False,
                    )
                    raise RunStopped("No titles returned")
            except Exception as e:
                if self.debug_logger:
                    self.debug_logger.log_error("get_titles", e, service=self.service)
                raise

            if self.debug_logger:
                titles_info = {
                    "type": titles.__class__.__name__,
                    "count": len(titles) if hasattr(titles, "__len__") else 1,
                    "title": str(titles),
                }
                if hasattr(titles, "seasons"):
                    titles_info["seasons"] = len(titles.seasons) if hasattr(titles, "seasons") else 0
                self.debug_logger.log(
                    level="INFO", operation="get_titles", service=self.service, context={"titles": titles_info}
                )

        metadata = TitleMetadata(
            self.tmdb_id,
            self.imdb_id,
            self.tvdb_id,
            self.anilist_id,
            cache=service.cache_identity(),
            service=self.service,
            anime=service.ANIME,
            metadata_provider=service.METADATA_PROVIDER,
            daily=service.DAILY,
            force_daily=self.daily,
            log=self.log,
        )
        titles = metadata.prepare(
            titles, enrich=self.enrich, tvdb_order=self.tvdb_order, continuous=self.continuous_episodes
        )

        console.print(Padding(title_rule(f"{titles.__class__.__name__}: {titles}"), (1, 2)))
        print_listing(titles.tree(verbose=list_titles))

        if list_titles:
            return self.outcome()

        if self.export and isinstance(titles, Series):
            # before --select-titles and -w drop titles, so a whole season can be told from part of one
            self.export.namer.seasons = season_episodes(titles)

        if select_titles and isinstance(titles, Movies) and len(titles) > 1:
            self.vaults.wait_loaded()
            console.print(Padding(Rule("[rule.text]Select Titles"), (1, 2)))

            selection_start = time.monotonic()
            selected_idx = select_multiple(
                [str(movie) for movie in titles],
                minimal_count=1,
                page_size=8,
                return_indices=True,
            )
            if not selected_idx:
                console.print(Padding(":x: Selection Cancelled...", (0, 5, 1, 5)))
                return self.outcome()
            start_time += time.monotonic() - selection_start

            keep = set(selected_idx)
            for i in range(len(titles) - 1, -1, -1):
                if i not in keep:
                    del titles[i]

            console.print(Padding(f"[text]Total selected: {len(titles)}[/]", (0, 5)))

        # Enables manual selection for Series when --select-titles is set
        if select_titles and isinstance(titles, Series):
            self.vaults.wait_loaded()
            console.print(Padding(Rule("[rule.text]Select Titles"), (1, 2)))

            selection_titles = []
            dependencies: dict[int, list[int]] = {}
            original_indices = {}

            current_season = None
            current_season_header_idx = -1

            unique_seasons = {t.season for t in titles}
            multiple_seasons = len(unique_seasons) > 1

            # Build selection options
            for i, t in enumerate(titles):
                # Insert season header only if multiple seasons exist
                if multiple_seasons and t.season != current_season:
                    current_season = t.season
                    header_text = f"Season {t.season}"
                    selection_titles.append(header_text)
                    current_season_header_idx = len(selection_titles) - 1
                    dependencies[current_season_header_idx] = []

                display_name = ((t.name[:30].rstrip() + "...") if len(t.name) > 30 else t.name) if t.name else None

                prefix = " " if multiple_seasons else ""
                part_label = f".{t.part}" if t.part is not None else ""
                option_text = f"{prefix}{t.number}{part_label}" + (f". {display_name}" if t.name else "")

                selection_titles.append(option_text)
                current_ui_idx = len(selection_titles) - 1

                original_indices[current_ui_idx] = i

                if current_season_header_idx != -1:
                    dependencies[current_season_header_idx].append(current_ui_idx)

            selection_start = time.monotonic()

            selected_ui_idx = select_multiple(
                selection_titles,
                minimal_count=1,
                page_size=8,
                return_indices=True,
                dependencies=dependencies,
                collapse_on_start=multiple_seasons,
            )

            if not selected_ui_idx:
                console.print(Padding(":x: Selection Cancelled...", (0, 5, 1, 5)))
                return self.outcome()

            selection_end = time.monotonic()
            start_time += selection_end - selection_start

            selected_idx = []
            for idx in selected_ui_idx:
                if idx in original_indices:
                    selected_idx.append(original_indices[idx])

            # Ensure indices are unique and ordered
            selected_idx = sorted(set(selected_idx))
            keep = set(selected_idx)

            for i in range(len(titles) - 1, -1, -1):
                if i not in keep:
                    del titles[i]

            if titles:
                count = len(titles)
                console.print(Padding(f"[text]Total selected: {count}[/]", (0, 5)))

        latest_keys = latest_episode_keys(titles, latest_episode, latest_episodes)
        if latest_keys:
            picked = ", ".join(f"S{season:02}E{number:02}" for season, number in latest_keys)
            self.log.info(f"Latest episode mode: Selecting {picked}")
            # replaces -w; a base SxE key selects every part of a split episode
            wanted = [f"{season}x{number}" for season, number in latest_keys]

        from unshackle.core.download_archive import DownloadArchive, archive_entries

        archive = (
            DownloadArchive(self.archive_cache or config.directories.cache, self.archive_scope)
            if skip_existing and self.archive_scope != "api-unowned"
            else None
        )
        archive_options = {
            "sample": sample,
            "skip_dl": skip_dl,
            "no_mux": no_mux,
            "video_only": video_only,
            "audio_only": audio_only,
            "subs_only": subs_only,
            "chapters_only": chapters_only,
            "no_video": no_video,
            "no_audio": no_audio,
            "no_subs": no_subs,
            "no_chapters": no_chapters,
            "no_attachments": no_attachments,
            "audio_description_only": audio_description_only,
            "forced_subs_only": forced_subs_only,
            "cdm_only": cdm_only,
            "list_": list_,
            "list_titles": list_titles,
            "skip_subtitle_errors": skip_subtitle_errors,
            "generate_dv": generate_dv,
        }

        strip_sdh = config.subtitle.get("strip_sdh", True)
        if strip_sdh not in (True, False, "replace"):
            self.log.warning(f"subtitle.strip_sdh {strip_sdh!r} is not true, false or replace, using true")
            strip_sdh = True

        selection = TrackSelection(
            quality=quality,
            vcodec=vcodec,
            acodec=acodec,
            vbitrate=vbitrate,
            abitrate=abitrate,
            vbitrate_min=vbitrate_min,
            vbitrate_max=vbitrate_max,
            abitrate_min=abitrate_min,
            abitrate_max=abitrate_max,
            range_=range_,
            generated_dv_bases=generated_dv_bases,
            channels=channels,
            no_atmos=no_atmos,
            lang=lang,
            v_lang=v_lang,
            a_lang=a_lang,
            s_lang=s_lang,
            video_excl=video_excl,
            audio_excl=audio_excl,
            s_lang_excl=s_lang_excl,
            fsl_excl=fsl_excl,
            forced_s_lang=forced_s_lang,
            require_audio=require_audio,
            require_video=require_video,
            require_subs=require_subs,
            forced_subs=forced_subs,
            forced_subs_only=forced_subs_only,
            exact_lang=exact_lang,
            video_only=video_only,
            audio_only=audio_only,
            subs_only=subs_only,
            chapters_only=chapters_only,
            no_subs=no_subs,
            no_audio=no_audio,
            no_chapters=no_chapters,
            no_video=no_video,
            no_attachments=no_attachments,
            audio_description=audio_description,
            audio_description_only=audio_description_only,
            worst=worst,
            best_available=best_available,
            generate_dv=generate_dv,
        )

        wanted = WantedKeys(wanted or ())
        post_script_pending: dict[Any, int] = {}
        for candidate in titles:
            if title_wanted(candidate, wanted):
                key = post_script_group(candidate)
                post_script_pending[key] = post_script_pending.get(key, 0) + 1
        post_script_last: dict[Any, dict[Path, dict[str, str]]] = {}
        post_script_folders: list[Path] = []
        post_script_sample: dict[str, str] = {}
        wanted_total = sum(post_script_pending.values())

        def settle_post_script_group(title: Any) -> None:
            """Count one title of its group as done; send the season event after the last one."""
            group_key = post_script_group(title)
            post_script_pending[group_key] = post_script_pending.get(group_key, 1) - 1
            if post_script_pending[group_key] <= 0:
                for folder, context in post_script_last.get(group_key, {}).items():
                    dispatch("success", "season", season_context(context, folder), postscript)

        def dispatch_failure(title: Title_T, e: BaseException) -> None:
            """Send the failure event of a title, unless a closed terminal stops the run. A fault never replaces ``e``."""
            if process_exit.hung_up(e):
                return
            try:
                context = build_context(
                    title,
                    service=self.service,
                    ids=metadata.post_script_ids(),
                    error=mask_content_keys(f"{type(e).__name__}: {e.reason if isinstance(e, RunStopped) else e}"),
                )
                dispatch("failure", "file", context, postscript)
            except Exception as fault:  # noqa: BLE001
                self.log.warning(f"Failure post-script of {title} did not run: {type(fault).__name__}: {fault}")

        def skip_title(title: Any, reason: str, kind_only: bool = False) -> None:
            """Skip a title that has no track the selection asks for, and report it to the API job.

            Only a kind-only Skip skips without --skip-missing; any other miss stops the run. A run with one
            title always stops, because it has nothing else to download.
            """
            if wanted_total <= 1 or not (kind_only or skip_missing):
                stop = f"{title}: {reason}"
                self.log.error(stop)
                raise RunStopped(stop)
            self.skipped_titles.append(SkippedTitle(title=str(title), reason=reason))
            if progress_sink:
                progress_sink({"skipped_titles": list(self.skipped_titles)})
            self.log.warning(f"Skipping {title}: {reason}")
            if not mux_skipped(no_mux, title):
                settle_post_script_group(title)

        header_music = titles if isinstance(titles, Music) else None

        def redraw_header(audio: Sequence[Audio]) -> None:
            """Draw the release header again, once, when the first chosen audio track changes its Quality row."""
            nonlocal header_music
            if header_music is not None and audio:
                if header := MusicRenderer().redraw_header(header_music, audio):
                    print_listing(header)
                header_music = None

        downloaded = 0
        for i, title in enumerate(self.title_turns(titles, service)):
            if not title_wanted(title, wanted):
                continue
            if max_downloads and downloaded >= max_downloads:
                self.log.info(f"Reached --max-downloads {max_downloads}: stopping before {title}")
                break
            published = len(self.completed_files)

            if progress_sink:
                if isinstance(title, Episode):
                    progress_sink(
                        {
                            "title": title.title,
                            "current_title": f"S{title.season or 0:02}E{title.number or 0:02}"
                            + (f".{title.part}" if title.part is not None else ""),
                        }
                    )
                else:
                    progress_sink({"title": getattr(title, "name", None) or str(title)})

            heading = f"Track {title.listing_number[1]:02}: {title.name}" if isinstance(title, Song) else str(title)
            console.print(Padding(title_rule(heading), (1, 2)))

            metadata.search(title, listing=list_ or list_titles)

            if slow and i != 0:
                delay = random.randint(slow[0], slow[1])
                spinner = Spinner("dots", text=f"Delaying by {delay} seconds...")
                with SyncLive(Padding(spinner, (0, 5)), console=console, refresh_per_second=12.5, transient=True):
                    for seconds_left in range(delay, 0, -1):
                        spinner.update(text=f"Delaying by {seconds_left} seconds...")
                        time.sleep(1)

            with console.status("Subscribing to events...", spinner="dots"):
                events.reset()
                events.subscribe(events.Types.SEGMENT_DOWNLOADED, service.on_segment_downloaded)
                events.subscribe(events.Types.TRACK_DOWNLOADED, service.on_track_downloaded)
                events.subscribe(events.Types.TRACK_DECRYPTED, service.on_track_decrypted)
                events.subscribe(events.Types.TRACK_REPACKED, service.on_track_repacked)
                events.subscribe(events.Types.TRACK_MULTIPLEX, service.on_track_multiplex)

            tracks_label = "Getting Remote Tracks..." if self.is_remote else "Getting Tracks..."
            tracks_spinner = Spinner("dots", text=tracks_label)
            with SyncLive(Padding(tracks_spinner, (0, 5)), console=console, refresh_per_second=12.5, transient=True):
                try:
                    load_tracks(
                        service,
                        title,
                        enrichment=metadata.enrichment,
                        workers=workers,
                        on_probe=partial(tracks_spinner.update, text="Probing HDR10 tracks for HDR10+..."),
                    )
                except Exception as e:
                    if self.debug_logger:
                        self.debug_logger.log_error(
                            "get_tracks", e, service=self.service, context={"title": str(title)}
                        )
                    raise

                if self.debug_logger:
                    tracks_info = {
                        "title": str(title),
                        "video_tracks": len(title.tracks.videos),
                        "audio_tracks": len(title.tracks.audio),
                        "subtitle_tracks": len(title.tracks.subtitles),
                        "has_chapters": bool(title.tracks.chapters),
                        "videos": [
                            {
                                "codec": str(v.codec),
                                "resolution": f"{v.width}x{v.height}" if v.width and v.height else "unknown",
                                "bitrate": v.bitrate,
                                "range": str(v.range),
                                "language": str(v.language) if v.language else None,
                                "drm": [drm_type_name(d) for d in v.drm] if v.drm else [],
                            }
                            for v in title.tracks.videos
                        ],
                        "audio": [
                            {
                                "codec": str(a.codec),
                                "bitrate": a.bitrate,
                                "channels": a.channels,
                                "language": str(a.language) if a.language else None,
                                "descriptive": a.descriptive,
                                "drm": [drm_type_name(d) for d in a.drm] if a.drm else [],
                            }
                            for a in title.tracks.audio
                        ],
                        "subtitles": [
                            {
                                "codec": str(s.codec),
                                "language": str(s.language) if s.language else None,
                                "forced": s.forced,
                                "sdh": s.sdh,
                                "cc": s.cc,
                            }
                            for s in title.tracks.subtitles
                        ],
                    }
                    self.debug_logger.log(
                        level="INFO", operation="get_tracks", service=self.service, context=tracks_info
                    )

            if dedupe_codecs := config.subtitle.get("dedupe_codecs"):
                codecs = map(SUBTITLE_CODEC.convert, dedupe_codecs)
                title.tracks.dedupe_subtitle_codecs([c for c in codecs if isinstance(c, Subtitle.Codec)])

            to_strip = prepare_strip(title.tracks, title.tracks.subtitles, strip_sdh)

            if real_video_bitrate:
                with console.status("Probing real video bitrates...", spinner="dots"):
                    apply_real_bitrates(
                        title.tracks.videos,
                        service.session,
                        log=self.log,
                        group_key=lambda t: (t.codec, t.range),
                    )

            if real_audio_bitrate:
                with console.status("Probing real audio bitrates...", spinner="dots"):
                    apply_real_bitrates(
                        title.tracks.audio,
                        service.session,
                        log=self.log,
                        group_key=lambda t: (t.codec, t.channels, str(t.language), t.descriptive),
                    )

            with console.status("Sorting tracks by language and bitrate...", spinner="dots"):
                audio_priority = config.audio.get("language_priority") or []
                subtitle_priority = config.subtitle.get("language_priority") or []

                title.tracks.sort_videos(
                    by_language=resolve_sort_langs(v_lang or lang, title.language, exact=exact_lang),
                    exact_match=exact_lang,
                )
                title.tracks.sort_audio(
                    by_language=resolve_sort_langs(
                        [*audio_priority, *(a_lang or lang)], title.language, exact=exact_lang
                    ),
                    codec_priority=config.audio.get("codec_priority"),
                    exact_match=exact_lang,
                )
                title.tracks.sort_subtitles(
                    by_language=resolve_sort_langs(
                        [*subtitle_priority, *(s_lang or [])], title.language, exact=exact_lang
                    ),
                    type_priority=config.subtitle.get("type_priority"),
                    group_by=config.subtitle.get("group_by"),
                    exact_match=exact_lang,
                )

            music = isinstance(title, Song)
            if list_:
                redraw_header([audio for audio in title.tracks.audio if not acodec or audio.codec in acodec])
                available_tracks, _ = title.tracks.tree(music=music)
                print_listing(listing_panel(available_tracks, "Available Tracks"))
                continue

            if no_proxy_download and any(service.session.proxies.values()):
                console.log("Bypassing proxy for downloads as --no-proxy-download was used...")
            elif proxy_download:
                console.log(f"Using a separate proxy for downloads: {mask_proxy(proxy_download)}")

            listed = list(title.tracks)
            outcome = self.select_licensable(selection, title, service)
            for track in listed:
                if isinstance(outcome, Skip) or track not in title.tracks:
                    track.take_playlist(None)
            if isinstance(outcome, Skip):
                skip_title(title, outcome.reason, outcome.kind_only)
                continue
            redraw_header(title.tracks.audio)
            range_ = outcome.ranges

            receipt_entries = archive_entries(self.service, title, archive_options) if archive else []
            if archive and receipt_entries and not force and archive.contains(receipt_entries):
                self.already_present.append(
                    {
                        "service": self.service,
                        "title_id": title.id,
                        "title": str(title),
                        "reason": "already_present",
                        "variants": [
                            {"quality": entry.quality, "range": entry.range, "codec": entry.codec}
                            for entry in receipt_entries
                        ],
                    }
                )
                self.log.info(f"Already present in completion archive: {title}")
                for track in title.tracks:
                    track.take_playlist(None)
                if progress_sink:
                    progress_sink({"already_present": list(self.already_present)})
                settle_post_script_group(title)
                continue

            selected_tracks, tracks_progress_callables = title.tracks.tree(add_progress=True, music=music)

            log_event(
                "track_select",
                level="INFO",
                message=(
                    f"Selected {len(title.tracks.videos)} video, {len(title.tracks.audio)} audio, "
                    f"{len(title.tracks.subtitles)} subtitle track(s)"
                ),
                context={
                    "videos": [
                        f"{v.codec} {v.range} {v.height}p {v.bitrate}bps {v.language}" for v in title.tracks.videos
                    ],
                    "audio": [
                        f"{a.codec} {a.language} {getattr(a, 'channels', None)}ch {a.bitrate}bps"
                        for a in title.tracks.audio
                    ],
                    "subtitles": [f"{s.codec} {s.language}" for s in title.tracks.subtitles],
                },
            )

            if progress_sink is not None:
                from unshackle.core.api.progress import build_job_progress_callables

                tracks_progress_callables = build_job_progress_callables(
                    list(title.tracks), tracks_progress_callables, progress_sink
                )

            download_table = Table.grid()
            download_table.add_row(selected_tracks)

            server_cdm_type = None
            if self._remote_service and self._remote_service.key_arrival.needs_no_cdm:
                server_cdm_type = self._remote_service.server_cdm_type
                self.cdm = cdm_type_stub(server_cdm_type)
                if self._remote_service.key_arrival is KeyArrival.EXPORT:
                    self.log.info("Using keys from the export; no CDM required")
                elif source := no_cdm_source([*title.tracks.videos, *title.tracks.audio], self.server_drm_types):
                    self.log.info(f"Using {source}; no local CDM required")
                else:
                    self.log.info(f"Using server CDM ({cdm_label(self.cdm)}); no local CDM required")

            if not server_cdm_type:
                self.follow_cdm_client()
                self.preselect_cdm(title.tracks.videos)

            title_all_drm = all_drm and not server_cdm_type
            if all_drm and server_cdm_type and DOWNLOAD_ALL_DRM.is_set():
                DOWNLOAD_ALL_DRM.clear()
                self.log.warning("--all-drm is ignored: the server CDM licenses this session with one DRM system")
            if title_all_drm:
                heights = {track.height for track in title.tracks.videos if track.height} or {None}
                for system, name in (("widevine", "Widevine"), ("playready", "PlayReady")):
                    system_cdms = [self.cdm_for(system, height) for height in heights]
                    if not all(cdm_system(system_cdm) == system for system_cdm in system_cdms):
                        hint = (
                            "drop --cdm, which selects one device"
                            if self.cdm_override
                            else f"set cdm.{self.service}.{system}"
                        )
                        raise click.ClickException(f"--all-drm needs a {name} CDM for {self.service}: {hint}")
                    if is_remote_cdm(system_cdms[0]) and name not in self.keys.all_drm_warned:
                        self.keys.all_drm_warned.add(name)
                        self.log.warning(f"The {name} CDM is remote and can answer with cached content keys")

            prepare_drm_for = partial(self.keys.licence_for, title=title, table=download_table, all_drm=title_all_drm)
            self.keys.take_server_keys(title)

            if sample and not skip_dl:
                whole_files = [
                    track
                    for track in (*title.tracks.videos, *title.tracks.audio)
                    if not track.can_sample(track.session or service.session)
                ]
                if whole_files:
                    raise click.ClickException(
                        f"--sample cannot cut {len(whole_files)} track(s) of {title}: "
                        f"{self.service} gives each one as one file with no segment index."
                    )

            disk_check = None if skip_dl or sample else DiskCheck(title.tracks, self.log.warning)

            subtitle_output_mode = config.subtitle.get("output_mode", "mux")
            sidecar_format = config.subtitle.get("sidecar_format", "srt")
            skip_subtitle_mux = subtitle_output_mode == "sidecar" and (title.tracks.videos or title.tracks.audio)
            sidecar_output = subtitle_output_mode in ("sidecar", "both") and not no_mux
            sidecar_original_paths: dict[str, Path] = {}
            sidecar_files: dict[Path, list[Path]] = {}
            early_subtitles = EarlySubtitles(
                title.tracks.subtitles,
                partial(
                    prepare_subtitles,
                    title.tracks,
                    sub_format=sub_format,
                    sample=sample,
                    to_strip=to_strip,
                    ass_style=ass_style,
                    originals=sidecar_original_paths if sidecar_output and sidecar_format == "original" else None,
                    log=self.log,
                ),
            )
            stream_mux = None
            if (
                isinstance(title, (Movie, Episode))
                and not skip_dl
                and not no_mux
                and streamable(
                    title.tracks,
                    downloads=downloads,
                    split_audio=split_audio,
                    merge_video=merge_video,
                    hybrid=Video.Range.HYBRID in range_,
                    subtitles_last=skip_subtitle_errors,
                )
            ):
                try:
                    stream_mux = StreamMux(
                        [*title.tracks.videos, *title.tracks.audio],
                        [] if skip_subtitle_mux else title.tracks.subtitles,
                        early_subtitles.files,
                    )
                except OSError as e:
                    self.log.debug(f"Muxing with mkvmerge after the download: {e}")

            dl_start_time = time.monotonic()

            try:
                with (
                    early_subtitles,
                    SyncLive(Padding(download_table, (1, 5)), console=console, refresh_per_second=10),
                ):

                    def download_track(
                        track: AnyTrack,
                        i: int,
                        *,
                        title: Title_T,
                        prepare_drm_for: Callable[[AnyTrack], partial],
                        progress_callables: list[partial],
                        disk_check: DiskCheck | None,
                        early_subtitles: EarlySubtitles,
                        stream_mux: StreamMux | None,
                        licence_only: bool = False,
                    ) -> None:
                        if licence_only and isinstance(track, Subtitle) and not track.drm:
                            return
                        # read before the download, whose decrypt of a held-key DRM clears track.drm
                        held = next((drm for drm in track.drm or [] if held_key(drm)), None)
                        progress = progress_callables[i]
                        track.download(
                            session=track.session or service.session,
                            no_proxy_download=no_proxy_download,
                            proxy_download=proxy_download,
                            prepare_drm=prepare_drm_for(track),
                            cdm=self.cdm,
                            max_workers=workers,
                            adaptive_workers=adaptive_workers,
                            progress=partial(without_skip_states, progress) if licence_only else progress,
                            on_segments=disk_check.add_segments if disk_check and not licence_only else None,
                            fairplay_bridge=service.fairplay_bridge() is not None,
                            on_merge=stream_mux.on_merge if stream_mux and not licence_only else None,
                        )
                        if licence_only:
                            return
                        if self.export:
                            self.export.record(title, track, held)
                        early_subtitles.downloaded(track)
                        if stream_mux:
                            stream_mux.downloaded(track)

                    def on_subtitle_skipped(track: Subtitle, *, title: Title_T) -> None:
                        lang = str(track.language)
                        self.log.warning(f"Subtitle {lang} failed to download, skipping it.")
                        self.skipped_subtitles.append(SkippedSubtitle(id=track.id, language=lang, title=str(title)))
                        try:
                            title.tracks.subtitles.remove(track)
                        except ValueError:
                            self.log.debug(f"Skipped subtitle {track.id} was already absent from the track list.")

                    skipped_before = len(self.skipped_subtitles)
                    grow_session_pool(service.session, downloads * (workers or default_max_workers()))
                    run_one = partial(
                        download_track,
                        title=title,
                        prepare_drm_for=prepare_drm_for,
                        progress_callables=tracks_progress_callables,
                        disk_check=disk_check,
                        early_subtitles=early_subtitles,
                        stream_mux=stream_mux,
                    )
                    if (license_first or service.LICENSE_FIRST) and not skip_dl:
                        license_before_download(
                            title.tracks,
                            downloads,
                            partial(run_one, licence_only=True),
                            service.on_track_downloaded,
                            skip_subtitle_errors=skip_subtitle_errors,
                        )
                    download_tracks_in_passes(
                        title.tracks,
                        downloads,
                        run_one,
                        skip_subtitle_errors=skip_subtitle_errors,
                        on_subtitle_skipped=partial(on_subtitle_skipped, title=title),
                    )

                    for attachment in title.tracks.attachments:
                        attachment.download(
                            attachment.session or service.session,
                            no_proxy_download=no_proxy_download,
                            proxy_download=proxy_download,
                        )

                    if (
                        len(self.skipped_subtitles) > skipped_before
                        and not title.tracks.videos
                        and not title.tracks.audio
                        and not title.tracks.subtitles
                    ):
                        self.log.warning(
                            f"{title}: all subtitles were skipped and no video or audio was "
                            "downloaded - nothing was produced for this title."
                        )

            except KeyboardInterrupt:
                if stream_mux:
                    stream_mux.cancel("the download was cancelled")
                console.print(Padding(":x: Download Cancelled...", (0, 5, 1, 5)))
                log_event(
                    "download_tracks",
                    level="WARNING",
                    service=self.service,
                    message="Download cancelled by user",
                    context={"title": str(title)},
                )
                self.keys.wait_vault_writes()
                if self.export:
                    self.export.log_summary()
                return self.outcome()
            except Exception as e:  # noqa
                if stream_mux:
                    stream_mux.cancel("the download failed")
                # Reported and swallowed (no re-raise): cli_result exits 1 on it, and the API
                # worker reads it from the outcome rather than completing with no output.
                self.download_error = e
                console.print(Padding(Group(*map(escape, self.failure_lines(e))), (1, 5)))
                if not isinstance(e, click.ClickException) and not retries_exhausted(e):
                    console.print_exception()

                if self.debug_logger:
                    self.debug_logger.log_error(
                        "download_tracks",
                        e,
                        service=self.service,
                        context={
                            "title": str(title),
                            "error_type": type(e).__name__,
                            "tracks_count": len(title.tracks),
                            "returncode": getattr(e, "returncode", None),
                        },
                    )

                dispatch_failure(title, e)
                self.keys.wait_vault_writes()
                if self.export:
                    self.export.log_summary()
                return self.outcome()
            except BaseException:
                if stream_mux:
                    stream_mux.cancel("the download failed")
                raise

            with early_subtitles:
                self.keys.wait_vault_writes()
                if self.export:
                    self.export.log_title(title)

            if skip_dl:
                console.log("Skipped downloads as --skip-dl was used...")
            else:
                self.title_failure = partial(dispatch_failure, title)
                dl_time = time_elapsed_since(dl_start_time)
                console.print(Padding(f"Track downloads finished in [progress.elapsed]{dl_time}[/]", (0, 5)))

                with console.status("Converting Subtitles..."):
                    early_subtitles.finish()

                with console.status("Checking Subtitles for Fonts..."):
                    fonts: list[tuple[tuple[str, bool, bool], set[str]]] = []
                    for subtitle in [] if no_attachments else title.tracks.subtitles:
                        if subtitle.codec in (Subtitle.Codec.SubStationAlpha, Subtitle.Codec.SubStationAlphav4):
                            fonts += Subtitle.used_fonts(subtitle.path.read_text("utf8")).items()

                    font_count, missing_fonts = self.attach_subtitle_fonts(fonts, title)

                    if font_count:
                        self.log.info(f"Attached {font_count} font files for the Subtitles")

                    if missing_fonts and sys.platform != "win32":
                        self.suggest_missing_fonts(missing_fonts)

                # Handle DRM decryption BEFORE repacking (must decrypt first!)
                drm_tracks = [track for track in title.tracks if track.drm]
                if drm_tracks:
                    with console.status("Decrypting tracks..."):
                        has_decrypted = False
                        for track in drm_tracks:
                            drm = track.get_drm_for_cdm(self.cdm)
                            if drm and hasattr(drm, "decrypt"):
                                self.keys.decrypt_verified(drm, track.path, prepare_drm_for(track), track=track)
                                if not own_cipher(drm):
                                    assert_fragments_decrypted(track.path)
                                    has_decrypted = True
                                events.emit(events.Types.TRACK_REPACKED, track=track)
                            else:
                                self.log.warning(
                                    f"No matching DRM found for track {track} with CDM type {type(self.cdm).__name__}"
                                )
                        if has_decrypted:
                            self.log.info("Decrypted tracks")

                if not no_subs and not service.NO_SUBTITLES and not video_only and not no_video:
                    for video_track_n, video_track in enumerate(title.tracks.videos):
                        has_manifest_cc = bool(getattr(video_track, "closed_captions", None))
                        has_eia_cc = (
                            not has_manifest_cc
                            and not title.tracks.subtitles
                            and any(
                                x.get("codec_name", "").startswith("eia_")
                                for x in ffprobe(video_track.path).get("streams", [])
                            )
                        )
                        if not has_manifest_cc and not has_eia_cc:
                            continue

                        with console.status(f"Checking Video track {video_track_n + 1} for Closed Captions..."):
                            try:
                                cc_lang = (
                                    Language.get(video_track.closed_captions[0]["language"])
                                    if has_manifest_cc and video_track.closed_captions[0].get("language")
                                    else title.language or video_track.language
                                )
                                if strip_sdh == "replace" and matching_languages(
                                    cc_lang, [s.language for s in title.tracks.subtitles if not s.forced], exact=True
                                ):
                                    self.log.info(
                                        f"Skipped the Closed Captions of Video track {video_track_n + 1}: "
                                        f"a {cc_lang} subtitle is already there"
                                    )
                                    continue
                                cc = video_track.ccextractor(
                                    track_id=f"ccextractor-{video_track.id}",
                                    out_path=config.directories.temp
                                    / config.filenames.subtitle.format(
                                        id=f"ccextractor-{video_track.file_id}", language=cc_lang
                                    ),
                                    language=cc_lang,
                                    original=False,
                                )
                            except OSError:
                                self.log.error(
                                    "Cannot extract Closed Captions as the ccextractor executable was not found..."
                                )
                                break
                            if not cc:
                                self.log.info(f"No Closed Captions were found in Video track {video_track_n + 1}")
                                continue
                            cc.cc = True
                            title.tracks.add(cc)
                            self.log.info(f"Extracted a Closed Caption from Video track {video_track_n + 1}")
                            strip_or_drop(title.tracks, prepare_strip(title.tracks, [cc], strip_sdh), self.log)

                # Now repack the decrypted tracks
                if progress_sink and any(getattr(t, "needs_repack", False) for t in title.tracks):
                    progress_sink({"phase": "repackaging", "progress": 92.0, "active_tracks": []})
                with console.status("Repackaging tracks with FFMPEG..."):
                    has_repacked = False
                    # Video tracks whose VUI was folded into the repack pass; skipped in the VUI loop below.
                    vui_folded = set()
                    for track in title.tracks:
                        if track.needs_repack:
                            bsf = track.vui_bsf() if isinstance(track, Video) else None
                            if track.repackage(bsf_v=bsf):
                                vui_folded.add(id(track))
                            has_repacked = True
                            events.emit(events.Types.TRACK_REPACKED, track=track)
                            if has_encrypted_sample_entry(track.path):
                                self.log.warning(f"Track {track.id} still has an encrypted sample entry after repack")
                    if has_repacked:
                        self.log.info("Repacked one or more tracks with FFMPEG")

                with console.status("Normalizing video VUI..."):
                    for track in title.tracks.videos:
                        if id(track) in vui_folded:
                            continue
                        try:
                            track.normalize_vui()
                        except Exception as e:  # noqa: BLE001
                            self.log.warning(f"VUI normalization skipped for {track.id}: {e}")

                remux_music_tracks(title, self.log, sample)

                placement = Placement(
                    title,
                    root=self.output_dir or config.directories.downloads,
                    no_folder=no_folder,
                    no_source=no_source,
                    sample=bool(sample),
                )
                skip_mux = mux_skipped(no_mux, title)
                kept_audio = [] if skip_mux else take_unmuxable_audio(title.tracks)
                if kept_audio and not title.tracks:
                    title.tracks.audio = kept_audio
                    kept_audio = []
                    skip_mux = True

                if skip_mux:
                    for video in title.tracks.videos:
                        if video.dv_compatible_bitstream and video.path:
                            settle_dv_box(video.path)
                    sample_track = next(iter(title.tracks.videos or title.tracks.audio or title.tracks.subtitles), None)
                    final_dir = placement.folder(
                        MediaInfo.parse(sample_track.path)
                        if placement.has_title_folder
                        and sample_track
                        and sample_track.path
                        and sample_track.path.exists()
                        else None
                    )
                    for track in title.tracks:
                        if not (track.path and track.path.exists()):
                            continue
                        fix_data_reference_indexes(track.path)
                        final_path = placement.track_file(final_dir, track, MediaInfo.parse(track.path))
                        shutil.move(track.path, final_path)
                        self.completed_files.append(final_path)
                        self.log.debug(f"Saved: {final_path.name}")
                elif isinstance(title, (Movie, Episode)):
                    sidecar_subtitles = (
                        [s for s in title.tracks.subtitles if s.path and s.path.exists()] if sidecar_output else []
                    )
                    try:
                        outputs, mux_sidecars = mux_title(
                            title,
                            placement,
                            log=self.log,
                            service_tag=self.service,
                            split_audio=split_audio,
                            merge_video=merge_video,
                            audio_expected=not video_only and not no_audio,
                            skip_subtitles=bool(skip_subtitle_mux),
                            quality=quality,
                            range_=range_,
                            vcodec=vcodec,
                            generate_dv=generate_dv,
                            progress_sink=progress_sink,
                            write_sidecars=partial(
                                self.output_subtitle_sidecars,
                                sidecar_subtitles,
                                sidecar_format=sidecar_format,
                                original_paths=sidecar_original_paths or None,
                            )
                            if sidecar_subtitles
                            else None,
                            stream_mux=stream_mux,
                        )
                    except RunStopped as stopped:
                        self.log.error(stopped.reason)
                        raise
                    sidecar_files.update(mux_sidecars)
                    for temp_path in sidecar_original_paths.values():
                        temp_path.unlink(missing_ok=True)
                else:
                    outputs = [
                        (track.path, placement.output_file(track.path, MediaInfo.parse(track.path)))
                        for track in title.tracks.audio
                        if track.path and track.path.exists()
                    ]

                if not skip_mux:
                    for muxed_path, final_path in outputs:
                        media_info = MediaInfo.parse(muxed_path)
                        final_path.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            os.replace(muxed_path, final_path)
                        except OSError:
                            if final_path.exists():
                                final_path.unlink()
                            shutil.move(muxed_path, final_path)
                        self.completed_files.append(final_path)
                        self.completed_files.extend(
                            p for p in sidecar_files.get(muxed_path, []) if p not in self.completed_files
                        )
                        for kept in kept_audio:
                            assert kept.path is not None
                            kept_path = placement.track_file(
                                final_path.parent, kept, MediaInfo.parse(kept.path), stem=final_path.stem
                            )
                            shutil.move(kept.path, kept_path)
                            self.completed_files.append(kept_path)
                            sidecar_files.setdefault(muxed_path, []).append(kept_path)
                            self.log.info(f"Saved {kept_path.name}: no muxer carries Audio Vivid")
                        kept_audio = []
                        tags.tag_file(
                            final_path,
                            title,
                            metadata.tmdb_id,
                            metadata.imdb_id,
                            metadata.tvdb_id,
                            metadata.anilist_id,
                            metadata.anime_hint(title),
                            prefer=metadata.provider_hint(title),
                            session=service.session,
                        )
                        if include_sample:
                            self.write_sample(final_path, title, media_info)
                        if isinstance(title, Song) and (lyrics_path := save_lyrics(title, final_path, self.log)):
                            sidecar_files.setdefault(muxed_path, []).append(lyrics_path)

                        post_script_context = build_context(
                            title,
                            media_info,
                            filepath=final_path,
                            sidecars=sidecar_files.get(muxed_path, []),
                            service=self.service,
                            ids=metadata.post_script_ids(),
                        )
                        dispatch("success", "file", post_script_context, postscript)
                        post_script_last.setdefault(post_script_group(title), {})[final_path.parent] = (
                            post_script_context
                        )
                        post_script_sample = post_script_context
                        if final_path.parent not in post_script_folders:
                            post_script_folders.append(final_path.parent)
                    settle_post_script_group(title)

                self.title_failure = None
                if archive and receipt_entries and not skip_mux and outputs:
                    archive.record(receipt_entries)

                title_dl_time = time_elapsed_since(dl_start_time)
                downloaded_label = "Track" if isinstance(title, Song) else "Title"
                console.print(
                    Padding(
                        f":tada: {downloaded_label} downloaded in [progress.elapsed]{title_dl_time}[/]!",
                        (0, 5, 1, 5),
                    )
                )

                if progress_sink:
                    progress_sink({"output_files": [str(p) for p in self.completed_files]})
            if skip_dl or len(self.completed_files) > published:
                downloaded += 1

            if service.login_cookies is not None:
                cookie_file = login.get_cookie_path(self.service, self.profile)
                if cookie_file:
                    login.save_cookies(cookie_file, service.login_cookies)

        self.keys.wait_vault_writes()
        service.close()

        if post_script_folders and post_script_sample:
            run_context = dict.fromkeys(post_script_sample, "")
            for folder in post_script_folders:
                run_context["folder"] = str(folder)
                dispatch("success", "run", run_context, postscript)

        if self.export:
            self.export.log_summary()
        if self.skipped_titles:
            if len(self.skipped_titles) == wanted_total:
                stop = f"Skipped all {wanted_total} titles"
                self.log.error(stop)
                raise RunStopped(stop)
            skipped = ", ".join(t["title"] for t in self.skipped_titles)
            self.log.warning(f"Skipped {len(self.skipped_titles)} of {wanted_total} titles: {skipped}")
        dl_time = time_elapsed_since(start_time)

        console.print(Padding(f"Processed all titles in [progress.elapsed]{dl_time}", (0, 5, 1, 5)))
        return self.outcome()

    def title_turns(self, titles: Iterable[Any], service: TitleSource) -> Iterator[Any]:
        """Yield each title, and free its tracks, with their parsed manifests, when the loop asks for the next one."""
        for title in titles:
            yield title
            title.tracks = Tracks()
            service.release_tracks(title)
            self.keys.first_windows.clear()

    def select_licensable(self, selection: TrackSelection, title: Title_T, service: TitleSource) -> Kept | Skip:
        """Select the tracks of ``title`` and load their deferred DRM.

        A selected video or audio track with no DRM that is FairPlay-only leaves the candidates and the selection runs
        again; each pass removes a track, so the loop ends. A FairPlay bridge hook keeps the HLS ones, as DASH has no
        bridge. So does an EXT-X-KEY tag that a DRM plugin licenses, unless the plugin needs a service callback that is
        missing; over --remote the server names the tags it licenses for the remote session, and keeps only an fMP4 track that
        decrypts whole with the content keys it sends, or an MPEG-TS or packed-audio track under its SAMPLE-AES tag.
        So does an identity SAMPLE-AES tag of an MPEG-TS or packed-audio playlist. An import has the keys of such a track in its export. A kind that loses each
        of its tracks skips the title.
        """
        hook = service.fairplay_bridge() is not None
        gate = service.key_arrival is not KeyArrival.EXPORT
        claimants = [plugin for plugin in plugins.plugins().values() if plugin.keyformats]
        remote = service.key_source is not None
        carried = service.server_keyformats if remote else carried_keyformats(service)
        own = {keyformat for p in claimants if p.licensing != "service" for keyformat in p.keyformats}
        claims, served_claims = (own, carried) if remote else (carried | own, frozenset())
        if hook:
            reason = "DASH has no FairPlay bridge"
        elif remote:
            reason = f"the server does not license this DRM for {self.service} in this remote session"
        else:
            reason = f"{self.service} has no FairPlay bridge hook"
            uncarried = [p for p in claimants if p.licensing == "service" and not carried & set(p.keyformats)]
            if uncarried:
                reason += f" or {', '.join(f'get_{p.id}_license' for p in uncarried)}"
        served_only: set[str] = set()

        def prepare(track: AnyTrack) -> bool:
            track.load_drm_if_needed(service)
            left = (
                gate
                and isinstance(track, (Video, Audio))
                and (not hook or track.descriptor is Track.Descriptor.DASH)
                and not track.drm
                and fairplay_only(track, service.session, claims, served_claims)
            )
            if left and served_claims and not fairplay_only(track, service.session, claims | served_claims):
                served_only.add(track.id)
            return left

        candidates = Tracks(title.tracks)
        probed: dict[str, bool] = {}
        while True:
            outcome = selection.select(title, service.NO_SUBTITLES)
            if isinstance(outcome, Skip):
                break
            if pending := [track for track in title.tracks if track.id not in probed]:
                with ThreadPoolExecutor(min(16, len(pending))) as pool:
                    probed.update(zip((track.id for track in pending), pool.map(prepare, pending), strict=True))
            if not any(probed[track.id] for track in title.tracks):
                break
            title.tracks = Tracks(candidates)
            title.tracks.videos = [video for video in title.tracks.videos if not probed.get(video.id)]
            title.tracks.audio = [audio for audio in title.tracks.audio if not probed.get(audio.id)]
        left_out = [track for track in candidates if probed.get(track.id)]
        if served_only:
            undecryptable = "--remote cannot decrypt the key tags of their playlists"
            reason = undecryptable if {t.id for t in left_out} <= served_only else f"{reason}, or {undecryptable}"
        if left_out:
            count = len(left_out)
            self.log.info(f"Left out {count} FairPlay-only track{'s' * (count != 1)}: {reason}")
        if isinstance(outcome, Skip):
            return outcome
        for kind, track_type, tracks in (("video", Video, title.tracks.videos), ("audio", Audio, title.tracks.audio)):
            if not tracks and any(isinstance(track, track_type) for track in left_out):
                return Skip(f"Each selected {kind} track is FairPlay-only: {reason}")
        return outcome

    def write_sample(self, source: Path, title: Title_T, media_info: MediaInfo) -> None:
        """Cut a 60 second sample from a finished file into a ``Sample`` folder next to it.

        The sample starts 2 minutes in. A file shorter than 3 minutes gives its middle 60 seconds.
        mkvmerge cuts only Matroska: an MP4 (3D video, or audio Matroska cannot carry) gets no sample.
        """
        if source.suffix.lower() != ".mkv":
            self.log.warning(f"No sample for {source.name}: mkvmerge cuts only Matroska files")
            return
        duration = float(media_info.general_tracks[0].duration or 0) / 1000
        start: float
        start, end = DEFAULT_SAMPLE
        length = end - start
        if duration < end:
            start = max(0.0, (duration - length) / 2)
        source = source.absolute()
        output = source.parent / SAMPLE_DIR / f"{sample_name(source.stem, title)}{source.suffix}"
        output.parent.mkdir(exist_ok=True)
        returncode = subprocess.run(
            [
                str(binaries.MKVToolNix),
                "-q",
                "-o",
                str(output),
                "--split",
                f"parts:{start:.3f}s-{start + length:.3f}s",
                source,
            ]
        ).returncode
        if returncode > 1 or not output.exists():
            self.log.warning(f"mkvmerge wrote no sample for {source.name}")

    @staticmethod
    def failure_lines(e: BaseException) -> list[str]:
        """Return the header and the one line that report a failed download.

        A ClickException is a deliberate stop with a message for the user, so it is reported
        without its type, and the caller prints no traceback for it. Neither does a request
        that failed on every retry: its line ends with its retry notes.
        """
        if isinstance(e, click.ClickException):
            line = e.format_message()
        else:
            line = f"{type(e).__name__}: {e}"
            if retries_exhausted(e):
                line += f", {'; '.join(e.__notes__)}"
            if free := low_free_space(e):
                line = line.removesuffix(".") + free
        return [":x: Download Failed...", f"   {line}"]

    def start_key_resolution(
        self,
        service: TitleSource,
        *,
        cdm_only: bool,
        vaults_only: bool,
        best_available: bool,
        export: ExportWriter | None,
    ) -> None:
        """Build the run's content-key resolution and make its verified decrypt the decrypt hook."""
        self.keys = ContentKeyResolver(
            self.vaults,
            self,
            service,
            self.service,
            source=self._remote_service,
            cdm_only=cdm_only,
            vaults_only=vaults_only,
            best_available=best_available,
            export=export.record if export else None,
            debug_logger=self.debug_logger,
        )
        verify.DECRYPT_HOOK = self.keys.decrypt_verified
        verify.EARLY_HOOK = self.keys.prove_first

    def cdm_for(self, system: str, quality: int | None = None) -> object | None:
        """Get the CDM for one DRM system, ``widevine``, ``playready`` or a DRM plugin id.

        A quality key that names one device applies to both DRM systems. When that device is for
        the other system, the ``widevine`` or ``playready`` config key selects the device. A plugin system
        that the config names no device of gets the plugin's default device.
        """
        cdm = self.get_cdm(self.service, self.profile, drm=system, quality=quality, same_system=True)
        if quality and cdm_system(cdm) != system:
            cdm = self.get_cdm(self.service, self.profile, drm=system, same_system=True)
        if cdm_system(cdm) != system and (name := default_device(system)):
            log_event("default_device", service=self.service, context={"system": system, "device": name})
            cdm = self.load_named_cdm(self.service, self.profile, name)
        return cdm

    def preselect_cdm(self, videos: Sequence[Video]) -> None:
        """Make the device of the run's DRM system for the highest video height the run device; a plugin DRM run keeps its."""
        if self.plugin_drm:
            return
        highest_quality = max((track.height for track in videos if track.height), default=0)
        system = cdm_system(self.cdm)
        if not highest_quality or not system:
            return
        quality_based_cdm = self.get_cdm(self.service, self.profile, drm=system, quality=highest_quality)
        if quality_based_cdm and quality_based_cdm != self.cdm:
            self.log.debug(
                f"Pre-selecting the {system} CDM for the highest quality {highest_quality}p of all video tracks"
            )
            self.cdm = quality_based_cdm

    @property
    def cdm_client(self) -> str | None:
        """The client kind the service reports in ``cdm_client``, read live; it keys the device of a ``cdm`` entry."""
        return reported_client(self.title_source)

    def follow_cdm_client(self) -> None:
        """Load the device for the client kind the service reports, when the kind changed since the last call.

        Over ``--remote`` only the licence device of dl follows: ``ctx.obj.cdm`` stays the first device of the
        remote session, which the stand-in device of the server describes.
        """
        client = self.cdm_client
        if self.cdm_override or client == self.followed_client:
            return
        self.followed_client = client
        cdm = self.load_run_cdm()
        if cdm is self.cdm:
            return
        if cdm:
            self.log_loaded_cdm(cdm, client)
        else:
            self.log.debug(f"The cdm entry of {self.service} gives no device for service client {client}")
        self.cdm = cdm
        if not self._remote_service and self.title_source and (ctx := self.title_source.ctx) and ctx.obj:
            ctx.obj.cdm = cdm

    def run_cdm_clients(self) -> tuple[str, ...]:
        """The client kinds of the service's ``cdm`` entry, without its credential profile names; none with ``--cdm``."""
        return () if self.cdm_override else service_clients(config.cdm, self.service, config.credentials)

    def run_plugin_drm(self, ctx: click.Context) -> str | None:
        """The DRM plugin of the run: the dl flag's, else the ``SOLE_DRM`` of the service.

        Over ``--remote`` the server's service list gives ``SOLE_DRM``, and a failed list leaves its error to the
        remote session create. An import reads it from a service that loads on this machine.
        """
        flag = ctx.params.get("plugin_drm")
        if not self.is_remote and not Services.is_import(ctx):
            return check_plugin_drm(Services.load(self.service), flag)
        if flag:
            return flag
        if not self.is_remote:
            return getattr(ensure_loaded(self.service), "SOLE_DRM", None)
        return Services.remote_entry(ctx.params.get("server"), self.service).get("sole_drm")

    def load_run_cdm(self) -> Any:
        """The device of the run with no quality known, of the requested DRM plugin when there is one.

        Raises a ClickException when it does not load.
        """
        try:
            return self.cdm_for(self.plugin_drm) if self.plugin_drm else self.get_cdm(self.service, self.profile)
        except ValueError as e:
            if self.debug_logger:
                self.debug_logger.log_error("load_cdm", e, service=self.service)
            raise click.ClickException(f"Failed to load CDM, {e}") from None

    def log_loaded_cdm(self, cdm: Any, client: str | None = None) -> None:
        """Log the loaded device, with the service client kind that picked it."""
        cdm_info = cdm_summary(cdm)
        where = " Remote" if cdm_info["remote"] else ""
        level = cdm_info.get("security_level")
        tier = f" (L{level})" if isinstance(level, int) else f" ({level})" if level else ""
        picked = f" for service client {client}" if client else ""
        self.log.info(f"Loaded {cdm_info['drm_type']}{where} CDM{picked}: {cdm_info['device']}{tier}")
        log_event("load_cdm", level="INFO", service=self.service, context={"cdm": cdm_info, "cdm_client": client})

    def cdm_from_service_entry(self) -> bool:
        """Whether the service's own ``cdm`` entry named the loaded device, not ``--cdm`` or the ``default`` entry."""
        return (
            self.cdm is not None
            and not self.cdm_override
            and cdm_entry_names_device(ci_get(config.cdm, self.service), self.profile)
        )

    def get_cdm(
        self,
        service: str,
        profile: str | None = None,
        drm: str | None = None,
        quality: int | None = None,
        same_system: bool = False,
    ) -> Any:
        """
        Get CDM for a specified service (either Local or Remote CDM).
        Now supports quality-based selection when the caller gives a quality.
        With no ``drm``, an entry gives the DRM system that it lists first.
        With ``same_system``, a named device of another DRM system than ``drm`` gives None and does not load.
        Raises a ValueError if there is a problem getting a CDM.
        """
        # A per-request override (set by the REST API per job) takes precedence over the
        # global config, so a job can select a specific CDM device without mutating shared state.
        cdm_name = resolve_cdm_name(config.cdm, service, getattr(self, "cdm_override", None))
        if not cdm_name:
            return None

        if isinstance(cdm_name, dict):
            if quality and (key := quality_key(cdm_name, quality)):
                cdm_name = cdm_name[key]
                self.log.debug(f"Selected CDM for quality {quality}p by its quality key {key}: {cdm_name}")

            if isinstance(cdm_name, dict):
                cdm_name = choose_cdm(config.cdm, service, profile, drm, entry=cdm_name, client=self.cdm_client).device
                if not cdm_name:
                    return None

        if not isinstance(cdm_name, str):
            from unshackle.core.cdm import load_cdm

            return load_cdm(cdm_name, service_name=service)
        if same_system and device_system(cdm_name) not in (None, drm_system(drm)):
            return None
        return self.load_named_cdm(service, profile, cdm_name)

    def load_named_cdm(self, service: str, profile: str | None, cdm_name: str) -> Any:
        """The CDM of the device name ``cdm_name``, loaded once per service and profile."""
        from unshackle.core.cdm import load_cdm

        cdm_cache: dict[tuple[str, str | None, str], Any] = getattr(self, "_cdm_cache", {})
        self._cdm_cache = cdm_cache

        cache_key = (service, profile, cdm_name)
        if cache_key not in cdm_cache:
            cdm_cache[cache_key] = load_cdm(cdm_name, service_name=service)
        return cdm_cache[cache_key]
