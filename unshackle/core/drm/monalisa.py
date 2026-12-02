"""
MonaLisa DRM System.

A WASM-based DRM system that uses local content key extraction from ticket data.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

from unshackle.core.cdm.monalisa import MonaLisaCDM
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.utils.subprocess import run_step

log = logging.getLogger(__name__)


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
        ticket: str | bytes,
        device_path: Path,
        tool_path: Path | None = None,
        command_builder: Callable[[Path, Path, Path, str, str], Sequence[str | Path]] | None = None,
        segment_decrypt: bool = True,
        **kwargs: Any,
    ) -> None:
        """
        Initialise MonaLisa DRM.

        Args:
            ticket: PSSH value from service API (base64 string or raw bytes).
            device_path: Path to the CDM device file (.mld).
            tool_path: Optional path to an external decryption binary.
            command_builder: Optional callback `(tool_path, src, dst, kid_hex, key_hex) -> args`
                that builds the decryption CLI invocation (default: `-i src -o dst -k kid:key`).
            segment_decrypt: Whether the external tool supports per-segment decryption.
            **kwargs: Additional metadata stored in self.data.

        Raises:
            TicketNotFound: If ticket/PSSH is empty.
            KeyExtractionFailed: If content key extraction fails.
        """
        if not ticket:
            raise MonaLisa.Exceptions.TicketNotFound("No PSSH/ticket data provided.")

        self._ticket = ticket
        self._device_path = device_path
        self._tool_path = tool_path
        self._command_builder = command_builder
        self._segment_decrypt = segment_decrypt
        self._decrypted_segments: int = 0
        self._kid: UUID | None = None
        self._key: str | None = None
        self.data: dict = kwargs or {}

        self.extract_keys()

    def extract_keys(self) -> None:
        """Extract keys from the ticket using the MonaLisa CDM."""

        try:
            cdm = MonaLisaCDM(device_path=self._device_path)
            session_id = cdm.open()
            try:
                keys = cdm.extract_keys(self._ticket)
                if keys:
                    kid_hex = keys.get("kid")
                    if kid_hex:
                        self._kid = UUID(hex=kid_hex)
                    self._key = keys.get("key")
            finally:
                cdm.close(session_id)
        except Exception as e:
            raise MonaLisa.Exceptions.KeyExtractionFailed(f"Failed to extract keys: {e}")  # noqa: B904

    @classmethod
    def from_ticket(
        cls,
        ticket: str | bytes,
        device_path: Path,
        tool_path: Path | None = None,
        command_builder: Callable[[Path, Path, Path, str, str], Sequence[str | Path]] | None = None,
        segment_decrypt: bool = True,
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
    def key(self) -> str | None:
        """Get the content key as hex string."""
        return self._key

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
    def content_keys(self) -> dict[UUID, str]:
        """
        Get content keys in the same format as Widevine/PlayReady.

        Returns:
            Dictionary mapping KID to the content key hex string.
        """
        if self._kid and self._key:
            return {self._kid: self._key}
        return {}

    @property
    def supports_segment_decrypt(self) -> bool:
        """Whether the configured external tool supports per-segment decryption."""
        return self._segment_decrypt

    @property
    def track_decrypted(self) -> bool:
        """Whether the service already decrypted the whole track into one clear segment file.

        The service can keep its merged ciphertext beside that file, and the merge leaves it out.
        """
        return not self._segment_decrypt and self._decrypted_segments > 0

    @property
    def key_pair(self) -> str:
        """The formatted ``KID:KEY`` for CLI decryptors (32hex:32hex)."""
        if self._kid and self._key:
            return f"{self._kid.hex}:{self._key}"
        return ""

    def decrypt_segment(self, segment_path: Path, output_path: Path | None = None) -> None:
        """
        Decrypt an individual segment file using the configured CLI tool via subprocess.

        Args:
            segment_path: Path to the segment file to decrypt.
            output_path: Optional path for the decrypted output segment.
        """
        self._execute_decrypt(segment_path, output_path, timeout=60)
        self._decrypted_segments += 1

    def decrypt(self, path: Path, output_path: Path | None = None, *, is_segment: bool = False) -> None:
        """
        Decrypt a media file (segment or track) using the configured CLI tool via subprocess.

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
        if output_path and not self._segment_decrypt:
            self._decrypted_segments += 1

    def _execute_decrypt(
        self,
        path: Path,
        output_path: Path | None = None,
        *,
        timeout: float | None = None,
    ) -> None:
        """Run the external tool into a temporary file, which replaces the target only on success."""
        if not path or not path.exists():
            raise ValueError(f"Target file does not exist: {path}")

        if not self._tool_path or not self._tool_path.exists():
            raise RuntimeError(f"MonaLisa decryption tool missing: {self._tool_path or 'no tool_path given'}")

        if not self.key or not self.kid:
            raise MonaLisa.Exceptions.KeyExtractionFailed("Missing content key for decryption.")

        target_output = output_path or path
        temp_out = target_output.with_stem(f"{target_output.stem}_decrypted")
        cmd: Sequence[str | Path] = [self._tool_path, "-i", path, "-o", temp_out, "-k", self.key_pair]
        if self._command_builder:
            cmd = self._command_builder(self._tool_path, path, temp_out, self.kid.hex, self.key)
        run_step(
            cmd,
            output=temp_out,
            label=f"MonaLisa decryption of {path.name}",
            timeout=timeout,
        )
        temp_out.replace(target_output)
