"""
MonaLisa DRM System.

A WASM-based DRM system that uses local content key extraction from ticket data.
"""

from __future__ import annotations

import base64
import functools
import gc
import logging
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

from unshackle.core import binaries
from unshackle.core.cdm.monalisa import MonaLisaCDM
from unshackle.core.drm.bbts import decrypt_bbts
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.utils.subprocess import run_step

log = logging.getLogger(__name__)

CommandBuilder = Callable[[Path, Path, Path, str, str], Sequence[str | Path]]

CDM_LOCK = threading.Lock()


def bbtsdecrypt_command(tool_path: Path, src: Path, dst: Path, kid: str, key: str) -> Sequence[str | Path]:
    """The bbtsdecrypt command that decrypts one file, a segment or a whole track."""
    return [tool_path, "-i", src, "-o", dst, "-k", f"{kid}:{key}"]


@functools.cache
def local_tool() -> Path | None:
    """This machine's bbtsdecrypt, which decrypts each segment, or None for the built-in decrypter."""
    return binaries.find("bbtsdecrypt", "bbtsdecryptor", "bbts-decrypt", "bbts-decryptor")


def monalisa_drm(track: Any) -> MonaLisa | None:
    """The MonaLisa DRM of a track, with or without a content key."""
    return next((d for d in getattr(track, "drm", None) or [] if isinstance(d, MonaLisa)), None)


class MonaLisa:
    """
    MonaLisa DRM System.

    Unlike Widevine/PlayReady, MonaLisa does not use a challenge/response flow
    with a license server. Instead, the service API gives the PSSH value (ticket)
    directly, and a WASM module extracts the content keys locally.
    """

    class Exceptions:
        class TicketNotFound(Exception):
            """Raised when the caller gives no PSSH/ticket data."""

            error_code = APIErrorCode.DRM_ERROR

        class KeyExtractionFailed(Exception):
            """Raised when content key extraction from the ticket fails."""

            error_code = APIErrorCode.DRM_ERROR

    def __init__(
        self,
        ticket: str | bytes | None = None,
        device_path: Path | None = None,
        tool_path: Path | None = None,
        command_builder: CommandBuilder | None = None,
        segment_decrypt: bool | None = None,
        *,
        kid: UUID | str | None = None,
        **kwargs: Any,
    ) -> None:
        """
        Initialise MonaLisa DRM.

        Args:
            ticket: PSSH value from service API (base64 string or raw bytes).
            device_path: Path to the CDM device file (.mld).
            tool_path: Optional path to an external decryption binary; without it, this machine's
                tool (`local_tool`) decrypts, else the built-in BBTS decrypter.
            command_builder: Optional callback `(tool_path, src, dst, kid_hex, key_hex) -> args`
                that builds the decryption CLI invocation (default: `bbtsdecrypt_command`).
            segment_decrypt: Whether the decrypter supports per-segment decryption.
            kid: The KID of a copy with no ticket, whose content key comes from elsewhere (a remote server).
            **kwargs: Additional metadata stored in self.data.

        Raises:
            TicketNotFound: If ticket/PSSH is empty and the caller gives no kid.
            KeyExtractionFailed: If content key extraction fails.
        """
        if not ticket and kid is None:
            raise MonaLisa.Exceptions.TicketNotFound("No PSSH/ticket data provided.")

        self._ticket = ticket or ""
        self._device_path = device_path
        self._tool_path = tool_path
        self._command_builder = command_builder or bbtsdecrypt_command
        self._segment_decrypt = segment_decrypt
        self._decrypted_segments: int = 0
        self._kid: UUID | None = kid if kid is None or isinstance(kid, UUID) else UUID(hex=kid)
        self.content_keys: dict[UUID, str] = {}
        self.data: dict = kwargs or {}

        if ticket:
            self.extract_keys()

    def extract_keys(self) -> None:
        """Extract keys from the ticket using the MonaLisa CDM.

        One licence at a time per process (`CDM_LOCK`): concurrent wasmtime sessions corrupt its shared function table.
        """

        if self._device_path is None:
            raise MonaLisa.Exceptions.KeyExtractionFailed("Failed to extract keys: no MonaLisa device file")
        with CDM_LOCK:
            try:
                keys = self._cdm_keys(self._device_path)
                if keys:
                    kid_hex = keys.get("kid")
                    if kid_hex:
                        self._kid = UUID(hex=kid_hex)
                    if self._kid and keys.get("key"):
                        self.content_keys[self._kid] = keys["key"]
                return
            except Exception as e:
                error = str(e)
            # the failed licence's traceback holds a wasmtime Store: free it while the lock is held
            gc.collect()
            raise MonaLisa.Exceptions.KeyExtractionFailed(f"Failed to extract keys: {error}")

    def _cdm_keys(self, device_path: Path) -> dict[str, Any]:
        """The KID and content key that one MonaLisa CDM session reads from the ticket."""
        cdm = MonaLisaCDM(device_path=device_path)
        session_id = cdm.open()
        try:
            return cdm.extract_keys(self._ticket)
        finally:
            cdm.close(session_id)

    def to_dict(self) -> dict[str, Any]:
        """This DRM in the export form; see ``wire.drm_to_dict``."""
        from unshackle.core.wire import drm_to_dict

        return drm_to_dict(self)

    @classmethod
    def from_ticket(
        cls,
        ticket: str | bytes,
        device_path: Path,
        tool_path: Path | None = None,
        command_builder: CommandBuilder | None = None,
        segment_decrypt: bool | None = None,
    ) -> MonaLisa:
        """
        Make a MonaLisa DRM instance from a PSSH/ticket.

        Args:
            ticket: PSSH value from service API.
            device_path: Path to the CDM device file (.mld).
            tool_path: Optional path to an external decryption binary.
            command_builder: Optional callback that builds the decryption CLI invocation.
            segment_decrypt: Whether the external tool supports per-segment decryption.

        Returns:
            MonaLisa DRM instance with extracted keys.
        """
        return cls(
            ticket=ticket,
            device_path=device_path,
            tool_path=tool_path,
            command_builder=command_builder,
            segment_decrypt=segment_decrypt,
        )

    @property
    def kid(self) -> UUID | None:
        """Get the Key ID."""
        return self._kid

    @property
    def kids(self) -> list[UUID]:
        """The KID of the track's content key, as a list like the other DRM systems give."""
        return [self._kid] if self._kid else []

    @property
    def key(self) -> str | None:
        """Get the content key as hex string."""
        return self.content_keys.get(self._kid) if self._kid else None

    @property
    def pssh(self) -> str:
        """
        Get the raw PSSH/ticket value as a string.

        Returns:
            The raw PSSH value as a base64 string.
        """
        if isinstance(self._ticket, bytes):
            try:
                return self._ticket.decode("utf-8")
            except UnicodeDecodeError:
                # Tickets are typically base64, so ASCII is a reasonable fallback.
                try:
                    return self._ticket.decode("ascii")
                except UnicodeDecodeError as e:
                    raise ValueError(
                        f"Ticket bytes must be UTF-8 text or ASCII base64; got undecodable bytes (len={len(self._ticket)})"
                    ) from e
        return self._ticket

    @property
    def content_id(self) -> str | None:
        """
        Extract the Content ID from the PSSH for display.

        The PSSH contains an embedded Content ID at bytes 21-75 with format:
        H5DCID-V3-P1-YYYYMMDD-HHMMSS-MEDIAID-TIMESTAMP-SUFFIX

        Returns:
            The Content ID string if extractable, None otherwise.
        """
        try:
            if isinstance(self._ticket, bytes):
                data = self._ticket
            else:
                data = base64.b64decode(self._ticket)

            # Content ID is at bytes 21-75 (55 bytes)
            if len(data) >= 76:
                content_id = data[21:76].decode("ascii")
                if content_id.startswith("H5DCID-"):
                    return content_id
        except (ValueError, TypeError):
            pass

        return None

    @property
    def tool(self) -> Path | None:
        """The external decrypter: the service's, else this machine's (`local_tool`), else None."""
        if self._tool_path is None:
            self._tool_path = local_tool()
        return self._tool_path

    @property
    def supports_segment_decrypt(self) -> bool:
        """Whether the decrypter supports per-segment decryption; the built-in one does."""
        return self._segment_decrypt is not False

    @property
    def track_decrypted(self) -> bool:
        """Whether the service already decrypted the whole track into one clear segment file.

        The service can keep its merged ciphertext beside that file, and the merge leaves it out.
        """
        return self._segment_decrypt is False and self._decrypted_segments > 0

    @property
    def key_pair(self) -> str:
        """The formatted ``KID:KEY`` for CLI decryptors (32hex:32hex)."""
        if self._kid and self.key:
            return f"{self._kid.hex}:{self.key}"
        return ""

    def decrypt_segment(self, segment_path: Path, output_path: Path | None = None) -> None:
        """
        Decrypt an individual segment file with the external tool, else the built-in decrypter.

        Args:
            segment_path: Path to the segment file to decrypt.
            output_path: Optional path for the decrypted output segment.
        """
        self._execute_decrypt(segment_path, output_path, timeout=60)
        self._decrypted_segments += 1

    def decrypt(self, path: Path, output_path: Path | None = None, *, is_segment: bool = False) -> None:
        """
        Decrypt a media file (segment or track) with the external tool, else the built-in decrypter.

        A whole-track tool runs once on a service's own merged file, which the service gives an ``output_path``.
        The in-place calls of core after it do nothing.

        Args:
            path: Path to the target file to decrypt.
            output_path: Optional path for the decrypted output file.
            is_segment: Set True if this is an individual segment rather than a full track.
        """
        if is_segment:
            return self.decrypt_segment(path, output_path)

        # If segments were already decrypted during chunk downloads, skip reprocessing on final track.
        if self._decrypted_segments > 0:
            log.debug(
                "MonaLisa: Track already decrypted during segment downloads (%s segments)", self._decrypted_segments
            )
            return

        self._execute_decrypt(path, output_path)
        if output_path and self._segment_decrypt is False:
            self._decrypted_segments += 1

    def _execute_decrypt(
        self,
        path: Path,
        output_path: Path | None = None,
        *,
        timeout: float | None = None,
    ) -> None:
        """Decrypt into a temporary file, which replaces the target only on success.

        Without an external tool, the built-in BBTS decrypter does the work.
        """
        if not path or not path.exists():
            raise ValueError(f"Target file does not exist: {path}")

        tool = self.tool
        if tool and not tool.exists():
            raise RuntimeError(f"MonaLisa decryption tool missing: {tool}")

        if not self.key or not self.kid:
            raise MonaLisa.Exceptions.KeyExtractionFailed("Missing content key for decryption.")

        target_output = output_path or path
        temp_out = target_output.with_stem(f"{target_output.stem}_decrypted")
        if tool:
            run_step(
                self._command_builder(tool, path, temp_out, self.kid.hex, self.key),
                output=temp_out,
                label=f"MonaLisa decryption of {path.name}",
                timeout=timeout,
            )
        else:
            try:
                decrypt_bbts(path, temp_out, bytes.fromhex(self.key))
            except BaseException:
                temp_out.unlink(missing_ok=True)
                raise
        temp_out.replace(target_output)
