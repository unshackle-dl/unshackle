"""
Custom DRM System.

A generic extensible DRM abstraction supporting local key extraction,
certificate + challenge/response flows, multi-key/IV rotation,
declarative CLI templates, built-in decryptor registry, and Remote compatibility.
"""

from __future__ import annotations

import base64
import functools
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from Crypto.Cipher import AES
from Crypto.Util import Counter
from Crypto.Util.Padding import unpad

from unshackle.core import binaries
from unshackle.core.drm.bbts import decrypt_bbts
from unshackle.core.remote_protocol import APIErrorCode
from unshackle.core.utils.subprocess import run_step

log = logging.getLogger(__name__)

CommandBuilder = Callable[[Path, Path, Path, str, str], Sequence[str | Path]]
KeyResolver = Callable[["CustomDRM"], dict[UUID, str] | tuple[UUID | None, str] | None]
DecryptFn = Callable[..., None]


def default_command_builder(tool_path: Path, src: Path, dst: Path, kid: str, key: str) -> Sequence[str | Path]:
    """Default CLI command builder: `<tool> -i <src> -o <dst> -k <kid>:<key>`."""
    return [tool_path, "-i", src, "-o", dst, "-k", f"{kid}:{key}"]


def _decrypt_builtin_bbts(src: Path, dst: Path, drm: CustomDRM, **_ctx: Any) -> None:
    if not drm.key:
        raise CustomDRM.Exceptions.KeyExtractionFailed("Missing content key for BBTS decryption.")
    decrypt_bbts(src, dst, bytes.fromhex(drm.key))


def _decrypt_builtin_aes_cbc(src: Path, dst: Path, drm: CustomDRM, **ctx: Any) -> None:
    key_hex = ctx.get("key") or drm.key
    iv_hex = ctx.get("iv") or drm.iv_hex
    if not key_hex or not iv_hex:
        raise CustomDRM.Exceptions.KeyExtractionFailed("AES-128-CBC requires both key and IV.")
    cipher = AES.new(bytes.fromhex(key_hex), AES.MODE_CBC, iv=bytes.fromhex(iv_hex))
    dst.write_bytes(unpad(cipher.decrypt(src.read_bytes()), AES.block_size))


def _decrypt_builtin_aes_ctr(src: Path, dst: Path, drm: CustomDRM, **ctx: Any) -> None:
    key_hex = ctx.get("key") or drm.key
    iv_hex = ctx.get("iv") or drm.iv_hex
    if not key_hex or not iv_hex:
        raise CustomDRM.Exceptions.KeyExtractionFailed("AES-128-CTR requires both key and IV.")
    iv_int = int.from_bytes(bytes.fromhex(iv_hex), "big")
    ctr = Counter.new(128, initial_value=iv_int)
    cipher = AES.new(bytes.fromhex(key_hex), AES.MODE_CTR, counter=ctr)
    dst.write_bytes(cipher.decrypt(src.read_bytes()))


_BUILTIN_DECRYPTORS: dict[str, Callable[..., None]] = {
    "bbts": _decrypt_builtin_bbts,
    "aes-128-cbc": _decrypt_builtin_aes_cbc,
    "aes-128-ctr": _decrypt_builtin_aes_ctr,
}


@functools.cache
def find_tool(*candidates: str) -> Path | None:
    """Locate an external decryption binary from candidate names."""
    if not candidates:
        return None
    return binaries.find(*candidates)


def custom_drm(track: Any) -> CustomDRM | None:
    """Return the first CustomDRM attached to `track`, if any."""
    return next((d for d in getattr(track, "drm", None) or [] if isinstance(d, CustomDRM)), None)


class CustomDRM:
    """
    Generic Custom DRM system for service-specific or non-standard protections.

    Supports:
    - Local key extraction via `key_resolver` and optional `session_initializer`.
    - Certificate + challenge/response flows via `certificate_resolver`,
      `challenge_builder`, `license_requester`, and `license_parser`.
    - Multi-key (`kids`), per-key/static IVs (`ivs`, `iv`), and `probe_kid`.
    - Built-in `decryptor` registry (`"bbts"`, `"aes-128-cbc"`, `"aes-128-ctr"`),
      declarative `command_template` / `tool_names`, `command_builder`, or `decrypt_fn`.
    """

    class Exceptions:
        class TicketNotFound(Exception):
            """Raised when neither ticket/PSSH nor KID/resolver is provided."""

            error_code = APIErrorCode.DRM_ERROR

        class KeyExtractionFailed(Exception):
            """Raised when content key extraction or resolution fails."""

            error_code = APIErrorCode.DRM_ERROR

        class CertificateError(Exception):
            """Raised when service certificate acquisition or setup fails."""

            error_code = APIErrorCode.DRM_ERROR

        class LicenseError(Exception):
            """Raised when license challenge or parsing fails."""

            error_code = APIErrorCode.DRM_ERROR

    def __init__(
        self,
        label: str = "Custom",
        pssh_or_ticket: str | bytes | None = None,
        *,
        display_id: str | None = None,
        kid: UUID | str | None = None,
        kids: Sequence[UUID | str] | None = None,
        content_keys: dict[UUID, str] | None = None,
        ivs: dict[UUID, str] | None = None,
        iv: str | bytes | None = None,
        probe_kid: bool = False,
        session_initializer: Callable[[CustomDRM], Any] | None = None,
        key_resolver: KeyResolver | None = None,
        certificate_resolver: Callable[..., bytes | str | None] | None = None,
        challenge_builder: Callable[..., bytes | str] | None = None,
        license_requester: Callable[..., bytes | str] | None = None,
        license_parser: Callable[..., dict[UUID, str]] | None = None,
        decryptor: str | None = None,
        tool_names: Sequence[str] | None = None,
        tool_path: Path | None = None,
        command_template: Sequence[str] | None = None,
        command_builder: CommandBuilder | None = None,
        decrypt_fn: DecryptFn | None = None,
        segment_decrypt: bool | None = None,
        decrypt_mode: Literal["segment", "track", "auto"] = "auto",
        resolve_immediately: bool = True,
        extra: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        has_resolver = bool(key_resolver or (challenge_builder and license_parser))
        if not pssh_or_ticket and kid is None and not kids and not content_keys and not has_resolver:
            raise CustomDRM.Exceptions.TicketNotFound("No PSSH/ticket, KID, or resolver provided.")

        self.label = label
        self._pssh_or_ticket = pssh_or_ticket or ""
        self._display_id = display_id
        self.probe_kid = probe_kid
        self._session_initializer = session_initializer
        self._session_initialized = False
        self._key_resolver = key_resolver
        self._certificate_resolver = certificate_resolver
        self._challenge_builder = challenge_builder
        self._license_requester = license_requester
        self._license_parser = license_parser
        self._decryptor = decryptor
        self._tool_names: tuple[str, ...] = tuple(tool_names) if tool_names else (
            ("bbtsdecrypt", "bbtsdecryptor", "bbts-decrypt", "bbts-decryptor") if decryptor == "bbts" else ()
        )
        self._tool_path = tool_path
        self._command_template: tuple[str, ...] | None = tuple(command_template) if command_template else None
        self._command_builder = command_builder or default_command_builder
        self._decrypt_fn = decrypt_fn
        if decrypt_mode == "segment":
            self._segment_decrypt: bool | None = True
        elif decrypt_mode == "track":
            self._segment_decrypt = False
        else:
            self._segment_decrypt = segment_decrypt
        self._decrypted_segments: int = 0

        parsed_kids: list[UUID] = []
        if kids:
            for item in kids:
                parsed_kid = item if isinstance(item, UUID) else UUID(hex=item)
                if parsed_kid not in parsed_kids:
                    parsed_kids.append(parsed_kid)
        if kid is not None:
            parsed_kid = kid if isinstance(kid, UUID) else UUID(hex=kid)
            if parsed_kid not in parsed_kids:
                parsed_kids.insert(0, parsed_kid)

        self._kid: UUID | None = parsed_kids[0] if parsed_kids else None
        self._extra_kids: list[UUID] = parsed_kids
        self.content_keys: dict[UUID, str] = dict(content_keys or {})
        self.ivs: dict[UUID, str] = dict(ivs or {})
        if isinstance(iv, bytes):
            self._iv_hex: str | None = iv.hex()
        else:
            self._iv_hex = iv
        if self._kid is None and self.content_keys:
            self._kid = next(iter(self.content_keys))
        self.extra: dict[str, Any] = dict(extra or {})
        self.data: dict[str, Any] = dict(kwargs)

        if resolve_immediately and key_resolver and not self.content_keys:
            self.extract_keys()

    def _ensure_session_initialized(self) -> None:
        if self._session_initializer and not self._session_initialized:
            self._session_initializer(self)
            self._session_initialized = True

    def extract_keys(self) -> dict[UUID, str]:
        """Run `session_initializer` (if any) and `key_resolver` to populate `self.content_keys`."""
        if not self._key_resolver:
            return self.content_keys
        try:
            self._ensure_session_initialized()
            result = self._key_resolver(self)
            if isinstance(result, dict):
                self.content_keys.update(result)
                if self._kid is None and self.content_keys:
                    self._kid = next(iter(self.content_keys))
            elif isinstance(result, tuple) and len(result) == 2:
                resolved_kid, resolved_key = result
                if resolved_kid is not None:
                    self._kid = resolved_kid if isinstance(resolved_kid, UUID) else UUID(hex=resolved_kid)
                if self._kid and resolved_key:
                    self.content_keys[self._kid] = resolved_key
            return self.content_keys
        except CustomDRM.Exceptions.KeyExtractionFailed:
            raise
        except Exception as e:
            raise CustomDRM.Exceptions.KeyExtractionFailed(f"Failed to extract keys: {e}") from e

    def get_content_keys(
        self,
        *,
        certificate: Callable[..., Any] | bytes | str | None = None,
        licence: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> dict[UUID, str]:
        """Resolve content keys via `key_resolver` or certificate/challenge/license pipeline."""
        if self.content_keys:
            return self.content_keys

        if self._key_resolver:
            return self.extract_keys()

        if self._challenge_builder and self._license_parser:
            self._ensure_session_initialized()

            cert_data: Any = None
            if self._certificate_resolver:
                try:
                    cert_data = self._certificate_resolver(self, **kwargs)
                except Exception as e:
                    raise CustomDRM.Exceptions.CertificateError(f"Failed to resolve certificate: {e}") from e
            elif callable(certificate):
                try:
                    cert_data = certificate(challenge=b"")
                except TypeError:
                    cert_data = certificate()
                except Exception as e:
                    raise CustomDRM.Exceptions.CertificateError(f"Failed to fetch certificate: {e}") from e
            else:
                cert_data = certificate

            try:
                challenge = self._challenge_builder(self, cert_data, **kwargs)
            except Exception as e:
                raise CustomDRM.Exceptions.LicenseError(f"Failed to build license challenge: {e}") from e

            requester = self._license_requester or licence
            if not requester:
                raise CustomDRM.Exceptions.LicenseError("No license requester provided for CustomDRM.")

            try:
                license_response = requester(challenge=challenge, **kwargs) if self._license_requester else requester(
                    challenge=challenge
                )
                keys = self._license_parser(self, license_response, **kwargs)
            except CustomDRM.Exceptions.LicenseError:
                raise
            except Exception as e:
                raise CustomDRM.Exceptions.LicenseError(f"Failed to license CustomDRM: {e}") from e

            if keys:
                self.content_keys.update(keys)
                if self._kid is None:
                    self._kid = next(iter(self.content_keys))
            return self.content_keys

        raise CustomDRM.Exceptions.KeyExtractionFailed("No key resolver or challenge/license pipeline configured.")

    @property
    def needs_licensing(self) -> bool:
        """Whether this DRM still needs `get_content_keys` called during key resolution."""
        return not self.content_keys and bool(self._key_resolver or (self._challenge_builder and self._license_parser))

    def to_dict(self) -> dict[str, Any]:
        """This DRM in the export form; see `wire.drm_to_dict`."""
        from unshackle.core.wire import drm_to_dict

        return drm_to_dict(self)

    @property
    def kid(self) -> UUID | None:
        return self._kid

    @property
    def kids(self) -> list[UUID]:
        merged = list(self._extra_kids)
        for k in self.content_keys:
            if k not in merged:
                merged.append(k)
        return merged

    @property
    def key(self) -> str | None:
        if self._kid and self._kid in self.content_keys:
            return self.content_keys[self._kid]
        if self.content_keys:
            return next(iter(self.content_keys.values()))
        return None

    @property
    def iv_hex(self) -> str | None:
        if self._kid and self._kid in self.ivs:
            return self.ivs[self._kid]
        if self._iv_hex:
            return self._iv_hex
        if self.ivs:
            return next(iter(self.ivs.values()))
        return None

    @property
    def pssh(self) -> str:
        if isinstance(self._pssh_or_ticket, bytes):
            try:
                return self._pssh_or_ticket.decode("utf-8")
            except UnicodeDecodeError:
                try:
                    return self._pssh_or_ticket.decode("ascii")
                except UnicodeDecodeError:
                    return base64.b64encode(self._pssh_or_ticket).decode("ascii")
        return self._pssh_or_ticket

    @property
    def display_id(self) -> str:
        return self._display_id or self.pssh

    @property
    def decryptor(self) -> str | None:
        return self._decryptor

    @property
    def tool_names(self) -> tuple[str, ...]:
        return self._tool_names

    @property
    def command_template(self) -> tuple[str, ...] | None:
        return self._command_template

    @property
    def tool(self) -> Path | None:
        if self._tool_path is None and self._tool_names:
            self._tool_path = find_tool(*self._tool_names)
        return self._tool_path

    @property
    def supports_segment_decrypt(self) -> bool:
        return self._segment_decrypt is not False

    @property
    def track_decrypted(self) -> bool:
        return self._segment_decrypt is False and self._decrypted_segments > 0

    @property
    def key_pair(self) -> str:
        if self._kid and self.key:
            return f"{self._kid.hex}:{self.key}"
        return ""

    def decrypt_segment(self, segment_path: Path, output_path: Path | None = None, **context: Any) -> None:
        self._execute_decrypt(segment_path, output_path, timeout=60, **context)
        self._decrypted_segments += 1

    def decrypt(self, path: Path, output_path: Path | None = None, *, is_segment: bool = False, **context: Any) -> None:
        if is_segment:
            return self.decrypt_segment(path, output_path, **context)

        if self._decrypted_segments > 0:
            log.debug(
                "%s: Track already decrypted during segment downloads (%s segments)",
                self.label,
                self._decrypted_segments,
            )
            return

        self._execute_decrypt(path, output_path, **context)
        if output_path and self._segment_decrypt is False:
            self._decrypted_segments += 1

    def _build_cli_command(self, tool: Path, src: Path, dst: Path, kid_hex: str, key_hex: str) -> Sequence[str | Path]:
        if self._command_template:
            mapping = {
                "tool": str(tool),
                "src": str(src),
                "dst": str(dst),
                "kid": kid_hex,
                "key": key_hex,
                "iv": self.iv_hex or "",
            }
            return [tool, *(part.format(**mapping) for part in self._command_template)]
        return self._command_builder(tool, src, dst, kid_hex, key_hex)

    def _execute_decrypt(
        self,
        path: Path,
        output_path: Path | None = None,
        *,
        timeout: float | None = None,
        **context: Any,
    ) -> None:
        if not path or not path.exists():
            raise ValueError(f"Target file does not exist: {path}")

        if not self.content_keys and not self.key:
            raise CustomDRM.Exceptions.KeyExtractionFailed("Missing content key for decryption.")

        target_output = output_path or path
        temp_out = target_output.with_stem(f"{target_output.stem}_decrypted")

        if self._decrypt_fn:
            try:
                try:
                    self._decrypt_fn(path, temp_out, self.content_keys, **context)
                except TypeError:
                    self._decrypt_fn(path, temp_out, self.content_keys)
            except BaseException:
                temp_out.unlink(missing_ok=True)
                raise
            temp_out.replace(target_output)
            return

        tool = self.tool
        if tool and not tool.exists():
            raise RuntimeError(f"{self.label} decryption tool missing: {tool}")

        if tool:
            kid_hex = self._kid.hex if self._kid else "0" * 32
            key_hex = self.key or ""
            run_step(
                self._build_cli_command(tool, path, temp_out, kid_hex, key_hex),
                output=temp_out,
                label=f"{self.label} decryption of {path.name}",
                timeout=timeout,
            )
            temp_out.replace(target_output)
            return

        builtin = _BUILTIN_DECRYPTORS.get(self._decryptor or "")
        if builtin:
            try:
                builtin(path, temp_out, self, **context)
            except BaseException:
                temp_out.unlink(missing_ok=True)
                raise
            temp_out.replace(target_output)
            return

        raise RuntimeError(f"No decryptor or external tool configured for {self.label} DRM.")
