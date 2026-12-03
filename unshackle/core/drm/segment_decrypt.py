from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.drm import CustomDRM, real_kids
from unshackle.core.drm.clearkey_cenc import ClearKeyCENC
from unshackle.core.drm.key_args import _hex
from unshackle.core.drm.playready import PlayReady
from unshackle.core.drm.verify import kidless_track_kids
from unshackle.core.drm.widevine import Widevine
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.utils.subprocess import ToolFailed

SEGMENT_DRM_T = Widevine | PlayReady | ClearKeyCENC

MAX_WORKERS = 16


def can_use(drm: Any, decryption: str, init: bytes | None = None) -> bool:
    """Whether unshackle can decrypt a track's segments one by one as they download.

    A track whose ``init`` mp4decrypt cannot key goes to the whole-file decrypt, which has the shaka fallback.
    So does a track whose DRM names a KID with no content key, as only that decrypt can license a KID the file uses.
    A plugin DRM that decrypts per segment always can: it needs neither mp4decrypt nor an init segment.
    """
    if isinstance(drm, CustomDRM):
        return drm.plugin.mode == "segment"
    return (
        isinstance(drm, (Widevine, PlayReady, ClearKeyCENC))
        and str(decryption).lower() == "mp4decrypt"
        and config.decrypt_segments
        and bool(binaries.Mp4decrypt)
        and not (init and set(kidless_track_kids(init).values()) - set(drm.content_keys))
        and set(getattr(drm, "kids", None) or []) <= set(drm.content_keys)
    )


class SegmentPool:
    """Decrypts segments on a thread pool as they arrive; a subclass decrypts one segment file into another."""

    track_keys: list[str]
    """The KID:KEY pairs that decrypt the segments: a resume reuses a decrypted segment only with the same pairs."""

    def __init__(self, workers: int | None = None) -> None:
        self.pool = ThreadPoolExecutor(max_workers=min(workers or os.cpu_count() or 4, MAX_WORKERS))
        self.futures: list[Future] = []

    def submit(self, segment: Path, output: Path) -> Future:
        """Queue one downloaded segment for decryption to output; the future gives output."""
        future = self.pool.submit(self.decrypt_segment, segment, output)
        self.futures.append(future)
        return future

    def decrypt_segment(self, segment: Path, output: Path) -> Path:
        """Decrypt segment to output, then remove segment.

        The output appears only once it is complete, so a segment file and its output never hold the same
        bytes in two states. A segment file that Windows still locks stays; the segment store removes it.
        """
        partial = output.with_name(output.name + ".!dev")
        partial.unlink(missing_ok=True)
        try:
            self.write(segment, partial)
            os.replace(partial, output)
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
    bytes as decrypting the merged file in one pass.
    """

    def __init__(self, drm: SEGMENT_DRM_T, init_data: bytes, work_dir: Path, workers: int | None = None) -> None:
        if not binaries.Mp4decrypt:
            raise coded(OSError("mp4decrypt executable not found but is required."), APIErrorCode.DRM_ERROR)

        self.drm = drm
        track_kids = kidless_track_kids(init_data)
        self.key_args = drm.mp4decrypt_key_args(track_kids)
        keys = drm.content_keys
        self.track_keys = sorted(
            f"{_hex(kid)}:{_hex(keys[kid])}" for kid in {*real_kids(drm), *track_kids.values()} if kid in keys
        )
        """The KID:KEY pairs of the KIDs this track names: a licence can return keys for other tracks too."""

        work_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir = Path(tempfile.mkdtemp(prefix="segdec-", dir=work_dir))
        self.init_path = self.work_dir / "init.mp4"
        self.init_path.write_bytes(init_data)

        super().__init__(workers)
        self._init_bytes: bytes | None = None

    def write(self, segment: Path, output: Path) -> None:
        self.run(["--fragments-info", str(self.init_path), str(segment), str(output)])

    def init_bytes(self) -> bytes:
        """Decrypt the init segment on first call and return its bytes.

        Independent of the media segments, so a rolling merge can write it at the head of the
        output before any segment lands.
        """
        if self._init_bytes is None:
            decrypted_init = self.work_dir / "init_decrypted.mp4"
            self.run([str(self.init_path), str(decrypted_init)])
            self._init_bytes = decrypted_init.read_bytes()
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


def make_decrypter(drm: Any, init_data: bytes, work_dir: Path, workers: int | None = None) -> SegmentPool:
    """The segment decrypter of a DRM that `can_use` accepts."""
    if isinstance(drm, CustomDRM):
        return PluginSegmentDecrypter(drm, init_data, workers)
    return SegmentDecrypter(drm, init_data, work_dir, workers)
