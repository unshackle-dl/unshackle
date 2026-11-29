"""The segment store: the segment directory of one segmented track, from restore to removal.

A later run can reuse the completed segment files of a track only after the manifest proves that the
segmentation did not change. The proof is a digest of the segmentation, kept in a JSON sidecar beside the
directory. The sidecar is never a file inside the directory: the parsers merge by globbing the directory with
no extension filter, so they would join any file in there into the output.

Track.download calls restore() before the parser and abandon() when the download fails. The parser calls
open() once its download mode is final, merging() when the last segment is on disk, rewriting() before its
merge first changes a segment file, and complete() after the merge. A DASH track collapsed to one ranged download
never opens the store: it makes no segment files.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

from unshackle.core.config import config
from unshackle.core.drm import DRM_T, PlayReady, Widevine
from unshackle.core.temp import resume_stash

if TYPE_CHECKING:
    from unshackle.core.tracks.track import Track

_VERSION = 1

log = logging.getLogger("track")


@dataclass(frozen=True)
class DownloadMode:
    """The final download mode of a track: what the resume verdict reads."""

    segment_decrypt: bool = False
    rolling_merge: bool = False
    drm: DRM_T | None = None
    aes128: bool = False
    merge_rewrites: bool = False
    """The merge rewrites segment files in place before it reads them."""


def _strip_url(url: str | None) -> str:
    """Drop query and fragment: auth tokens rotate between runs and would make every digest unique."""
    if not url:
        return ""
    scheme, netloc, path, _, _ = urlsplit(url)
    return urlunsplit((scheme, netloc, path, "", ""))


def fingerprint(
    manifest_url: str | None,
    segments: Sequence[tuple[str, str | None]],
    extra: Sequence[str] = (),
) -> str:
    """Stable digest of the segmentation of a track.

    Hashes the manifest URL and each segment URL without their query, the segment count, and each byte
    range as it is. When the stripped URLs are not unique, the query is the only identity and is kept.
    extra carries identity inputs of one protocol.
    """
    stripped = [[_strip_url(url), byte_range or ""] for url, byte_range in segments]
    if len({tuple(pair) for pair in stripped}) != len(stripped):
        stripped = [[url, byte_range or ""] for url, byte_range in segments]
    payload = {
        "version": _VERSION,
        "manifest": _strip_url(manifest_url),
        "count": len(segments),
        "segments": stripped,
        "extra": list(extra),
    }
    canonical = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sidecar(save_dir: Path) -> Path:
    return save_dir.with_name(save_dir.name + ".resume.json")


class SegmentStore:
    """The segment directory of one track, its resume sidecar and its stash entry."""

    def __init__(self, track: Track, save_dir: Path) -> None:
        self.track = track
        self.save_dir = save_dir
        self.mode = DownloadMode()

    @property
    def sidecar(self) -> Path:
        return _sidecar(self.save_dir)

    @property
    def keeps(self) -> bool:
        """True when a failed download keeps its completed segments for the next run."""
        return config.continue_downloads and self._owned

    def resumable(self, mode: DownloadMode) -> bool:
        """True when the segments of a download in this mode can cross a run boundary.

        Segment decryption decrypts each segment in place, so a kept one would be decrypted twice or never.
        A rolling merge unlinks each segment once it appends it, so nothing is left to reuse. The HLS merge
        decrypts AES-128 segments and every DRM other than Widevine and PlayReady in place, segment by
        segment, so a kept file can be plain or encrypted.
        """
        if not self.keeps or mode.segment_decrypt or mode.rolling_merge:
            return False
        if self.track.descriptor is self.track.Descriptor.HLS:
            return not mode.aes128 and (mode.drm is None or isinstance(mode.drm, (Widevine, PlayReady)))
        return True

    def open(
        self,
        manifest_url: str | None,
        segments: Sequence[tuple[str, str | None]],
        extra: Sequence[str] = (),
        *,
        mode: DownloadMode,
    ) -> bool:
        """Make the directory ready for the download and return True when it keeps the segments of a prior run.

        Call it once the download mode is final. The segments of a prior run stay only when the mode is
        resumable and the sidecar records the same digest; otherwise the directory starts empty.
        """
        self.mode = mode
        resumable = self.resumable(mode)
        digest = fingerprint(manifest_url, segments, extra)
        reused = resumable and self._recorded_digest() == digest
        if not reused:
            shutil.rmtree(self.save_dir, ignore_errors=True)
        self.save_dir.mkdir(parents=True, exist_ok=True)
        # a file the wipe could not remove (locked on Windows) belongs to another segmentation
        if resumable and (reused or not any(self.save_dir.iterdir())):
            self.sidecar.write_text(json.dumps({"version": _VERSION, "digest": digest}), encoding="utf-8")
        else:
            self.sidecar.unlink(missing_ok=True)
        return reused

    def merging(self) -> None:
        """End the download phase: remove the .!dev files that superseded downloads left, so no merge reads one.

        When the mode says the merge rewrites segments in place (the WebVTT rebase of a multi-period DASH
        subtitle), the sidecar goes now. HLS calls rewriting() itself before its first rewrite. Any other merge
        only reads and deletes segments, so a merge that fails leaves segments that are still good.
        """
        if self.save_dir.is_dir():
            for control_file in self.save_dir.rglob("*.!dev"):
                control_file.unlink(missing_ok=True)
        if self.mode.merge_rewrites:
            self.rewriting()

    def rewriting(self) -> None:
        """Withdraw the sidecar before the merge rewrites a segment in place, so no later run reuses a rewritten one.

        Call it before every in-place write. Until then the merge only reads segments, so a merge step that fails
        (an init fetch, a licence) keeps them.
        """
        self.sidecar.unlink(missing_ok=True)

    def complete(self) -> None:
        """Remove the directory and its sidecar after the merge, also when a superseded download left a file."""
        if self._owned:
            shutil.rmtree(self.save_dir, ignore_errors=True)
        self.sidecar.unlink(missing_ok=True)

    def restore(self) -> None:
        """Start a download: take back a stashed directory and drop its partial files, or wipe it when nothing is kept.

        A partial file never crosses a run boundary. A completed segment does, and open() decides if the download
        uses it.
        """
        if self.keeps:
            self._unstash()
        self._sweep(self.keeps)

    def abandon(self) -> None:
        """Clean up a failed or cancelled download and stash the directory when a later run can use it.

        A directory without a sidecar goes: the next run would wipe it. The downloader does not wait for its
        workers on failure, so on Windows one can still hold a .!dev file open (WinError 32). A cleanup error
        must not replace the error of the download.
        """
        keep = self.keeps and self.sidecar.exists()
        with contextlib.suppress(OSError):
            self._sweep(keep)
        if keep:
            with contextlib.suppress(OSError):
                self._stash()

    @property
    def _owned(self) -> bool:
        """False for a directory the store must never remove, such as the temp directory of a URL track."""
        return self.save_dir.name.endswith("_segments")

    def _recorded_digest(self) -> str | None:
        """The digest in the sidecar; None when it is missing, unreadable or malformed."""
        try:
            data = json.loads(self.sidecar.read_text(encoding="utf-8"))
            return data.get("digest") or None
        except (OSError, ValueError, AttributeError):
            return None

    def _sweep(self, keep: bool) -> None:
        """Keep only completed segments and the sidecar when keep is set, else remove both."""
        if not self._owned:
            return
        if keep:
            if self.save_dir.exists():
                for partial in self.save_dir.rglob("*.!dev"):
                    partial.with_name(partial.name.removesuffix(".!dev")).unlink(missing_ok=True)
                    partial.unlink(missing_ok=True)
        else:
            if self.save_dir.exists():
                shutil.rmtree(self.save_dir)
            self.sidecar.unlink(missing_ok=True)

    def _move(self, target: Path) -> None:
        """Rename the directory, then its sidecar. A failure only logs."""
        try:
            self.save_dir.rename(target)
        except OSError as e:
            log.debug("Could not move %s: %s", self.save_dir, e)
            return
        try:
            if self.sidecar.exists():
                self.sidecar.replace(_sidecar(target))
        except OSError as e:
            log.debug("Could not move %s: %s", self.sidecar, e)

    def _stash(self) -> None:
        """Move the completed segments, then the sidecar, into the stash file by file. Skip a segment on an OS error.

        A directory rename would be simpler, but on Windows a worker that still writes a partial file after the
        failure blocks the rename of its directory (WinError 5), and the task directory removal then loses it all.
        """
        stash = resume_stash()
        if stash is None or not self.save_dir.is_dir():
            return
        target = stash / self.save_dir.name
        if target.exists():
            return
        target.mkdir(parents=True)
        for path in self.save_dir.rglob("*"):
            if not path.is_file() or path.name.endswith(".!dev") or path.with_name(path.name + ".!dev").exists():
                continue
            moved = target / path.relative_to(self.save_dir)
            try:
                moved.parent.mkdir(parents=True, exist_ok=True)
                path.replace(moved)
            except OSError as e:
                log.debug("Could not stash %s: %s", path, e)
        sidecar = _sidecar(target)
        self.sidecar.replace(sidecar)
        # replace keeps the old mtime, and the stash sweep ages entries by it
        os.utime(sidecar)

    def _unstash(self) -> None:
        """Move a stashed directory and its sidecar back, if the stash has them and the directory is free."""
        stash = resume_stash()
        if stash is None:
            return
        stashed = SegmentStore(self.track, stash / self.save_dir.name)
        if stashed.save_dir.is_symlink() or not stashed.save_dir.is_dir() or self.save_dir.exists():
            return
        stashed._move(self.save_dir)
