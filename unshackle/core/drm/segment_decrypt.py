from __future__ import annotations

import contextlib
import hashlib
import multiprocessing
import multiprocessing.connection
import os
import shutil
import signal
import subprocess
import tempfile
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_EXCEPTION, Future, ProcessPoolExecutor, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any
from uuid import UUID

from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.constants import DOWNLOAD_CANCELLED, DownloadCancelled
from unshackle.core.drm import CustomDRM, own_cipher, real_kids
from unshackle.core.drm.clearkey import ClearKey
from unshackle.core.drm.clearkey_cenc import ClearKeyCENC
from unshackle.core.drm.decrypters import decrypt_own_kids, misread_kids
from unshackle.core.drm.key_args import _hex
from unshackle.core.drm.playready import PlayReady
from unshackle.core.drm.sample_aes import SampleAES
from unshackle.core.drm.verify import CipherKids, clear_header, is_webm, kidless_track_kids
from unshackle.core.drm.widevine import Widevine
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.tracks.track import not_mp4
from unshackle.core.utils.subprocess import ToolFailed

SEGMENT_DRM_T = Widevine | PlayReady | ClearKeyCENC

MAX_WORKERS = 16


def can_use(drm: Any, decryption: str, init: bytes | None = None, engine: bool = False) -> bool:
    """Whether unshackle can decrypt a track's segments one by one as they download.

    The tool is mp4decrypt, or boltcutter when ``engine`` says boltcutter merges the track as it downloads.
    A track whose ``init`` the tool cannot key goes to the whole-file decrypt, which has the shaka fallback.
    So does a WebM track with mp4decrypt, which reads only MP4.
    So does a track whose DRM names a KID with no content key, as only that decrypt can license a KID the file uses.
    A plugin DRM that decrypts per segment always can: it needs neither mp4decrypt nor an init segment.
    SAMPLE-AES can under ``decrypt_segments``, with no tool.
    """
    if isinstance(drm, CustomDRM):
        return drm.plugin.mode == "segment"
    if isinstance(drm, SampleAES):
        return config.decrypt_segments
    return (
        isinstance(drm, (Widevine, PlayReady, ClearKeyCENC))
        and config.decrypt_segments
        and (
            (str(decryption).lower() == "mp4decrypt" and bool(binaries.Mp4decrypt) and not is_webm(init or b""))
            or (str(decryption).lower() == "boltcutter" and engine)
        )
        and not (init and set(kidless_track_kids(init).values()) - set(drm.content_keys))
        and set(getattr(drm, "kids", None) or []) <= set(drm.content_keys)
    )


class SegmentPool:
    """Decrypts segments on a thread pool as they arrive; a subclass decrypts one segment file into another."""

    drm: Any = None
    """The DRM that decrypts every segment; None when each segment has its own."""

    track_keys: list[str]
    """An entry for each content key that decrypts the segments, KID:KEY for CENC. A resume reuses a decrypted segment
    only with the same entries, and a list that is not empty makes the segment store remove each segment file that a
    .clear file replaces."""

    kids: CipherKids | None = None
    """The KIDs of each ciphertext segment, for a decrypter that reads them."""

    licence: Callable | None = None
    """The licence callback of the track, for a KID that only a segment names."""

    def __init__(self, workers: int | None = None, initializer: Callable[[], None] | None = None) -> None:
        self.pool = ThreadPoolExecutor(min(workers or os.cpu_count() or 4, MAX_WORKERS), initializer=initializer)
        self.futures: list[Future] = []

    def submit(self, segment: Path, output: Path) -> Future:
        """Queue one downloaded segment for decryption to output; the future gives output."""
        future = self.pool.submit(self.decrypt_segment, segment, output)
        self.futures.append(future)
        return future

    def decrypt_segment(self, segment: Path, output: Path) -> Path:
        """Decrypt segment to output, then remove segment.

        The output appears only once it is complete, so a segment file and its output never hold the same
        bytes in two states. A segment file that Windows still locks stays; the segment store removes it. A segment
        that fails to decrypt because it is not MP4, as an HTML page, raises NotMP4.
        """
        partial = output.with_name(output.name + ".!dev")
        partial.unlink(missing_ok=True)
        try:
            self.write(segment, partial)
            os.replace(partial, output)
        except Exception as e:
            if self.drm and not own_cipher(self.drm) and (error := not_mp4(segment, segment.name)):
                raise error from e
            raise
        finally:
            with contextlib.suppress(OSError):
                partial.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            segment.unlink()
        return output

    def write(self, segment: Path, output: Path) -> None:
        """Write the clear bytes of one segment to output."""
        raise NotImplementedError

    def init_bytes(self) -> bytes:
        """The init segment that heads the clear output."""
        raise NotImplementedError

    def finish(self) -> bytes:
        """Wait for every queued segment, then return the init segment bytes of the clear output."""
        try:
            for future in self.futures:
                future.result()
            return self.init_bytes()
        finally:
            self.close()

    def close(self) -> None:
        """Drop any pending work. Safe to call twice."""
        for future in self.futures:
            future.cancel()
        self.futures.clear()
        self.pool.shutdown(wait=True)


class SegmentDecrypter(SegmentPool):
    """Decrypts fMP4 segments as they arrive, via mp4decrypt --fragments-info, on a thread pool.

    mp4decrypt cannot read a bare `moof+mdat` segment on its own, so every call passes the
    track's init segment through --fragments-info for the moov it needs. One last call
    decrypts the init segment itself without that flag, which rewrites encv/enca back to the
    real codec 4CC. Concatenating that init segment with the decrypted segments gives the same
    bytes as decrypting the merged file in one pass. A segment with ``misread_kids`` goes to boltcutter.
    """

    kids: CipherKids

    def __init__(self, drm: SEGMENT_DRM_T, init_data: bytes, work_dir: Path, workers: int | None = None) -> None:
        if not binaries.Mp4decrypt:
            raise coded(OSError("mp4decrypt executable not found but is required."), APIErrorCode.DRM_ERROR)

        self.drm = drm
        self.kids = CipherKids(init_data)
        track_kids = kidless_track_kids(init_data)
        self.key_args = drm.mp4decrypt_key_args(track_kids)
        keys = drm.content_keys
        named = {*real_kids(drm), *track_kids.values(), *self.kids.moov.kids}
        self.track_keys = sorted(f"{_hex(kid)}:{_hex(keys[kid])}" for kid in named if kid in keys)
        """The KID:KEY pairs of the KIDs this track names: a licence can return keys for other tracks too."""

        work_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir = Path(tempfile.mkdtemp(prefix="segdec-", dir=work_dir))
        self.init_path = self.work_dir / "init.mp4"
        self.init_path.write_bytes(init_data)

        super().__init__(workers)
        self._init_bytes: bytes | None = None
        self.licence_turn = threading.Lock()
        self.asked: dict[UUID, Exception | None] = {}

    def write(self, segment: Path, output: Path) -> None:
        if kids := misread_kids(self.drm, self.kids.read(int(segment.stem), segment)):
            self.write_own_kids(segment, output, kids)
        else:
            self.run(["--fragments-info", str(self.init_path), str(segment), str(output)])

    def write_own_kids(self, segment: Path, output: Path, kids: set[UUID | None]) -> None:
        """Decrypt a segment with the ``misread_kids`` ``kids`` behind the init segment, whose length boltcutter keeps."""
        if self.licence:
            self.license_kids(self.licence, {kid for kid in kids if kid})
        joined = self.work_dir / segment.name
        try:
            with joined.open("wb") as dst, segment.open("rb") as src:
                dst.write(self.kids.init)
                shutil.copyfileobj(src, dst)
            decrypt_own_kids(self.drm, joined, kids)
            with joined.open("rb") as src, output.open("wb") as dst:
                src.seek(len(self.kids.init))
                shutil.copyfileobj(src, dst)
        finally:
            with contextlib.suppress(OSError):
                joined.unlink(missing_ok=True)

    def license_kids(self, licence: Callable, kids: set[UUID]) -> None:
        """License each of ``kids`` with no content key once for the whole track. Each segment raises a failed licence."""
        with self.licence_turn:
            for kid in kids - self.drm.content_keys.keys():
                if kid not in self.asked:
                    self.asked[kid] = None
                    self.drm.fragment_kids.add(kid)
                    try:
                        licence(self.drm, track_kid=kid)
                    except Exception as e:
                        self.asked[kid] = e
                if refused := self.asked[kid]:
                    raise refused

    def init_bytes(self) -> bytes:
        """Decrypt the init segment on first call and return its bytes.

        Independent of the media segments, so a rolling merge can write it at the head of the
        output before any segment lands. mp4decrypt leaves a sample entry with an all-zero KID encrypted when no
        content key stands in for that KID, although the segments name their own.
        """
        if self._init_bytes is None:
            decrypted_init = self.work_dir / "init_decrypted.mp4"
            self.run([str(self.init_path), str(decrypted_init)])
            init = decrypted_init.read_bytes()
            defaults = {entry[0] for entries in self.kids.moov.entries.values() for entry in entries if entry}
            zeroed = UUID(int=0) in defaults and defaults - {UUID(int=0)} <= self.drm.content_keys.keys()
            self._init_bytes = clear_header(init) if zeroed else init
        return self._init_bytes

    def close(self) -> None:
        """Drop any pending work and remove the temporary files. Safe to call twice."""
        super().close()
        shutil.rmtree(self.work_dir, ignore_errors=True)

    def run(self, args: list[str]) -> None:
        """Run mp4decrypt with the track keys and check its output.

        mp4decrypt exits 0 after it fails to process a file, so this also reads its stderr.
        """
        cmd = [str(binaries.Mp4decrypt), *self.key_args, *args]
        try:
            p = subprocess.run(
                cmd,
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.CalledProcessError as e:
            error = f"mp4decrypt failed on {args[-2]}: {e.stderr.strip() if e.stderr else f'exit code {e.returncode}'}"
            raise coded(RuntimeError(error), APIErrorCode.DRM_ERROR) from e
        if "failed to process" in p.stderr:
            raise coded(ToolFailed("mp4decrypt", p.returncode, cmd, p.stdout, p.stderr), APIErrorCode.DRM_ERROR)
        output = Path(args[-1])
        if not output.exists() or not output.stat().st_size:
            error = f"mp4decrypt failed on {args[-2]}: output file {output.name} is missing or empty"
            raise coded(RuntimeError(error), APIErrorCode.DRM_ERROR)


class AES128Decrypter(SegmentPool):
    """Decrypts HLS AES-128 segments: segment i with the content key and IV at i of ``pairs``, None for a clear one.

    The track never resumes, but ``track_keys`` still tells the segment store that .clear files replace segment files.
    """

    def __init__(self, pairs: Sequence[tuple[ClearKey, bytes] | None], workers: int | None = None) -> None:
        super().__init__(workers)
        self.pairs = pairs
        self.track_keys = [f"{i}:{pair[0].key.hex()}:{pair[1].hex()}" for i, pair in enumerate(pairs) if pair]

    def submit(self, segment: Path, output: Path) -> Future:
        """Queue one downloaded segment as the other pools do; a clear segment stays the file it is."""
        if self.pairs[int(segment.stem)]:
            return super().submit(segment, output)
        clear: Future[Path] = Future()
        clear.set_result(segment)
        return clear

    def write(self, segment: Path, output: Path) -> None:
        pair = self.pairs[int(segment.stem)]
        assert pair is not None
        drm, iv = pair
        drm.decrypt_to(segment, output, iv)

    def init_bytes(self) -> bytes:
        return b""


class PluginSegmentDecrypter(SegmentPool):
    """Decrypts each segment with the plugin of a DRM in segment mode. The init segment stays as it is."""

    def __init__(self, drm: CustomDRM, init_data: bytes, workers: int | None = None) -> None:
        super().__init__(workers)
        self.drm = drm
        self.init_data = init_data
        self.track_keys = [f"{_hex(drm.kid)}:{_hex(drm.key)}"] if drm.kid and drm.key else []

    def write(self, segment: Path, output: Path) -> None:
        self.drm.decrypt_to(segment, output)

    def init_bytes(self) -> bytes:
        return self.init_data


def block_interrupts() -> None:
    """Start each worker process from a thread that blocks SIGINT, so a worker that is still starting gets no Ctrl+C."""
    if hasattr(signal, "pthread_sigmask"):
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})


def start_worker() -> None:
    """Leave Ctrl+C and Ctrl+Break to the parent, which stops the workers, and end with a parent that ends without that stop."""
    for name in ("SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_IGN)
    if hasattr(signal, "pthread_sigmask"):
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
    if parent := multiprocessing.parent_process():
        threading.Thread(target=end_with, args=(parent.sentinel,), daemon=True).start()


def end_with(sentinel: int) -> None:
    """End this worker process when the parent process of the ``sentinel`` ends."""
    multiprocessing.connection.wait([sentinel])
    os._exit(1)


class SampleAESDecrypter(SegmentPool):
    """Decrypts SAMPLE-AES segments on worker processes: the cipher is Python, so threads would share one GIL.

    The threads of the pool wait for the workers and run the checks of SampleAES. A segment of the download takes
    the IV at its index in ``ivs``; a keyed span after the download gives its own (``decrypt_span``).
    """

    def __init__(self, workers: int | None = None, drm: SampleAES | None = None, ivs: Sequence[bytes] = ()) -> None:
        cpus = os.cpu_count() or 4
        count = min(workers or cpus, cpus, MAX_WORKERS)
        super().__init__(count, block_interrupts)
        self.procs = ProcessPoolExecutor(
            count, mp_context=multiprocessing.get_context("spawn"), initializer=start_worker
        )
        self.drm = drm
        self.ivs = ivs
        self.track_keys = [f"{drm.key.hex()}:{hashlib.sha256(b''.join(ivs)).hexdigest()}"] if drm else []

    def write(self, segment: Path, output: Path) -> None:
        assert self.drm is not None
        self.drm.decrypt_to(segment, output, self.ivs[int(segment.stem)], self.procs)

    def init_bytes(self) -> bytes:
        return b""

    def decrypt_span(self, drm: SampleAES, files: list[Path], ivs: list[bytes]) -> None:
        """Decrypt each segment file of a keyed span in place with its IV; the first failure or a cancel stops the span.

        The first segment of an unchecked content key decrypts alone, so that its decode check reads that segment. It
        runs on a thread of the pool, which starts a worker with SIGINT blocked.
        """
        first = int(drm.decodes is None)
        if first:
            self.pool.submit(drm.decrypt, files[0], ivs[0], self.procs).result()
        pending = {
            self.pool.submit(drm.decrypt, f, iv, self.procs) for f, iv in zip(files[first:], ivs[first:], strict=True)
        }
        self.futures += pending
        while pending:
            done, pending = wait(pending, timeout=0.25, return_when=FIRST_EXCEPTION)
            for future in done:
                future.result()
            if DOWNLOAD_CANCELLED.is_set():
                raise DownloadCancelled()

    def close(self) -> None:
        """Drop any pending work and stop the worker processes. Safe to call twice."""
        super().close()
        self.procs.shutdown(wait=True, cancel_futures=True)


def make_decrypter(
    drm: Any, init_data: bytes, work_dir: Path, workers: int | None = None, ivs: Sequence[bytes] = ()
) -> SegmentPool:
    """The segment decrypter of a DRM that `can_use` accepts; a SAMPLE-AES segment takes its IV from ``ivs``."""
    if isinstance(drm, SampleAES):
        return SampleAESDecrypter(workers, drm, ivs)
    if isinstance(drm, CustomDRM):
        return PluginSegmentDecrypter(drm, init_data, workers)
    return SegmentDecrypter(drm, init_data, work_dir, workers)
