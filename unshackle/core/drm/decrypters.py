"""Whole-file CENC decryption with mp4decrypt or shaka-packager, shared by Widevine, PlayReady and ClearKeyCENC."""

import contextlib
import logging
import subprocess
from collections.abc import Callable
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import UUID

import click

from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.drm.key_args import shaka_noise
from unshackle.core.drm.verify import (
    decrypter_for,
    has_encrypted_sample_entry,
    kidless_track_kids,
    read_top_level_box,
)
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.utilities import log_event
from unshackle.core.utils.subprocess import ToolFailed, run_tool

log = logging.getLogger(__name__)


def mp4decrypt_or_shaka(drm: Any, path: Path) -> None:
    """Decrypt ``path`` with mp4decrypt, and again with shaka-packager when mp4decrypt copied it through.

    mp4decrypt copies a track it has no content key for unchanged, so its first moof stays the same.
    """
    first_moof = read_top_level_box(path, b"moof")
    drm.decrypt_with_mp4decrypt(path)
    if has_encrypted_sample_entry(path) and read_top_level_box(path, b"moof") == first_moof:
        log.warning(f"mp4decrypt left {path.name} encrypted, decrypting it with shaka-packager")
        drm.decrypt_with_shaka_packager(path)


def decrypt_cenc(drm: Any, path: Path, drm_type: str) -> None:
    """Decrypt ``path`` in place with the decrypter ``decrypter_for`` picks, using the content keys of ``drm``."""
    if not drm.content_keys:
        raise click.ClickException(f"Cannot decrypt the {drm_type} track: no content keys")

    if not path or not path.exists():
        raise ValueError("Tried to decrypt a file that does not exist.")

    decrypter = decrypter_for(path)
    tool = "mp4decrypt" if decrypter == "mp4decrypt" else "shaka-packager"

    log_event(
        "drm_decrypt",
        level="DEBUG",
        message=f"Decrypting {path.name} with {tool}",
        drm_type=drm_type,
        tool=tool,
        file=path.name,
        key_count=len(drm.content_keys),
    )

    decrypt_start = monotonic()
    if decrypter == "mp4decrypt":
        mp4decrypt_or_shaka(drm, path)
    else:
        drm.decrypt_with_shaka_packager(path)

    log_event(
        "drm_decrypt_complete",
        level="DEBUG",
        message=f"Decrypted {path.name} with {tool}",
        drm_type=drm_type,
        tool=tool,
        file=path.name,
        duration_ms=round((monotonic() - decrypt_start) * 1000, 1),
        output_size=path.stat().st_size if path.exists() else 0,
    )


def mp4decrypt(path: Path, key_args_for: Callable[[dict[int, UUID]], list[str]]) -> None:
    """Decrypt ``path`` in place with mp4decrypt, taking the ``--key`` arguments from ``key_args_for(track_kids)``.

    A failure keeps ``path`` as it is and removes the output. mp4decrypt exits 0 after it fails to
    process a file and leaves a partial output, so this function also reads its stderr.
    """
    if not binaries.Mp4decrypt:
        raise coded(OSError("mp4decrypt executable not found but is required."), APIErrorCode.DRM_ERROR)

    output_path = path.with_stem(f"{path.stem}_decrypted")
    key_args = key_args_for(kidless_track_kids(read_top_level_box(path, b"moov") or b""))
    cmd = [str(binaries.Mp4decrypt), "--show-progress", *key_args, str(path), str(output_path)]

    output_path.unlink(missing_ok=True)
    try:
        p = run_tool("mp4decrypt", cmd, "mp4decrypt")
        if b"failed to process" in p.stderr:
            raise ToolFailed("mp4decrypt", p.returncode, cmd, p.stdout, p.stderr)
        if not output_path.exists():
            raise RuntimeError(f"mp4decrypt failed: output file {output_path} was not created")
        if output_path.stat().st_size == 0:
            raise RuntimeError(f"mp4decrypt failed: output file {output_path} is empty")
        output_path.replace(path)
    except (ToolFailed, RuntimeError) as e:
        raise coded(e, APIErrorCode.DRM_ERROR) from None
    finally:
        with contextlib.suppress(OSError):
            output_path.unlink(missing_ok=True)


def shaka_decrypt(path: Path, keys: str) -> None:
    """Decrypt ``path`` in place with shaka-packager and its ``--keys`` value ``keys``.

    Only a non-zero exit is a failure; its error names the last non-noise log lines.
    A track that shaka-packager skips because it has no samples leaves ``path`` as it is.
    """
    if not binaries.ShakaPackager:
        raise coded(OSError("Shaka Packager executable not found but is required."), APIErrorCode.DRM_ERROR)

    output_path = path.with_stem(f"{path.stem}_decrypted")
    config.directories.temp.mkdir(parents=True, exist_ok=True)
    arguments: list[str | Path] = [
        f"input={path},stream=0,output={output_path},output_format=MP4",
        "--enable_raw_key_decryption",
        "--keys",
        keys,
        "--use_fake_clock_for_muxer",
        "--temp_dir",
        config.directories.temp,
    ]

    cmd = [binaries.ShakaPackager, *arguments]
    p = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    stream_skipped = False
    shaka_log_buffer = ""
    assert p.stderr is not None
    for line in iter(p.stderr.readline, ""):
        line = line.strip()
        if not line:
            continue
        if "Skip stream" in line:
            stream_skipped = True
        if shaka_noise(line):
            continue
        shaka_log_buffer += f"{line}\n"

    p.wait()

    if p.returncode == 0xC000013A:  # STATUS_CONTROL_C_EXIT
        raise KeyboardInterrupt()
    if p.returncode != 0:
        raise coded(ToolFailed("shaka-packager", p.returncode, cmd, stderr=shaka_log_buffer), APIErrorCode.DRM_ERROR)

    if stream_skipped:
        log.warning(f"shaka-packager found no samples in {path.name}, kept the file as it is")
        output_path.unlink(missing_ok=True)
    else:
        output_path.replace(path)
