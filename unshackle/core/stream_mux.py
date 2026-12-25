"""The mux of a title while its tracks download: FFmpeg copies each growing track file as boltcutter merges it.

mkvmerge cannot read a file that still grows, so FFmpeg writes the Matroska file from the engine merge outputs, and
mkvpropedit then writes what Tracks.mux tells mkvmerge: the title, the names, languages and flags, the chapters, the
attachments and the track statistics. The caller takes the file only when ``StreamMux.finish`` accepts it, and runs
mkvmerge otherwise.
"""

from __future__ import annotations

import contextlib
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from io import FileIO
from pathlib import Path
from typing import Any

from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.manifests.trim import child_boxes
from unshackle.core.tracks import Audio, Subtitle, Track, Tracks, Video
from unshackle.core.tracks.tracks import mkvmerge_tracks
from unshackle.core.utils.subprocess import ToolFailed, log_tool_run, run_tool, tool_reason

log = logging.getLogger("mux")

CODECS = (Video.Codec.AVC, Video.Codec.HEVC, Audio.Codec.AAC, Audio.Codec.AC3, Audio.Codec.EC3)
"""The codecs whose FFmpeg copy carries the packets and properties of the mkvmerge one."""
TAGS: dict[Video.Codec | Audio.Codec | None, str] = {Video.Codec.AVC: "avc1", Video.Codec.HEVC: "hvc1"}
"""The sample entry each video copy takes: the Matroska muxer of FFmpeg refuses the Dolby Vision ones (dvh1, dvhe)."""
SUBTITLE_SUFFIXES = (".srt", ".ass")
RESERVE = ["-metadata", f"title={'x' * 512}", "-metadata:s", f"title={'x' * 512}"]
"""Placeholder names that make room at the head of the file, so mkvpropedit sets the real ones in place: a track
list that grows past its space moves behind the clusters, where older readers do not look."""
CHUNK = 1 << 20
STALL = 30

TRACK_OPTIONS = {
    "--track-name": "name",
    "--language": "language",
    "--default-track": "flag-default",
    "--forced-track": "flag-forced",
    "--hearing-impaired-flag": "flag-hearing-impaired",
    "--visual-impaired-flag": "flag-visual-impaired",
    "--original-flag": "flag-original",
    "--color-transfer-characteristics": "color-transfer-characteristics",
}
"""The mkvmerge track options and the mkvpropedit property each one sets."""
SAME_OPTIONS = {"--compression": "0:none", "--sub-charset": "0:UTF-8"}
"""mkvmerge track options with the one value that the FFmpeg copy already gives."""
COLOUR = {
    "color_matrix_coefficients": ("color-matrix-coefficients",),
    "color_bits_per_channel": ("color-bits-per-channel",),
    "chroma_subsample": ("chroma-subsample-horizontal", "chroma-subsample-vertical"),
    "cb_subsample": ("cb-subsample-horizontal", "cb-subsample-vertical"),
    "chroma_siting": ("chroma-siting-horizontal", "chroma-siting-vertical"),
    "color_range": ("color-range",),
    "color_transfer_characteristics": ("color-transfer-characteristics",),
    "color_primaries": ("color-primaries",),
    "max_content_light": ("max-content-light",),
    "max_frame_light": ("max-frame-light",),
    "chromaticity_coordinates": tuple(
        f"chromaticity-coordinates-{c}-{xy}" for c in ("red", "green", "blue") for xy in ("x", "y")
    ),
    "white_color_coordinates": ("white-coordinates-x", "white-coordinates-y"),
    "max_luminance": ("max-luminance",),
    "min_luminance": ("min-luminance",),
}
"""The colour properties of mkvmerge -J and the mkvpropedit properties that hold them."""


def identity(stat: os.stat_result) -> tuple[int, int, int, int]:
    """What changes when anything replaces or rewrites a file."""
    return stat.st_ino, stat.st_dev, stat.st_size, stat.st_mtime_ns


def open_shared(path: Path) -> FileIO:
    """Open a file to read it while its writer may still rename or delete it, which Windows allows only by a flag."""
    if sys.platform == "win32":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = wintypes.HANDLE
        # GENERIC_READ, FILE_SHARE_READ | WRITE | DELETE, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL
        handle = kernel32.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x80, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        return open(msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY), "rb", buffering=0)
    return open(path, "rb", buffering=0)


def mp4_tracks(path: Path) -> int:
    """The number of trak boxes in the moov in the first MB of an MP4 file; 0 when it holds no whole moov."""
    with open_shared(path) as f:
        data = f.read(1 << 20)
    moov = next(((start, end) for kind, start, end in child_boxes(data, 0, len(data)) if kind == b"moov"), None)
    return sum(kind == b"trak" for kind, _, _ in child_boxes(data, moov[0] + 8, moov[1])) if moov else 0


def tracks_first(path: Path) -> bool:
    """Whether the Info and Tracks elements of a Matroska file come before its first Cluster, where every reader looks."""
    with open(path, "rb") as f:
        data = f.read(1 << 16)

    def vint(at: int, size: bool) -> tuple[int, int]:
        length = 9 - data[at].bit_length()
        value = int.from_bytes(data[at : at + length], "big")
        return (value & ((1 << 7 * length) - 1) if size else value), at + length

    seen: set[int] = set()
    try:
        at = vint(0, False)[1]
        header, at = vint(at, True)
        at = vint(vint(at + header, False)[1], True)[1]
        while True:
            element, at = vint(at, False)
            size, at = vint(at, True)
            if element == 0x1F43B675:
                return seen == {0x1549A966, 0x1654AE6B}
            if element in (0x1549A966, 0x1654AE6B):
                seen.add(element)
            at += size
    except IndexError:
        return False


def dolby_vision(path: Path) -> bool:
    """Whether FFprobe finds a Dolby Vision configuration record in the first video track of the file."""
    probe = subprocess.run(
        [str(binaries.FFProbe), "-v", "error", "-select_streams", "v:0"]
        + ["-show_entries", "stream_side_data=side_data_type", "-of", "csv=p=0", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return "DOVI configuration record" in probe.stdout


class Feeder:
    """Sends one track file to FFmpeg over a loopback connection while boltcutter appends to it.

    It reads from byte 0 and stops at the length of the finished merge. ``final`` is the stat of the file when the
    merge ended; the mux compares it with the file it gets.
    """

    def __init__(self, track: Video | Audio) -> None:
        self.track = track
        self.server = socket.create_server(("127.0.0.1", 0))
        self.server.settimeout(0.2)
        self.url = f"tcp://127.0.0.1:{self.server.getsockname()[1]}"
        self.path: Path | None = None
        self.final: os.stat_result | None = None
        self.fed = 0
        self.error: str | None = None
        self.stop = threading.Event()
        self.conn: socket.socket | None = None
        self.thread = threading.Thread(target=self.run, name=f"feed-{track.id}", daemon=True)

    def run(self) -> None:
        try:
            while self.path is None:
                if self.stop.wait(0.2):
                    return
            while self.conn is None:
                if self.stop.is_set():
                    return
                try:
                    self.conn = self.server.accept()[0]
                except TimeoutError:
                    continue
            self.conn.settimeout(None)
            while not self.path.exists():
                if self.stop.wait(0.01):
                    return
            with open_shared(self.path) as f:
                self.feed(f, self.conn)
            self.conn.shutdown(socket.SHUT_WR)
        except OSError as e:
            self.error = self.error or f"feeding {self.track.id} failed: {e}"
        finally:
            self.server.close()

    def feed(self, f: FileIO, conn: socket.socket) -> None:
        buffer = bytearray(CHUNK)
        view = memoryview(buffer)
        while not self.stop.is_set():
            final = self.final
            n = f.readinto(buffer)
            if n:
                conn.sendall(view[:n])
                self.fed += n
            elif final is not None:
                if final.st_size != self.fed or not os.path.samestat(os.fstat(f.fileno()), final):
                    self.error = f"fed {self.fed} of {final.st_size} bytes of {self.track.id}"
                return
            elif self.stop.wait(0.01):
                break
        self.error = self.error or "stopped"

    def close(self) -> None:
        self.stop.set()
        for sock in (self.conn, self.server):
            if sock:
                try:
                    sock.close()
                except OSError:
                    pass
        self.thread.join(5)


class StreamMux:
    """The FFmpeg mux of the one output of a title while its video and audio tracks download.

    FFmpeg starts once each subtitle in ``waits`` has downloaded and ``prepare`` has made the subtitle files to mux.
    """

    def __init__(
        self,
        tracks: Sequence[Video | Audio],
        waits: Sequence[Subtitle],
        prepare: Callable[[], list[Path]],
    ) -> None:
        self.feeders = {track.id: Feeder(track) for track in tracks}
        self.waits = {s.id for s in waits}
        self.prepare = prepare
        first = tracks[0]
        self.output = config.directories.temp / f"{type(first).__name__}_{first.id}.stream.mkv"
        self.subtitles: list[Path] = []
        self.subtitle_ids: list[tuple[int, int, int, int]] = []
        self.process: subprocess.Popen[str] | None = None
        self.errors: deque[str] = deque(maxlen=5)
        self.lock = threading.Lock()
        self.checked: set[str] = set()
        self.done = False
        self.prepared = False
        for feeder in self.feeders.values():
            feeder.thread.start()
        if not self.waits:
            self.start()

    def on_merge(self, track: Track, path: Path, done: bool | None) -> None:
        """The engine merge of ``track`` into ``path``: None when it starts to append, True when the file holds the
        whole track, False when it failed and the file goes."""
        feeder = self.feeders.get(track.id)
        if not feeder:
            return
        if done is None:
            feeder.path = path
        elif done:
            feeder.final = os.stat(path)
        else:
            self.cancel(f"the merge of {track.id} failed")

    def downloaded(self, track: Track) -> None:
        """Record a streamed track whose download, wrong-key check included, ended well; start FFmpeg when the last
        subtitle in waits has downloaded while a streamed track still downloads."""
        with self.lock:
            if track.id in self.feeders:
                self.checked.add(track.id)
            if track.id not in self.waits:
                return
            self.waits.discard(track.id)
            if self.waits or self.done:
                return
        if not track.path:
            self.cancel(f"the subtitle {track.id} did not download")
            return
        if all(f.final for f in self.feeders.values()):
            self.cancel("the subtitles finished after the video and audio")
            return
        try:
            self.subtitles = self.prepare()
        except Exception as e:  # noqa: BLE001 - the step after the download runs it again and reports it
            self.cancel(f"the subtitles could not be prepared: {e}")
            return
        self.prepared = True
        self.start()

    def start(self) -> None:
        if any(path.suffix.lower() not in SUBTITLE_SUFFIXES for path in self.subtitles):
            self.cancel("a subtitle is not SRT or ASS")
            return
        if not binaries.FFMPEG or not binaries.FFProbe or not binaries.Mkvpropedit:
            self.cancel("FFmpeg, FFprobe or mkvpropedit was not found")
            return
        inputs: list[str] = []
        for feeder in self.feeders.values():
            inputs += ["-f", "mp4", "-ignore_editlist", "1", "-i", feeder.url]
        for path in self.subtitles:
            inputs += ["-i", str(path)]
        maps: list[str] = []
        for i, feeder in enumerate(self.feeders.values()):
            # a video file can also hold a caption track that mkvmerge leaves out
            maps += ["-map", f"{i}:{'v' if isinstance(feeder.track, Video) else 'a'}:0"]
            if tag := TAGS.get(feeder.track.codec):
                maps += [f"-tag:{i}", tag]
        for i in range(len(self.feeders), len(self.feeders) + len(self.subtitles)):
            maps += ["-map", str(i)]
        try:
            self.subtitle_ids = [identity(os.stat(path)) for path in self.subtitles]
            self.output.unlink(missing_ok=True)
            with self.lock:
                if self.done:
                    return
                self.process = subprocess.Popen(
                    [str(binaries.FFMPEG), "-nostdin", "-hide_banner", "-loglevel", "error", *inputs, *maps]
                    + ["-c", "copy", "-map_metadata", "-1", "-map_chapters", "-1", "-fflags", "+bitexact", *RESERVE]
                    + ["-f", "matroska", str(self.output)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
        except OSError as e:
            self.cancel(f"FFmpeg could not start: {e}")
            return
        threading.Thread(target=self.read_errors, args=(self.process,), daemon=True).start()

    def read_errors(self, process: subprocess.Popen[str]) -> None:
        assert process.stderr is not None
        for line in process.stderr:
            self.errors.append(line.strip())

    def finish(self, command: Sequence[str], output_path: Path, progress: Callable[..., None] | None) -> bool:
        """Move the streamed file to ``output_path`` with what the mkvmerge ``command`` sets; False leaves the mux to
        mkvmerge.

        The file is taken only when the inputs of the command are the files FFmpeg read, each one unchanged since its
        merge ended and fed whole, FFmpeg and mkvpropedit exit 0, and the file holds one track per input.
        """
        try:
            reason = self.check(command, output_path, progress or (lambda **_: None))
        except Exception as e:  # noqa: BLE001 - any fault of this mux leaves the file to mkvmerge
            reason = f"{type(e).__name__}: {e}"
        if reason:
            self.cancel(reason)
            return False
        log.debug(f"Muxed {output_path.name} while its tracks downloaded")
        return True

    def check(self, command: Sequence[str], output_path: Path, progress: Callable[..., None]) -> str | None:
        """Why the streamed file cannot be the output, or None once it is."""
        if self.done or not self.process:
            return "FFmpeg did not start"
        parsed = parse_command(command)
        if isinstance(parsed, str):
            return parsed
        info, tracks, extra = parsed
        feeders = list(self.feeders.values())
        if [Path(path) for path, _ in tracks] != [f.path for f in feeders] + self.subtitles:
            return "the mux inputs are not the streamed files"
        if [identity(os.stat(path)) for path in self.subtitles] != self.subtitle_ids:
            return "a subtitle changed after FFmpeg read it"
        for feeder in feeders:
            if feeder.track.id not in self.checked:
                return f"the download of {feeder.track.id} did not end"
            if not feeder.final or not feeder.path:
                return f"the merge of {feeder.track.id} did not end"
            if identity(os.stat(feeder.path)) != identity(feeder.final):
                return f"{feeder.path.name} changed after its download"
            # FFmpeg starts each input at its earliest stream, a caption track that mkvmerge leaves out included
            if (count := mp4_tracks(feeder.path)) != 1:
                return f"{feeder.path.name} holds {count} tracks"
        total = sum(f.final.st_size for f in feeders if f.final) or 1
        if (fed := sum(f.fed for f in feeders)) * 4 < total * 3:
            return f"FFmpeg had read {fed * 100 // total}% of the tracks when the mux started"
        moved = time.monotonic()
        with ThreadPoolExecutor() as pool:
            probes = pool.map(mkvmerge_tracks, [f.path for f in feeders])
            while self.process.poll() is None:
                if fed != (fed := sum(f.fed for f in feeders)):
                    moved = time.monotonic()
                    progress(total=100, completed=min(99, fed * 100 // total))
                elif time.monotonic() - moved > STALL:
                    return f"FFmpeg read nothing for {STALL} s"
                try:
                    self.process.wait(0.1)
                except subprocess.TimeoutExpired:
                    pass
            sources = list(probes)
        log_tool_run("FFmpeg stream mux", "ffmpeg", self.process.returncode, handled=True)
        if self.process.returncode:
            errors = tool_reason("\n".join(self.errors))
            return f"FFmpeg exited {self.process.returncode}: {errors}"
        for feeder in feeders:
            feeder.thread.join(STALL)
            if feeder.error or feeder.thread.is_alive():
                return feeder.error or f"the feed of {feeder.track.id} did not end"
        written = mkvmerge_tracks(self.output)
        kinds = [f.track.__class__.__name__.lower() for f in feeders] + ["subtitles"] * len(self.subtitles)
        if [t.get("type") for t in written] != kinds:
            return f"FFmpeg wrote {len(written)} tracks for {len(kinds)} inputs"
        if any(
            isinstance(f.track, Video) and f.path and dolby_vision(f.path) and not dolby_vision(self.output)
            for f in feeders
        ):
            return "FFmpeg left out the Dolby Vision configuration"
        edits = list(info)
        if not any(arg.startswith("title=") for arg in info):
            edits += ["--delete", "title"]
        for number, (_, options) in enumerate(tracks, start=1):
            edits += ["--edit", f"track:{number}"]
            if number <= len(feeders):
                edits += reconcile(sources[number - 1], written[number - 1])
            if not any(name == "name" for name, _ in options):
                edits += ["--delete", "name"]
            for name, value in options:
                edits += ["--set", f"{name}={value}"]
        try:
            run_tool(
                "mkvpropedit",
                [str(binaries.Mkvpropedit), "-q", str(self.output), "--engage", "no_variable_data", *edits, *extra]
                + ["--add-track-statistics-tags"],
                "mkvpropedit stream mux",
                handled=(1, 2),
            )
        except ToolFailed as e:
            return f"mkvpropedit exited {e.returncode}: {e.reason}"
        if not tracks_first(self.output):
            return "mkvpropedit moved the track list behind the clusters"
        with self.lock:
            if self.done:
                return "the mux was cancelled"
            os.replace(self.output, output_path)
            self.done = True
        progress(total=100, completed=100)
        return None

    def cancel(self, reason: str) -> None:
        """Stop FFmpeg and the feeders and delete the streamed file, with one debug line; a finished mux stays."""
        with self.lock:
            if self.done:
                return
            self.done = True
        log.debug(f"Muxing with mkvmerge after the download: {reason}")
        if self.process and self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        for feeder in self.feeders.values():
            feeder.close()
        with contextlib.suppress(OSError):
            self.output.unlink(missing_ok=True)


def streamable(
    tracks: Tracks,
    *,
    downloads: int,
    split_audio: bool | None,
    merge_video: bool | None,
    hybrid: bool,
    subtitles_last: bool = False,
) -> bool:
    """Whether muxing.during_download can mux the tracks of a title while they download.

    It needs one output file, every video and audio track and the first subtitle downloading at the same time, and
    each video and audio track merged by boltcutter in a codec that the FFmpeg copy keeps as mkvmerge does. A
    sample, hybrid DV, a track with DV only in its supplemental codecs, 3D, closed captions and a track that keeps only
    its own stream take mkvmerge.
    """
    from unshackle.core.manifests.segment_pipeline import engine_merges
    from unshackle.core.mux_step import group_videos_by_variant, merge_settings

    streamed: list[Video | Audio] = [*tracks.videos, *tracks.audio]
    merge_audio, merge_video = merge_settings(split_audio, merge_video)
    return (
        bool(config.muxing.get("during_download"))
        and bool(streamed)
        and not config.sample
        and not hybrid
        and downloads >= len(streamed) + bool(tracks.subtitles)
        and not (subtitles_last and tracks.subtitles)
        and len(group_videos_by_variant(tracks.videos, merge=merge_video)) <= 1
        and (merge_audio or len({a.codec for a in tracks.audio}) <= 1)
        and all(
            t.codec in CODECS
            and t.descriptor in (Track.Descriptor.DASH, Track.Descriptor.HLS)
            and not t.data.get("own_stream_only")
            and engine_merges(t)
            for t in streamed
        )
        and not any(v.stereo or v.dv_compatible_bitstream or getattr(v, "closed_captions", None) for v in tracks.videos)
    )


def reconcile(source: list[dict[str, Any]], written: dict[str, Any]) -> list[str]:
    """The mkvpropedit edits that give a track the colour that mkvmerge reads from its source, and no bit depth.

    FFmpeg writes colour and an audio bit depth from the codec data, where mkvmerge writes only what the container
    says.
    """
    want = source[0].get("properties", {}) if source else {}
    have = written.get("properties", {})
    edits = ["--delete", "bit-depth"] if "audio_bits_per_sample" in have else []
    for key, names in COLOUR.items():
        if key in want and want[key] != have.get(key):
            values = str(want[key]).split(",")
            edits += [arg for name, value in zip(names, values, strict=True) for arg in ("--set", f"{name}={value}")]
        elif key not in want and key in have:
            edits += [arg for name in names for arg in ("--delete", name)]
    return edits


def parse_command(command: Sequence[str]) -> tuple[list[str], list[tuple[str, list[tuple[str, str]]]], list[str]] | str:
    """The info edits, the inputs with their mkvpropedit properties, and the chapter and attachment arguments of a
    mkvmerge command; or the option that mkvpropedit cannot apply."""
    info = ["--edit", "info"]
    tracks: list[tuple[str, list[tuple[str, str]]]] = []
    extra: list[str] = []
    options: list[tuple[str, str]] = []
    attachment: list[str] = []
    args = iter(command[1:])
    for arg in args:
        if arg in ("--no-date", "--gui-mode"):
            continue
        if arg == "(":
            tracks.append((next(args), options))
            options = []
            next(args)
            continue
        value = next(args)
        if arg == "--title":
            info += ["--set", f"title={value}"]
        elif arg == "--output":
            continue
        elif arg in ("--chapter-charset", "--chapters"):
            extra += [arg, value]
        elif arg in ("--attachment-description", "--attachment-mime-type", "--attachment-name"):
            attachment += [arg, value]
        elif arg == "--attach-file":
            extra += [*attachment, "--add-attachment", value]
            attachment = []
        elif SAME_OPTIONS.get(arg) == value:
            continue
        elif arg in TRACK_OPTIONS and value.startswith("0:"):
            value = value[2:]
            if value in ("True", "False"):
                value = str(int(value == "True"))
            if value or arg != "--track-name":
                options.append((TRACK_OPTIONS[arg], value))
        else:
            return f"mkvpropedit cannot apply {arg} {value}"
    return info, tracks, extra
