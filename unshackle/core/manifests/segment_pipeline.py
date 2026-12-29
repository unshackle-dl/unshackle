"""The segment pipeline: the steps DASH, HLS and ISM share to download a segmented track.

Each manifest finds its own segments and supplies its own quirks; the pipeline runs the
licence step, the download with its rolling merge, the DASH and ISM merge after the download, the decrypt
hand-off and the cleanup.
"""

from __future__ import annotations

import html
import io
import logging
import re
import shutil
import zlib
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, field
from functools import cached_property
from itertools import accumulate
from pathlib import Path
from typing import Any, BinaryIO
from uuid import UUID

from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED, MAX_INFLATE_BYTES, AnyTrack, DownloadCancelled
from unshackle.core.downloaders.requests import default_max_workers, requests
from unshackle.core.drm import (
    DRM_T,
    ClearKey,
    ClearKeyCENC,
    ClearKeyCTR,
    CustomDRM,
    PlayReady,
    Widevine,
    drm_type_name,
    held_key,
    own_cipher,
    verify,
)
from unshackle.core.drm.segment_decrypt import SegmentPool
from unshackle.core.drm.verify import (
    CipherKids,
    decrypt_track,
    has_encrypted_sample_entry,
    kidless_track_kids,
    read_top_level_box,
)
from unshackle.core.events import events
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.session import AnySession
from unshackle.core.tracks import DownloadContext, Subtitle, Track
from unshackle.core.tracks.segment_store import SegmentStore, decrypted, resumes, segment_index
from unshackle.core.tracks.track import assert_fragments_decrypted, iter_top_level_boxes, not_mp4
from unshackle.core.utilities import log_event, try_ensure_utf8

log = logging.getLogger("download")

KIDS_EVERY = 5.0
"""The seconds between two records of the KIDs of decrypted segment files; boltcutter checkpoints a merge as often."""


def text_subtitle_bytes(data: bytes) -> bytes:
    """`data` as UTF-8, with the &lrm; and &rlm; entities as their characters."""
    return (
        try_ensure_utf8(data)
        .decode("utf8")
        .replace("&lrm;", html.unescape("&lrm;"))
        .replace("&rlm;", html.unescape("&rlm;"))
        .encode("utf8")
    )


WEBVTT_HEADER = re.compile(rb"(?:\xef\xbb\xbf)?WEBVTT(?:[ \t\r\n]|\Z)")


def append_segment(dst: BinaryIO, segment_file: Path, is_text_subtitle: bool) -> None:
    """Append one segment file to the output, with the text subtitle fixups when they apply.

    A segment that starts with a WEBVTT header gets a blank line before it when the output already holds data,
    because the last cue of the segment before it can end with no newline.
    """
    with open(segment_file, "rb") as file:
        src: BinaryIO = io.BytesIO(text_subtitle_bytes(file.read())) if is_text_subtitle else file
        if dst.tell() and WEBVTT_HEADER.match(src.read(10)):
            dst.write(b"\n\n")
        src.seek(0)
        shutil.copyfileobj(src, dst, 1024 * 1024)


class RollingMerge:
    """Appends segments to the output in index order as they arrive, out of order, and unlinks them.

    A cursor holds the next expected index; every `add` records one ready segment and then drains
    every contiguous ready segment from the cursor onward. A segment that carries a future (per-segment
    decryption) appends the file that future gives, so the output never holds raw bytes. A merge that
    resumes a checkpoint starts at its cursor, with dst at the checkpoint length.

    `append(dst, segment_file)` writes one segment; the default is `append_segment` with no text fixups. A parser
    whose merge needs a per-segment transform, or a head that only exists once segment 0 has
    landed (ISM), passes its own.
    """

    def __init__(
        self,
        dst: BinaryIO,
        append: Callable[[BinaryIO, Path], None] | None = None,
        cursor: int = 0,
    ) -> None:
        self.dst = dst
        self.append = append or (lambda dst, path: append_segment(dst, path, is_text_subtitle=False))
        self.cursor = cursor
        self.length = dst.tell()
        self.ready: dict[int, tuple[Path, Future | None]] = {}

    def add(self, index: int, segment_file: Path, future: Future | None = None) -> None:
        # runs on the downloader's own loop, so a decrypt wait or a catch-up burst
        # delays new submissions; move the drain to a writer thread if throughput measurably drops
        self.ready[index] = (segment_file, future)
        while self.cursor in self.ready:
            path, pending = self.ready.pop(self.cursor)
            if pending is not None:
                path = pending.result()
            self.append(self.dst, path)
            self.cursor, self.length = self.cursor + 1, self.dst.tell()
            # the bytes are already in the output; a handle another process still holds on
            # the just-replaced file (Windows) must not fail the track, the segment dir sweep
            # after the download removes any leftover
            try:
                path.unlink()
            except OSError:
                pass

    decrypted = False
    """The output holds clear bytes: always False, a segment decrypter gives clear segment files."""

    @property
    def merged(self) -> int:
        return self.cursor


@dataclass
class Engine:
    """How boltcutter merges the segments of a track into ctx.save_path, and decrypts them, while they download.

    Each segment goes in inflated when it is one whole gzip member, and decrypted with the content keys of ``drm`` or
    with its own AES-128 content key and IV of ``aes``. ``piff`` is the per-sample IV size of the senc box that a PIFF
    senc box becomes in a merge that does not decrypt CENC.
    """

    init: bytes | None = None
    """The init segment: the head of a new output, and the moov that CENC decryption reads."""
    drm: DRM_T | None = None
    aes: list[tuple[ClearKey, bytes]] = field(default_factory=list)
    piff: int | None = None
    retime: Callable[[Path, list[int]], bytes | None] | None = None
    """Moves decode times in place in the finished output, which gets the ``offsets`` of the segments.

    It returns the init segment when it cut the output back into the segment files instead.
    """
    cut: bytes | None = None
    """What ``retime`` returned: the segment files then wait for the merge after the download."""
    sizes: dict[int, int] = field(default_factory=dict)
    """The bytes of each segment, as the file events of boltcutter report them."""

    def offsets(self, path: Path, total: int) -> list[int]:
        """Where each segment starts in the finished output at path, then the end of the last one.

        MergeRefused when the sizes do not add up to the file or a segment does not start at a box: a gzip body
        reports its size before it was inflated.
        """
        from unshackle.core.downloaders.helper import MergeRefused

        offsets = list(accumulate((self.sizes.get(i, 0) for i in range(total)), initial=len(self.init or b"")))
        end = path.stat().st_size
        starts = {at for _, at, _ in iter_top_level_boxes(path)} | {end}
        if len(self.sizes) != total or offsets[-1] != end or not starts.issuperset(offsets):
            raise MergeRefused("the segment sizes do not match the output")
        return offsets

    @cached_property
    def keys(self) -> list[str]:
        """The KID:KEY of each content key of the CENC decryption, as boltcutter decrypt gets them."""
        if not isinstance(self.drm, (Widevine, PlayReady, ClearKeyCENC)):
            return []
        return list(self.drm.mp4decrypt_key_args(kidless_track_kids(self.init or b""))[1::2])

    @property
    def decrypts(self) -> bool:
        return bool(self.keys or self.aes)

    @cached_property
    def kids(self) -> CipherKids:
        """The KIDs of the ciphertext of each segment, as the kids events of boltcutter report them."""
        return CipherKids(self.init or b"")

    def job(self, store: SegmentStore, path: Path) -> dict[str, Any]:
        """The merge field of the boltcutter job: the segments from the store cursor on go to the output at path."""
        from unshackle.core.downloaders.requests import MERGE_MEMORY
        from unshackle.core.drm.decrypters import boltcutter_keys

        return dict(
            output=str(path),
            length=store.length if store.cursor else 0,
            init=self.init.hex() if self.init else None,
            **boltcutter_keys(self.keys),
            aes=[(drm.key.hex(), iv.hex()) for drm, iv in self.aes[store.cursor :]],
            piff=self.piff,
            inflate_max=MAX_INFLATE_BYTES,
            keep=store.resumes,
            memory=MERGE_MEMORY,
        )

    def warn(self, index: int, note: str, size: int, name: str) -> None:
        """The ClearKey warning of an aes event: what ClearKey.decrypt logs for that segment."""
        drm = self.aes[index][0]
        if note == "unpad":
            drm.warn_unpad(name)
        elif note == "ts":
            drm.warn_clear("the segment is clear MPEG-TS")
        else:
            drm.warn_clear(f"the segment length ({size} bytes) is not a multiple of 16")


@dataclass
class EngineMerge:
    """The merge of boltcutter as its merged events report it: the segments below cursor are the first length bytes."""

    cursor: int
    length: int
    decrypted: bool

    @property
    def merged(self) -> int:
        return self.cursor


def engine_merges(track: AnyTrack) -> bool:
    """Whether boltcutter may merge the track as it downloads: merge_segments is on, the track has the default
    downloader, and no SEGMENT_DOWNLOADED subscriber needs the segment files."""
    from unshackle.core.downloaders.requests import requests
    from unshackle.core.title_source import TitleSource

    return (
        config.merge_segments
        and track.downloader is requests
        and all(
            getattr(callback, "__func__", None) is TitleSource.on_segment_downloaded
            for callback in events.subscribers(events.Types.SEGMENT_DOWNLOADED)
        )
    )


@contextmanager
def licensing(ctx: DownloadContext) -> Iterator[None]:
    """Show FAILED and cancel the pending track downloads when the body raises anything but DownloadAgain.

    The pool of dl cancels them too, but later: the cancel here ends the first round of segments that ``prove_first``
    waits for before it raises.
    """
    try:
        yield
    except verify.DownloadAgain:
        raise
    except Exception:
        DOWNLOAD_CANCELLED.set()
        ctx.progress(downloaded="[red]FAILED")
        raise


LICENSABLE: dict[Track.Descriptor, tuple[type, ...]] = {
    Track.Descriptor.URL: (Widevine, PlayReady, ClearKeyCENC, ClearKeyCTR, CustomDRM),
    Track.Descriptor.DASH: (Widevine, PlayReady, ClearKeyCENC, CustomDRM),
    Track.Descriptor.HLS: (Widevine, PlayReady, CustomDRM),
    Track.Descriptor.ISM: (Widevine, PlayReady, CustomDRM),
}
"""The DRM systems the licence step licenses, by the kind of manifest the track comes from.

A plugin DRM that holds its key gets no licence (``held_key``).
"""


def inflate_gzip(path: Path) -> None:
    """Inflate in place a segment whose body is one whole gzip member, which a CDN can send with no Content-Encoding.

    Any other body stays as it is: AES-128 ciphertext can start with the gzip magic too.
    """
    with open(path, "rb") as f:
        if f.read(3) != b"\x1f\x8b\x08":
            return

    decompressor = zlib.decompressobj(31)
    try:
        data = decompressor.decompress(path.read_bytes(), MAX_INFLATE_BYTES + 1)
    except zlib.error:
        return
    if len(data) > MAX_INFLATE_BYTES:
        raise ValueError(f"Segment {path.name} inflates beyond {MAX_INFLATE_BYTES} bytes")
    if decompressor.eof and not decompressor.unused_data:
        inflated = path.with_name(path.name + ".inflated")
        inflated.write_bytes(data)
        inflated.replace(path)


def license_drm(
    track: AnyTrack,
    drm: DRM_T | None,
    ctx: DownloadContext,
    kid: UUID | None = None,
    probe: Callable[[], UUID | None] | None = None,
    span_drms: list[DRM_T] | None = None,
) -> None:
    """The licence step: get the content keys of `drm` for `track` through ctx.license_widevine, with progress.

    A DRM system that LICENSABLE does not list for the track gets no licence. The track KID is `kid`, else
    what `probe` reads from the init. An HLS or ISM DRM comes from the track's own key tag or protection
    header, so its first KID stands in when the init names none. A cipher that is not CENC (``own_cipher``) gets
    no KID: there is none in its media. A failed licence shows FAILED, a failed `probe` does not.
    ctx.license_widevine licenses every DRM system; dl and services pass it by keyword. A track with more than one
    content key span gives the DRM objects of the span in `span_drms`.
    """
    if not isinstance(drm, LICENSABLE[track.descriptor]) or held_key(drm):
        return
    track_kid = None
    if not own_cipher(drm):
        track_kid = kid or (probe() if probe else None)
        if not track_kid and track.descriptor in (Track.Descriptor.HLS, Track.Descriptor.ISM):
            track_kid = getattr(drm, "kid", None)
    with licensing(ctx):
        if not (licence := ctx.span_licence(track, span_drms)):
            raise coded(
                ValueError(f"No licence callback for the {drm_type_name(drm)} DRM of track {track.id}"),
                APIErrorCode.DRM_ERROR,
            )
        ctx.progress(downloaded="LICENSING")
        licence(drm, track_kid=track_kid)
        ctx.progress(downloaded="[yellow]LICENSED")


def fetch_segments(
    track: AnyTrack,
    ctx: DownloadContext,
    session: AnySession,
    label: str,
    urls: list[dict[str, Any]],
    output_dir: Path,
    filename: str,
    store: SegmentStore,
    *,
    rolling: bool = False,
    init: bytes | None = None,
    append: Callable[[BinaryIO, Path], None] | None = None,
    decrypter: SegmentPool | None = None,
    engine: Engine | None = None,
) -> tuple[RollingMerge | EngineMerge | None, bytes | None]:
    """Download the segment requests and return the rolling merge, if any, and the init that heads the output.

    With rolling, the init (or the decrypter's decrypted init) and each segment go into ctx.save_path
    as they land, from the checkpoint of the store when it kept one. The download skips each segment the
    store already holds. Each segment gets its SEGMENT_DOWNLOADED event before the decrypter gets it. Any
    failure closes the decrypter, and a rolling output stays for the next run only when the store records
    its checkpoint. The returned init is the decrypter's decrypted init, else init.

    With an engine, boltcutter merges instead (``engine_merges``); when it refuses a segment, the download starts
    over on the merge of unshackle, with no decrypter: the rolling merge, or with no rolling the one after the
    download. With ctx.again it raises DownloadAgain instead. An output that the engine cut back into its segment files
    gives no merge, and its own init. ctx.on_merge hears False when boltcutter does not merge.
    """
    if engine is not None:
        from unshackle.core.downloaders.helper import MergeRefused

        try:
            merge = engine_merge(track, ctx, session, label, urls, output_dir, filename, store, engine)
            return (None, engine.cut) if engine.cut else (merge, engine.init)
        except MergeRefused as e:
            store.merge_refused()
            if ctx.again:
                raise verify.DownloadAgain(f"boltcutter refused to merge: {e}") from e
            log.debug(f"boltcutter refused to merge {ctx.save_path.name}, merging it again in unshackle ({e})")
            ctx.progress(completed=0)
    if ctx.on_merge:
        ctx.on_merge(track, ctx.save_path, False)
    if decrypter:
        decrypter.licence = ctx.license_widevine
    merger: RollingMerge | None = None
    skip = store.skip
    skipping: dict[str, Any] = {"skip": skip} if skip else {}
    output: BinaryIO
    try:
        with ExitStack() as stack:
            if rolling:
                if store.cursor:
                    store.cut_back()
                    output = stack.enter_context(open(ctx.save_path, "r+b"))
                    output.seek(store.length)
                else:
                    output = stack.enter_context(open(ctx.save_path, "wb"))
                    head = decrypter.init_bytes() if decrypter else init
                    if head:
                        output.write(head)
                merger = RollingMerge(output, append, store.cursor)
                for index, path in sorted(store.clear.items()):
                    merger.add(index, path)

            # an exception raised in this body (a decrypt failure re-raised by the merge)
            # must close the generator now, so its finally aborts the workers
            stream = stack.enter_context(
                closing(
                    track.downloader(
                        urls=urls,
                        output_dir=output_dir,
                        filename=filename,
                        headers=session.headers,
                        cookies=session.cookies,
                        proxy=ctx.proxy,
                        max_workers=ctx.max_workers,
                        session=session,
                        adaptive=ctx.adaptive_workers,
                        **skipping,
                    )
                )
            )
            for status_update in stream:
                file_downloaded = status_update.get("file_downloaded")
                if file_downloaded:
                    if skip and int(file_downloaded.stem) in skip:
                        # a service downloader that ignores skip fetched a segment the store holds
                        file_downloaded.unlink(missing_ok=True)
                        continue
                    inflate_gzip(file_downloaded)
                    events.emit(events.Types.SEGMENT_DOWNLOADED, track=track, segment=file_downloaded)
                    future = decrypter.submit(file_downloaded, decrypted(file_downloaded)) if decrypter else None
                    if merger:
                        merger.add(int(file_downloaded.stem), file_downloaded, future)
                    store.record_kids(every=KIDS_EVERY)
                else:
                    downloaded = status_update.get("downloaded")
                    if downloaded and downloaded.endswith("/s"):
                        status_update["downloaded"] = f"{label} {downloaded}"
                    ctx.progress(**status_update)

        head_init = decrypter.finish() if decrypter else init
    except BaseException as e:
        if decrypter:
            decrypter.close()
        if merger:
            store.merge_failed(e, merger.cursor, merger.length)
        else:
            store.record_kids()
        raise
    return merger, head_init


def engine_merge(
    track: AnyTrack,
    ctx: DownloadContext,
    session: AnySession,
    label: str,
    urls: list[dict[str, Any]],
    output_dir: Path,
    filename: str,
    store: SegmentStore,
    engine: Engine,
) -> EngineMerge:
    """Download the segment requests from the store cursor on while boltcutter merges them into ctx.save_path.

    Each merged event before the last segment becomes the checkpoint of the store; boltcutter synced its bytes. A
    failure keeps the output for the next run only when the store records its checkpoint; a MergeRefused keeps nothing.
    ctx.on_merge hears when the output starts to grow from a new file or the checkpoint, and how the merge ended. It
    hears a failure at the start for a track with no init segment, and for an encrypted track that boltcutter does not
    decrypt, whose decryption after the merge replaces the output, and for an engine that retimes the output.
    """
    from unshackle.core.downloaders.helper import MergeRefused

    merged = EngineMerge(store.cursor, store.length, engine.decrypts)
    store.cut_back()
    if ctx.on_merge:
        final = engine.init and (engine.decrypts or not track.drm) and not engine.retime
        ctx.on_merge(track, ctx.save_path, None if final else False)
    stream = track.downloader(
        urls=urls,
        output_dir=output_dir,
        filename=filename,
        headers=session.headers,
        cookies=session.cookies,
        proxy=ctx.proxy,
        max_workers=ctx.max_workers,
        session=session,
        adaptive=ctx.adaptive_workers,
        skip=range(store.cursor),
        merge=engine.job(store, ctx.save_path),
        again=ctx.again,
    )
    try:
        with closing(stream):
            for update in stream:
                if "merged" in update:
                    cursor, merged.length = update["merged"]
                    merged.cursor = store.cursor + cursor
                    if merged.cursor < len(urls):
                        store.checkpoint(merged.cursor, merged.length, synced=True)
                elif "aes" in update:
                    index, *note = update["aes"]
                    engine.warn(store.cursor + index, *note)
                elif "kids" in update:
                    index, kids = update["kids"]
                    engine.kids.add(store.cursor + index, kids)
                else:
                    if (index := update.pop("index", None)) is not None:
                        engine.sizes[store.cursor + index] = update.pop("written")
                    downloaded = update.get("downloaded")
                    if downloaded and downloaded.endswith("/s"):
                        update["downloaded"] = f"{label} {downloaded}"
                    ctx.progress(**update)
        if engine.retime and merged.cursor == len(urls):
            offsets = engine.offsets(ctx.save_path, len(urls))
            store.rewriting()
            engine.cut = engine.retime(ctx.save_path, offsets)
    except MergeRefused:
        if ctx.on_merge:
            ctx.on_merge(track, ctx.save_path, False)
        raise
    except BaseException as e:
        if ctx.on_merge:
            ctx.on_merge(track, ctx.save_path, False)
        store.merge_failed(e, merged.cursor, merged.length, synced=True)
        raise
    if ctx.on_merge:
        ctx.on_merge(track, ctx.save_path, merged.cursor == len(urls) and not engine.cut)
    return merged


def staging(save_dir: Path) -> Path:
    """The folder beside the segment folder where the first segments wait for the store, with no leftover of a killed run."""
    folder = save_dir.with_name(save_dir.name + ".first")
    for stale in (folder, folder.with_name(folder.name + ".!dev"), folder.with_name(folder.name + ".mp4")):
        if stale.is_dir():
            shutil.rmtree(stale, ignore_errors=True)
        else:
            stale.unlink(missing_ok=True)
    return folder


def first_count(durations: list[float], total: int, seconds: float = 4.0, most: int = 10, fallback: int = 3) -> int:
    """How many first segments hold `seconds` of media (the longest decode window of a content key check), at most `most`.

    `fallback` when the durations do not add up in `most` segments: a parser can give no durations or placeholder ones.
    """
    held = 0.0
    for count, duration in enumerate(durations[:most], 1):
        held += duration
        if held >= seconds:
            return min(count, total)
    return min(fallback, total)


def prove_first(
    track: AnyTrack,
    ctx: DownloadContext,
    session: AnySession,
    drm: DRM_T | None,
    init: bytes | None,
    urls: list[dict[str, Any]],
    filename: str,
    folder: Path,
    durations: list[float],
    kid: UUID | None = None,
    append: Callable[[BinaryIO, Path], None] | None = None,
) -> None:
    """Test a vault content key of `drm` on the first segments of the track before the batch downloads the rest.

    The test needs a CENC init. Only a content key with no verdict in this run stages segments into `folder` under
    their final names, where `adopt_first` hands them to the store, so the batch fetches none of them again. A new
    track stages the first round of the batch (one segment per worker), and the test starts as soon as its first
    segments hold 4 s of media; a resumed track stages only those. Only the default downloader stages the first round,
    because a service downloader can ignore `skip`. A clear lead adds segments up to 30 s, so that 4 s of encrypted
    media follow it. The track starts no new round of requests until a content key passes. A probe file of the init
    and the first segments, joined by `append`, is what the test decrypts and decodes.
    """
    if not isinstance(drm, (Widevine, PlayReady, ClearKeyCENC)) or not init:
        return
    probe = folder.with_name(folder.name + ".mp4")
    join = append or (lambda dst, path: append_segment(dst, path, is_text_subtitle=False))
    cipher = CipherKids(init)
    landed: dict[int, Path] = {}
    staged = first_count(durations, len(urls))
    first_round: Future[None] | None = None
    again: dict[str, Any] = {"again": True} if ctx.again else {}

    def fetch(count: int, adaptive: bool, skip: range = range(0)) -> None:
        for event in track.downloader(
            urls=urls[:count],
            output_dir=folder,
            filename=filename,
            headers=session.headers,
            cookies=session.cookies,
            proxy=ctx.proxy,
            max_workers=ctx.max_workers,
            session=session,
            adaptive=adaptive,
            skip=skip,
            **again,
        ):
            if (path := event.get("file_downloaded")) and (index := segment_index(Path(path))) is not None:
                landed[index] = Path(path)

    def have(count: int) -> None:
        """Download the first `count` segments, after the first round when it holds some of them, and read their KIDs."""
        if count > staged and first_round is not None:
            first_round.result()
        if any(i not in landed for i in range(count)):
            fetch(count, ctx.adaptive_workers)
        for i in range(count):
            if i not in cipher.segments and i in landed:
                inflate_gzip(landed[i])
                cipher.read(i, landed[i])

    def stage() -> Path:
        nonlocal first_round
        count, most = staged, first_count(durations, len(urls), 30, 30, 30)
        if track.downloader is requests and not resumes(folder.with_name(folder.name.removesuffix(".first"))):
            size = min(ctx.max_workers or default_max_workers(), len(urls))
            if size > count:
                pool = ThreadPoolExecutor(1, thread_name_prefix="first-round")
                first_round = pool.submit(fetch, size, False, range(count))
                pool.shutdown(wait=False)
        while True:
            have(count)
            first = next((i for i in range(count) if cipher.protects(i)), None)
            need = first + first_count(durations[first:], len(urls) - first) if first is not None else count * 2
            if need <= count or count >= most:
                break
            count = min(need, most)
        with open(probe, "wb") as out:
            out.write(init)
            for i in range(count):
                if i in landed:
                    join(out, landed[i])
        return probe

    try:
        try:
            with licensing(ctx):
                verify.prove_first(drm, stage, ctx.license_widevine, kid, track=track, kids=cipher.moov.kids)
        except BaseException:
            if first_round is not None:
                wait([first_round])
            raise
        if first_round is not None:
            first_round.result()
        if DOWNLOAD_CANCELLED.is_set():
            raise DownloadCancelled()
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    finally:
        probe.unlink(missing_ok=True)


def adopt_first(folder: Path, output_dir: Path, store: SegmentStore) -> None:
    """Move the segments that wait in `folder` into the segment folder, unless the kept output or a kept file holds one."""
    if not folder.is_dir():
        return
    for path in folder.iterdir():
        index, target = segment_index(path), output_dir / path.name
        if index is None or index < store.cursor or index in store.clear or target.exists():
            path.unlink()
        else:
            path.replace(target)
    shutil.rmtree(folder, ignore_errors=True)


def check_merged(
    merger: RollingMerge | EngineMerge,
    total: int,
    track: AnyTrack,
    label: str,
    store: SegmentStore,
) -> None:
    """Remove the output and raise FileNotFoundError when the rolling merge appended fewer than total segments."""
    if merger.merged == total:
        return
    error_msg = f"Rolling merge appended {merger.merged} of {total} segments: {store.save_dir}"
    log_event(
        f"manifest_{label.lower()}_rolling_merge_incomplete",
        level="ERROR",
        message=error_msg,
        context={
            "track_id": getattr(track, "id", None),
            "track_type": track.__class__.__name__,
            "save_dir": str(store.save_dir),
            "merged": merger.merged,
            "total_segments": total,
            "downloader": "requests",
        },
    )
    store.discard()
    raise FileNotFoundError(error_msg)


def check_boxes(track: AnyTrack, ctx: DownloadContext, path: Path, drm: DRM_T | None = None) -> None:
    """Raise ClickException when `path`, a file of merged segments, has a moov box and holds data that is not MP4.

    `drm` is the DRM that still has to decrypt `path`: a cipher that is not CENC hides its boxes until then. A text
    subtitle can have an init segment too, and passes.
    """
    boxed = not isinstance(track, Subtitle) or track.codec in (Subtitle.Codec.fVTT, Subtitle.Codec.fTTML)
    if own_cipher(drm) or not boxed or not read_top_level_box(path, b"moov"):
        return
    if error := not_mp4(path, ctx.save_path.name):
        raise error


def merge_downloaded(
    track: AnyTrack,
    ctx: DownloadContext,
    label: str,
    store: SegmentStore,
    init: bytes | None,
    append: Callable[[BinaryIO, Path], None],
    prepare: Callable[[list[Path]], None] | None = None,
) -> None:
    """Merge the segment files of ctx.save_dir into ctx.save_path in name order after the download.

    The init heads the output, `prepare` gets the segment files before the first write, and the merge removes each
    segment file after it appends it. A missing segment directory, or one with no segment file, raises
    FileNotFoundError.
    """
    save_dir = ctx.save_dir
    event = f"manifest_{label.lower()}_download"
    context = {
        "track_id": getattr(track, "id", None),
        "track_type": track.__class__.__name__,
        "save_dir": str(save_dir),
        "downloader": "requests",
    }
    if not save_dir.exists():
        error_msg = f"Output directory does not exist: {save_dir}"
        log_event(
            f"{event}_output_missing",
            level="ERROR",
            message=error_msg,
            context={**context, "save_path": str(ctx.save_path)},
        )
        raise FileNotFoundError(error_msg)

    store.merging()
    segment_files = [x for x in sorted(save_dir.iterdir()) if x.is_file()]
    log_event(
        f"{event}_complete",
        level="DEBUG",
        message=f"{label} download complete, preparing to merge",
        context={
            **context,
            "segments_found": len(segment_files),
            "segment_files": [f.name for f in segment_files[:10]],
        },
    )
    if not segment_files:
        error_msg = f"No segment files found in output directory: {save_dir}"
        log_event(
            f"{event}_no_segments",
            level="ERROR",
            message=error_msg,
            context={**context, "directory_contents": [str(p) for p in save_dir.iterdir()]},
        )
        raise FileNotFoundError(error_msg)

    if prepare:
        prepare(segment_files)
    ctx.progress(downloaded="Merging", completed=0, total=len(segment_files))
    with open(ctx.save_path, "wb") as f:
        if init:
            f.write(init)
        for segment_file in segment_files:
            append(f, segment_file)
            with suppress(OSError):
                segment_file.unlink()
            ctx.progress(advance=1)


def check_decrypted(track: AnyTrack, path: Path, drm: DRM_T) -> None:
    """Raise if a fragment of `path` still carries encryption, and mark the track for a repack when its moov does.

    A cipher that is not CENC leaves no fragments to check. An encrypted sample entry that survives the decrypt
    would lock the muxer to a generic codec.
    """
    if not own_cipher(drm):
        assert_fragments_decrypted(path)
    if has_encrypted_sample_entry(path):
        track.needs_repack = True


def check_segments(
    track: AnyTrack,
    path: Path,
    drm: DRM_T,
    licence: Callable | None = None,
    kid: UUID | None = None,
    kids: CipherKids | None = None,
) -> None:
    """Check a file whose segments are already clear, with the KID map of their ciphertext `kids` when there is one.

    A plugin first runs its finish, which says if it proves a content key.
    """
    if not isinstance(drm, CustomDRM) or drm.finish(path, track):
        decrypt_track(
            drm, path, licence, kid, decrypt=False, track=track, cipher_map=kids.kid_map(path) if kids else None
        )


def decrypt_output(
    track: AnyTrack,
    ctx: DownloadContext,
    drm: DRM_T,
    decrypt: bool = True,
    kid: UUID | None = None,
    kids: CipherKids | None = None,
) -> None:
    """Decrypt ctx.save_path through decrypt_track, check it, and emit TRACK_DECRYPTED.

    `decrypt=False` means a segment decrypter already decrypted the segments, so only the check runs.
    """
    if decrypt:
        decrypt_track(drm, ctx.save_path, ctx.license_widevine, kid, track=track)
    else:
        check_segments(track, ctx.save_path, drm, ctx.license_widevine, kid, kids)
    check_decrypted(track, ctx.save_path, drm)
    track.drm = None
    events.emit(events.Types.TRACK_DECRYPTED, track=track, drm=drm, segment=None)


def complete_track(
    track: AnyTrack,
    ctx: DownloadContext,
    drm: DRM_T | None,
    store: SegmentStore,
    decrypt: bool = True,
    kid: UUID | None = None,
    kids: CipherKids | None = None,
) -> None:
    """Hand the merged file to the track, decrypt it with `drm` (key ID `kid`), and remove the segment directory.

    The store withdraws its checkpoint before a decrypt or a plugin finish rewrites the file. `kids` holds the KIDs of
    the ciphertext of segments that a segment decrypter cleared.
    """
    track.path = ctx.save_path

    if drm:
        if decrypt or (isinstance(drm, CustomDRM) and drm.plugin.finish):
            store.rewriting()
        if decrypt:
            ctx.progress(downloaded="Decrypting", completed=0, total=None)
        decrypt_output(track, ctx, drm, decrypt, kid, kids)
        ctx.progress(downloaded="Decrypted", completed=100, total=100)

    store.complete()
    ctx.progress(downloaded="Downloaded", completed=100, total=100)


__all__ = (
    "Engine",
    "adopt_first",
    "prove_first",
    "staging",
    "EngineMerge",
    "RollingMerge",
    "append_segment",
    "check_boxes",
    "check_decrypted",
    "check_merged",
    "check_segments",
    "text_subtitle_bytes",
    "complete_track",
    "decrypt_output",
    "engine_merge",
    "engine_merges",
    "fetch_segments",
    "license_drm",
    "licensing",
    "merge_downloaded",
)
