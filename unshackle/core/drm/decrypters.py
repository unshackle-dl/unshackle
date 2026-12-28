"""Whole-file CENC decryption with boltcutter, mp4decrypt or shaka-packager, shared by Widevine, PlayReady and ClearKeyCENC."""

import contextlib
import json
import logging
import signal
import subprocess
from collections.abc import Callable, Collection
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import UUID

import click

from unshackle.core import binaries
from unshackle.core.config import config
from unshackle.core.drm.key_args import _hex, shaka_noise
from unshackle.core.drm.verify import (
    OwnKid,
    decrypter_for,
    has_encrypted_sample_entry,
    kidless_track_kids,
    overriding_kids,
    read_top_level_box,
)
from unshackle.core.remote_protocol import APIErrorCode, coded
from unshackle.core.utilities import log_event
from unshackle.core.utils.subprocess import ToolFailed, log_tool_run, run_tool, tool_reason

log = logging.getLogger(__name__)

TOOLS = {"mp4decrypt": "mp4decrypt", "boltcutter": "boltcutter"}
WEBM_SHOWN: set[str] = set()
"""The names of the WebM files whose swap of mp4decrypt for shaka-packager the run showed."""


def mp4decrypt_or_shaka(drm: Any, path: Path) -> None:
    """Decrypt ``path`` with mp4decrypt, and again with shaka-packager when mp4decrypt copied it through.

    mp4decrypt copies a track it has no content key for unchanged, so its first moof stays the same.
    """
    first_moof = read_top_level_box(path, b"moof")
    drm.decrypt_with_mp4decrypt(path)
    if has_encrypted_sample_entry(path) and read_top_level_box(path, b"moof") == first_moof:
        log.warning(f"mp4decrypt left {path.name} encrypted, decrypting it with shaka-packager")
        drm.decrypt_with_shaka_packager(path)


class NoContentKey(click.ClickException):
    """The fragments of a file set KIDs that the DRM holds no content key for."""

    error_code = APIErrorCode.DRM_ERROR

    def __init__(self, kids: list[UUID], name: str) -> None:
        super().__init__(f"No content key for KID {kids[0].hex} of {name}")
        self.kids = kids


def misread_kids(drm: Any, own: Collection[OwnKid]) -> set[UUID | None]:
    """The KIDs of ``own`` (``verify.overriding_kids``) whose samples only boltcutter decrypts; None for clear samples.

    mp4decrypt and shaka-packager use the content key of the sample entry for them and report no error. That is the
    right content key when, for example, ``zero_kid_key`` gives the one of the fragment to an all-zero KID.
    """
    if not own:
        return set()
    keys = drm.content_keys
    given = dict(arg.lower().split(":") for arg in drm.mp4decrypt_key_args()[1::2])
    return {kid for default, kid in own if kid not in keys or _hex(keys[kid]) != given.get(_hex(default))}


def decrypt_own_kids(drm: Any, path: Path, kids: set[UUID | None], refusal: str | None = None) -> None:
    """Decrypt ``path``, which has samples of the ``misread_kids`` ``kids``, in place with boltcutter, or stop with one line.

    ``refusal`` is the reason of a boltcutter that refused the file already.
    """
    named = sorted(kid for kid in kids if kid)
    if unkeyed := [kid for kid in named if kid not in drm.content_keys]:
        raise NoContentKey(unkeyed, path.name)
    if refusal := refusal or boltcutter(path, drm.mp4decrypt_key_args):
        what = f"fragments of KID {named[0].hex}" if named else "clear samples"
        line = f"Only boltcutter decrypts the {what} in {path.name}: {refusal}"
        raise coded(click.ClickException(line), APIErrorCode.DRM_ERROR)


def decrypt_cenc(drm: Any, path: Path, drm_type: str, own: Collection[OwnKid] | None = None) -> None:
    """Decrypt ``path`` in place with the decrypter ``decrypter_for`` picks, using the content keys of ``drm``.

    A file with ``misread_kids`` goes to boltcutter in place of another decrypter. ``own`` is what
    ``verify.overriding_kids`` gives for the file, when the caller has it.
    """
    if not drm.content_keys:
        raise click.ClickException(f"Cannot decrypt the {drm_type} track: no content keys")

    if not path or not path.exists():
        raise ValueError("Tried to decrypt a file that does not exist.")

    def misread() -> set[UUID | None]:
        return misread_kids(drm, overriding_kids(path) if own is None else own)

    configured = str(getattr(config, "decryption", "")).lower()
    kids = misread() if configured != "boltcutter" else set()
    decrypter = "boltcutter" if kids or configured == "boltcutter" else decrypter_for(path)
    tool = TOOLS.get(decrypter, "shaka-packager")
    if configured == "mp4decrypt" and decrypter == "shaka" and path.name not in WEBM_SHOWN:
        WEBM_SHOWN.add(path.name)
        log.info(f"{path.name} is WebM: decrypting it with shaka-packager, not mp4decrypt")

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
    if kids:
        decrypt_own_kids(drm, path, kids)
    elif decrypter == "boltcutter" and (refusal := boltcutter(path, drm.mp4decrypt_key_args)):
        if kids := misread():
            decrypt_own_kids(drm, path, kids, refusal)
        decrypter = "mp4decrypt" if decrypter_for(path) == "mp4decrypt" else "shaka"
        tool = TOOLS.get(decrypter, "shaka-packager")
        log.debug(f"boltcutter cannot decrypt {path.name} ({refusal}), decrypting it with {tool}")
    if decrypter == "mp4decrypt":
        mp4decrypt_or_shaka(drm, path)
    elif decrypter != "boltcutter":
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


def boltcutter_keys(pairs: list[str]) -> dict[str, dict[str, str]]:
    """The keys and track_keys of a boltcutter request from the mp4decrypt KID:KEY values, whose KID can be a track ID."""
    keys: dict[str, dict[str, str]] = {"keys": {}, "track_keys": {}}
    for value in pairs:
        name, key = value.split(":")
        keys["keys" if len(name) == 32 else "track_keys"][name] = key
    return keys


def boltcutter(path: Path, key_args_for: Callable[[dict[int, UUID]], list[str]]) -> str | None:
    """Decrypt ``path`` in place with boltcutter and the keys mp4decrypt would get; the reason when it cannot.

    boltcutter refuses a file it cannot decrypt with certainty, which leaves ``path`` as it was. It writes a new
    file, so a hard link to ``path`` keeps the ciphertext. The keys go on its stdin, never on its command line.
    """
    from unshackle.core.downloaders import helper

    binary = helper.locate()
    if binary is None:
        return "no boltcutter binary"
    keys = boltcutter_keys(key_args_for(kidless_track_kids(read_top_level_box(path, b"moov") or b""))[1::2])
    output_path = path.with_stem(f"{path.stem}_decrypted")
    request = json.dumps({"input": str(path), "output": str(output_path), **keys})
    cmd = [str(binary), "decrypt"]
    output_path.unlink(missing_ok=True)
    start = monotonic()
    try:
        p = subprocess.Popen(  # noqa: S603 - the binary path comes from the operator's environment
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert p.stdin is not None and p.stdout is not None and p.stderr is not None
        try:
            p.stdin.write(request + "\n")
            p.stdin.flush()
            events = [json.loads(line) for line in p.stdout if line.startswith("{") and line.endswith("\n")]
        finally:
            # the end of its stdin cancels a run that is still going
            with contextlib.suppress(OSError):
                p.stdin.close()
            stderr = p.stderr.read()
            p.wait()
            duration_ms = round((monotonic() - start) * 1000, 1)
            log_tool_run("boltcutter decrypt", str(binary), p.returncode, duration_ms=duration_ms, handled=True)
        if p.returncode in (-signal.SIGINT, 0xC000013A):  # STATUS_CONTROL_C_EXIT
            raise KeyboardInterrupt()
        last = events[-1] if events else {}
        if last.get("ev") == "refused":
            return f"{last.get('reason')}: {last.get('message')}"
        if last.get("ev") == "error":
            failed = ToolFailed("boltcutter", p.returncode, [*cmd, request], stderr=str(last.get("message")))
            raise coded(failed, APIErrorCode.DRM_ERROR)
        if last.get("ev") == "done":
            if (size := output_path.stat().st_size) == path.stat().st_size:
                output_path.replace(path)
                return None
            reason = f"an output of {size} bytes for an input of {path.stat().st_size}"
        else:
            reason = f"exit {p.returncode}, {last.get('message') or tool_reason(stderr) or 'no output'}"
        # exit 2 with no event is a boltcutter that has no decrypt command
        if last or p.returncode != 2:
            log.warning(f"boltcutter failed on {path.name} ({reason})")
        return reason
    finally:
        with contextlib.suppress(OSError):
            output_path.unlink(missing_ok=True)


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
